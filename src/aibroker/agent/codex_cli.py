"""Real adapter: CodexCLI drives the OFFICIAL OpenAI Codex CLI (`codex exec --json`).

UNVERIFIED against a real run (phase 4): the argv shape was checked against `codex exec --help` /
`codex exec resume --help` / `codex login --help` of the pinned 0.162.1 image (2026-10-11); the
JSONL parser and the login-status wording come from the public docs. Registered only when the
worker lane starts (register_real_adapters).

Safety, by construction (mirrors ClaudeCLI):
- Codex has no per-tool allow-list: it is confined by `sandbox_mode="workspace-write"` (writes only
  in the run workspace, network only for executor runs) and `approval_policy="never"`;
  `allowed_tools` must be empty. There is NO `-a` flag on `codex exec` in 0.162.1, so the policy is
  a `-c` override. Never `--dangerously-bypass-approvals-and-sandbox`, never a wider sandbox;
- `--ignore-user-config` (nothing in CODEX_HOME/config.toml is read - auth still uses CODEX_HOME)
  and `--ignore-rules`; the login method is forced with constant `-c` overrides
  (`forced_login_method="chatgpt"`, `cli_auth_credentials_store="file"`);
- `-m` / `--model=<id>` exactly as given; resume ONLY with the exact thread id (a UUID): the CLI
  would also resolve a "thread name", so anything else is refused, and never `--last`;
- the prompt goes on stdin (`-`); CLI and probe get a minimal environment (CODEX_HOME, no keys);
- auth is read here for TWO non-secret fields only: `auth_mode` and `last_refresh` of $CODEX_HOME/auth.json - never a token
  (subscription_identity.py reads a third one, the account id, and keeps only its digest).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePath

from aibroker.agent.adapter import AgentRunSpec, AuthAttestation, BillingMode, StreamEvent
from aibroker.agent.constants import GIT_WORKER_SOCKET, RPC_SOCKETS
from aibroker.agent.events import FileRef, SessionAssigned
from aibroker.agent.executor_profile import executor_profile_config
from aibroker.agent.hub_proxy import CALL_TIMEOUT_S, KEY_ENV, SERVER, HubProxy
from aibroker.agent.images import export_generated_pngs, snapshot_generated_paths
from aibroker.agent.parsers import CodexParser, parse_codex_login_status, sandbox_failure
from aibroker.agent.real_cli import Probe, SubprocessCLI
from aibroker.config import get_settings

CODEX_ENV_KEYS = ("PATH", "HOME", "CODEX_HOME", "LANG", "TMPDIR")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
# Constant overrides - never built from caller input. The one other override, the reasoning effort,
# is a closed list (adapter.Effort).
CONFIG_OVERRIDES = (
    'sandbox_mode="workspace-write"', 'approval_policy="never"',
    'forced_login_method="chatgpt"', 'cli_auth_credentials_store="file"',
    # Codex starts every `sh -lc` command with `. $CODEX_HOME/shell_snapshots/<id>.sh`. The run may not read
    # CODEX_HOME, and in dash a failed `.` ends the shell: exit code 2, no output, the command never runs.
    "features.shell_snapshot=false",
)
PERMISSION_PROFILE = "broker"
PUBLIC_TEXT_CWD = "/opt/aibroker-public-text"
# The Office (Vera room) as this ChatGPT login has it connected: app ids of `codex_apps_tools`. The
# Office sees every call of these apps as DOT, so a run gets the reading tools only: with the rest it
# could message people and approve outgoing mail in DOT's name. event_get reads personal mail.
# The value is the prefix of the tool names: the Vera hub shows the same tools as `vera__room__...`.
OFFICE_APPS = {"asdk_app_6b2a5e8e5c188191a2f89e10e810ee0b": "",
               "asdk_app_6ac7ded8497c819188ed593360c9b907": "",
               "asdk_app_6b2a5804d8188191a716da3e77a54a3c": "vera__room__"}
# `hello` is the entry: without its `instance` the Office answers no reading call. It writes one session record.
OFFICE_READ_TOOLS = ("hello", "task_get", "task_list", "room_tasks", "room_task_history",
                     "room_task_changes", "room_task_questions", "room_history", "room_message_get")
# `--disable` features for a no_shell run (codex-cli 0.162.1 `codex features list`; all eight
# still listed in 0.167.1, re-checked 2026-11-12). Verified live
# 2026-10-16: with these off, "Run: id" is answered "command execution is disabled" and the JSON
# stream has no command_execution item. image_generation stayed on in 0.162.1; in 0.167.1 the image
# tool runs through code mode, so a no_shell run makes NO image (docs/api.md, no_shell limitation).
NO_SHELL_FEATURES = ("shell_tool", "unified_exec", "code_mode_host", "browser_use",
                     "browser_use_external", "computer_use", "in_app_browser", "apps")
PUBLIC_DISABLED = ("memories", "external_agent_memory_import", "image_generation", "multi_agent",
                   "multi_agent_v2", "view_image", "plugins", "hooks", "skill_search",
                   "skill_mcp_dependency_install", "sleep_tool", "goals", "tool_suggest")
_ABS_PATH = re.compile(r"^/[A-Za-z0-9_./-]+\Z")
_WORKSPACE_PATH = re.compile(r"^(?:[A-Za-z]:)?/[A-Za-z0-9_./-]+\Z")   # a drive only on a dev box


def _empty_image_dir(path: str) -> bool:
    """A plain empty directory: the volume's mount point in the image while nothing is mounted there.
    What cannot be listed is not taken for empty."""
    try:
        return not os.path.ismount(path) and not os.listdir(path)
    except OSError:
        return False


def executor_private_dirs() -> list[str]:
    """What no command of any run may reach, where this container has it: the worker's own RPC socket
    (it accepts wake-ups and workspace checks), and the deploy keys and repos of the agent-executor
    profile. Only existing directories: the sandbox cannot mask a missing path on a read-only root.
    With the profile off and nothing mounted, ordinary runs do not depend on the profile's paths; a
    path that is mounted or holds anything is denied whatever the settings say."""
    cfg = executor_profile_config()
    keys_and_repos = [d for d in (cfg.credentials_dir, cfg.workspace_root)
                      if _ABS_PATH.match(d) and os.path.isdir(d) and (cfg.enabled or not _empty_image_dir(d))]
    socket_dir = RPC_SOCKETS["agent:codex"].parent.as_posix()
    own = [socket_dir] if _ABS_PATH.match(socket_dir) and os.path.isdir(socket_dir) else []
    git_dir = GIT_WORKER_SOCKET.parent.as_posix()        # an empty mount point unless Codex uses agent-git
    if _ABS_PATH.match(git_dir) and os.path.isdir(git_dir) and not _empty_image_dir(git_dir):
        own.append(git_dir)
    hub_dir = get_settings().AGENT_HUB_TOKEN_DIR
    if _ABS_PATH.match(hub_dir) and os.path.isdir(hub_dir):
        own.append(hub_dir)
    return [d.rstrip("/") for d in (*own, *keys_and_repos)]


def codex_hub_override(hub: HubProxy) -> str:
    """`-c` value with the hub's server. Its tools need no prompt: the hub decides what the executor may do."""
    return (f'mcp_servers={{{SERVER}={{url="{hub.url}",bearer_token_env_var="{KEY_ENV}",'
            f'default_tools_approval_mode="approve",tool_timeout_sec={CALL_TIMEOUT_S + 30:.0f}}}}}')


