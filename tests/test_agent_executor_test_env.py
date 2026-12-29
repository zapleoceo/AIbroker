from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from aibroker.agent import executor_test_env as envs
from aibroker.agent.codex_cli import CodexCLI


@pytest.fixture
def db():
    """Dependency selection is independent of the database."""
    yield


@pytest.fixture
def project(tmp_path):
    workspace = tmp_path / 'work' / 'muai'
    workspace.mkdir(parents=True)
    (workspace / 'requirements.lock').write_text('pytest==9.1.1\n')
    target = tmp_path / 'envs' / 'muai'
    (target / 'bin').mkdir(parents=True)
    (target / 'bin' / 'python').touch()
    hashes = {'requirements.lock': hashlib.sha256((workspace / 'requirements.lock').read_bytes()).hexdigest()}
    (target / 'manifests.json').write_text(json.dumps(hashes))
    return workspace, target


def test_selects_project_environment_without_inheriting_secrets(project):
    workspace, target = project
    result = envs.environment_for(workspace, {'PATH': '/usr/bin', 'SECRET': 'hidden'}, target.parent)
    assert result['PATH'] == f'{target}/bin:/usr/bin'
    assert result['VIRTUAL_ENV'] == str(target)
    assert 'SECRET' not in result
    assert not envs.environment_for(workspace.with_name('other'), {}, target.parent)


@pytest.mark.parametrize('damage', ['changed', 'deleted', 'broken-json', 'traversal', 'new-lock'])
def test_stale_or_invalid_manifest_does_not_select_environment(project, damage):
    workspace, target = project
    if damage == 'changed':
        (workspace / 'requirements.lock').write_text('pytest==8.0\n')
    elif damage == 'deleted':
        (workspace / 'requirements.lock').unlink()
    elif damage == 'broken-json':
        (target / 'manifests.json').write_text('{')
    elif damage == 'new-lock':
        (workspace / 'uv.lock').write_text('version = 1\n')
    else:
        (target / 'manifests.json').write_text('{"../outside": "digest"}')
    assert envs.environment_for(workspace, {}, target.parent) == {}


def test_requirements_build_uses_lock_and_verifies_pytest(tmp_path, monkeypatch):
    manifests = tmp_path / 'manifest'
    manifests.mkdir()
    (manifests / 'requirements.lock').write_text('pytest==9.1.1\n')
    (manifests / 'requirements.txt').write_text('pytest\n')
    destination = tmp_path / 'envs'
    target = destination / 'muai'
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        target.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(envs.subprocess, 'run', run)
    envs.build_environment('muai', manifests, destination)
    assert calls[1][0] == ['uv', 'pip', 'sync', str(manifests / 'requirements.lock'),
                           '--python', str(target / 'bin/python')]
    assert calls[1][1]['cwd'] == manifests
    assert calls[2][0][-1] == 'import pytest'
    assert (target / 'manifests.json').is_file()


def test_uv_build_is_frozen_and_does_not_install_project(tmp_path, monkeypatch):
    manifests = tmp_path / 'manifest'
    manifests.mkdir()
    (manifests / 'uv.lock').write_text('version = 1\n')
    (manifests / 'pyproject.toml').write_text('[project]\nname="example"\n')
    target = tmp_path / 'envs' / 'muai'
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        target.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(envs.subprocess, 'run', run)
    envs.build_environment('muai', manifests, target.parent)
    assert calls[0][0][:3] == ['uv', 'sync', '--frozen']
    assert '--no-install-project' in calls[0][0]
    assert '--no-python-downloads' in calls[0][0]
    assert calls[0][1]['env']['UV_PROJECT_ENVIRONMENT'] == str(target)


def test_failed_install_does_not_write_success_manifest(tmp_path, monkeypatch):
    (tmp_path / 'requirements.txt').write_text('missing\n')

    def fail(*args, **kwargs):
        raise envs.subprocess.CalledProcessError(1, args[0])

    target = tmp_path / 'envs/muai'
    target.mkdir(parents=True)
    (target / 'manifests.json').write_text('{}')
    monkeypatch.setattr(envs.subprocess, 'run', fail)
    with pytest.raises(envs.subprocess.CalledProcessError):
        envs.build_environment('muai', tmp_path, tmp_path / 'envs')
    assert not (tmp_path / 'envs/muai/manifests.json').exists()


def test_cli_process_selects_environment_and_keeps_fresh_home(tmp_path, monkeypatch):
    monkeypatch.setattr('aibroker.agent.codex_cli.environment_for',
                        lambda workspace, source: {'PATH': '/opt/test/bin:/usr/bin', 'VIRTUAL_ENV': '/opt/test'})
    adapter = CodexCLI(env={'PATH': '/usr/bin', 'CODEX_HOME': '/auth'})
    result = adapter.process_env(SimpleNamespace(workspace=str(tmp_path)))
    assert result['PATH'].startswith('/opt/test/bin:')
    assert result['HOME'] == str(tmp_path / '.agent-home')
    assert result['CODEX_HOME'] == '/auth'


def test_guidance_reports_ci_only_and_card_results(monkeypatch, tmp_path):
    monkeypatch.setattr(envs, 'environment_for', lambda *args: {})
    guidance = envs.test_guidance(tmp_path)
    assert 'No matching' in guidance
    assert 'only in CI' in guidance
    assert '/tmp' in guidance and 'Office card' in guidance


def test_selected_path_runs_isolated_python_with_workspace_sources(project):
    import os
    import subprocess
    import sys

    workspace, target = project
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', '--clear', str(target)], check=True)
    (target / 'manifests.json').write_text(json.dumps({
        'requirements.lock': hashlib.sha256((workspace / 'requirements.lock').read_bytes()).hexdigest(),
    }))
    (workspace / 'src').mkdir()
    (workspace / 'src' / 'workspace_probe.py').write_text('VALUE = "workspace"\n')
    environment = {**os.environ, **envs.environment_for(workspace, os.environ, target.parent),
                   'PYTHONPATH': str(workspace / 'src')}
    result = subprocess.run(['python', '-c',
                             'import sys, workspace_probe; print(sys.prefix); print(workspace_probe.VALUE)'],
                            cwd=workspace, env=environment, check=True, capture_output=True, text=True)
    assert result.stdout.splitlines() == [str(target), 'workspace']


def test_plain_requirements_install_includes_transitive_dependencies(tmp_path, monkeypatch):
    manifests = tmp_path / 'manifests'
    manifests.mkdir()
    (manifests / 'requirements.txt').write_text('pytest\n')
    target = tmp_path / 'envs' / 'muai'
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        target.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(envs.subprocess, 'run', run)
    envs.build_environment('muai', manifests, target.parent)
    assert calls[1][:5] == ['uv', 'pip', 'install', '--requirement', str(manifests / 'requirements.txt')]


def test_manifest_links_cannot_leave_project(project, tmp_path):
    workspace, target = project
    (workspace / 'requirements.lock').unlink()
    outside = tmp_path / 'outside'
    outside.write_text('pytest==9.1.1\n')
    (workspace / 'requirements.lock').symlink_to(outside)
    assert envs.environment_for(workspace, {}, target.parent) == {}
