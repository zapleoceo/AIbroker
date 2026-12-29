"""Route queues — a named, versioned list of model steps (Office redesign T1 §5, part B1).

A queue replaces "capability -> chain from code" with "queue name -> steps the owner chose":
each step is a provider (optionally an exact model and a key tier) with its own timeout, and the
version carries the whole-walk deadline and a concurrency cap. This module is POLICY only (shapes
and the save/read rules); the database side is services/route_queues.py and the execution is
run_chat in services/llm_service.py, which walks a queue through the same `_Step` list a model
pin uses.

System queues: `chat-fast` and `chat-smart` mirror the `chat:fast` / `chat:smart` capability
chains. Until the owner activates a version of one in the table, the broker runs its BUILT-IN
version 0, flagged `legacy`: run_chat then takes exactly the old capability walk (free-first,
JSON and deepseek reshaping, affinity), so `capability=` callers see no change.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from aibroker.providers.catalog import UnknownModel, resolve_pin
from aibroker.providers.job_contract import JOB_CAPABILITIES
from aibroker.providers.registry import disabled_reason, model_for, model_spec, providers_with_json
from aibroker.providers.subscriptions import (
    NIGHTLY_MODELS,
    NIGHTLY_PROJECT,
    NIGHTLY_QUEUE,
    VIDEO_MODEL,
    VIDEO_PROJECT,
    VIDEO_QUEUE,
    VIDEO_RESERVE,
)
from aibroker.providers.vivix import VIVIX_VIDEO_IDS
from aibroker.routing.chains import chain_for

# Queue name: what callers put in `?queue=`. Lowercase, dots for namespaces (agent.triage).
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

MAX_STEPS = 6
MAX_SYSTEM_STEPS = 20
# Distinct routes in the first three steps. One provider can serve several models or tiers.
DISTINCT_HEAD = 3
MIN_STEP_TIMEOUT_MS = 200
# Flat-rate subscription routes; allowed only with an explicit flag and never as the first step
# of a queue with a deadline under 30 s (a CLI run takes seconds to start).
# opencode-sub has no catalog model: agent/opencode_qa.py says which stored queue may name it.
SUBSCRIPTION_PROVIDERS = frozenset({"codex-sub", "claude-sub", "opencode-sub"})
SUBSCRIPTION_MIN_DEADLINE_MS = 30_000

# Capabilities a queue may serve: the chat-shaped job lanes run_chat handles. chat:deep is
# left out (single provider, 19-minute calls: nothing a queue would change).
# Video uses the typed async media executor and its own queue rules.
QUEUE_CAPABILITIES = frozenset((JOB_CAPABILITIES - {"chat:deep"}) | {"video"})

KINDS = frozenset({"request_type", "agent", "system"})
# What an agent chain may spend outside its steps: a free slot, the hand-off to a subscription.
AGENT_SERVICE_MS = 30_000
# The lane of a new agent chain whose owner did not name one: the first that every step serves.
AGENT_LANES = ("chat:smart", "vision", "structured", "translate", "prefilter")
# A queue whose stored deadline is at most this short fails at once when no step answered in time:
# its caller has a seconds-long SLA and its own fallback. Longer queues retry like any job.
NO_RETRY_DEADLINE_MS = 60_000
DATA_POLICIES = frozenset({"personal_ok", "no_personal"})
TIERS = frozenset({"free", "paid"})

# Per-call timeout of the legacy capability walk (llm_service._CALL_TIMEOUT_S) and its
# wall-clock budget (llm_service._CHAT_WALL_DEADLINE_S); the built-in system versions report them.
LEGACY_STEP_TIMEOUT_MS = 60_000
LEGACY_DEADLINE_MS = 18 * 60_000

SYSTEM_QUEUES: dict[str, str] = {"chat-fast": "chat:fast", "chat-smart": "chat:smart"}
CAPABILITY_SYSTEM_QUEUE: dict[str, str] = {cap: name for name, cap in SYSTEM_QUEUES.items()}


class QueueInvalid(ValueError):
    """A queue version breaks a rule; `problems` lists every broken rule."""

    def __init__(self, name: str, problems: list[str]) -> None:
        super().__init__(f"queue {name!r} is invalid: " + "; ".join(problems))
        self.name = name
        self.problems = problems


@dataclass(frozen=True)
class QueueStep:
    provider: str
    model: str | None = None
    tier: str | None = None          # None = any key; "free" / "paid" = that tier only
    timeout_ms: int = LEGACY_STEP_TIMEOUT_MS
    follow_latest: bool = False      # subscription steps only; model is the fallback pin


class RouteSkipReason(StrEnum):
    DISPATCHER_QUICK = "dispatcher_quick"
    MEDIA_CAPABILITY = "media_capability"
    ALREADY_TRIED = "subscription_already_tried"
    MODEL_UNVERIFIED = "subscription_model_unverified"
    ROUTE_BLOCKED = "subscription_route_blocked"
    NO_ACCOUNT = "subscription_no_account"
    POLICY_BLOCKED = "subscription_policy_blocked"
    BILLING_BLOCKED = "subscription_billing_blocked"
    LOGGED_OUT = "subscription_logged_out"
    ACCOUNT_PAUSED = "subscription_account_paused"
    ACCOUNT_UNAVAILABLE = "subscription_account_unavailable"
    LANE_FULL = "subscription_lane_full"


@dataclass(frozen=True)
class SkippedStep:
    step: QueueStep
    reason: str


@dataclass(frozen=True)
class QueueVersion:
    name: str
    version: int
    capability: str
    steps: tuple[QueueStep, ...]
    deadline_ms: int
    kind: str = "request_type"
    hedge_after_ms: int | None = None
    max_concurrency: int | None = None
    json_required: bool = False
    data_policy: str = "personal_ok"
    # Stored for the console (B2) and later parts; not enforced by the B1 walk.
    budget_usd_day: float | None = None
    owner_project_id: int | None = None
    # Built-in system version: run the capability walk unchanged (see module docstring).
    legacy: bool = False
    note: str | None = field(default=None, compare=False)
    # Set by `on_lane` for one request of another lane than the chain's own; never stored.
    rerouted: bool = field(default=False, compare=False)
    skipped_steps: tuple[SkippedStep, ...] = field(default=(), compare=False)

    @property
    def is_agent(self) -> bool:
        """An agent chain: the owner sets each step's timeout, the total follows from them."""
        return self.kind == "agent"

    @property
    def steps_ms(self) -> int:
        return sum(s.timeout_ms for s in self.steps)

    @property
    def run_deadline_ms(self) -> int:
        """The deadline a job really runs under. An agent chain: its steps plus a bounded service
        time, never less than the stored value; until then a step may START, and a started step
        always gets its own timeout. Every other queue: the stored `deadline_ms`."""
        if not self.is_agent:
            return self.deadline_ms
        return max(self.deadline_ms, self.steps_ms + AGENT_SERVICE_MS)

    @property
    def paid_grace_ms(self) -> int:
        """How much later than the stored `deadline_ms` the run ends. A paid attempt may not start
        in that extra time: it was added for the free steps and subscriptions, not to spend more."""
        return self.run_deadline_ms - self.deadline_ms

    @property
    def longest_run_ms(self) -> int:
        """The upper bound of one pass of an agent chain: a step started at the last moment."""
        return self.run_deadline_ms + max((s.timeout_ms for s in self.steps), default=0)


