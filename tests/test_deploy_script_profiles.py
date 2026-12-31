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
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "infra" / "aibroker-deploy.sh").read_text(encoding="utf-8")
COMPOSE_SERVICES = {
    # the base file last: an override repeats only parts of a service the base defines
    name: service
    for file in ("docker-compose.executor-claude.yml", "docker-compose.yml")
    for name, service in yaml.safe_load((ROOT / file).read_text(encoding="utf-8"))["services"].items()
}


def _profiled_services() -> set[str]:
    return {name for name, service in COMPOSE_SERVICES.items() if service.get("profiles")}


def _agent_services_var() -> set[str]:
    m = re.search(r'^AGENT_SERVICES="([^"]*)"', SCRIPT, re.M)
    return set(m.group(1).split()) if m else set()


def test_agent_services_list_matches_compose_profiles():
    profiled = _profiled_services()
    assert profiled, "expected at least one profiled service (agent-worker)"
    assert _agent_services_var() == profiled


def test_agent_workers_share_the_image_built_from_agent_worker():
    canonical = COMPOSE_SERVICES["agent-worker"]
    assert "agent" in canonical["profiles"]
    for name in _profiled_services():
        assert COMPOSE_SERVICES[name]["image"] == canonical["image"], name
        assert COMPOSE_SERVICES[name]["build"] == canonical["build"], name


def test_deploy_removes_a_container_whose_service_left_the_compose_file():
    """The self-hosted vision service is gone (2026-12-23): the normal deploy stops and
    deletes its container as an orphan, and nothing in the stack may still wait for it."""
    assert re.search(r'^docker compose up "\$\{UP_ARGS\[@\]\}" --remove-orphans$', SCRIPT, re.M)
    assert "vision-local" not in SCRIPT and "vision-local" not in COMPOSE_SERVICES
    for name, service in COMPOSE_SERVICES.items():
        assert "vision-local" not in (service.get("depends_on") or {}), name
        assert "cgroup_parent" not in service, name


def test_health_gate_sees_exited_containers():
    assert re.search(r'^\s*PS="\$\(docker compose .*\bps -a --format', SCRIPT, re.M)


def test_worker_up_and_dry_run_use_active_agent_only():
    lines = [ln for ln in SCRIPT.splitlines() if "--profile agent up" in ln]
    assert len(lines) == 5, lines  # the real up, its plan before, the drift check after; the return: plan and up
    for ln in lines:
        assert "$ACTIVE_AGENT" in ln
        assert "$AGENT_SERVICES" not in ln


def _merge_gate(monkeypatch, landed: str, before: str, topic: str, runs: list[dict], jobs: list[str]) -> int:
    gate = runpy.run_path(str(ROOT / ".github" / "scripts" / "require-green-ci.py"))["main"]
    api = "/repos/zapleoceo/AIbroker/actions"
    responses = {
        f"{api}/workflows/deploy.yml/runs?head_sha={topic}&event=pull_request&per_page=100": {"workflow_runs": runs},
        f"{api}/runs/42/jobs?per_page=100": {"jobs": [{"name": name, "conclusion": "success"} for name in jobs]},
    }
    monkeypatch.setitem(gate.__globals__, "git", lambda *_: landed)
    monkeypatch.setitem(gate.__globals__, "fetch", responses.__getitem__)
    monkeypatch.setenv("GITHUB_REPOSITORY", "zapleoceo/AIbroker")
    monkeypatch.setenv("PUSH_BEFORE", before)
    return gate()


CHECKED = ["docs", "quality", "affected (1)"]


def _run(topic: str, **changed: object) -> dict:
    return {"id": 42, "event": "pull_request", "conclusion": "success", "path": ".github/workflows/deploy.yml",
            "head_sha": topic, "head_repository": {"full_name": "zapleoceo/AIbroker"}, **changed}


def test_two_pull_requests_with_their_own_green_runs_land_one_after_another(monkeypatch):
    base, one, merge_one, two, merge_two = (letter * 40 for letter in "abcde")
    assert _merge_gate(monkeypatch, f"{merge_one} {base} {one}", base, one, [_run(one)], CHECKED) == 0
    # the second run was made on `base`, before the first merge
    assert _merge_gate(monkeypatch, f"{merge_two} {merge_one} {two}", merge_one, two, [_run(two)], CHECKED) == 0


@pytest.mark.parametrize(("changed", "jobs"), [
    ({"conclusion": "failure"}, CHECKED),
    ({"event": "push"}, CHECKED),
    ({"head_repository": {"full_name": "fork/AIbroker"}}, CHECKED),
    ({}, ["docs", "quality"]),
], ids=["red", "not-a-pr", "fork", "draft-run"])
def test_a_merge_without_green_checks_is_not_deployed(monkeypatch, changed, jobs):
    base, topic, merge = (letter * 40 for letter in "abc")
    assert _merge_gate(monkeypatch, f"{merge} {base} {topic}", base, topic, [_run(topic, **changed)], jobs) == 1


def test_a_direct_push_is_not_deployed(monkeypatch):
    base, landed = "a" * 40, "b" * 40
    assert _merge_gate(monkeypatch, f"{landed} {base}", base, landed, [_run(landed)], CHECKED) == 1


# --- behaviour, with a fake docker on PATH -----------------------------------

DEPLOY_SH = ROOT / "infra" / "aibroker-deploy.sh"
needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
AGENT_UP = "docker compose --profile agent up -d --no-deps"
AGENT_BUILD = "docker compose --profile agent build --quiet agent-worker"
API_DIGEST, WORKER_DIGEST = ("sha256:" + x * 64 for x in "ab")
API_ID, WORKER_ID = ("sha256:" + x * 64 for x in "12")

