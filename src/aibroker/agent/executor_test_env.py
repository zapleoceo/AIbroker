"""Build project test dependencies into worker layers and select a matching environment."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

ENV_ROOT = Path('/opt/aibroker-test-envs')


def manifest_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob('*') if p.is_file())


def build_environment(project: str, manifests: Path, destination: Path) -> None:
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', project):
        raise ValueError('invalid project key')
    files = manifest_files(manifests)
    hashes = {str(p.relative_to(manifests)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in files}
    target = destination / project
    (target / 'manifests.json').unlink(missing_ok=True)
    env = {**os.environ, 'UV_PROJECT_ENVIRONMENT': str(target)}
    if (manifests / 'uv.lock').is_file():
        command = ['uv', 'sync', '--frozen', '--all-extras', '--all-groups',
                   '--no-install-project', '--no-install-workspace', '--no-editable', '--no-python-downloads',
                   '--project', str(manifests)]
        subprocess.run(command, env=env, check=True)
    else:
        requirements = next((manifests / name for name in ('requirements.lock', 'requirements.txt')
                             if (manifests / name).is_file()), None)
        if requirements is None:
            raise ValueError('supply uv.lock + pyproject.toml or requirements.lock/requirements.txt')
        subprocess.run(['uv', 'venv', '--clear', '--no-python-downloads', str(target)], check=True)
        operation = (['sync', str(requirements)] if requirements.name == 'requirements.lock'
                     else ['install', '--requirement', str(requirements)])
        subprocess.run(['uv', 'pip', *operation, '--python', str(target / 'bin/python')],
                       cwd=manifests, check=True)
    subprocess.run([str(target / 'bin/python'), '-c', 'import pytest'], check=True)
    (target / 'manifests.json').write_text(json.dumps(hashes), encoding='utf-8')


def environment_for(workspace: Path, source: Mapping[str, str],
                    root: Path = ENV_ROOT) -> dict[str, str]:
    target = root / workspace.name
    try:
        hashes = json.loads((target / 'manifests.json').read_text(encoding='utf-8'))
        if not isinstance(hashes, dict) or not hashes:
            return {}
        primary = next((name for name in ('uv.lock', 'requirements.lock', 'requirements.txt')
                        if (workspace / name).is_file()), None)
        if primary not in hashes or (primary == 'uv.lock' and 'pyproject.toml' not in hashes):
            return {}
        for name, digest in hashes.items():
            relative = Path(name)
            if relative.is_absolute() or '..' in relative.parts:
                return {}
            candidate = workspace / relative
            if not candidate.resolve().is_relative_to(workspace.resolve()):
                return {}
            if hashlib.sha256(candidate.read_bytes()).hexdigest() != digest:
                return {}
        if not (target / 'bin/python').is_file():
            return {}
    except (OSError, ValueError, TypeError, RuntimeError):
        return {}
    return {'PATH': f"{target / 'bin'}:{source.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
            'VIRTUAL_ENV': str(target), 'PYTHONDONTWRITEBYTECODE': '1'}


def test_guidance(workspace: Path) -> str:
    selected = environment_for(workspace, {})
    state = ('Project test dependencies match the image manifests.' if selected else
             'No matching project test environment in the worker image; report missing dependencies to PM.')
    return (f'\n\nServer test environment: {state} Run tests with workspace sources first in PYTHONPATH '
            '(for example PYTHONPATH=src:. python -m pytest -p no:cacheprovider <test>). '
            'Report command, exit code, passed/failed/skipped counts and version in this Office card. '
            'Keep raw run logs outside the project (for example /tmp); use the card for the result, '
            'rather than adding pytest.txt or pytest-pg.txt to docs/evidence. '
            'Postgres integration tests are checked only in CI unless a separate test service was '
            'actually exercised; skipped tests do not confirm them.')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project')
    parser.add_argument('manifests', type=Path)
    parser.add_argument('--destination', type=Path, default=ENV_ROOT)
    args = parser.parse_args()
    build_environment(args.project, args.manifests.resolve(), args.destination.resolve())


if __name__ == '__main__':
    main()