NIGHTLY = QueueVersion(
    name=NIGHTLY_QUEUE, version=2, capability="chat:smart", kind="agent", owner_project_id=NIGHTLY_PROJECT,
    deadline_ms=480_000, steps=tuple(QueueStep(m.split("/")[0], m, timeout_ms=160_000) for m in NIGHTLY_MODELS),
)


def is_system(name: str) -> bool:
    return name in SYSTEM_QUEUES


def builtin_system_version(name: str) -> QueueVersion:
    """Version 0 of a system queue: today's capability chain, run by the legacy walk."""
    capability = SYSTEM_QUEUES[name]
    return QueueVersion(
        name=name, version=0, capability=capability, kind="system", legacy=True,
        steps=tuple(QueueStep(p) for p in chain_for(capability)),  # type: ignore[arg-type]
        deadline_ms=LEGACY_DEADLINE_MS,
    )


def on_lane(v: QueueVersion, capability: str, *, inline_media: bool = False) -> QueueVersion:
    """Chain `v` for a request of another lane. An empty result retains the version and excluded
    steps for the error receipt. A subscription reads images, but not inline video or PDF."""
    if capability == v.capability:
        return v
    steps = tuple(s for s in v.steps if _step_serves(s, capability)
                  and not (inline_media and s.provider in SUBSCRIPTION_PROVIDERS))
    skipped = tuple(SkippedStep(s, "media_capability") for s in v.steps if s not in steps)
    return replace(v, capability=capability, steps=steps, rerouted=True,
                   skipped_steps=(*v.skipped_steps, *skipped))