def office_read_override() -> str:
    """`-c` value that lets the Office reading tools run without a prompt. Under `approval_policy=never`
    Codex rejects every app tool that is not marked read-only, and the Office marks none."""
    apps = []
    for app, prefix in OFFICE_APPS.items():
        tools = ",".join(f'"{prefix}{name}"={{approval_mode="approve"}}' for name in OFFICE_READ_TOOLS)
        apps.append(f'"{app}"={{tools={{{tools}}}}}')
    return "apps={" + ",".join(apps) + "}"


def permission_overrides(codex_home: str | None, workspace: str | None, *,
                         network: bool = False, read_only: bool = False) -> list[str]:
    """`-c` values for the READ-isolation profile (Codex permission profiles, 0.162.1): the profile
    extends `:workspace` (writes only in the workspace) and DENIES reads+writes of CODEX_HOME (the
    ChatGPT auth.json) and /proc (other processes' environ) to every command the model runs. The CLI
    itself still reads its own auth - the sandbox only wraps the model's commands. The whole profile is
    one inline TOML table because `-c` does not unquote dotted keys (paths contain dots/slashes) and a
    `/proc/*/environ` glob makes Codex scan /proc and fail.

    Runs share one worker and their directories are siblings under the workspace root, so the root
    is denied too and only the run's own `workspace` is opened again (the most specific path wins).
    `executor_private_dirs` are denied to EVERY run: neither a write deploy key nor the worker's
    socket may reach a prompt.
    `network` opens outbound access for the commands (executor runs); without it even DNS fails.
    ValueError for an unusable CODEX_HOME or workspace."""
    if not codex_home or not _ABS_PATH.match(codex_home) or ".." in codex_home.split("/"):
        raise ValueError("CODEX_HOME must be an absolute plain path to build the read-deny profile")
    own = PurePath(workspace or "").as_posix()
    root = own.rsplit("/", 1)[0]
    if (not _WORKSPACE_PATH.match(own) or ".." in own.split("/")
            or not root or root.endswith(":")):
        raise ValueError("workspace must be an absolute plain path below a workspace root")
    rules = dict.fromkeys([codex_home.rstrip("/"), "/proc", *executor_private_dirs(), root], "deny")
    rules[own] = "read" if read_only else "write"
    base = ":read-only" if read_only else ":workspace"
    deny = "{" + ",".join(f'"{path}"="{access}"' for path, access in rules.items()) + "}"
    net = ",network={enabled=true}" if network else ""
    return [f'default_permissions="{PERMISSION_PROFILE}"',
            f'permissions={{{PERMISSION_PROFILE}={{extends="{base}",filesystem={deny}{net}}}}}']
