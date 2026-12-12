"""infra/aibroker-retention.sh, run with a fake docker on PATH: it must only ever delete what the
rules say, delete nothing in --dry-run, and stop on the first failing statement."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "infra" / "aibroker-retention.sh"
needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")

STUB_DOCKER = r"""#!/bin/bash
echo "$*" >> "$STUB_LOG"
[ -n "${STUB_FAIL:-}" ] && exit 1
echo 7
"""


def _run(tmp_path: Path, *args: str, **env_extra: str):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "docker").write_bytes(STUB_DOCKER.encode())
    (bindir / "docker").chmod(0o755)
    log = tmp_path / "log.txt"
    log.write_text("")
    env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
           "STUB_LOG": str(log), **env_extra}
    proc = subprocess.run([shutil.which("bash"), str(SCRIPT), *args], env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    return proc, log.read_text().splitlines()


@needs_bash
def test_dry_run_only_counts(tmp_path):
    proc, log = _run(tmp_path, "--dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(log) == 4
    assert all("SELECT count(*) FROM" in line for line in log)
    assert not any("DELETE" in line or "VACUUM" in line for line in log)


@needs_bash
def test_real_run_deletes_by_age_and_never_open_jobs(tmp_path):
    proc, log = _run(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    deletes = [line for line in log if "DELETE FROM" in line]
    assert [line.split("DELETE FROM ")[1].split()[0] for line in deletes] == [
        "usage_log", "agent_run_events", "deep_jobs", "deep_job_files"]
    assert "created_at < (now() at time zone 'utc') - interval '90 days'" in deletes[0]
    assert "status NOT IN ('pending', 'running')" in deletes[2]
    assert "expires_at < (now() at time zone 'utc')" in deletes[3]
    # parallel vacuum workers need more /dev/shm than the postgres container has
    assert [line for line in log if "VACUUM" in line and "PARALLEL 0" not in line] == []


@needs_bash
@pytest.mark.parametrize(("args", "env"), [((), {"RETENTION_DAYS": "10"}),
                                           ((), {"RETENTION_DAYS": "90; drop"}),
                                           (("--execute",), {})])
def test_bad_settings_touch_nothing(tmp_path, args, env):
    proc, log = _run(tmp_path, *args, **env)
    assert proc.returncode == 2
    assert log == []


@needs_bash
def test_a_failing_statement_stops_the_run(tmp_path):
    proc, log = _run(tmp_path, STUB_FAIL="1")
    assert proc.returncode != 0
    assert len(log) == 1