def _step_serves(s: QueueStep, capability: str) -> bool:
    if s.provider in SUBSCRIPTION_PROVIDERS:
        from aibroker.providers.subscriptions import subscription_model

        spec = subscription_model(s.model)
        return spec is not None and capability in spec.capabilities
    if not s.model:
        return model_for(s.provider, capability) is not None
    try:
        resolve_pin(s.model, capability, [s.provider])
    except UnknownModel:
        return False
    return True


def parse_steps(raw: Any) -> tuple[QueueStep, ...]:
    """Steps from their stored JSON; a shape error raises QueueInvalid."""
    if not isinstance(raw, list):
        raise QueueInvalid("?", ["steps must be a JSON array"])
    steps = []
    for i, s in enumerate(raw, 1):
        if not isinstance(s, dict) or not isinstance(s.get("provider"), str):
            raise QueueInvalid("?", [f"step {i}: provider is required"])
        timeout = s.get("timeout_ms", LEGACY_STEP_TIMEOUT_MS)
        if not isinstance(timeout, int) or isinstance(timeout, bool):
            raise QueueInvalid("?", [f"step {i}: timeout_ms must be an integer"])
        follow_latest = s.get("follow_latest", False)
        if type(follow_latest) is not bool:
            raise QueueInvalid("?", [f"step {i}: follow_latest must be a boolean"])
        steps.append(QueueStep(provider=s["provider"], model=s.get("model") or None,
                               tier=s.get("tier") or None, timeout_ms=timeout, follow_latest=follow_latest))
    return tuple(steps)


def _subscription_step_problems(i: int, s: QueueStep, v: QueueVersion) -> list[str]:
    """Rules of a flat-rate subscription step (codex-sub, claude-sub, opencode-sub). It does not run in the API
    walk: the job queue hands the job to the subscription run at its configured position (services/subscription_primary.py)
    and the API steps after it answer only when the subscription did not."""
    from aibroker.agent.opencode_qa import list_unread
    from aibroker.providers.subscription_families import subscription_family
    from aibroker.providers.subscriptions import subscription_model
    from aibroker.services.subscription_primary import PRIMARY_CAPABILITIES

    out: list[str] = []
    if i == 1 and v.run_deadline_ms < SUBSCRIPTION_MIN_DEADLINE_MS:
        out.append(f"step {i}: a subscription step cannot lead a queue with a deadline "
                   f"under {SUBSCRIPTION_MIN_DEADLINE_MS} ms")
    if v.capability not in PRIMARY_CAPABILITIES and v.name != VIDEO_QUEUE:
        out.append(f"step {i}: capability {v.capability} has no subscription route")
    if s.follow_latest:
        if not (s.model and s.model.startswith(f"{s.provider}/") and subscription_family(s.model)):
            out.append(f"step {i}: follow_latest needs a fallback pin of a recognized {s.provider} family")
    elif (spec := subscription_model(s.model, queue=v.name)) is None or spec.provider != s.provider:
        if s.provider == "opencode-sub" and list_unread(s.model):
            return out
        if off := disabled_reason(s.model):
            out.append(f"step {i}: model {s.model} is switched off: {off}")
            return out
        out.append(f"step {i}: a {s.provider} step needs a model of that subscription (model: "
                   f"'{s.provider}/<id>')")
    return out


def video_queue_eligible(provider: str, model: str) -> bool:
    """Static input and transport support. A paid submission still requires admission."""
    if provider == "vivix":
        return model in VIVIX_VIDEO_IDS
    spec = model_spec(model)
    return bool(spec and provider == spec.provider == "gemini" and "video" in spec.capabilities
                and spec.transport == "gemini_video" and spec.input_usd_per_mtok is not None
                and spec.output_usd_per_mtok is not None)


def _video_queue_problems(v: QueueVersion) -> list[str]:
    # Only a compatible input can select a step, before creating any paid dispatch.
    out: list[str] = []
    seen: set[str] = set()
    for i, step in enumerate(v.steps, 1):
        if (step.tier != "paid" or not step.model or step.follow_latest
                or not video_queue_eligible(step.provider, step.model)):
            out.append(f"step {i}: video needs a paid, explicit Gemini or Vivix video model")
        elif step.model in seen:
            out.append(f"step {i}: duplicate video model")
        else:
            seen.add(step.model)
    if v.max_concurrency is not None or v.budget_usd_day is not None:
        out.append("video uses the media worker and project/key spend caps, without queue-specific limits")
    if v.json_required or v.data_policy != "personal_ok":
        out.append("video returns a media file and does not support queue-specific data policy")
    return out


