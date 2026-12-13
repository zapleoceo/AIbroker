"""Regression: the restricted deploy script must cover compose-profiled services.

Services under `profiles:` are invisible to a plain `docker compose build/up/ps`,
so deploy never rebuilt or checked them (agent-worker ran stale code on prod,
2026-10-13). The script names them explicitly; this test keeps that list equal to
the compose file and pins the build order and the `ps -a` health gate.

Also pins that production gets exactly the commit whose CI gates passed, never an
older one than it already has.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "infra" / "aibroker-deploy.sh").read_text(encoding="utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def _profiled_services() -> set[str]:
    found: set[str] = set()
    in_services = False
    current = ""
    for line in COMPOSE.splitlines():
        if re.match(r"^services:\s*$", line):
            in_services = True
        elif re.match(r"^\S", line):
            in_services = False
        elif in_services:
            if m := re.match(r"^  ([\w.-]+):\s*$", line):
                current = m.group(1)
            elif current and re.match(r"^    profiles:", line):
                found.add(current)
    return found


def _agent_services_var() -> set[str]:
    m = re.search(r'^AGENT_SERVICES="([^"]*)"', SCRIPT, re.M)
    return set(m.group(1).split()) if m else set()


def test_agent_services_list_matches_compose_profiles():
    profiled = _profiled_services()
    assert profiled, "expected at least one profiled service (agent-worker)"
    assert _agent_services_var() == profiled


def test_agent_build_line_covers_profiled_services_after_default_build():
    lines = SCRIPT.splitlines()
    default = [i for i, ln in enumerate(lines) if re.match(r"^docker compose build\b", ln)]
    agent = [i for i, ln in enumerate(lines) if re.match(r"^docker compose --profile agent build\b", ln)]
    assert default, "default `docker compose build` missing"
    assert agent, "agent-profile build missing"
    assert max(default) < min(agent), "default services must build before the workers (base image)"
    assert "$AGENT_SERVICES" in lines[agent[0]] or all(
        s in lines[agent[0]] for s in _profiled_services()
    )


def test_health_gate_sees_exited_containers():
    assert re.search(r'^\s*PS="\$\(docker compose .*\bps -a --format', SCRIPT, re.M)


def test_worker_up_and_dry_run_use_active_agent_only():
    lines = [ln for ln in SCRIPT.splitlines() if "--profile agent up" in ln]
    assert len(lines) == 2, lines  # the real up and its dry-run
    for ln in lines:
        assert "$ACTIVE_AGENT" in ln
        assert "$AGENT_SERVICES" not in ln


# --- behaviour, with a fake docker on PATH -----------------------------------

DEPLOY_SH = ROOT / "infra" / "aibroker-deploy.sh"
needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
AGENT_UP = "docker compose --profile agent up -d --no-deps"
AGENT_BUILD = "docker compose --profile agent build --quiet agent-worker agent-worker-claude2 agent-worker-codex"

STUB_DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$STUB_LOG"
args=" $* "
case "$args" in
  *" ps --status running --services "*)
    [ -n "${STUB_PS_FAIL:-}" ] && exit 1
    for s in $STUB_RUNNING; do echo "$s"; done ;;
  *" ps -a --format "*)
    echo "api|healthy|running|aibroker-api"
    echo "redis||running|aibroker-redis"
    echo "api||exited|aibroker-api-run-abc123"
    for s in $STUB_RUNNING; do echo "$s||running|aibroker-$s"; done ;;
esac
exit 0
"""


def _stub(bindir: Path, name: str, body: str) -> None:
    (bindir / name).write_bytes(body.encode())
    (bindir / name).chmod(0o755)