STUB_DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$STUB_LOG"
args=" $* "
case "$args" in
  *" pull ghcr.io/zapleoceo/aibroker-agent-worker@"*) [ -n "${STUB_PULL_FAIL:-}" ] && exit 1
                 if [ -n "${STUB_PULL_FAIL_ONCE:-}" ] && [ ! -e "$STUB_LOG.pulled" ]; then : > "$STUB_LOG.pulled"; exit 1; fi ;;
  *" image inspect "*"aibroker-api@"*)
    revision="${SSH_ORIGINAL_COMMAND%% *}"
    [ -n "${STUB_WRONG_REVISION:-}" ] && revision=wrong
    printf '%s sha256:1111111111111111111111111111111111111111111111111111111111111111\n' "$revision" ;;
  *" image inspect "*"aibroker-agent-worker@"*)
    printf '%s sha256:2222222222222222222222222222222222222222222222222222222222222222\n' "${SSH_ORIGINAL_COMMAND%% *}" ;;
  *" inspect "*"{{.State.Running}}"*) echo false ;;
  *" inspect "*"aibroker-monitor "*|*" inspect "*"aibroker-api "*)
    echo sha256:1111111111111111111111111111111111111111111111111111111111111111 ;;
  *" inspect "*"aibroker-agent-"*) echo sha256:2222222222222222222222222222222222222222222222222222222222222222 ;;
  *" config --format json "*)
    api="${STUB_COMPOSE_API:-aibroker-api:latest}"
    printf '{"services":{"api":{"image":"%s"},"monitor":{"image":"aibroker-api:latest"},"agent-worker":{"image":"aibroker-agent-worker"},"agent-worker-claude2":{"image":"aibroker-agent-worker"},"agent-worker-codex":{"image":"aibroker-agent-worker"}}}\n' "$api" ;;
  *" ps --status running --services "*)
    [ -n "${STUB_PS_FAIL:-}" ] && exit 1
    for s in $STUB_RUNNING; do echo "$s"; done ;;
  *" ps -a --format "*)
    health=healthy
    if [ -n "${STUB_IMAGE_HEALTH_FAIL:-}" ] && ! grep -qx "docker tag aibroker-api:previous aibroker-api:latest" "$STUB_LOG"; then
      exit 1
    fi
    if [ -n "${STUB_BROKEN:-}" ] && ! grep -qx "docker tag aibroker-api:previous aibroker-api:latest" "$STUB_LOG"; then
      health=unhealthy
    fi
    echo "api|$health|running|aibroker-api"
    echo "redis||running|aibroker-redis"
    echo "api||exited|aibroker-api-run-abc123"
    for s in agent-worker agent-worker-claude2 agent-worker-codex agent-git; do
      case " $STUB_RUNNING " in
        *" $s "*) echo "$s||running|aibroker-$s" ;;
        *) echo "$s||exited|aibroker-$s" ;;
      esac
    done ;;
  *" --profile agent up -d "*"--dry-run "*)
    [ -n "${STUB_PLAN_FAIL:-}" ] && { echo "no such image"; exit 1; }
    [ -n "${STUB_PLAN_EMPTY:-}" ] && exit 0
    if [ -n "${STUB_CHANGES:-}" ] && [ ! -f "$STUB_LOG.up" ]; then
      echo " DRY-RUN MODE -  Container aibroker-agent-worker  Recreate"
    else
      echo " DRY-RUN MODE -  Container aibroker-agent-worker  Running"
    fi ;;
  *" up -d "*"--dry-run "*) echo " DRY-RUN MODE -  Container aibroker-api  Running" ;;
  *" --profile agent up -d "*) touch "$STUB_LOG.up"; [ -n "${STUB_UP_FAIL:-}" ] && exit 1 ;;
  *"FROM deep_jobs"*)          # one answer per poll, the last one repeats
    read -r left rest < "$STUB_LOG.runs"
    if [ -n "$rest" ]; then echo "$rest" > "$STUB_LOG.runs"; fi
    [ "$left" = down ] && exit 1
    echo "$left" ;;
  *" compose build "*) [ -n "${STUB_BUILD_FAIL:-}" ] && exit 1 ;;
  *" tag aibroker-api:previous "*) [ -n "${STUB_RETURN_FAIL:-}" ] && exit 1 ;;
  *" config --quiet "*) [ -n "${STUB_CONFIG_FAIL:-}" ] && exit 1 ;;
  *" exec aibroker-postgres psql "*)
    [ -n "${STUB_DB_FAIL:-}" ] && exit 1
    for name in ${STUB_DB_INVALID:-}; do
      case "$args" in *"NOT indisvalid"*"'$name'"*) echo t; exit 0 ;; esac
    done
    for name in ${STUB_DB_HAS:-}; do
      case "$args" in *"'$name'"*) echo t; exit 0 ;; esac
    done
    echo f ;;