def problems(v: QueueVersion) -> list[str]:
    """Every rule `v` breaks (empty = valid). Checked on save (B2) and again on read, so a row
    edited by hand is refused instead of half-run."""
    out: list[str] = []
    if v.name == NIGHTLY_QUEUE and v != NIGHTLY:
        out.append("agent.office.nightly is a fixed subscription-only route")
    if not NAME_RE.match(v.name):
        out.append("name: lowercase letters, digits, '.', '_' or '-', at most 64")
    if v.name == VIDEO_QUEUE:
        expected = (QueueStep("codex-sub", VIDEO_MODEL, timeout_ms=60_000),
                    QueueStep("gemini", VIDEO_RESERVE, tier="free", timeout_ms=30_000))
        if (v.capability != "vision" or v.steps != expected or v.deadline_ms != 90_000
                or v.owner_project_id != VIDEO_PROJECT or v.kind != "request_type"
                or v.json_required or v.data_policy != "no_personal"):
            out.append("video.recognize requires its project, fixed vision steps and free reserve")
    if v.kind not in KINDS:
        out.append(f"kind must be one of {sorted(KINDS)}")
    system_capability = SYSTEM_QUEUES.get(v.name)
    if system_capability is not None and v.capability != system_capability:
        out.append(f"system queue {v.name} requires capability {system_capability}")
    if v.kind == "system" and system_capability is None:
        out.append("kind 'system' is reserved for the built-in system queues")
    if v.capability not in QUEUE_CAPABILITIES:
        out.append(f"capability must be one of {sorted(QUEUE_CAPABILITIES)}")
        return out
    max_steps = MAX_SYSTEM_STEPS if system_capability else MAX_STEPS
    if not 1 <= len(v.steps) <= max_steps:
        out.append(f"a queue has 1..{max_steps} steps")
    if v.data_policy not in DATA_POLICIES:
        out.append(f"data_policy must be one of {sorted(DATA_POLICIES)}")
    if v.deadline_ms <= 0:
        out.append("deadline_ms must be positive")
    if v.max_concurrency is not None and v.max_concurrency < 1:
        out.append("max_concurrency must be >= 1")
    if v.hedge_after_ms is not None:
        # Hedging (a second step started while the first still runs) is not executed yet:
        # refuse it instead of silently ignoring a setting the owner relies on.
        out.append("hedge_after_ms is not supported yet")
    if v.capability == "video":
        out.extend(_video_queue_problems(v))
    incapable = providers_with_json("incapable")
    seen = set()
    for i, s in enumerate(v.steps, 1):
        if s.tier is not None and s.tier not in TIERS:
            out.append(f"step {i}: tier must be free, paid or empty")
        if s.timeout_ms < MIN_STEP_TIMEOUT_MS:
            out.append(f"step {i}: timeout_ms must be >= {MIN_STEP_TIMEOUT_MS}")
        if v.capability == "video":
            continue  # provider, tier and model already validated by _video_queue_problems
        route = (s.provider, s.model, s.tier, s.follow_latest)
        if i <= DISTINCT_HEAD and route in seen:
            out.append(f"step {i}: route for {s.provider} is already used by an earlier step")
        seen.add(route)
        if s.provider in SUBSCRIPTION_PROVIDERS:
            out.extend(_subscription_step_problems(i, s, v))
            continue
        if s.follow_latest:
            out.append(f"step {i}: follow_latest is only available for subscription steps")
        if s.model:
            try:
                resolve_pin(s.model, v.capability, [s.provider])
            except UnknownModel as e:
                out.append(f"step {i}: {e}")
        elif not model_for(s.provider, v.capability):
            out.append(f"step {i}: provider {s.provider} has no model for {v.capability}")
        if v.json_required and s.provider in incapable:
            out.append(f"step {i}: provider {s.provider} cannot return JSON")
    if not v.is_agent and v.steps_ms > v.deadline_ms:
        out.append("sum of step timeout_ms exceeds deadline_ms")
    return out


def validated(v: QueueVersion) -> QueueVersion:
    """`v` when it breaks no rule, else QueueInvalid. Built-in legacy versions skip the check:
    they are the capability chain itself (6 steps for chat:fast, 60 s each)."""
    if v.legacy:
        return v
    found = problems(v)
    if found:
        raise QueueInvalid(v.name, found)
    return v