def _run_deploy(tmp_path: Path, running: str, ps_fail: bool = False):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (
        ("docker", STUB_DOCKER),
        ("git", "#!/bin/bash\nexit 0\n"),
        ("sleep", "#!/bin/bash\nexit 0\n"),
        ("flock", "#!/bin/bash\nexit 0\n"),
    ):
        _stub(bindir, name, body)
    (tmp_path / ".git").mkdir()
    log = tmp_path / "log.txt"
    log.write_text("")
    env = {
        **os.environ,
        "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
        "AIBROKER_DEPLOY_DIR": str(tmp_path),
        "STUB_LOG": str(log),
        "STUB_RUNNING": running,
        "SSH_ORIGINAL_COMMAND": "a" * 40,
    }
    if ps_fail:
        env["STUB_PS_FAIL"] = "1"
    proc = subprocess.run(
        [shutil.which("bash"), str(DEPLOY_SH)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return proc, log.read_text().splitlines()


@needs_bash
@pytest.mark.parametrize(
    "running",
    ["agent-worker agent-worker-claude2 agent-worker-codex", "agent-worker", ""],
    ids=["all", "one", "none"],
)
def test_deploy_recreates_only_running_workers(tmp_path, running):
    proc, log = _run_deploy(tmp_path, running)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert log.index("docker compose build --quiet") < log.index(AGENT_BUILD)
    ups = [ln for ln in log if ln.startswith(AGENT_UP)]
    dry = [ln for ln in log if ln.startswith("docker compose --profile agent up -d --dry-run")]
    if running:
        assert ups == [f"{AGENT_UP} {running}"]
        assert dry == [f"docker compose --profile agent up -d --dry-run --no-deps {running}"]
    else:
        assert ups == []
        assert dry == []


@needs_bash
def test_deploy_aborts_when_running_probe_fails(tmp_path):
    proc, log = _run_deploy(tmp_path, "agent-worker", ps_fail=True)
    assert proc.returncode != 0
    assert not any(ln.startswith("docker compose up") for ln in log)


# --- deploy contract: a worker the owner stopped stays stopped ------------------
# Pairs with `restart: unless-stopped` in docker-compose.yml: the restart policy keeps a stopped
# worker down across reboots, and deploy must not be the thing that brings it back.

FORCING = re.compile(r"--force-recreate|--always-recreate-deps|\bcompose\b.*\b(start|restart|unpause)\b")


def test_deploy_script_never_forces_or_starts_workers():
    commands = [ln.strip() for ln in SCRIPT.splitlines() if ln.strip().startswith("docker ")]
    assert commands
    for ln in commands:
        assert not FORCING.search(ln), ln
        assert not re.match(r"docker (start|restart|unpause)\b", ln), ln


def test_only_the_guarded_up_can_create_a_profiled_worker():
    guarded = re.search(
        r'if \[ -n "\$ACTIVE_AGENT" \]; then\n\s+docker compose --profile agent up -d --no-deps \$ACTIVE_AGENT\n\s*fi',
        SCRIPT,
    )
    assert guarded, "the worker `up` must sit inside an ACTIVE_AGENT guard"
    # the profile-less `up` cannot see profiled services, so it never starts a stopped worker
    assert re.search(r"^docker compose up -d --remove-orphans$", SCRIPT, re.M)


@needs_bash
def test_stopped_workers_get_no_start_or_up_during_deploy(tmp_path):
    proc, log = _run_deploy(tmp_path, "agent-worker")  # claude2 and codex were stopped by the owner
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for stopped in ("agent-worker-claude2", "agent-worker-codex"):
        touching = [
            ln
            for ln in log
            if stopped in ln and not ln.startswith(AGENT_BUILD) and " ps " not in ln
        ]
        assert touching == [], touching
    assert not [ln for ln in log if FORCING.search(ln)], log


def test_a_failed_gate_still_raises_the_deploy_alert():
    """A failed gate skips the deploy job, so an alert step inside it never ran."""
    text = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    parts = re.split(r"^  ([a-z-]+):\n", text.split("\njobs:\n", 1)[1], flags=re.M)
    jobs = dict(zip(parts[1::2], parts[2::2], strict=True))
    notify = jobs.pop("notify-failure")
    needs = re.search(r"needs: \[([^\]]*)\]", notify).group(1)
    assert set(needs.replace(" ", "").split(",")) == set(jobs)
    assert "always()" in notify and "contains(needs.*.result, 'failure')" in notify
    assert "Notify on failure" not in jobs["deploy"]


# --- the deployed commit is the gated one ---------------------------------------
# Real git (origin plus a server checkout), stubbed docker.

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")


def _git(cwd: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test",
           "-c", "commit.gpgsign=false", *args]
    done = subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


class _Server:
    """Server checkout at `old`; origin/master already has `old -> gated -> later`."""

    def __init__(self, tmp_path: Path):
        self.origin = tmp_path / "origin"
        self.checkout = tmp_path / "server"
        self.bindir = tmp_path / "bin"
        self.log = tmp_path / "log.txt"
        self.origin.mkdir()
        self.bindir.mkdir()
        self.log.write_text("")
        for name, body in (("docker", STUB_DOCKER), ("sleep", "#!/bin/bash\nexit 0\n"),
                           ("flock", "#!/bin/bash\nexit 0\n")):
            _stub(self.bindir, name, body)
        _git(self.origin, "init", "-q", "-b", "master")
        self.old = self.commit("old")
        _git(tmp_path, "clone", "-q", str(self.origin), str(self.checkout))
        self.gated = self.commit("gated")
        self.later = self.commit("later")

    def commit(self, message: str) -> str:
        _git(self.origin, "commit", "-q", "--allow-empty", "-m", message)
        return _git(self.origin, "rev-parse", "HEAD")

    def head(self) -> str:
        return _git(self.checkout, "rev-parse", "HEAD")

    def deploy(self, command: str | None):
        env = {
            **os.environ,
            "PATH": str(self.bindir) + os.pathsep + os.environ["PATH"],
            "AIBROKER_DEPLOY_DIR": str(self.checkout),
            "STUB_LOG": str(self.log),
            "STUB_RUNNING": "",
        }
        env.pop("SSH_ORIGINAL_COMMAND", None)
        if command is not None:
            env["SSH_ORIGINAL_COMMAND"] = command
        return subprocess.run([shutil.which("bash"), str(DEPLOY_SH)], env=env,
                              capture_output=True, text=True, timeout=60, check=False)


@needs_bash
@needs_git
def test_deploys_the_requested_commit_not_the_tip_of_master(tmp_path):
    server = _Server(tmp_path)
    proc = server.deploy(server.gated)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert server.head() == server.gated
    assert f"deployed-sha: {server.gated}" in proc.stdout.splitlines()


@needs_bash
@needs_git
def test_an_older_commit_never_rolls_the_server_back(tmp_path):
    server = _Server(tmp_path)
    assert server.deploy(server.later).returncode == 0
    server.log.write_text("")
    proc = server.deploy(server.gated)  # finished out of order, or an old run re-run
    assert proc.returncode == 14, proc.stdout + proc.stderr
    assert server.head() == server.later
    assert server.log.read_text() == ""
    assert "deployed-sha:" not in proc.stdout


@needs_bash
@needs_git
def test_the_same_commit_can_be_deployed_again(tmp_path):
    server = _Server(tmp_path)
    assert server.deploy(server.gated).returncode == 0
    proc = server.deploy(server.gated)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert server.head() == server.gated


@needs_bash
@needs_git
def test_a_commit_that_is_not_on_master_is_refused(tmp_path):
    server = _Server(tmp_path)
    _git(server.checkout, "commit", "-q", "--allow-empty", "-m", "local only")
    local = server.head()
    proc = server.deploy(local)
    assert proc.returncode == 13, proc.stdout + proc.stderr
    assert server.log.read_text() == ""


@needs_bash
@pytest.mark.parametrize("command", [None, "", "origin/master", "abc1234", "A" * 40,
                                     "a" * 40 + "; id"])
def test_anything_but_a_full_commit_id_is_refused_before_any_work(tmp_path, command):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "log.txt"
    log.write_text("")
    for name in ("git", "docker", "flock"):
        _stub(bindir, name, f'#!/bin/bash\necho {name} >> "$STUB_LOG"\n')
    env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
           "AIBROKER_DEPLOY_DIR": str(tmp_path), "STUB_LOG": str(log)}
    env.pop("SSH_ORIGINAL_COMMAND", None)
    if command is not None:
        env["SSH_ORIGINAL_COMMAND"] = command
    proc = subprocess.run([shutil.which("bash"), str(DEPLOY_SH)], env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert log.read_text() == ""


def _trigger_step_script() -> str:
    text = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    step = text.split("      - name: Trigger restricted deploy\n", 1)[1]
    step = step.split("\n      - name:", 1)[0]
    assert "shell: bash" in step
    block = step.split("        run: |\n", 1)[1]
    return "".join(line[10:] + "\n" for line in block.splitlines())


@needs_bash
@pytest.mark.parametrize(
    ("server_says", "ssh_exit", "passes"),
    [("deployed-sha: {sha}", 0, True), ("all services healthy", 0, False),
     ("deployed-sha: {other}", 0, False), ("deployed-sha: {sha}", 14, False)],
    ids=["confirmed", "old-entrypoint", "another-commit", "server-failed"],
)
def test_workflow_sends_the_gated_commit_and_requires_confirmation(
    tmp_path, server_says, ssh_exit, passes
):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sha, other = "a" * 40, "b" * 40
    said = server_says.format(sha=sha, other=other)
    _stub(bindir, "ssh",
          f'#!/bin/bash\necho "${{@: -1}}" > sent.txt\necho "{said}"\nexit {ssh_exit}\n')
    env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
           "GITHUB_SHA": sha, "HOST": "host.test", "PORT": "1"}
    proc = subprocess.run([shutil.which("bash"), "-c", _trigger_step_script()], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=60, check=False)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert (tmp_path / "sent.txt").read_text().strip() == sha
