"""Centralized settings — pydantic-settings reads from env once at startup."""
from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _validate_session_secret(v: str) -> str:
    # Empty is allowed — services that never serve the dashboard (the monitor)
    # set no SESSION_SECRET, and the dashboard fails closed at runtime if it
    # tries to issue a cookie without one. But a NON-empty secret must be strong:
    # a weak one makes admin cookies forgeable. NB: a plain Field(min_length=32)
    # validated even the empty DEFAULT under pydantic-settings and crash-looped
    # the monitor (2026-07-10, pinning a CPU core) — hence an AfterValidator that
    # skips the empty case, not a field constraint.
    if v and len(v) < 32:
        raise ValueError("SESSION_SECRET, if set, must be at least 32 characters")
    return v


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # DB
    DATABASE_URL: str = Field(..., description="postgres+asyncpg://...")
    # Bypass URL for the ONE consumer PgBouncer's transaction pooling can't
    # serve: the deep-jobs LISTEN connection (NOTIFY subscriptions need a
    # session pinned to a real server backend). Empty = no pooler in front,
    # fall back to DATABASE_URL — single-node setups set nothing.
    DIRECT_DATABASE_URL: str = ""
    # SQLAlchemy pool per process. Defaults suit the api; monitor and the agent
    # workers touch the DB lightly and set a small pool in docker-compose.yml so
    # they do not each hold up to 30 pgbouncer client connections.
    DB_POOL_SIZE: int = Field(10, ge=1)
    DB_MAX_OVERFLOW: int = Field(20, ge=0)

    @property
    def direct_database_url(self) -> str:
        return self.DIRECT_DATABASE_URL or self.DATABASE_URL

    # Crypto
    TOKEN_SECRET: str = Field(..., min_length=20)

    # Auth
    ADMIN_KEY: str = Field(..., min_length=20)
    INTERNAL_SECRET: str = Field(..., min_length=20)
    CONSOLE_MANAGEMENT_KEY_SHA256: str = ""
    CONSOLE_MANAGEMENT_SCOPES: str = ""
    HUB_MANAGEMENT_KEY_SHA256: str = ""
    HUB_MANAGEMENT_SCOPES: str = ""

    # Alerts + TG login widget for dashboard
    TELEGRAM_BOT_TOKEN: str = ""
    OWNER_TELEGRAM_ID: int = 0
    TELEGRAM_BOT_USERNAME: str = ""   # widget needs it, e.g. "Dimondra_Ai_Bot"

    # Session cookie HMAC (for /dashboard browser sessions). See the validator.
    SESSION_SECRET: Annotated[str, AfterValidator(_validate_session_secret)] = ""

    # Limits
    GLOBAL_DAILY_CAP_USD: float = 20.0
    # A paid-tier call on a model with no price would reserve and book $0, so no cost cap
    # would apply: it is refused before the provider request (docs/pricing.md).
    REFUSE_UNPRICED_PAID_CALLS: bool = True

    # Hard wall-clock ceilings (asyncio.wait_for) on the non-chat provider
    # calls, like call_llm's timeout (2026-10-03 review): litellm's own
    # `timeout` kwarg does not reliably cut a hung call (confirmed live on zai,
    # see call_llm), and embed/transcribe had NO ceiling at all, so one hung
    # upstream could pin a request and its reservation until the client gave
    # up. A hit raises TimeoutError → classified rate_limit → key cooled.
    EMBED_TIMEOUT_S: float = 60.0
    # Whisper (groq/openai atranscription) and chat-based transcription (gemini
    # fallback). Typical is ~1 s; the ceiling covers a 25 MB upload.
    TRANSCRIBE_TIMEOUT_S: float = 120.0
    GEMINI_ASR_TIMEOUT_S: float = 60.0
    # Gemini TTS (/v1/speech): a voice note of a few sentences renders in ~3-10 s.
    GEMINI_TTS_TIMEOUT_S: float = 60.0
    # POST /v1/voice/reply (SIM's cloned voice in calls): off until it is released on purpose,
    # so the route answers 404 and nothing is spent (Dot #9631).
    VOICE_REPLY_ENABLED: bool = False
    ASYNC_SPEECH_ADMISSION_ENABLED: bool = False  # turn on only once all job workers understand speech
    # Route queues (T1 §5, routing/queues.py): POST /v1/jobs?queue=<name> and the table-driven
    # chat-fast / chat-smart. Off (the default until the owner switches it on): `queue=` answers
    # 503 and capability calls never read the tables, so every existing call keeps its route.
    ROUTE_QUEUES_ENABLED: bool = False
    # Gemini Omni video (/v1/video/jobs): ONE ceiling for the whole generation: the
    # create call, waiting for the hosted file to become ACTIVE, and the download.
    GEMINI_VIDEO_TIMEOUT_S: float = 420.0
    # Seconds between two looks at the hosted file while it is still processing.
    GEMINI_VIDEO_POLL_S: float = 5.0
    # Gemini image generation (/v1/images/jobs): one generateContent call; a 1K image
    # with two references took 8.4 s live (2026-11-21), 4K on the Pro model far longer.
    GEMINI_IMAGE_TIMEOUT_S: float = 180.0
    # Gemini Live (/v1/live): connect + setup ceiling per key attempt, and the
    # longest call. Google closes one Live WebSocket after ~10 min (goAway first),
    # so a call is capped below that; the reservation covers the whole ceiling.
    LIVE_CONNECT_TIMEOUT_S: float = 15.0
    LIVE_MAX_SESSION_S: float = 540.0
    # The caller must send its `start` message this soon after the socket opens.
    LIVE_START_TIMEOUT_S: float = 10.0
    # Upper-leaning pre-call holds (dense scripts, low-bitrate audio, live instructions and
    # tools). Booked cost, prices and caps do not depend on it (docs/budget-reservations.md).
    CONSERVATIVE_RESERVATIONS: bool = True

    # How long a request family stays pinned to the (provider, model, key) whose
    # provider-side prompt cache is warm (routing/affinity.py). Default 2h.
    AFFINITY_TTL_S: float = 7200.0

    # Self-hosted vision (llama.cpp serving Qwen3-VL-4B-Instruct Q4_K_M on
    # CPU) — empty = the "local" provider is unreachable and vision falls
    # straight through to gemini/openrouter/openai (see routing/chains.py).
    VISION_LOCAL_URL: str = ""
    # Measured on this host 2026-08-31: 69s for a chat screenshot through
    # llama-server with the model already resident, 81-192s (median 163s) for
    # the same images through the one-shot CLI that reloads the model every
    # call. Documents are the slow end. 300s leaves room for the slowest
    # document plus a cold model load (22s) without cooling the key on a
    # provider that is simply still working — the same logic as any slow
    # self-hosted provider that is simply still working.
    VISION_LOCAL_TIMEOUT_S: float = 300.0
    # Longest edge, in pixels, an image is downscaled to before it reaches the
    # model. NOT a nicety: at native resolution the vision encoder does not fit
    # in memory on this host, and a native-resolution probe ran past 600s
    # without ever completing while the same image at 1024px took 69s.
    VISION_LOCAL_MAX_PX: int = 1024
    # How long a second vision request may WAIT for the one local slot before
    # it escalates to the cloud tail (2026-09-12). llama-server runs
    # --parallel 1; before this, concurrent requests queued INSIDE it against
    # the 300s HTTP timeout, so the waiting one timed out (45 TimeoutErrors a
    # day), cooled the local key, and every image behind it spilled to the
    # rate-limited cloud pool. The slot is an in-process semaphore: waiting
    # costs nothing, and 240s covers one worst-case document ahead of you.
    VISION_LOCAL_QUEUE_WAIT_S: float = 240.0

    # Agent runs (docs/agent-runs.md): a dedicated, owner-only worker lane. OFF by default;
    # enable on exactly the process/container that has the CLIs and subscription logins.
    AGENT_WORKER_ENABLED: bool = False
    AGENT_CONCURRENCY_CODEX: int = 1       # per capability, independent of LLM jobs
    AGENT_CONCURRENCY_CLAUDE: int = 1
    # Slots a worker keeps for interactive (priority 0) runs: once free slots <= this, it claims
    # only interactive runs. Effective value is min(this, concurrency - 1), so concurrency 1 reserves 0.
    AGENT_INTERACTIVE_RESERVE: int = Field(1, ge=0, le=8)
    # How long a subscription run waits for the caller's tool result before the call expires (and
    # its worker slot is freed). The run keeps its slot while it waits.
    AGENT_TOOL_WAIT_S: int = Field(300, ge=10, le=1800)
    # Model-retry inside one run (docs/subscription-tool-loop.md): schema-breaking tool calls the
    # model may be told about, and "call the tool now" follow-up turns after a plain-text finish.
    AGENT_TOOL_ARG_RETRIES: int = Field(2, ge=0, le=5)
    AGENT_TOOL_REQUIRED_REMINDERS: int = Field(1, ge=0, le=3)
    AGENT_WORKSPACE_ROOT: str = "/var/lib/aibroker/agent-workspaces"
    # The owner has checked in the Claude account settings that usage credits / extra usage are
    # OFF (a missing API key does NOT prove that). Until true, autonomous/exam agent runs are
    # refused; a manual run needs its own explicit per-run acknowledgement. We never change
    # account settings.
    AGENT_PAID_CONTINUATION_VERIFIED_OFF: bool = False
    # Compose sets zero by default (closed). A standalone installation without the
    # setting keeps its existing project policy and account billing gates.
    CLAUDE_HANDOFF_PROJECT_ID: int | None = Field(None, ge=0)
    # Dispatcher only. The second worker maps this login's flag to its local primary flag.
    AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF: bool = False
    # Separate owner confirmation for the Codex account. Claude's confirmation never
    # authorizes an autonomous Codex run.
    AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF: bool = False
    # After a gated Codex run proves the login works at the current `last_refresh`, new runs skip
    # the start-up auth gate for this long (agent/codex_refresh_proof.py). 0 = always gate when due.
    AGENT_CODEX_REFRESH_PROOF_S: float = Field(1800.0, ge=0, le=3600)
    # ...but never once last_refresh is this old: near Codex's own (~8 d, UNVERIFIED) interval every
    # start-up is gated again, so the time-based refresh happens under the lease.
    AGENT_CODEX_REFRESH_PROOF_MAX_AGE_S: float = Field(6.5 * 24 * 3600, ge=0, le=7 * 24 * 3600)
    # Server-side allowlist of project ids that may use agent runs (comma-separated ints). EMPTY =
    # FAIL-CLOSED: every agent request is refused (403 agent_project_not_allowed) even with the
    # llm:agent scope, and the worker refuses queued runs of other projects.
    AGENT_ALLOWED_PROJECT_IDS: str = ""
    # Per-project agent policy, JSON: {"11": {"models": ["<exact id>"], "accounts": ["owner"]}}.
    # "*" admits known subscription candidates of the requested agent capability only.
    # Fail-closed: no entry / empty lists -> 403 agent_policy_missing; malformed -> everyone refused.
    AGENT_PROJECT_POLICY: str = ""
    # Which agent capabilities THIS worker process claims (comma-separated). Production runs one
    # container per CLI (agent-worker: agent:claude, agent-worker-codex: agent:codex) so each CLI
    # sees only its own auth volume; the default claims both (dev / single container).
    AGENT_WORKER_CAPABILITIES: str = "agent:claude,agent:codex"
    # Which account's runs THIS worker claims (agent_runs.account_id). One container per
    # subscription login (agent-worker = "owner", agent-worker-claude2 = "claude-2"). EMPTY = claim
    # runs of every account (dev / tests only): a worker that claims agent:claude refuses to start
    # with it empty (worker_image_problem), so a Claude login never serves another account's runs.
    AGENT_ACCOUNT_ID: str = ""
    # A never-started agent run still pending after this many seconds (no worker serves its
    # account) is failed `account_unavailable`. 0 disables.
    AGENT_PENDING_MAX_S: float = 1800.0
    # Explicit subscription pins visible in /v1/models. The Codex lane stays off until its
    # isolated worker profile is separately approved and deployed.
    AGENT_SUBSCRIPTION_MODELS: str = ('{"claude-sub":["claude-sonnet-5-5","claude-opus-5-5",'
                                      '"claude-haiku-5-5"],"codex-sub":['
                                      '"gpt-6.2-astra","gpt-6.2-sol","gpt-6.1-sol","gpt-6-astra","gpt-6.1-terra","gpt-6-sol",'
                                      '"gpt-6-luna","gpt-5.6-sol","gpt-5.6-terra","gpt-5.6-luna"]}')
    # Exact account-confirmed route ids. Candidate models remain visible but unavailable until
    # confirmed; confirmation never overrides project policy or the Codex worker gate.
    AGENT_SUBSCRIPTION_VERIFIED_MODELS: str = '{"claude-sub":["claude-sonnet-5-5"],"codex-sub":[]}'
    # Input image capability is confirmed separately from a model's text availability.
    AGENT_SUBSCRIPTION_VISION_VERIFIED_MODELS: str = '{"codex-sub":[]}'
    # Codex models whose image GENERATION (exported PNG files) was verified live; the catalog lists
    # them with output_modalities ["text", "image"]. Must be verified Codex models.
    AGENT_SUBSCRIPTION_IMAGE_OUTPUT_VERIFIED_MODELS: str = '{"codex-sub":[]}'
    # Live-test evidence per catalog id ({id: {capability: job_id_or_note}}); informational only,
    # never gates selection (that is VERIFIED_MODELS).
    AGENT_SUBSCRIPTION_TESTED_MODELS: str = "{}"
    # Subscription-first chat lanes per project (services/subscription_primary.py): JSON
    # {"<project id>": {"model": "codex-sub/<verified model>", "capabilities": ["chat:smart"]}}.
    # A matching job runs on the subscription first and falls back to the project's normal API
    # walk only when the subscription fails. "{}" = off.
    SUBSCRIPTION_PRIMARY: str = "{}"
    # Exact project allowed read-only client tools on agent.sniffer (0 = disabled).
    SNIFFER_SUBSCRIPTION_PROJECT_ID: int = Field(0, ge=0)
    # Quota failover between subscription providers (agent/failover.py, docs/agent-runs.md):
    # JSON {"<project id>"|"*": {"codex-sub": "claude-sub/<model>", "claude-sub": "codex-sub/<model>"}}.
    # A queued /v1/jobs subscription run whose account is out of quota moves to the other
    # provider's model when an account there has quota. "{}" = off.
    AGENT_QUOTA_FAILOVER: str = "{}"
    # chat:batch (mass text analytics) lane default: ordered subscription models tried before the
    # gemini free -> gemini paid walk, for every project allowed agent runs (a project's own
    # SUBSCRIPTION_PRIMARY entry listing chat:batch overrides it). JSON list of catalog ids, e.g.
    # ["codex-sub/gpt-6.1-sol", "claude-sub/claude-sonnet-5-5"]. "[]" = API walk only.
    CHAT_BATCH_SUBSCRIPTION_MODELS: str = "[]"
    # Per project and agent lane: chat:batch subscription runs queued or running at once.
    CHAT_BATCH_MAX_CONCURRENT: int = Field(2, ge=1, le=64)
    # How long (since submit) a chat:batch job may wait for a free subscription lane share
    # before it takes the gemini walk; 0 = never wait.
    CHAT_BATCH_SLOT_WAIT_S: int = Field(600, ge=0, le=21600)
    # IANA zone the subscription CLIs print local times in (the worker containers' TZ, prod
    # "UTC"). Codex says "try again at Dec 23rd, 2026 10:40 AM" without a zone: only with this
    # set is such a dated reset a confirmed pause; empty = an estimate, the short backoff applies.
    AGENT_CLI_TZ: str = ""
    AGENT_SUBSCRIPTION_CODEX_ENABLED: bool = False
    AGENT_SUBSCRIPTION_CODEX_TOOLS_ENABLED: bool = False
    AGENT_SUBSCRIPTION_CODEX_TOOLS_VERIFIED_MODELS: str = "[]"
    AGENT_SUBSCRIPTION_CODEX_TOOLS_CANARY_MODELS: str = "[]"
    # Comma-separated project ids for the exact-model tool canaries of BOTH providers (the name is
    # historical); duplicates or junk make it empty. Prod: "12" (Orchestra).
    AGENT_SUBSCRIPTION_CODEX_TOOLS_CANARY_PROJECT_IDS: str = ""
    # Claude client tools (claude_tool_turn): same gate shape as Codex.
    AGENT_SUBSCRIPTION_CLAUDE_TOOLS_ENABLED: bool = False
    AGENT_SUBSCRIPTION_CLAUDE_TOOLS_VERIFIED_MODELS: str = "[]"
    AGENT_SUBSCRIPTION_CLAUDE_TOOLS_CANARY_MODELS: str = "[]"
    # Canary routes with a recorded live client-tool round-trip (call -> caller result -> final
    # answer) on that exact id: the catalog advertises supports_tools=true for them to the canary
    # projects. Evidence before listing: Sonnet job 557226 (2026-10-14).
    AGENT_SUBSCRIPTION_TOOLS_ATTESTED_MODELS: str = '["claude-sub/claude-sonnet-5-5"]'
    # How long new-run selection skips a Claude account after a run on it failed with
    # `subscription_disabled` (the organization turned off subscription access; agent/accounts.py).
    AGENT_ACCOUNT_DISABLED_PAUSE_S: float = 3600.0
    # Login health + dashboard re-login (docs/subscription-logins.md). Each subscription worker
    # asks its own CLI every AGENT_LOGIN_PROBE_S whether it is signed in; a dashboard re-login
    # waits AGENT_LOGIN_CODE_WAIT_S for the owner to paste the Claude code.
    AGENT_LOGIN_ENABLED: bool = True
    AGENT_LOGIN_PROBE_S: float = 300.0
    AGENT_LOGIN_CODE_WAIT_S: float = 600.0
    AGENT_SUBSCRIPTION_DISCOVERY_ENABLED: bool = False
    # Claude accounts never picked for NEW /v1/jobs runs (comma-separated account ids, empty = none),
    # e.g. a login that is known broken until the owner signs in again (agent/accounts.py).
    AGENT_CLAUDE_EXCLUDED_ACCOUNTS: str = ""
    # Session lease (agent_session_leases): TTL must exceed ~3 heartbeats so one missed beat
    # never frees a live session, yet a crashed worker's lease expires on its own.
    AGENT_SESSION_LEASE_TTL_S: float = 120.0
    AGENT_SESSION_LEASE_HEARTBEAT_S: float = 30.0
    AGENT_CANCEL_POLL_S: float = 1.0
    AGENT_CANCEL_GRACE_S: float = 15.0     # how long adapter.cancel() may take
    # On SIGTERM an agent worker waits this long for runs in flight, then stops them. Keep it
    # below the workers' stop_grace_period in docker-compose.yml.
    AGENT_DRAIN_S: float = 180.0
    AGENT_FILE_MAX_BYTES: int = 256 * 1024     # per returned file
    AGENT_FILES_TOTAL_BYTES: int = 1024 * 1024
    AGENT_FILES_MAX_COUNT: int = 20
    # per exported generated image; Codex gpt-image PNGs run 1.7-2.1 MB, so 2 MiB dropped some
    AGENT_IMAGE_MAX_BYTES: int = 8 * 1024 * 1024
    AGENT_IMAGES_MAX_COUNT: int = 4
    # all images of one run together (generated + written to out/); over it: skipped=total_budget
    AGENT_IMAGES_TOTAL_BYTES: int = 24 * 1024 * 1024
    AGENT_FILES_TTL_S: int = 3600          # returned file content expires after this
    # New agent jobs keep already-compressed files (png measured; jpeg/webp/gif assumed incompressible) as raw bytes in
    # deep_job_files instead of base64 in result_meta. OFF = write inline as before; readers
    # understand both formats either way (docs/agent-runs.md, migration 025).
    AGENT_FILES_IN_TABLE: bool = False
    # Profile "agent-executor" (docs/agent-runs.md#profile-agent-executor): off unless the owner
    # binds each repo it may clone to the broker projects allowed to run it (project_ids).
    # A credential is a NAME: the repo's own write deploy key is the file
    # AGENT_EXECUTOR_CREDENTIALS_DIR/<name> (0400/0600, worker-owned), next to a pinned
    # known_hosts; never an env value, never a PAT.
    AGENT_EXECUTOR_WORKSPACE_ROOT: str = "/var/lib/aibroker/executor-workspaces"
    AGENT_EXECUTOR_REPOS: str = "{}"
    AGENT_EXECUTOR_CREDENTIALS_DIR: str = "/run/secrets/aibroker-executor"
    AGENT_EXECUTOR_ALLOWED_TOOLS: str = "Read(**),Glob(**),Grep(**),Edit(**),Write(**)"
    AGENT_EXECUTOR_SLOTS: int = Field(1, ge=0, le=16)
    AGENT_EXECUTOR_GIT_TIMEOUT_S: float = Field(300.0, ge=10, le=1800)
    # A named volume has no size limit, so the worker keeps these two itself (agent/executor_disk.py)
    AGENT_EXECUTOR_MIN_FREE_MB: int = Field(4096, ge=0)
    AGENT_EXECUTOR_MAX_WORKSPACE_MB: int = Field(2048, ge=1)
    # The ONE project key the Claude executor serves. Set = login claude-2 runs agent-executor runs of
    # this project and nothing else, ordinary Claude runs use the other logins (agent/claude_executor.py).
    AGENT_EXECUTOR_CLAUDE_PROJECT: str = ""
    # Where the git of the Codex executor runs: in its own worker, or in agent-git (always for Claude)
    AGENT_EXECUTOR_GIT: Literal["local", "agent-git"] = "local"
    # Gives runs of the Claude executor the run_checks tool: fixed quick checks in the agent-checks
    # container (docs/quick-checks.md). Off = no tool, no socket, the CLI command line as before.
    AGENT_QUICK_CHECKS_ENABLED: bool = False
    # file:// remotes are for tests only (Dot #9027); production stays False
    AGENT_EXECUTOR_ALLOW_FILE_REMOTES: bool = False

    # Production Compose enables the cutover. Local tools can exercise the rollback.
    CONSOLE_ONLY_HTML: bool = False

    # Host
    PUBLIC_HOST: str = "aib.zapleo.com"

    # Ops
    LOG_LEVEL: str = "INFO"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def alerts_enabled(self) -> bool:
        return bool(self.TELEGRAM_BOT_TOKEN) and self.OWNER_TELEGRAM_ID > 0


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