_LOGIN_OVERRIDES = ('forced_login_method="chatgpt"', 'cli_auth_credentials_store="file"')
SUBSCRIPTION_PROVIDER = "openai-chatgpt-subscription"


SandboxProbe = Callable[[list[str], Mapping[str, str], str], Awaitable[tuple[int, str]]]
AGENT_HOME_DIR = ".agent-home"      # per-run empty HOME, inside the run workspace


async def _run_sandbox_probe(argv: list[str], env: Mapping[str, str],
                             cwd: str) -> tuple[int, str]:  # pragma: no cover - runs the real CLI
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, cwd=cwd, env=dict(env), start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return 124, "sandbox self-test timed out"
    return proc.returncode or 0, out.decode(errors="replace")


def codex_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The ONLY environment Codex and its login probe ever see: built from scratch from an
    allow-list (no OPENAI_*, no CODEX_API_KEY, no broker secret)."""
    src = os.environ if source is None else source
    return {k: src[k] for k in CODEX_ENV_KEYS if k in src}


def read_auth_mode(codex_home: str | None) -> str | None:
    """The `auth_mode` string of $CODEX_HOME/auth.json - and nothing else: the file also holds
    tokens, which are never kept, returned or logged. None when absent / unreadable."""
    if not codex_home:
        return None
    try:
        data = json.loads((Path(codex_home) / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    mode = data.get("auth_mode") if isinstance(data, dict) else None
    return mode if isinstance(mode, str) else None


# Codex refreshes the ChatGPT token in $CODEX_HOME/auth.json when `last_refresh` is old (its
# interval is ~8 days) or after a 401. Refresh tokens rotate, so two processes refreshing at once
# can invalidate the login. UNVERIFIED: the 8-day interval is from memory of the Codex source and
# could not be checked offline; the field name and its ISO-8601 format are UNVERIFIED too (no real
# file is kept in the repo), so anything unreadable counts as due. We use a conservative 4 days so a refresh is serialized well before it is due.
# A 401-triggered refresh cannot be predicted from the file and is not covered.
CODEX_REFRESH_DUE_AFTER_S = 4 * 24 * 3600.0
AUTH_READ_MAX_BYTES = 1024 * 1024        # a real auth.json is a few KB; anything bigger is refused


def read_last_refresh(codex_home: str | None) -> datetime | None:
    """The `last_refresh` timestamp of $CODEX_HOME/auth.json - and nothing else (the file also
    holds tokens: never read, kept or logged). None when absent / unreadable / unparseable."""
    if not codex_home:
        return None
    try:
        with (Path(codex_home) / "auth.json").open("rb") as fh:
            blob = fh.read(AUTH_READ_MAX_BYTES + 1)
        if len(blob) > AUTH_READ_MAX_BYTES:
            return None                      # not a plausible auth.json: treat as unreadable
        data = json.loads(blob.decode("utf-8"))
        raw = data.get("last_refresh") if isinstance(data, dict) else None
        if not isinstance(raw, str):
            return None
        # Codex is documented to write nanoseconds ("...05.123456789Z"); fromisoformat takes at most 6 digits.
        raw = re.sub(r"(\.\d{6})\d+", r"\1", raw.strip())
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (OSError, ValueError, RecursionError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def refresh_due(last: datetime | None, now: datetime | None = None,
                after_s: float = CODEX_REFRESH_DUE_AFTER_S) -> bool:
    """True when a refresh may happen soon for this `last_refresh`. A missing or unreadable
    timestamp counts as due (serialize conservatively); one in the future (clock skew) does not."""
    if last is None:
        return True
    return ((now or datetime.now(UTC)) - last).total_seconds() >= after_s


def refresh_maybe_due(codex_home: str | None, now: datetime | None = None,
                      after_s: float = CODEX_REFRESH_DUE_AFTER_S) -> bool:
    """refresh_due for the login in `codex_home`."""
    return refresh_due(read_last_refresh(codex_home), now, after_s)


def build_codex_argv(run: AgentRunSpec, binary: str = "codex",
                     codex_home: str | None = None, hub: HubProxy | None = None) -> list[str]:
    """`codex exec [resume <thread id>] --json ... -` with constant overrides; ValueError when
    the request cannot be expressed safely."""
    if run.allowed_tools:
        raise ValueError("agent:codex is sandboxed to the workspace; allowed_tools must be empty")
    argv = [binary, "exec"]
    if run.session_id:
        if not UUID_RE.match(run.session_id):
            raise ValueError("resume needs the exact thread id (a UUID), never a name or --last")
        argv += ["resume", run.session_id]
    argv += [f"--image={p}" for p in run.attachments]       # real files, not descriptions
    argv.append("--json")
    if run.model:
        argv.append(f"--model={run.model}")
    effort = (f'model_reasoning_effort="{run.effort}"',) if run.effort else ()
    config = CONFIG_OVERRIDES
    if run.stepan_public:
        if (not run.no_shell or run.session_id or run.executor_project or run.attachments
                or run.client_tools or run.tool_choice or run.confirm_video_model or run.sniffer_direct_tools):
            raise ValueError("invalid public text run")
        # Codex's read-only profile cannot initialize a CWD below a denied ancestor.
        argv += ["--cd", PUBLIC_TEXT_CWD, "--ephemeral",
                 *(f"--disable={feature}" for feature in PUBLIC_DISABLED)]
        config = ('sandbox_mode="read-only"', *CONFIG_OVERRIDES[1:], 'web_search="disabled"', 'mcp_servers={}')
    for override in (*config, *effort,
                     *permission_overrides(codex_home, run.workspace, network=run.executor_project,
                                           read_only=run.stepan_public)):
        argv += ["-c", override]
    if hub is not None:
        argv += ["-c", codex_hub_override(hub)]
    if hub is not None and hub.reads_office:
        argv.append("--disable=apps")             # the Office through them would see the run as DOT
    elif run.executor_project:
        argv += ["-c", office_read_override()]
    if run.no_shell:
        argv += [f"--disable={feature}" for feature in NO_SHELL_FEATURES]
    argv += ["--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "-"]
    return argv


def build_codex_prompt(run: AgentRunSpec) -> str:
    if not run.attachments:
        return run.prompt
    listing = "\n".join(f"- {p}" for p in run.attachments)
    return f"{run.prompt}\n\nAttached input files (real files in the working directory):\n{listing}\n"


class CodexCLI(SubprocessCLI):
    """OpenAI Codex CLI (`codex exec --json`). UNVERIFIED against a real run."""

    def __init__(self, binary: str = "codex", probe: Probe | None = None,
                 kill_grace_s: float = 5.0, env: Mapping[str, str] | None = None,
                 sandbox_probe: SandboxProbe | None = None) -> None:
        super().__init__(binary, probe, kill_grace_s, env)
        self._sandbox_probe = sandbox_probe or _run_sandbox_probe
        self.image_max_bytes = 8 * 1024 * 1024        # set by the executor from ExecConfig
        self.image_max_count = 4
        self.image_total_bytes = 24 * 1024 * 1024
        self.image_ttl_s = 3600
        self._image_baseline: set[str] | None = None
        self._image_session_id: str | None = None

    def refresh_maybe_due(self, after_s: float = CODEX_REFRESH_DUE_AFTER_S) -> bool:
        return refresh_maybe_due(self._env.get("CODEX_HOME"), after_s=after_s)

    def last_refresh(self) -> datetime | None:
        """`last_refresh` of this login (the timestamp only; see read_last_refresh)."""
        return read_last_refresh(self._env.get("CODEX_HOME"))

    def snapshot_artifacts(self) -> None:
        """Called just before this run starts; only the run's own thread dir is compared."""
        self._image_baseline = snapshot_generated_paths(self._env.get("CODEX_HOME"))

    def make_env(self, source: Mapping[str, str] | None) -> dict[str, str]:
        return codex_env(source)

    def build_argv(self, run: AgentRunSpec) -> list[str]:
        return build_codex_argv(run, self.binary, self._env.get("CODEX_HOME"), self._hub)

    def new_parser(self, run: AgentRunSpec) -> CodexParser:
        return CodexParser()

    async def start(self, run: AgentRunSpec) -> AsyncIterator[StreamEvent]:
        """Bind artifacts to the fresh thread ID emitted by this CLI process.

        A resumed thread can also be driven by a stale process after lease expiry;
        its shared image directory has no per-run ownership marker, so no PNG is
        exported for resumes until the CLI supplies exact per-call provenance.
        """
        self._image_session_id = None
        session_seen = False
        if run.client_tools or run.confirm_video_model:
            from aibroker.agent.codex_app_server import run_tool_turn
            stream = run_tool_turn(self, run)
        else:
            stream = super().start(run)
        async for item in stream:
            if isinstance(item, SessionAssigned):
                if session_seen:
                    self._image_session_id = None  # ambiguous CLI identity
                elif run.session_id is None and UUID_RE.fullmatch(item.session_id):
                    self._image_session_id = item.session_id
                session_seen = True
            yield item

    def stdin_payload(self, run: AgentRunSpec) -> str:
        return build_codex_prompt(run)

    def preflight(self, run: AgentRunSpec) -> tuple[str, str] | None:
        if not self._env.get("CODEX_HOME"):
            return "settings_refused", "CODEX_HOME is not set"
        if (Path(run.workspace) / ".codex").exists():       # project-level config layer
            return "settings_refused", "the run workspace carries a .codex directory"
        return None

    def export_artifacts(self, run: AgentRunSpec, since: float) -> list[FileRef]:
        """Generated images: copied by THIS (worker) process from the fixed
        $CODEX_HOME/generated_images into the run's out/ - the model never sees CODEX_HOME."""
        if run.session_id is not None or self._image_baseline is None or self._image_session_id is None:
            return []
        if any(p.startswith(f"{self._image_session_id}/") for p in self._image_baseline):
            return []  # a claimed new thread already has artifacts: cannot prove ownership
        return export_generated_pngs(
            self._env.get("CODEX_HOME"), run.workspace, since, max_bytes=self.image_max_bytes,
            max_count=self.image_max_count, ttl_s=self.image_ttl_s, total_bytes=self.image_total_bytes,
            baseline=self._image_baseline, session_id=self._image_session_id)

    def process_env(self, run: AgentRunSpec) -> dict[str, str]:
        """HOME is a fresh EMPTY directory inside the run workspace - never the Claude state dir and
        never CODEX_HOME (auth stays reachable only through CODEX_HOME itself).
        Temporary files go there too: /tmp is one small tmpfs for all runs, and when it is full no sandbox
        starts. Not TMPDIR: Codex mounts that directory by itself, which the AppArmor profile refuses."""
        home = Path(run.workspace) / AGENT_HOME_DIR
        tmp = home / "tmp"
        for directory in (home, tmp):
            directory.mkdir(mode=0o700, exist_ok=True)
        return {**self._env, "HOME": str(home), "TEMP": str(tmp), "TMP": str(tmp)}

    async def preflight_async(self, run: AgentRunSpec) -> tuple[str, str] | None:
        """Sandbox self-test before EVERY run (`codex sandbox -P broker -c ... true` executes `true`
        under the Codex Linux sandbox WITH the read-deny profile, so a profile Codex cannot apply fails
        here too): if the sandbox cannot be applied (no user namespaces, landlock,
        seccomp, ...) the run fails closed as `sandbox_unavailable` - there is no retry without it."""
        try:
            argv = [self.binary, "sandbox", "-P", PERMISSION_PROFILE,
                    *(a for o in permission_overrides(self._env.get("CODEX_HOME"), run.workspace,
                                                      network=run.executor_project,
                                                      read_only=run.stepan_public)
                      for a in ("-c", o)),
                    "true"]
            cwd = PUBLIC_TEXT_CWD if run.stepan_public else run.workspace
            rc, text = await self._sandbox_probe(argv, self.process_env(run), cwd)
        except Exception as exc:  # noqa: BLE001 - cannot tell -> unavailable (fail closed)
            return "sandbox_unavailable", f"sandbox self-test could not run: {exc}"[:300]
        if rc != 0 or sandbox_failure(text):
            return "sandbox_unavailable", (text.strip() or f"sandbox self-test exited {rc}")[:300]
        return None

    async def billing_mode(self) -> BillingMode:
        """Subscription only if BOTH `codex login status` states a ChatGPT login AND
        $CODEX_HOME/auth.json says auth_mode == "chatgpt"; an API-key login is "api"; anything
        else (not logged in, unreadable, unknown wording) is "unknown" and the guard refuses."""
        self._auth = None
        try:
            text = await self._probe(
                [self.binary, "login", "-c", _LOGIN_OVERRIDES[0], "-c", _LOGIN_OVERRIDES[1],
                 "status"], self._env)
            probed = parse_codex_login_status(text)
            auth_mode = read_auth_mode(self._env.get("CODEX_HOME"))
        except Exception:  # noqa: BLE001 - cannot tell -> unknown -> the guard refuses
            return "unknown"
        if probed == "api" or (auth_mode or "").lower().replace("_", "") in ("apikey",):
            return "api"
        if probed == "subscription" and auth_mode == "chatgpt":
            self._auth = AuthAttestation("chatgpt", SUBSCRIPTION_PROVIDER)
            return "subscription"
        return "unknown"