esac
exit 0
"""


def _stub(bindir: Path, name: str, body: str) -> None:
    (bindir / name).write_bytes(body.encode())
    (bindir / name).chmod(0o755)


def _run_deploy(tmp_path: Path, running: str, ps_fail: bool = False, runs: str = "0", **extra: str):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in (
        ("docker", STUB_DOCKER),
        ("git", "#!/bin/bash\nexit 0\n"),
        ("sleep", "#!/bin/bash\nexit 0\n"),
        ("flock", "#!/bin/bash\nexit 0\n"),
    ):
        _stub(bindir, name, body)
    (tmp_path / ".git").mkdir(exist_ok=True)
    log = tmp_path / "log.txt"
    log.write_text("")
    (tmp_path / "log.txt.runs").write_bytes(f"{runs}\n".encode())
    env = {
        **os.environ,
        **extra,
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
    ["agent-worker agent-worker-claude2 agent-worker-codex agent-git", "agent-worker-codex", ""],
    ids=["all", "only-codex", "none"],
)
def test_deploy_recreates_only_running_workers(tmp_path, running):
    proc, log = _run_deploy(tmp_path, running)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    builds = [line for line in log if line.startswith("docker compose ") and " build " in line]
    assert builds == ["docker compose build --quiet", AGENT_BUILD]
    ups = [ln for ln in log if ln.startswith(AGENT_UP)]
    dry = [ln for ln in log if ln.startswith("docker compose --profile agent up -d --dry-run")]
    if running:
        assert ups == [f"{AGENT_UP} {running}"]
        assert dry == [f"docker compose --profile agent up -d --dry-run --no-deps {running}"] * 2
    else:
        assert ups == []
        assert dry == []


@needs_bash
def test_deploy_aborts_when_running_probe_fails(tmp_path):
    proc, log = _run_deploy(tmp_path, "agent-worker", ps_fail=True)
    assert proc.returncode != 0
    assert not any(ln.startswith("docker compose up") for ln in log)


# --- a deploy waits for executor runs before it replaces the workers


def _polls(log: list[str]) -> list[int]:
    return [i for i, line in enumerate(log) if "FROM deep_jobs" in line]


def _at(log: list[str], start: str) -> int:
    return next(i for i, line in enumerate(log) if line.startswith(start))


@needs_bash
@pytest.mark.parametrize("runs, polls", [("0", 1), ("2", 1)], ids=["idle", "busy"])
def test_the_workers_are_replaced_after_the_executor_runs_end(tmp_path, runs, polls):
    proc, log = _run_deploy(tmp_path, "agent-worker agent-git", runs=runs, STUB_CHANGES="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    asked = _polls(log)
    assert len(asked) == polls
    # the api is updated before the wait, the workers after it, and every poll renews the pause first
    assert _at(log, "docker compose up -d --remove-orphans") < asked[0]
    assert asked[0] < _at(log, "docker compose --profile agent stop agent-worker") < _at(log, AGENT_UP)
    assert not any(" stop " in line and "agent-git" in line for line in log)
    assert asked[-1] < _at(log, AGENT_UP)
    assert all(log[i].index("INSERT INTO agent_session_leases") < log[i].index("FROM deep_jobs") for i in asked)
    assert "DELETE FROM agent_session_leases" in log[-1]
    assert "NOT updated" not in proc.stdout


@needs_bash
@pytest.mark.parametrize("runs, extra, reason, polls", [
    ("down", {}, "cannot pause executor claims", 1),
    ("0", {"STUB_PLAN_FAIL": "1"}, "docker compose gave no plan: no such image", 0),
    ("0", {"STUB_PLAN_EMPTY": "1"}, "docker compose gave no plan", 0),
], ids=["database-down", "dry-run-fails", "dry-run-empty"])
def test_without_a_confirmed_zero_the_workers_stay_and_a_rerun_finishes(tmp_path, runs, extra, reason, polls):
    proc, log = _run_deploy(tmp_path, "agent-worker", runs=runs, STUB_CHANGES="1", **extra)
    assert proc.returncode == 18, proc.stdout + proc.stderr
    assert f"::error::NOT updated, still on their previous version: agent-worker. Reason: {reason}" in proc.stdout
    assert "deployed-sha:" not in proc.stdout                     # so the workflow is red
    assert not [line for line in log if line.startswith(AGENT_UP)]
    assert "docker compose up -d --remove-orphans" in log         # the api is new
    assert len(_polls(log)) == polls
    assert len([line for line in log if "DELETE FROM agent_session_leases" in line]) == bool(polls)

    proc, log = _run_deploy(tmp_path, "agent-worker", STUB_CHANGES="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _polls(log)[-1] < _at(log, AGENT_UP) and "deployed-sha:" in proc.stdout


@needs_bash
def test_a_failed_deploy_lets_the_workers_claim_again(tmp_path):
    proc, log = _run_deploy(tmp_path, "agent-worker", STUB_CHANGES="1", STUB_UP_FAIL="1")
    assert proc.returncode != 0
    assert "DELETE FROM agent_session_leases" in log[-1]


@needs_bash
@pytest.mark.parametrize("running, changes", [("agent-worker", ""), ("", "1")], ids=["same-image", "no-worker"])
def test_nothing_waits_when_no_worker_is_replaced(tmp_path, running, changes):
    proc, log = _run_deploy(tmp_path, running, runs="1", STUB_CHANGES=changes)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not [line for line in log if "agent_session_leases" in line]


def test_deploy_waits_for_worker_stop_instead_of_polling_for_thirty_minutes():
    assert "RUNS_POLLS" not in SCRIPT
    assert "docker compose --profile agent stop $workers" in SCRIPT
    assert 'if [ "$svc" != agent-git ]' in SCRIPT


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
    worker_up = 'docker compose --profile agent up "${UP_ARGS[@]}" --no-deps $ACTIVE_AGENT'
    direct_ups = re.findall(r"^[ \t]*(docker compose --profile agent up .+)$", SCRIPT, re.M)
    assert direct_ups == [f"{worker_up} || return 1", worker_up]
    assert re.search(
        r'if \[ -n "\$DEFERRED" \]; then\n[ \t]+lift_pause[^\n]*\n'
        r'elif \[ -n "\$ACTIVE_AGENT" \]; then\n[ \t]+' + re.escape(worker_up) + r'\nfi',
        SCRIPT,
    ), "forward deploy must use only active workers and skip a deferred replacement"

    rollback = re.search(r"^return_previous\(\) \{\n(.*?)^\}", SCRIPT, re.M | re.S)
    assert rollback
    body = rollback.group(1)
    previous = 'docker tag "${image%:*}:previous" "$image" || return 1'
    guarded = re.search(
        r'if \[ -n "\$WORKERS_UP" \]; then\n[^\n]+\n[ \t]+if \[ -n "\$changes" \]; then\n'
        r'[ \t]+executor_runs_ended[^\n]*\n[ \t]+' + re.escape(worker_up) + r' \|\| return 1\n',
        body,
    )
    assert guarded and body.index(previous) < guarded.start()
    assert re.search(r'^docker compose up "\$\{UP_ARGS\[@\]\}" --remove-orphans$', SCRIPT, re.M)


@needs_bash
def test_stopped_workers_get_no_start_or_up_during_deploy(tmp_path):
    proc, log = _run_deploy(tmp_path, "agent-worker")  # claude2 and codex were stopped by the owner
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for stopped in ("agent-worker-claude2", "agent-worker-codex", "agent-git"):
        touching = [
            ln
            for ln in log
            if stopped in ln and " ps " not in ln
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
    pull_request_only = {"tested-tree", "affected"}
    assert all("github.event_name == 'pull_request'" in jobs[name] for name in pull_request_only)
    assert set(needs.replace(" ", "").split(",")) == set(jobs) - pull_request_only
    assert "always()" in notify and "contains(needs.*.result, 'failure')" in notify
    assert "Tell the owner" not in jobs["deploy"]


@needs_bash
@pytest.mark.parametrize(("flow", "deploy", "returned", "says"), [
    ("deploy", "skipped", "", "не прошла проверки перед выпуском. Работает прежняя версия"),
    ("deploy", "failure", "a" * 40, "Прежняя версия вернулась сама"),
    ("deploy", "failure", "", "нужно проверить"),
    ("full-tests", "", "", "Новая версия остаётся в работе"),
])
def test_the_owner_gets_a_plain_message(tmp_path, flow, deploy, returned, says):
    jobs = yaml.safe_load((ROOT / f".github/workflows/{flow}.yml").read_text(encoding="utf-8"))["jobs"]
    [step] = [step for step in jobs["notify-failure"]["steps"] if step["name"] == "Tell the owner"]
    script = tmp_path / "say.sh"
    script.write_bytes(b'curl() { printf "%s\\n" "$@"; }\n' + step["run"].replace("-o /dev/null", "").encode())
    done = subprocess.run(["bash", script.as_posix()], capture_output=True, encoding="utf-8", timeout=30, check=True,
                          env={**os.environ, "BOT": "b", "OWNER": "1", "RUN": "https://run", "DEPLOY": deploy,
                               "RETURNED": returned})
    text = done.stdout.split("text=", 1)[1]
    assert says in text and "https://run" in text
    assert "git" not in text and "aaaa" not in text


def test_the_whole_suite_follows_every_merge_and_holds_a_manual_recovery():
    flows = {name: yaml.safe_load((ROOT / ".github/workflows" / f"{name}.yml").read_text(encoding="utf-8"))
             for name in ("deploy", "full-tests")}
    full, deploy = flows["full-tests"], flows["deploy"]["jobs"]
    assert full["run-name"] == "Full tests of master"  # auto-release finds the run by this title
    assert full[True]["push"] == {"branches": ["master"]}  # YAML 1.1 reads the key `on` as true
    assert full["concurrency"] == {"group": "full-tests-${{ github.event_name == 'push' && 'master' "
                                            "|| github.run_id }}"}, "one run goes, the newest waits"
    assert {"test", "integration"} <= set(full["jobs"])
    assert deploy["full"]["uses"] == "./.github/workflows/full-tests.yml"
    assert "needs.full.result == 'success'" in deploy["deploy"]["if"]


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
                           ("flock", "#!/bin/bash\nexit 0\n"),
                           ("python3", f'#!/bin/bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n')):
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

    def deploy(self, command: str | None, **extra: str):
        env = {
            **os.environ,
            "PATH": str(self.bindir) + os.pathsep + os.environ["PATH"],
            "AIBROKER_DEPLOY_DIR": str(self.checkout),
            "STUB_LOG": str(self.log),
            "STUB_RUNNING": "",
            **extra,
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


def _with_image_compose(server: _Server) -> str:
    (server.origin / "docker-compose.yml").write_text("services: {}\n")
    _git(server.origin, "add", "docker-compose.yml")
    return server.commit("compose")


@needs_bash
@needs_git
def test_ci_images_are_pulled_and_verified_then_deployed_without_a_build(tmp_path):
    server = _Server(tmp_path)
    target = _with_image_compose(server)
    proc = server.deploy(f"{target} {API_DIGEST} {WORKER_DIGEST}", STUB_RUNNING="agent-worker", STUB_CHANGES="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert server.head() == target
    log = server.log.read_text()
    assert log.index(f"docker pull ghcr.io/zapleoceo/aibroker-agent-worker@{WORKER_DIGEST}") < log.index("docker tag")
    assert f"docker tag {API_ID} aibroker-api:latest" in log
    assert f"docker tag {WORKER_ID} aibroker-agent-worker:latest" in log
    assert "docker compose build" not in log and "build --quiet" not in log
    assert "docker compose up -d --no-build --pull never --remove-orphans" in log
    assert "docker compose --profile agent up -d --no-build --pull never --no-deps agent-worker" in log
    assert (f"deployed-images: ghcr.io/zapleoceo/aibroker-api@{API_DIGEST} "
            f"ghcr.io/zapleoceo/aibroker-agent-worker@{WORKER_DIGEST}") in proc.stdout.splitlines()


@needs_bash
@needs_git
@pytest.mark.parametrize(("flag", "value"), [
    ("STUB_PULL_FAIL", "1"), ("STUB_WRONG_REVISION", "1"), ("STUB_COMPOSE_API", "wrong:latest"),
])
def test_bad_image_preflight_leaves_checkout_and_running_containers_untouched(tmp_path, flag, value):
    server = _Server(tmp_path)
    target = _with_image_compose(server)
    proc = server.deploy(f"{target} {API_DIGEST} {WORKER_DIGEST}", **{flag: value})
    assert proc.returncode == 19, proc.stdout + proc.stderr
    assert server.head() == server.old
    log = server.log.read_text()
    assert "docker tag" not in log and " up " not in log and " build " not in log


@needs_bash
@needs_git
def test_a_pull_broken_by_another_deploy_is_repeated(tmp_path):
    server = _Server(tmp_path)
    target = _with_image_compose(server)
    proc = server.deploy(f"{target} {API_DIGEST} {WORKER_DIGEST}", STUB_PULL_FAIL_ONCE="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert server.head() == target
    assert server.log.read_text().count(f"docker pull ghcr.io/zapleoceo/aibroker-agent-worker@{WORKER_DIGEST}") == 2


@needs_bash
@needs_git
def test_failed_ci_image_release_uses_the_previous_local_images_without_build(tmp_path):
    server = _Server(tmp_path)
    target = _with_image_compose(server)
    proc = server.deploy(f"{target} {API_DIGEST} {WORKER_DIGEST}", STUB_IMAGE_HEALTH_FAIL="1")
    assert proc.returncode == 11, proc.stdout + proc.stderr
    assert server.head() == server.old
    log = server.log.read_text()
    assert f"returned-sha: {server.old}" in proc.stdout
    assert "docker tag aibroker-api:previous aibroker-api:latest" in log
    assert log.count("docker compose up -d --no-build --pull never --remove-orphans") == 2
    assert " build " not in log


@needs_bash
@needs_git
def test_protocol_probe_does_not_touch_checkout_or_docker(tmp_path):
    server = _Server(tmp_path)
    proc = server.deploy("aibroker-deploy-image-protocol")
    assert proc.returncode == 0 and proc.stdout.strip() == "aibroker-deploy-image-protocol: 2"
    assert server.head() == server.old and server.log.read_text() == ""


@needs_bash
@needs_git
def test_the_shared_cache_cleanup_runs_before_the_build_and_never_stops_the_deploy(tmp_path):
    server = _Server(tmp_path)
    cleanup = tmp_path / "cleanup.sh"
    cleanup.write_bytes(b'echo "cleanup lock=$BROKER_LOCK" >> "$STUB_LOG"\nexit 1\n')
    proc = server.deploy(server.gated, SHARED_CLEANUP=cleanup.as_posix())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = server.log.read_text()
    assert 0 <= log.index("cleanup lock=/none/none") < log.index("compose build")


# --- a failed deploy puts the previous version back


def test_the_previous_images_cover_every_image_the_compose_file_builds():
    built = {svc["image"] for svc in COMPOSE_SERVICES.values() if "build" in svc}
    kept = re.search(r'^BUILT_IMAGES="([^"]+)"$', SCRIPT, re.M).group(1).split()
    assert {name if ":" in name else f"{name}:latest" for name in built} == set(kept)


@needs_bash
@needs_git
@pytest.mark.parametrize("fault", ["STUB_BROKEN", "STUB_BUILD_FAIL"])
def test_a_failed_deploy_returns_the_previous_version(tmp_path, fault):
    server = _Server(tmp_path)
    proc = server.deploy(server.gated, STUB_RUNNING="agent-worker", STUB_CHANGES="1", **{fault: "1"})
    assert proc.returncode == (11 if fault == "STUB_BROKEN" else 1), proc.stdout + proc.stderr
    assert server.head() == server.old
    said = proc.stdout.splitlines()
    assert f"returned-sha: {server.old}" in said
    assert not [line for line in said if line.startswith("deployed-sha:")]
    log = server.log.read_text().splitlines()
    back = log.index("docker tag aibroker-api:previous aibroker-api:latest")
    assert "docker tag aibroker-agent-worker:previous aibroker-agent-worker:latest" in log[back:]
    assert "docker compose up -d --remove-orphans" in log[back:]
    if fault == "STUB_BUILD_FAIL":      # the workers never left the previous version
        assert not [line for line in log if line.startswith(AGENT_UP)]
    # the next release goes forward from the returned version
    assert server.deploy(server.later).returncode == 0
    assert server.head() == server.later


@needs_bash
@needs_git
def test_a_failed_return_is_said_aloud(tmp_path):
    server = _Server(tmp_path)
    proc = server.deploy(server.gated, STUB_BROKEN="1", STUB_RETURN_FAIL="1")
    assert proc.returncode == 11, proc.stdout + proc.stderr
    assert f"RETURN to {server.old} FAILED" in proc.stdout
    assert "returned-sha:" not in proc.stdout


@needs_bash
@needs_git
def test_workers_left_for_a_rerun_do_not_undo_the_release(tmp_path):
    server = _Server(tmp_path)
    proc = server.deploy(server.gated, STUB_RUNNING="agent-worker", STUB_PLAN_FAIL="1")
    assert proc.returncode == 18, proc.stdout + proc.stderr
    assert server.head() == server.gated and "returned-sha:" not in proc.stdout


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


# --- schema gate: a missing migration stops the deploy before anything changes -----

SCHEMA_FILE = "infra/sql/required-schema.txt"
COLUMN = ("worker_deaths executor_project_key model_discovery_at model_discovery quota_reading "
          "data active_version steps")  # all of them
INDEX = "ux_agent_runs_idem"
FUNCTION = "public.agent_run_may_start(bigint,text)"
OTHER_TABLES = ("public.deep_jobs public.agent_login_status public.deep_job_files "
                "public.route_queues public.route_queue_versions")
TABLES = f"{OTHER_TABLES} public.agent_runs"


def _commit_schema_file(server: _Server, text: str) -> str:
    path = server.origin / SCHEMA_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    _git(server.origin, "add", SCHEMA_FILE)
    return server.commit("needs schema")


@needs_bash
@needs_git
@pytest.mark.parametrize("env", [
    {"STUB_DB_HAS": TABLES}, {"STUB_DB_HAS": f"{TABLES} {COLUMN}"},
    {"STUB_DB_HAS": f"{TABLES} {INDEX}"},
    {"STUB_DB_HAS": f"{COLUMN} {INDEX}", "STUB_DB_FAIL": "1"},
], ids=["nothing", "no-index", "no-column", "database-unreachable"])
def test_a_missing_migration_stops_the_deploy_before_any_change(tmp_path, env):
    server = _Server(tmp_path)
    target = _commit_schema_file(server, (ROOT / SCHEMA_FILE).read_text(encoding="utf-8"))
    proc = server.deploy(target, **env)
    assert proc.returncode == 16, proc.stdout + proc.stderr
    assert server.head() == server.old                    # still the running code
    log = server.log.read_text().splitlines()
    assert log and all(ln.startswith("docker exec aibroker-postgres psql ") for ln in log), log
    assert "deployed-sha:" not in proc.stdout
    if "STUB_DB_FAIL" not in env:                         # the operator gets the exact command
        wanted = ("017_agent_runs.sql" if COLUMN in env["STUB_DB_HAS"]
                  else "036_agent_runs_executor_project.sql")
        assert f"{target}:infra/sql/migrations/{wanted}" in proc.stdout
    else:                                                 # e.g. a new server: how to start it
        assert "docker compose up -d --wait postgres" in proc.stdout


@needs_bash
@needs_git
@pytest.mark.parametrize("invalid", [True, False], ids=["invalid", "absent"])
def test_an_invalid_index_is_dropped_before_the_migration_is_applied(tmp_path, invalid):
    """The migration has IF NOT EXISTS: alone it would leave the INVALID index as it is."""
    server = _Server(tmp_path)
    target = _commit_schema_file(server, (ROOT / SCHEMA_FILE).read_text(encoding="utf-8"))
    proc = server.deploy(target, STUB_DB_HAS=f"{TABLES} {COLUMN}",
                         STUB_DB_INVALID=INDEX if invalid else "")
    assert proc.returncode == 16, proc.stdout + proc.stderr
    drop = f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX};"
    assert (drop in proc.stdout) is invalid
    if invalid:
        assert proc.stdout.index(drop) < proc.stdout.index("017_agent_runs.sql |")
    assert "DROP" not in server.log.read_text()          # printed for the operator, never run


@needs_bash
@needs_git
def test_a_missing_table_is_not_answered_with_a_migration_that_needs_it(tmp_path):
    server = _Server(tmp_path)
    target = _commit_schema_file(server, (ROOT / SCHEMA_FILE).read_text(encoding="utf-8"))
    proc = server.deploy(target, STUB_DB_HAS=OTHER_TABLES)
    assert proc.returncode == 16, proc.stdout + proc.stderr
    assert "do not exist at all: agent_runs\n" in proc.stdout
    assert "docker exec -i" not in proc.stdout            # no command that would fail
    assert server.head() == server.old


@needs_bash
@needs_git
@pytest.mark.parametrize("broken", ["ls-tree", "show"])
def test_a_git_error_does_not_skip_the_schema_gate(tmp_path, broken):
    server = _Server(tmp_path)
    target = _commit_schema_file(server, (ROOT / SCHEMA_FILE).read_text(encoding="utf-8"))
    _stub(server.bindir, "git",
          f'#!/bin/bash\n[ "$1" = {broken} ] && exit 128\nexec "{shutil.which("git")}" "$@"\n')
    proc = server.deploy(target, STUB_DB_HAS=f"{TABLES} {COLUMN} {INDEX}")
    assert proc.returncode == 16, proc.stdout + proc.stderr
    assert server.head() == server.old and server.log.read_text() == ""


@needs_bash
@needs_git
def test_an_applied_migration_lets_the_deploy_through(tmp_path):
    server = _Server(tmp_path)
    target = _commit_schema_file(server, (ROOT / SCHEMA_FILE).read_text(encoding="utf-8"))
    proc = server.deploy(target, STUB_DB_HAS=f"{COLUMN} {INDEX} {FUNCTION}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert server.head() == target
    asked = [ln for ln in server.log.read_text().splitlines() if "psql" in ln]
    assert len(asked) == 10 and not any(re.search(r"\b(ALTER|CREATE|INSERT)\b", ln) for ln in asked)
    index = next(ln for ln in asked if INDEX in ln)       # not just any index of that name
    assert "t.relname = 'agent_runs'" in index and "indisvalid AND i.indisunique" in index
    function = next(ln for ln in asked if FUNCTION in ln)
    assert f"to_regprocedure('{FUNCTION}')" in function     # the rest: tests/test_agent_db_role.py


@needs_bash
@needs_git
def test_a_missing_function_stops_the_deploy_before_any_change(tmp_path):
    server = _Server(tmp_path)
    target = _commit_schema_file(server, (ROOT / SCHEMA_FILE).read_text(encoding="utf-8"))
    proc = server.deploy(target, STUB_DB_HAS=f"{COLUMN} {INDEX}")
    assert proc.returncode == 16, proc.stdout + proc.stderr
    assert server.head() == server.old
    assert f"{target}:infra/sql/migrations/044_agent_run_may_start.sql" in proc.stdout
    assert "do not exist at all" not in proc.stdout


@needs_bash
@needs_git
@pytest.mark.parametrize("line", [
    "column agent_runs.x');DROP 036.sql", "function public.agent_run_may_start 044.sql",
    "function public.f(bigint');DROP) 044.sql", "column agent_runs.x(bigint) 036.sql"])
def test_an_unreadable_schema_line_never_reaches_the_database(tmp_path, line):
    server = _Server(tmp_path)
    target = _commit_schema_file(server, line + "\n")
    proc = server.deploy(target)
    assert proc.returncode == 16, proc.stdout + proc.stderr
    assert server.head() == server.old and server.log.read_text() == ""


# --- compose gate: a variable the new compose files need is asked for before anything changes ---

CLAUDE_COMPOSE = "docker-compose.executor-claude.yml"


def _commit_compose(server: _Server, *names: str) -> str:
    for name in names:
        (server.origin / name).parent.mkdir(exist_ok=True)
        (server.origin / name).write_text("services: {}\n")
        _git(server.origin, "add", name)
    return server.commit("compose")


@needs_bash
@needs_git
@pytest.mark.parametrize("compose_file, fail, code", [
    (None, "", 0), (f'"docker-compose.yml:{CLAUDE_COMPOSE}"', "", 0),
    (f"docker-compose.yml:{CLAUDE_COMPOSE}", "1", 17),
    ("docker-compose.yml:docker-compose.gone.yml", "", 17), ("docker-compose.yml:../other.yml", "", 17)],
    ids=["no-setting", "two-files", "variable-missing", "file-missing", "outside"])
def test_the_target_compose_files_are_read_before_the_checkout_moves(tmp_path, compose_file, fail, code):
    server = _Server(tmp_path)
    target = _commit_compose(server, "docker-compose.yml", CLAUDE_COMPOSE)
    (server.checkout / ".env").write_text("" if compose_file is None else f"COMPOSE_FILE={compose_file}\n")
    proc = server.deploy(target, STUB_CONFIG_FAIL=fail)
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert server.head() == (target if code == 0 else server.old)
    log = server.log.read_text().splitlines()
    checks = [ln for ln in log if " config --quiet" in ln]
    if code:
        assert log == checks                                 # no build, no up
        assert "nothing was changed" in proc.stdout
    else:
        assert log[0] == checks[0] and "/docker-compose.yml" in checks[0]
        assert (f"/{CLAUDE_COMPOSE}" in checks[0]) is (compose_file is not None)


@needs_bash
@needs_git
@pytest.mark.parametrize("name, where, said", [
    ("docker-compose.local.yml", "server", "exists only on this server"),
    ("docker-compose.gone.yml", "nowhere", "does not have"),
    ("infra/docker-compose.x.yml", "target", "not at the top of the checkout"),
    ("compose.yml", "target", "reads only files named docker-compose"),
    ("docker-compose.x.yaml", "target", None),
], ids=["untracked", "gone", "subdirectory", "other-name", "yaml"])
def test_the_compose_gate_says_why_it_cannot_read_a_file(tmp_path, name, where, said):
    server = _Server(tmp_path)
    target = _commit_compose(server, "docker-compose.yml", *([name] if where == "target" else []))
    if where == "server":
        (server.checkout / name).write_text("services: {}\n")
    (server.checkout / ".env").write_text(f"COMPOSE_FILE=docker-compose.yml:{name}\n")
    proc = server.deploy(target)
    assert proc.returncode == (17 if said else 0), proc.stdout + proc.stderr
    assert server.head() == (server.old if said else target)
    if said:
        line = next(ln for ln in proc.stdout.splitlines() if f"names {name}, " in ln)
        assert said in line and "nothing was changed" in line


@needs_bash
@needs_git
@pytest.mark.parametrize("setting", ["", "COMPOSE_FILE=\n", "COMPOSE_FILE=docker-compose.yml\n"],
                         ids=["unset", "empty", "named"])
@pytest.mark.parametrize("where", ["target", "server"])
def test_the_compose_gate_reads_the_override_file_compose_would_load(tmp_path, where, setting):
    override = "docker-compose.override.yml"
    server = _Server(tmp_path)
    target = _commit_compose(server, "docker-compose.yml", *([override] if where == "target" else []))
    if where == "server":
        (server.checkout / override).write_text("services: {}\n")
    (server.checkout / ".env").write_text(setting)
    proc = server.deploy(target, STUB_CONFIG_FAIL="1")
    assert proc.returncode == 17, proc.stdout + proc.stderr
    assert server.head() == server.old
    check = server.log.read_text().splitlines()[0]
    loaded = "docker-compose.yml" not in setting             # compose adds it only without COMPOSE_FILE
    assert " config --quiet" in check and (override in check) is loaded
    assert (f"{server.checkout}/{override}" in check) is (loaded and where == "server")


def test_the_schema_file_names_real_migrations_and_objects():
    lines = [ln.split() for ln in (ROOT / SCHEMA_FILE).read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.startswith("#")]
    assert lines
    for kind, name, migration in lines:
        assert kind in ("column", "index", "unique_index", "function")
        body = (ROOT / "infra/sql/migrations" / migration).read_text(encoding="utf-8")
        table, _, item = name.partition(".")
        item = item.partition("(")[0]
        assert item and table in body and item in body


def _step_script(name: str) -> str:
    text = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    step = text.split(f"      - name: {name}\n", 1)[1]
    step = step.split("\n      - name:", 1)[0]
    assert "shell: bash" in step
    block = step.split("        run: |\n", 1)[1]
    return "".join(line[10:] + "\n" for line in block.splitlines())


SSH_STUB = 'ssh() { printf "%s\\n" "$@" > sent.txt; printf "%s\\n" "$STUB_SAID"; return "$STUB_CODE"; }\n'
SSH_ARGS = ["-p", "1", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "root@host.test"]


@needs_bash
@pytest.mark.parametrize(("receipt", "passes"), [
    ("aibroker-deploy-image-protocol: 2", True), ("aibroker-deploy-image-protocol: 1", False),
])
def test_workflow_probe_sends_only_the_protocol_command(tmp_path, receipt, passes):
    env = {**os.environ, "HOST": "host.test", "PORT": "1", "STUB_SAID": receipt, "STUB_CODE": "0"}
    proc = subprocess.run(
        [shutil.which("bash"), "-c", SSH_STUB + _step_script("Verify installed image-deploy entrypoint")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert (tmp_path / "sent.txt").read_text().splitlines() == [*SSH_ARGS, "aibroker-deploy-image-protocol"]


@needs_bash
@pytest.mark.parametrize(
    ("server_says", "ssh_exit", "passes"),
    [("deployed-sha: {sha}\n{images}", 0, True), ("all services healthy", 0, False),
     ("deployed-sha: {other}\n{images}", 0, False), ("deployed-sha: {sha}", 0, False),
     ("deployed-sha: {sha}\n{images}", 14, False)],
    ids=["confirmed", "old-entrypoint", "another-commit", "no-image-receipt", "server-failed"],
)
def test_workflow_sends_the_gated_commit_and_requires_confirmation(
    tmp_path, server_says, ssh_exit, passes
):
    sha, other = "a" * 40, "b" * 40
    images = f"deployed-images: ghcr.io/zapleoceo/aibroker-api@{API_DIGEST} ghcr.io/zapleoceo/aibroker-agent-worker@{WORKER_DIGEST}"
    env = {**os.environ, "GITHUB_SHA": sha, "HOST": "host.test", "PORT": "1", "GITHUB_OUTPUT": "output.txt",
           "API_DIGEST": API_DIGEST, "WORKER_DIGEST": WORKER_DIGEST,
           "STUB_SAID": server_says.format(sha=sha, other=other, images=images), "STUB_CODE": str(ssh_exit)}
    proc = subprocess.run([shutil.which("bash"), "-c", SSH_STUB + _step_script("Trigger restricted deploy")], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=60, check=False)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert (tmp_path / "sent.txt").read_text().splitlines() == [*SSH_ARGS, f"{sha} {API_DIGEST} {WORKER_DIGEST}"]
    assert (tmp_path / "output.txt").read_text() == f"code={ssh_exit}\n"


@needs_bash
@pytest.mark.parametrize(("code", "outside"), [
    ("15", True), ("16", True), ("18", True), ("19", True), ("255", True), ("", True), ("0", False), ("11", False), ("17", False)])
def test_workflow_asks_to_revert_only_a_broken_change(tmp_path, code, outside):
    env = {**os.environ, "GITHUB_SHA": "a" * 40, "CODE": code,
           "GITHUB_OUTPUT": "output.txt", "GITHUB_STEP_SUMMARY": "summary.txt"}
    subprocess.run([shutil.which("bash"), "-c", _step_script("Name the change to revert")], cwd=tmp_path,
                   env=env, capture_output=True, timeout=60, check=True)
    assert ("git revert" not in (tmp_path / "summary.txt").read_text(encoding="utf-8")) is outside
    assert (tmp_path / "output.txt").read_text(encoding="utf-8").startswith("outside=" if outside else "returned=")


def test_image_publish_is_gated_and_the_operator_confirms_before_ssh():
    jobs = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))["jobs"]
    images, deploy = jobs["images"], jobs["deploy"]
    assert images["permissions"] == {"contents": "read", "packages": "write"}
    assert "premerge-proof" in images["needs"] and "needs.full.result == 'success'" in images["if"]
    worker = next(step for step in images["steps"] if step.get("id") == "worker")
    assert worker["with"]["build-args"] == "BASE_IMAGE=ghcr.io/zapleoceo/aibroker-api@${{ steps.api.outputs.digest }}"
    assert "images" in deploy["needs"]
    names = [step["name"] for step in deploy["steps"]]
    assert (names.index("Require operator confirmation of the image entrypoint") < names.index("Set up SSH")
            < names.index("Verify installed image-deploy entrypoint") < names.index("Trigger restricted deploy"))
