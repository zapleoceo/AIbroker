"""Chat / embed / decision / transcribe orchestration — the WALKS.

Routes stay thin (validate → call → shape response). This module decides WHICH
(provider, model, key) to try next and when to stop; what happens to a single
key attempt (reserve → call → release → gate → record → affinity, with one error
path) is services/attempt.py, shared by every capability. Dated tuning history
for the constants below: docs/history/llm-service-tuning.md.
"""
from __future__ import annotations

import asyncio  # noqa: F401 — kept for callers patching svc.asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from aibroker.agent.subscription_job import output_problem
from aibroker.config import get_settings
from aibroker.db.models import ProjectRow
from aibroker.providers.adapters import extra_for_provider, is_deepseek_big_json_prompt
from aibroker.providers.catalog import PinTarget, UnknownModel, resolve_pin
from aibroker.providers.context_limits import (
    MIN_LEARNABLE_CEILING,
    estimate_prompt_tokens,
    fits_context,
    reservation_prompt_tokens,
)
from aibroker.providers.cost import (
    bills_on_free_key,
    estimate_llm_cost,
    estimate_transcription_cost,
)
from aibroker.providers.decisions import (
    DECISION_FALLBACK_MODEL,
    JEV_INPUT_USD_PER_TOKEN,
    estimate_tokens,
)
from aibroker.providers.media_inputs import media_kinds
from aibroker.providers.model_table import key_slot
from aibroker.providers.observations import learned_ceilings
from aibroker.providers.peak_pricing import peak_multiplier
from aibroker.providers.prompt_cache import cache_key_for

# Re-exported: tests and services/__init__ import classify_provider_error from here.
from aibroker.providers.provider_errors import classify_provider_error, is_timeout
from aibroker.providers.public_errors import public_detail, public_error
from aibroker.providers.registry import (
    disabled_reason,
    exceeds_context,
    max_keys_for,
    model_for,
    paid_providers,
    providers_with_json,
    reads_media,
    refuses_tools,
    rotation_for,
)
from aibroker.providers.transport import call_llm, decide, embed, transcribe
from aibroker.routing import (
    CostGuardError,
    affinity,
    chain_for,
    circuit,
    deprioritize_deepseek_for_savings,
    deprioritize_for_json,
    pick_and_reserve,
    pin_chain_for,
    scope_for,
)
from aibroker.routing.chains import (
    FREE_THEN_PAID_CAPABILITIES,
    FREE_WALK_CAPABILITIES,
    free_first_walk,
)
from aibroker.routing.model_cooldown import cooled_models
from aibroker.routing.queues import SUBSCRIPTION_PROVIDERS, QueueVersion
from aibroker.routing.selector import has_free_key
from aibroker.services import response_cache
from aibroker.services.attempt import (
    Attempt,
    AttemptResult,
    Flow,
    Rejection,
    UnpricedModelError,
    run_attempt,
)
from aibroker.services.tool_contract import TOOL_PROVIDERS, tool_model_provider, validate_result

__all__ = [
    "BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED_MONTHLY", "CONTENT_FAILED", "ChatOutcome", "RequestRejected", "DecisionFailed", "DecisionOutcome", "EmbedFailed",
    "EmbedOutcome", "EmbedRequestInvalid", "TranscribeBudgetExhausted", "TranscribeFailed", "TranscribeOutcome", "classify_provider_error",
    "run_chat", "run_decision", "run_embed", "run_transcribe",
]

log = logging.getLogger(__name__)

# Keys tried per provider before the walk moves on: ProviderSpec.max_keys
# (default 5; gemini/cerebras 3 — they rate-limit their keys in lockstep).
# EmptyBody / InvalidJSON are properties of the (model, prompt) pair, not of the
# key: after the first one a request moves to the NEXT provider instead of trying
# the sibling keys of the same model (2026-10-04: one 39k-token Stepan prompt burned
# ~36 attempts over 13 min, 3-4 deepseek keys per walk, every one empty). See
# docs/routing.md "Content failures".
# Failure kinds a quality gate raises for a deterministic bad answer.
_CONTENT_FAILURES = frozenset({"EmptyBody", "InvalidJSON"})

# Distinct keys of one provider that must return an empty body inside the breaker
# window before we try the free tier ahead of it (one flaky key must not reorder).
_EMPTY_STORM_MIN_KEYS = 2

# Absolute runaway backstop on provider-call attempts per request; the real budget
# is the sum of per-provider key allowances over the chain (see `_attempt_budget`)
# and this must stay ABOVE the longest real chain's key sum.
_MAX_ATTEMPTS_ABS = 100

# Per-provider-call timeout (seconds): a safety net against a hung upstream, not a
# latency budget. chat:deep legitimately runs minutes, so it gets a long ceiling
# that still fires before the job queue's 25-min stale-reclaim window.
_CALL_TIMEOUT_S = 60.0
_DEEP_CALL_TIMEOUT_S = 19 * 60.0

# Overall wall-clock budget for a NON-deep walk, kept under job_queue's 25-min
# reclaim so a slow storm walk finishes before a second worker could re-execute it.
_CHAT_WALL_DEADLINE_S = 18 * 60.0

# chat:deep's single call is ~19 min, so only fast key rotation in the first
# minutes is allowed (5 + 19 = 24 < 25).
_DEEP_WALL_DEADLINE_S = 5 * 60.0

# The gate is a FINISH-BY deadline: "can this attempt finish in time" (now + its
# call timeout <= finish_by), not "may it start" — a longer timeout or a second
# local key can then never create a double-execution.
_DEEP_FINISH_BY_S = _DEEP_WALL_DEADLINE_S + _DEEP_CALL_TIMEOUT_S

# Transcription is one call per attempt too, so it shares the non-deep budget.
_TRANSCRIBE_WALL_DEADLINE_S = _CHAT_WALL_DEADLINE_S

_CAP_MESSAGES = {
    "daily": "daily budget cap reached — retry after 00:00 UTC",
    "monthly": "monthly budget cap reached — retry after the 1st of next month, 00:00 UTC",
}
_CAP_MESSAGE = _CAP_MESSAGES["daily"]


def free_only(project: ProjectRow, window: str) -> bool:
    """A project cap of 0 allows no paid model at all: nothing was spent, nothing resets."""
    return getattr(project, f"{window}_cost_cap_usd", None) == 0


def cap_message(window: str, *, free_only: bool = False) -> str:
    """Client-facing text for a spent budget window (daily | monthly), or for a
    project whose cap is 0. Clients match the "<window> budget cap reached" prefix."""
    if free_only:
        return (f"{window} budget cap reached: the cap is $0, so paid models are not allowed "
                "for this project, and no free model answered right now")
    return _CAP_MESSAGES.get(window, _CAP_MESSAGE)


def _now() -> float:
    """Monotonic clock — indirected so the wall-clock gate is unit-testable."""
    return time.monotonic()


def _max_keys(provider: str) -> int:
    return max_keys_for(provider)


def _attempt_budget(chain: list[str], extra: int = 0) -> int:
    """Total attempts allowed over `chain`: the sum of every provider's key
    allowance (+ `extra`: a free pass that walks every free key), bounded by the
    runaway backstop — so each provider (incl. the paid tail) is reachable before
    a 503; a saturated provider costs 0 attempts."""
    return min(_MAX_ATTEMPTS_ABS, sum(_max_keys(p) for p in chain) + extra)


def _call_timeout(capability: str) -> float:
    """Per-call ceiling: chat:deep gets the long rope, everything else 60s."""
    return _DEEP_CALL_TIMEOUT_S if capability == "chat:deep" else _CALL_TIMEOUT_S


def _transcribe_call_timeout() -> float:
    """Longest a single transcription attempt can run: the litellm/chat-audio
    transports bound it by TRANSCRIBE_TIMEOUT_S, the Gemini ASR transport by its
    own setting."""
    s = get_settings()
    return max(s.TRANSCRIBE_TIMEOUT_S, s.GEMINI_ASR_TIMEOUT_S)


def _wants_json(response_format: dict[str, Any] | None) -> bool:
    return bool(response_format) and response_format.get("type") in (
        "json_object", "json_schema"
    )


# ─── Outcomes ───────────────────────────────────────────────────────────────


@dataclass
class ChatOutcome:
    text: str
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # The EXACT model that answered when it says more than `model` (the routing
    # name) does — see providers/model_identity.py. None when they are the same.
    model_served: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    finish_reason: str | None = None
    refusal: str | None = None
    key_tier: str | None = None    # tier of the key that answered (free / trial / paid)


class _BudgetExhausted:
    """Sentinel run_chat returns when a PROJECT/GLOBAL cap is spent — a
    distinct outcome from None (no provider had capacity), so the caller can fail
    the job honestly and stop retrying (more retries can't create budget).
    `window` says which budget ran out ("daily" | "monthly") so the message can
    carry the right retry hint."""
    __slots__ = ("window",)

    def __init__(self, window: str = "daily") -> None:
        self.window = window


BUDGET_EXHAUSTED = _BudgetExhausted()
BUDGET_EXHAUSTED_MONTHLY = _BudgetExhausted("monthly")


def _exhausted_for(err: BaseException | None) -> _BudgetExhausted:
    """The sentinel matching the window of the cap-block behind `err`."""
    if getattr(err, "window", "daily") == "monthly":
        return BUDGET_EXHAUSTED_MONTHLY
    return BUDGET_EXHAUSTED


class _ContentFailed:
    """Sentinel run_chat returns when EVERY attempt of the walk got a billed,
    deterministic bad answer (EmptyBody / InvalidJSON) and nothing else went wrong
    (no rate limit, timeout, 5xx, capped key). The prompt, not capacity, is the
    problem, so the job queue gives it one more try at most instead of eight."""
    __slots__ = ()


CONTENT_FAILED = _ContentFailed()


class RequestRejected:
    """run_chat result when every provider that was tried refused the REQUEST itself
    (HTTP 400 / INVALID_ARGUMENT - e.g. a json_schema Gemini cannot serve), or the
    broker refused it as an unpriced paid call, and nothing else went wrong. Retrying
    cannot help: the job fails at once with `message`, the provider's own reason with
    URLs, keys and account ids cut out."""
    __slots__ = ("message", "provider")

    def __init__(self, provider: str, message: str) -> None:
        self.provider = provider
        self.message = message


class _Cancelled:
    """Sentinel run_chat returns when `should_stop` said the client cancelled the job between
    attempts. Nothing is in flight at that point; a call already sent earlier may still be billed."""
    __slots__ = ()


CANCELLED = _Cancelled()


# ─── Chat ───────────────────────────────────────────────────────────────────


def _chat_gate(
    *, provider: str, key_id: int, response_format: dict[str, Any] | None,
    tools: list[dict[str, Any]] | None, tool_choice: Any,
):
    """The chat quality gate: native-tool contract and the deterministic JSON check
    (an unparseable body is billed but a failure)."""

    def check(text: str, meta: dict[str, Any]) -> Rejection | None:
        if tools and (failure := validate_result(text, meta, tools, tool_choice)):
            return Rejection(failure, Flow.NEXT_PROVIDER, http_status=502)
        problem = output_problem(text, response_format) if _wants_json(response_format) else None
        if problem:
            # Empty and malformed are both a (model, prompt) property: the next
            # provider, never a sibling key of this model.
            if not (text or "").strip():
                return Rejection(
                    "EmptyBody", Flow.NEXT_PROVIDER,
                    note=lambda: circuit.note_empty_body(provider, key_id),
                    log_message=f"provider {provider} returned an empty JSON body, next provider")
            return Rejection(
                "InvalidJSON", Flow.NEXT_PROVIDER,
                log_message=f"provider {provider} returned invalid JSON ({problem}), next provider")
        return None

    return check


async def _size_filtered(full_chain: list[str], est_tokens: int, capability: str) -> list[str]:
    # Drop providers whose single-request ceiling can't fit this prompt (a
    # guaranteed 413). Ceilings never drop below MIN_LEARNABLE_CEILING, so a smaller
    # prompt fits EVERY provider — skip the DB round-trip on the small-prompt path.
    # Falls back to the full chain if every provider is size-skipped.
    if est_tokens < MIN_LEARNABLE_CEILING:
        return full_chain
    learned = await learned_ceilings()
    sized_chain = [
        p for p in full_chain if fits_context(p, est_tokens, learned.get(p))
    ]
    if len(sized_chain) < len(full_chain):
        log.info("chat:%s prompt ~%d tok — skipping over-ceiling providers: %s",
                 capability, est_tokens,
                 [p for p in full_chain if p not in sized_chain])
    return sized_chain or full_chain


@dataclass(frozen=True)
class _Step:
    """One leg of a walk: a provider, optionally a fixed model (a pin) and an
    optional key-tier restriction (free pass / paid pass of a pinned walk)."""
    provider: str
    model: str | None = None
    tier: str | None = None
    key_id: int | None = None      # route-affinity leg: exactly this key, one attempt
    free_only: bool = False        # affinity leg must not spend where free-first walks
    attempts: int | None = None    # free pass of a free-then-paid walk: every free key
    timeout_s: float | None = None  # route-queue step: the whole leg's time budget


# A queue step whose remaining budget is below this starts no call: it cannot answer in time.
_MIN_QUEUE_CALL_S = 0.2


def _attempt_outcome(res: AttemptResult) -> str:
    """Short outcome of one attempt for the job's `route` trace."""
    if res.flow is Flow.SUCCESS:
        return "ok"
    if res.error is not None and is_timeout(res.error):
        return "timeout"
    if res.rejection:
        return res.rejection
    if res.error is not None:
        return classify_provider_error(res.error)
    return res.flow.name.lower()


async def _queue_steps(
    queue: QueueVersion, *, tools: list[dict[str, Any]] | None, media: frozenset[str],
    response_format: dict[str, Any] | None, est_tokens: int, paid_only: bool, free_only: bool,
    trace: list[dict[str, Any]] | None,
) -> list[_Step]:
    """A route queue's steps in the OWNER's order (no reshaping, no affinity), each with its own
    time budget. A step this request cannot use (tools, inline media, JSON, prompt size, key tier)
    is skipped and the skip is written to the trace."""
    capability = queue.capability
    incapable = set(_wants_json(response_format) and providers_with_json("incapable") or ())
    sized = set(await _size_filtered([s.provider for s in queue.steps], est_tokens, capability))
    out: list[_Step] = []
    for qs in queue.steps:
        if qs.provider in SUBSCRIPTION_PROVIDERS:   # served by the job queue's subscription hand-off
            if trace is not None and not any(
                s["provider"] == qs.provider and s["model"] == qs.model for s in trace
            ):
                trace.append({"provider": qs.provider, "model": qs.model, "ms": 0,
                              "outcome": "skipped:subscription"})
            continue
        model = resolve_pin(qs.model, capability, [qs.provider])[0].model if qs.model else None
        reason = None
        if tools and (qs.provider not in TOOL_PROVIDERS or refuses_tools(model)):
            reason = "skipped:tools"
        elif media and not _media_pool(qs.provider, capability, model, media):
            reason = "skipped:media"
        elif qs.provider in incapable:
            reason = "skipped:json"
        elif qs.provider not in sized or exceeds_context(model, est_tokens):
            reason = "skipped:size"
        elif (paid_only and qs.tier == "free") or (free_only and qs.tier == "paid"):
            reason = "skipped:tier"
        if reason:
            if trace is not None:
                trace.append({"provider": qs.provider, "model": model, "ms": 0, "outcome": reason})
            continue
        out.append(_Step(qs.provider, model, qs.tier, timeout_s=qs.timeout_ms / 1000))
    return out


def _free_then_paid_steps(chain: list[str], *, paid_only: bool) -> list[_Step]:
    """Every free-tier key of the chain first, then the paid keys (chat:batch): a mixed provider
    such as gemini must not pick its paid key while a free one can still answer."""
    paid = paid_providers()
    free_pass = [] if paid_only else [_Step(p, None, "free") for p in chain if p not in paid]
    return free_pass + [_Step(p, None, "paid") for p in chain]


async def _every_free_key(steps: list[_Step]) -> list[_Step]:
    """The free pass of a free-then-paid walk gets one attempt per free-tier key of its
    provider (gemini has ~7, its usual allowance is 3), so the paid key is reached only
    after every free one had its turn. A failed count keeps the usual allowance."""
    out = []
    for step in steps:
        if step.tier == "free" and step.key_id is None:
            try:
                n = await _free_key_count(step.provider)
            except Exception:  # noqa: BLE001 - the usual allowance still walks the pass
                log.debug("free key count failed", exc_info=True)
                n = 0
            step = replace(step, attempts=max(_max_keys(step.provider), n))
        out.append(step)
    return out


async def _free_key_count(provider: str) -> int:
    """Live free-tier keys of `provider` (an upper bound of what the free pass can pick)."""
    from sqlalchemy import func, select

    from aibroker.db import get_session
    from aibroker.db.models import ApiKeyRow

    async with get_session() as s:
        return int(await s.scalar(
            select(func.count()).select_from(ApiKeyRow)
            .where(ApiKeyRow.provider == provider if (slot := key_slot(provider)) is None
                   else ApiKeyRow.id == slot, ApiKeyRow.tier == "free",
                   ApiKeyRow.is_active.is_(True), ApiKeyRow.is_alive.is_(True))) or 0)


def _pinned_steps(targets: list[PinTarget], *, paid_only: bool) -> list[_Step]:
    """Deterministic walk for a pinned model: FREE-tier keys of every candidate
    first (providers in fixed rank order), then paid keys — never shuffled."""
    paid = paid_providers()
    free_pass = [] if paid_only else [
        _Step(t.provider, t.model, "free") for t in targets if t.provider not in paid]
    return free_pass + [_Step(t.provider, t.model, "paid") for t in targets]


async def _with_affinity(
    steps: list[_Step], project_id: int, workflow: str | None, capability: str,
    pinned: str | None, *, paid_only: bool, prefix: str = "",
) -> list[_Step]:
    """Put the request family's affine (provider, model, key) in front of the walk.

    The leg is a single attempt on exactly that key; when it is cooling / capped /
    errored the normal walk follows and the success re-pins (see
    routing/affinity.py). Only a target the walk would allow anyway is promoted —
    it must still be one of the shaped steps (tools / size / JSON / pin filters
    already applied) — and a paid target never jumps a free head."""
    if not steps:
        return steps
    target = await affinity.lookup_route(project_id, workflow, capability, pinned, prefix)
    if target is None or not affinity.may_promote(target, steps[0].provider,
                                                  paid_only=paid_only):
        return steps
    if not any(s.provider == target.provider and (not s.model or s.model == target.model)
               for s in steps):
        return steps
    free_head = not paid_only and steps[0].provider not in paid_providers()
    return [_Step(target.provider, target.model, "paid" if paid_only else None,
                  key_id=target.key_id, free_only=free_head), *steps]


def _shape_chain(
    chain: list[str], *, capability: str, paid_only: bool,
    response_format: dict[str, Any] | None, messages: list[dict[str, Any]],
    at: datetime | None,
) -> list[str]:
    """Order the capability chain for this request (free-first walk, JSON
    reliability, deepseek savings)."""
    chain = free_first_walk(capability, chain, paid_only=paid_only)
    # JSON requests: JSON-reliable providers first, incapable ones dropped — cuts
    # InvalidJSON at the source, not after the wasted call.
    if _wants_json(response_format):
        chain = deprioritize_for_json(chain)
    # Savings: chat:smart anchors on deepseek, but not during its peak-pricing hours
    # (2x), on a big-JSON prompt that empties its body, or in a provider-side
    # empty-body storm — free providers get first shot and deepseek stays the
    # fallback (deferral, not a skip).
    should_defer_deepseek = (
        peak_multiplier("deepseek", at) > 1.0
        or is_deepseek_big_json_prompt(response_format, messages)
        or "deepseek" in circuit.providers_in_empty_storm(_EMPTY_STORM_MIN_KEYS)
    )
    return deprioritize_deepseek_for_savings(chain, should_defer=should_defer_deepseek)


def _chat_outcome(provider: str, key_label: str, res: AttemptResult,
                  key_tier: str | None = None) -> ChatOutcome:
    meta = res.meta
    return ChatOutcome(
        key_tier=key_tier,
        text=res.payload, provider=provider, model=meta["model"],
        model_served=meta.get("model_served"),
        tokens_in=meta["tokens_in"], tokens_out=meta["tokens_out"],
        cost_usd=meta["cost_usd"], latency_ms=meta["latency_ms"],
        key_label=key_label, request_id=res.usage_id or 0,
        cache_read_tokens=meta.get("cache_read_tokens", 0),
        cache_write_tokens=meta.get("cache_write_tokens", 0),
        tool_calls=meta.get("tool_calls"), finish_reason=meta.get("finish_reason"),
        refusal=meta.get("refusal"),
    )


async def run_chat(
    *,
    project: ProjectRow,
    capability: str,
    messages: list[dict[str, Any]],
    model: str | None,
    max_tokens: int,
    temperature: float,
    response_format: dict[str, Any] | None,
    workflow: str | None,
    paid_only: bool = False,
    at: datetime | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    should_stop: Callable[[], Awaitable[bool]] | None = None,
    key_tier: str = "auto",
    queue: QueueVersion | None = None,
    trace: list[dict[str, Any]] | None = None,
    deadline_at: float | None = None, wall_at: float | None = None, paid_until: float | None = None,
    no_paid: bool = False,
) -> ChatOutcome | _BudgetExhausted | _ContentFailed | _Cancelled | None:
    """Walk the capability chain; return the first provider that succeeds, else None.

    `model` pins EXACTLY that model (a routing id or a bare canonical name — see
    providers/catalog.resolve_pin; UnknownModel if it is not in the catalog): the
    walk is then deterministic — free-tier keys of every provider serving it first,
    then paid keys, providers in fixed rank order, no rotation, no reshuffling.

    `at` overrides the clock for deepseek's peak-hour check (tests pin it).
    `paid_only=True` demands a paid-tier key on every pick (the job queue's
    final-retry escalation). Returns `BUDGET_EXHAUSTED` (not None) when a
    project/global daily cap is spent, so the job fails honestly instead of
    burning retries that cannot create budget. Returns `CONTENT_FAILED` when every
    attempt was an EmptyBody / InvalidJSON and nothing transient happened.
    `should_stop` is polled before every attempt (the job queue's cancel flag); True -> `CANCELLED`.
    `key_tier` (routing/key_tier.py): "paid" walks paid keys only from the first attempt
    (same shape as `paid_only`), "free" walks free-tier keys only and never escalates.
    `no_paid` is the strict form of "free": it also skips trial keys, paid providers and every model that
    debits a balance on a free key (`bills_on_free_key`).
    `queue` (routing/queues.py): a route queue's version. A built-in (legacy) version changes
    nothing — the capability walk runs as before. Any other version walks ITS steps in order,
    each within its own `timeout_ms` (a timed-out step moves on to the next one at once), the
    whole walk within `deadline_ms` — or by `deadline_at` (time.monotonic()) when the caller
    already started the queue's clock (waiting for a concurrency slot counts against the same
    deadline); `capability` must be the queue's and `model` is ignored.
    `trace`, when given, receives one entry per attempt or skipped step:
    {provider, model, ms, outcome} — the job's `route.steps`.
    An agent chain (`queue.is_agent`): the deadline stops new steps only, and a started step has
    its whole `timeout_ms`, also above the general per-call timeout.
    """
    custom = queue is not None and not queue.legacy
    if custom:
        capability = queue.capability
        model = None
    free_only = no_paid or key_tier == "free"
    paid_only = (paid_only and not free_only) or key_tier == "paid"
    pinned_tool_provider = tool_model_provider(model) if tools else None
    scope = scope_for(capability)

    # Exact-match cache for deterministic capabilities (translate/prefilter).
    # A request rerouted to another lane of an agent chain is not cached: the key knows no chain,
    # so a second chain would get the answer of the first.
    uncached = bool(tools) or (custom and queue.rerouted)
    cached = (None if uncached else response_cache.get(capability, messages, model=model,
                                 max_tokens=max_tokens, temperature=temperature,
                                 project_id=project.id,
                                 response_format=response_format))
    if cached is not None:
        return ChatOutcome(
            text=cached, provider="cache", model="cache",
            tokens_in=0, tokens_out=0, cost_usd=0.0, latency_ms=0,
            key_label="cache", request_id=0,
        )

    est_tokens = estimate_prompt_tokens(messages)
    # Inline video / PDF: only models that read them inline may be walked (Gemini),
    # every other provider would drop or reject the block.
    media = media_kinds(messages)
    retry_when_capped = False   # a spent budget leaves the job to a later retry on free keys
    if custom:
        steps = await _queue_steps(queue, tools=tools, media=media,
                                   response_format=response_format, est_tokens=est_tokens,
                                   paid_only=paid_only, free_only=free_only, trace=trace)
    elif model:
        targets = resolve_pin(model, capability, pin_chain_for(capability))
        if media:
            targets = [t for t in targets if reads_media(t.model, media)]
            if not targets:
                raise UnknownModel(model, [], f"model {model!r} does not read inline "
                                              f"{'/'.join(sorted(media))}")
        if tools:
            targets = [t for t in targets if t.provider in TOOL_PROVIDERS
                       and not refuses_tools(t.model)
                       and (pinned_tool_provider is None or t.provider == pinned_tool_provider)]
        if _wants_json(response_format):
            capable = set(deprioritize_for_json([t.provider for t in targets]))
            targets = [t for t in targets if t.provider in capable]
        wanted = await _size_filtered([t.provider for t in targets], est_tokens, capability)
        steps = _pinned_steps([t for t in targets if t.provider in wanted], paid_only=paid_only)
    else:
        chain = _shape_chain(chain_for(capability), capability=capability,
                             paid_only=paid_only, response_format=response_format,
                             messages=messages, at=at)
        if tools:
            chain = [p for p in chain if p in TOOL_PROVIDERS
                     and (pinned_tool_provider is None or p == pinned_tool_provider)]
        if media:
            chain = [p for p in chain if _media_pool(p, capability, None, media)]
        chain = await _size_filtered(chain, est_tokens, capability)
        if capability in FREE_THEN_PAID_CAPABILITIES:
            steps = await _every_free_key(_free_then_paid_steps(chain, paid_only=paid_only))
        elif capability in FREE_WALK_CAPABILITIES:
            retry_when_capped = True
            steps = await _every_free_key(_free_then_paid_steps(chain, paid_only=paid_only))
            if not paid_only:
                # Only the job's final retry (paid_only) may pay, also when no free key is live:
                # the owner allowed no other paid picture call.
                steps = [s for s in steps if s.tier != "paid"]
        else:
            steps = [_Step(p) for p in chain]
    if tools:
        est_tokens += len(json.dumps(tools, ensure_ascii=False)) // 3 + 1
    # Sizes the money hold only; routing and size learning keep est_tokens.
    hold_tokens = (reservation_prompt_tokens(messages, tools)
                   if get_settings().CONSERVATIVE_RESERVATIONS else est_tokens)

    prefix = affinity.prefix_fingerprint(messages)
    if not custom:   # a queue's order is the owner's choice: no affine leg jumps it
        steps = await _with_affinity(steps, project.id, workflow, capability, model,
                                     paid_only=paid_only, prefix=prefix)
    if media:
        steps = [s for s in steps if s.model is None or reads_media(s.model, media)]
    if free_only:
        # A pinned walk's paid pass is dropped; every other leg must land on a free key.
        steps = [s for s in steps if s.tier != "paid"]
    if no_paid:
        steps = _unbilled_steps(steps, trace)
    attempt_cap = _attempt_budget(
        [s.provider for s in steps],
        extra=sum(s.attempts - _max_keys(s.provider) for s in steps if s.attempts))
    rejected_providers: set[str] = set()   # refused the request itself: its paid keys would too
    base_tier = "paid" if paid_only else ("free" if free_only else None)
    degraded_free = False   # a spent paid budget downgrades the REST of the walk
    # Every capability gets a wall-clock deadline so a storm walk can't outlast the
    # job's stale-reclaim window and get re-executed by another worker.
    finish_by = _now() + (
        _DEEP_FINISH_BY_S if capability == "chat:deep" else _CHAT_WALL_DEADLINE_S)
    if wall_at is not None:     # the job's own limit: several walks of one claim share it
        finish_by = min(finish_by, wall_at)
    wall_end = finish_by
    if custom:
        finish_by = min(finish_by, deadline_at if deadline_at is not None
                        else _now() + queue.run_deadline_ms / 1000)
    own_time = custom and queue.is_agent
    if not own_time:
        wall_end = finish_by
    elif paid_until is None:
        paid_until = (_now() + queue.deadline_ms / 1000 if deadline_at is None
                      else deadline_at - queue.paid_grace_ms / 1000)
    attempts = 0
    content_failures = 0     # attempts that came back EmptyBody / InvalidJSON
    rejected: RequestRejected | None = None   # first provider 400 on the request itself
    other_failures = False   # any failure that a later retry could plausibly cure
    for step in steps:
        provider = step.provider
        if step.tier == "paid" and provider in rejected_providers:
            continue
        require_tier = "free" if (degraded_free and step.tier is None) else (
            step.tier or base_tier)
        # Starting offset into the provider's model pool, fixed ONCE from the first
        # key we get: varying it per key id spreads which model burns its daily
        # quota first, then advancing by attempt_in_provider guarantees consecutive
        # attempts hit DIFFERENT models.
        rotation_base: int | None = None
        if own_time and _now() >= finish_by:
            if trace is not None:
                trace.append({"provider": provider, "model": step.model, "ms": 0,
                              "outcome": "deadline"})
            log.info("chat:%s queue %s deadline reached", capability, queue.name)
            return None
        step_started = _now()
        step_finish_by = (min(wall_end, _now() + step.timeout_s)
                          if step.timeout_s is not None else finish_by)
        tried = False
        for attempt_in_provider in range(
                1 if step.key_id else (step.attempts or _max_keys(provider))):
            if should_stop is not None and await should_stop():
                log.info("chat:%s cancelled by the client before attempt %d", capability, attempts + 1)
                return CANCELLED
            if attempts >= attempt_cap:
                log.warning("chat:%s hit per-request attempt cap (%d) — 503",
                            capability, attempt_cap)
                return None
            # An agent chain: past its stored deadline, or past the general call timeout within a
            # step (where a call used to be cut and the step left), only what costs nothing may start.
            unpaid = no_paid or (own_time and (
                paid_until - _now() < _MIN_QUEUE_CALL_S
                or _now() - step_started >= _call_timeout(capability)))
            if unpaid and not no_paid:
                if require_tier == "paid" or provider in paid_providers():
                    if trace is not None and not tried:
                        trace.append({"provider": provider, "model": step.model, "ms": 0,
                                      "outcome": "deadline"})
                    break
                require_tier = "free"
            call_timeout = _call_timeout(capability)
            if step.timeout_s is not None:
                # Queue step: the call gets what is left of the step (and of the deadline).
                left = step_finish_by - _now()
                call_timeout = left if own_time else min(call_timeout, left)
                if call_timeout < _MIN_QUEUE_CALL_S:
                    if trace is not None and not tried:
                        trace.append({"provider": provider, "model": step.model, "ms": 0,
                                      "outcome": "deadline"})
                    if step_finish_by >= wall_end:
                        log.info("chat:%s queue %s deadline reached", capability, queue.name)
                        return None
                    break   # this step's budget is spent: next step
            elif _now() + call_timeout > finish_by:
                log.warning("chat:%s — a %ds %s attempt would end past the "
                            "finish-by deadline mid-walk; stop starting attempts "
                            "so the job finishes before stale-reclaim "
                            "(no double-execution)",
                            capability, int(call_timeout), provider)
                return None
            primary = model_for(provider, capability)
            pool = (_media_pool(provider, capability, step.model, media) if media
                    else _model_pool(provider, capability, primary, step.model))
            if unpaid:
                pool = [m for m in pool if not bills_on_free_key(m)]
                if not pool:
                    _trace_tier_skip(trace, step)
                    break
            if media and not pool:
                break   # no model of this provider reads the attachment
            key = await pick_and_reserve(provider, scope=scope,
                                          require_tier=require_tier,
                                          project_id=project.id,
                                          models=pool or None,
                                          **({"only_key_id": step.key_id}
                                             if step.key_id else {}))
            if key is not None and (step.free_only or unpaid) and key.tier != "free":
                # free-first is policy: a warm paid cache is not worth a bill;
                # no_paid: a trial key may still be booked with a cost
                key = None
            if key is None:
                if trace is not None and not tried:
                    trace.append({"provider": provider, "model": step.model, "ms": 0,
                                  "outcome": "no_key"})
                break  # no (more) available key for this provider → next step
            attempts += 1
            tried = True
            # Rotate across the provider's models instead of hammering one: Google
            # meters its free tier PER MODEL per key, so a 429 on the primary says
            # nothing about the others. Offsetting by key.id and attempt spreads the
            # load and stays deterministic per key. A PIN never rotates.
            if step.model:
                use_model = step.model
            elif primary is None:
                use_model = None
            else:
                if rotation_base is None:
                    rotation_base = key.id
                use_model = await _rotate_model(
                    pool, key.id, (rotation_base + attempt_in_provider) % len(pool))
            if not use_model:
                break  # provider can't serve this capability → next step
            if own_time and (key.tier != "free" or provider in paid_providers()
                             or bills_on_free_key(use_model)):
                # a paid call keeps the general timeout and ends by the stored deadline, as before
                call_timeout = min(call_timeout, _call_timeout(capability), max(paid_until - _now(), _MIN_QUEUE_CALL_S))
            ck = cache_key_for(project.id, workflow or "", capability, model or "", prefix)
            started = _now()
            res = await run_attempt(Attempt(
                key=key, project=project, provider=provider, model=use_model,
                capability=capability, workflow=workflow, est_tokens=est_tokens,
                # Worst-case cost (full max_tokens generated) reserved BEFORE the
                # call; free-tier keys skip reservation except for paid
                # OpenRouter routes that can debit their prepaid balance.
                estimated_cost=(0.0 if key.tier == "free" and not bills_on_free_key(use_model)
                                else estimate_llm_cost(use_model, hold_tokens, max_tokens)),
                call=_chat_call(
                    provider=provider, key=key, model=use_model, messages=messages,
                    max_tokens=max_tokens, temperature=temperature,
                    response_format=response_format, capability=capability,
                    timeout=call_timeout, tools=tools, tool_choice=tool_choice,
                    cache_key=ck, hard_timeout=step.timeout_s is not None),
                check=_chat_gate(provider=provider, key_id=key.id,
                                 response_format=response_format, tools=tools,
                                 tool_choice=tool_choice),
                pinned_model=model, prefix=prefix,
            ))
            flow = res.flow
            if trace is not None:
                trace.append({"provider": provider, "model": use_model,
                              "ms": int((_now() - started) * 1000),
                              "outcome": _attempt_outcome(res)})
            if (step.timeout_s is not None and flow is not Flow.SUCCESS
                    and res.error is not None and is_timeout(res.error)):
                # A queue step that hung is over: the next step, not a sibling key.
                other_failures = True
                break
            if flow is Flow.NEXT_KEY and isinstance(res.error, UnpricedModelError):
                rejected = rejected or RequestRejected(provider, str(res.error))
                if require_tier == "paid":
                    break
                require_tier = "free"    # only a key that costs nothing may still serve it
                continue
            if flow is Flow.REQUEST_REJECTED:
                if rejected is None and res.error is not None:
                    rejected = RequestRejected(provider, public_detail(res.error))
                if step.attempts:      # free pass of a free-then-paid walk
                    rejected_providers.add(provider)
                break      # sibling keys would refuse it the same way; next provider
            if flow is not Flow.SUCCESS:
                if res.rejection in _CONTENT_FAILURES:
                    content_failures += 1
                else:
                    other_failures = True
            if flow is Flow.SUCCESS:
                # Cache deterministic (translate/prefilter) successes for repeats.
                if not uncached:
                    response_cache.put(capability, messages, res.payload, model=model,
                                        max_tokens=max_tokens, temperature=temperature,
                                        project_id=project.id,
                                        response_format=response_format)
                return _chat_outcome(provider, key.label, res, key.tier)
            if flow is Flow.BUDGET_EXHAUSTED:
                if paid_only:
                    log.warning("chat:%s — paid tail budget-capped, no free "
                                "fallback (final retry)", capability)
                    return _exhausted_for(res.error)
                if retry_when_capped:
                    break
                if step.tier is not None:
                    # Pinned walk: the free pass already ran before the paid one.
                    return _exhausted_for(res.error)
                # A project/global COST cap normally blocks paid keys; free keys
                # serving paid OpenRouter routes can also be capped. A cap-block
                # must not abort a mixed-provider walk: retry THIS provider free-only
                # (gemini is MIXED: 1 paid + 7 free keys; the same loop is bounded by
                # _max_keys and pick_and_reserve now filters to free).
                if require_tier != "free":
                    require_tier = "free"
                    degraded_free = True
                    log.info("chat:%s paid budget-capped — walking free-only tail",
                             capability)
                    continue
                break
            if flow is Flow.NEXT_PROVIDER:
                if step.attempts and res.rejection in _CONTENT_FAILURES:
                    continue   # free pass: an empty / invalid answer - the next free key first
                break
            # Flow.NEXT_KEY — walk to this provider's next key
    if rejected is not None and not other_failures and not content_failures:
        return rejected
    if content_failures and not other_failures:
        return CONTENT_FAILED
    return None


def _trace_tier_skip(trace: list[dict[str, Any]] | None, step: _Step) -> None:
    if trace is not None:
        trace.append({"provider": step.provider, "model": step.model, "ms": 0,
                      "outcome": "skipped:tier"})


def _unbilled_steps(steps: list[_Step], trace: list[dict[str, Any]] | None) -> list[_Step]:
    """Steps of providers that can answer for free: a paid provider bills whatever tier its
    key was registered with."""
    paid = paid_providers()
    for step in steps:
        if step.provider in paid:
            _trace_tier_skip(trace, step)
    return [s for s in steps if s.provider not in paid]


def _model_pool(provider: str, capability: str, primary: str | None,
                pinned: str | None) -> list[str]:
    """Every model a chat attempt on `provider` may use: the caller's pin alone,
    else primary + rotation extras ([] when the provider has no model)."""
    if pinned:
        return [pinned]
    if primary is None:
        return []
    return [primary, *(m for m in rotation_for(provider, capability) if m != primary)]


def _media_pool(provider: str, capability: str, pinned: str | None,
                media: frozenset[str]) -> list[str]:
    """The provider's model pool narrowed to models that read every `media` kind."""
    pool = _model_pool(provider, capability, model_for(provider, capability), pinned)
    return [m for m in pool if reads_media(m, media)]


async def _rotate_model(pool: list[str], api_key_id: int, start: int) -> str:
    """pool[start], advanced past models this key has cooling down (per-model
    daily quota). One DB read, only for a multi-model pool; fails open — a
    cooldown lookup error must never block a request."""
    if len(pool) < 2:
        return pool[start]
    try:
        cooled = await cooled_models(api_key_id)
    except Exception:  # noqa: BLE001 — fail open
        log.debug("cooled_models lookup failed", exc_info=True)
        return pool[start]
    for i in range(len(pool)):
        candidate = pool[(start + i) % len(pool)]
        if candidate not in cooled:
            return candidate
    return pool[start]


def _chat_call(*, provider: str, key, model: str, messages: list[dict[str, Any]],
               max_tokens: int, temperature: float,
               response_format: dict[str, Any] | None, capability: str,
               timeout: float, tools: list[dict[str, Any]] | None, tool_choice: Any,
               cache_key: str, hard_timeout: bool = False):
    async def call(plain: str):
        if hard_timeout:
            # Route-queue step: OUR clock bounds the call, whatever the transport does with
            # `timeout` (a queue switches steps within the step's budget, T1 §11 B1).
            return await asyncio.wait_for(_send(plain), timeout)
        return await _send(plain)

    async def _send(plain: str):
        return await call_llm(
            model=model, messages=messages, api_key=plain,
            max_tokens=max_tokens, temperature=temperature,
            response_format=response_format,
            extra=extra_for_provider(provider, getattr(key, "account_id", None)),
            timeout=timeout, capability=capability, cache_key=cache_key,
            **({"tools": tools, "tool_choice": tool_choice} if tools else {}),
        )
    return call


# ─── Embedding ──────────────────────────────────────────────────────────────


@dataclass
class EmbedOutcome:
    embeddings: list[list[float]]
    provider: str
    model: str
    tokens_in: int
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int
    model_served: str | None = None
    key_tier: str | None = None


class EmbedFailed(Exception):
    """Every key of `provider` failed — route maps this to HTTP 502."""


class EmbedRequestInvalid(ValueError):
    """The request itself is wrong (e.g. a model that belongs to another
    provider) — route maps this to HTTP 400. Nothing was sent anywhere."""


async def run_embed(
    *,
    project: ProjectRow,
    provider: str,
    inputs: list[str],
    model: str | None,
    workflow: str | None,
) -> EmbedOutcome | None:
    """Embed `inputs` via `provider`, retrying up to `max_keys(provider)` keys of
    that SAME provider. None → no key at all (503); EmbedFailed → every key tried
    and failed (502).

    Deliberately does NOT fall back to another provider: voyage and cohere embed
    into different vector spaces, so silently switching mid-batch would poison a
    vector index. `provider` is the caller's explicit choice — the broker only
    rotates KEYS within it. (Voyage APIConnectionError is a transient blip: a
    fresh key retry turns most of them into a success.)
    """
    # Same guard chat has had since 2026-09-26: LiteLLM routes by the model's OWN
    # prefix, so `?provider=voyage` + `model="cohere/embed-..."` would send a
    # voyage key to cohere (a 401 -> mark_dead on a healthy key). The catalog
    # resolves the pin against [provider] only, so a foreign model is rejected here.
    if model:
        try:
            use_model = resolve_pin(model, "embedding", [provider])[0].model
        except UnknownModel as e:
            raise EmbedRequestInvalid(str(e)) from e
    else:
        use_model = model_for(provider, "embedding") or "voyage/voyage-4"
        if off := disabled_reason(use_model):
            raise EmbedRequestInvalid(f"model {use_model!r} is switched off: {off}")
    any_key_seen = False
    last_error: str | None = None
    require_tier: str | None = None
    for _ in range(_max_keys(provider)):
        key = await pick_and_reserve(provider, scope=scope_for("embedding"),
                                      require_tier=require_tier,
                                      project_id=project.id, models=[use_model])
        if key is None:
            break  # no (more) available key for this provider
        any_key_seen = True
        res = await run_attempt(Attempt(
            key=key, project=project, provider=provider, model=use_model,
            capability="embedding", workflow=workflow,
            estimated_cost=(0.0 if key.tier == "free" else
                            estimate_llm_cost(use_model, sum(len(t) for t in inputs) // 4, 0)),
            call=_embed_call(use_model, inputs),
            cap_flow=Flow.NEXT_KEY,    # a key's own cap — a sibling may have room
            pinned_model=model,
        ))
        if res.flow is Flow.SUCCESS:
            vectors, meta = res.payload, res.meta
            return EmbedOutcome(
                model_served=meta.get("model_served"), key_tier=key.tier,
                embeddings=vectors, provider=provider, model=use_model,
                tokens_in=meta["tokens_in"], cost_usd=meta["cost_usd"],
                latency_ms=meta["latency_ms"], key_label=key.label,
                request_id=res.usage_id or 0,
            )
        last_error = _failure_text(res)
        if isinstance(res.error, UnpricedModelError):
            require_tier = "free"
        if res.flow is Flow.BUDGET_EXHAUSTED:
            raise EmbedFailed(_failure_text(res))
        if res.flow is Flow.NEXT_PROVIDER:
            break  # model gone / too large: the other keys would fail identically
    if not any_key_seen:
        return None
    raise EmbedFailed(last_error or "all keys failed")


def _embed_call(model: str, inputs: list[str]):
    async def call(plain: str):
        return await embed(model=model, texts=inputs, api_key=plain)
    return call


def _failure_text(res: AttemptResult) -> str:
    """Client-facing message for a failed attempt: the cap message for any cap block,
    else the safe summary of the provider error (the log has the full text)."""
    if isinstance(res.error, CostGuardError):
        return cap_message(res.error.window,
                           free_only=res.error.kind == "project" and res.error.limit == 0)
    return public_error(res.error, res.provider) if res.error else "attempt failed"


# ─── Typed decisions ────────────────────────────────────────────────────────


@dataclass
class DecisionOutcome:
    answers: dict[str, Any]
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int
    model_served: str | None = None


class DecisionFailed(Exception):
    """Every paid decisions key failed — route maps this to HTTP 502."""


async def run_decision(
    *,
    project: ProjectRow,
    state: str,
    questions: dict[str, Any],
    model: str | None,
    workflow: str | None,
) -> DecisionOutcome | None:
    """Typed decisions via OpenRouter, rotating PAID keys only.

    None → no paid key carries llm:decision (503); DecisionFailed → every key
    tried and failed (502). Paid-only so the spend lands on the account that holds
    the prepaid credit and its spend limit (a $0 free-tier key is NOT refused by
    this model, so routing billed traffic there would spread it where no limit is
    set). The reservation is sized from our own per-token price (input tokens are
    estimated before the call).

    Fallback: when the caller did not pin `model` and the primary attempt on a key
    fails (provider error or cap block), the free DECISION_FALLBACK_MODEL is tried
    on that same key, unreserved ($0) and never penalizing the key. A pinned model
    never falls back.
    """
    provider = "openrouter"
    capability = "decision"
    use_model = (resolve_pin(model, capability, [provider])[0].model if model
                 else model_for(provider, capability) or "openrouter/typesafe/jev-1.13")
    if off := disabled_reason(use_model):
        raise DecisionFailed(f"model {use_model!r} is switched off: {off}")
    use_fallback = (model is None and use_model != DECISION_FALLBACK_MODEL
                    and not disabled_reason(DECISION_FALLBACK_MODEL))
    estimated_cost = estimate_tokens(state, questions) * JEV_INPUT_USD_PER_TOKEN
    any_key_seen = False
    last_error: str | None = None
    for _ in range(_max_keys(provider)):
        key = await pick_and_reserve(provider, scope=scope_for(capability),
                                      require_tier="paid", project_id=project.id)
        if key is None:
            break
        any_key_seen = True
        res = await run_attempt(Attempt(
            key=key, project=project, provider=provider, model=use_model,
            capability=capability, workflow=workflow, estimated_cost=estimated_cost,
            call=_decide_call(use_model, state, questions),
            cap_flow=Flow.NEXT_KEY, pinned_model=model,
        ))
        used_model = use_model
        last_error = _failure_text(res) if res.flow is not Flow.SUCCESS else last_error
        if res.flow is not Flow.SUCCESS and use_fallback:
            # Same key: we already hold it (it may be cooled in the DB after the
            # failure above). $0 by construction, so reserve=False — a spent cap
            # must not refuse a free call.
            fb = await run_attempt(Attempt(
                key=key, project=project, provider=provider,
                model=DECISION_FALLBACK_MODEL, capability=capability,
                workflow=workflow,
                call=_decide_call(DECISION_FALLBACK_MODEL, state, questions),
                reserve=False, penalize=False,
            ))
            if fb.flow is Flow.SUCCESS:
                log.warning("provider %s key %s: %s unavailable (%s), answered by %s",
                            provider, key.label, use_model, last_error,
                            DECISION_FALLBACK_MODEL)
                res, used_model = fb, DECISION_FALLBACK_MODEL
            else:
                last_error = _failure_text(fb)
        if res.flow is not Flow.SUCCESS:
            if res.flow is Flow.BUDGET_EXHAUSTED:
                raise DecisionFailed(_failure_text(res))
            continue
        meta = res.meta
        return DecisionOutcome(
            answers=res.payload, provider=provider, model=used_model,
            tokens_in=meta["tokens_in"], tokens_out=meta["tokens_out"],
            cost_usd=meta["cost_usd"], latency_ms=meta["latency_ms"],
            key_label=key.label, request_id=res.usage_id or 0,
            model_served=meta.get("model_served"),
        )
    if not any_key_seen:
        return None
    raise DecisionFailed(last_error or "all keys failed")


def _decide_call(model: str, state: str, questions: dict[str, Any]):
    async def call(plain: str):
        return await decide(model=model, state=state, questions=questions, api_key=plain)
    return call


# ─── Transcription ──────────────────────────────────────────────────────────


@dataclass
class TranscribeOutcome:
    text: str
    provider: str
    model: str
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int
    model_served: str | None = None


class TranscribeFailed(Exception):
    """All transcription providers in the chain failed — route maps to 502."""


class TranscribeBudgetExhausted(TranscribeFailed):
    """A project/global cap is spent and no free key served. `retryable`: a free key
    exists and may serve a later attempt."""

    def __init__(self, window: str, *, retryable: bool, free_only: bool = False) -> None:
        super().__init__(cap_message(window, free_only=free_only))
        self.window = window
        self.retryable = retryable


def _transcribe_call(model: str, audio: bytes, filename: str):
    async def call(plain: str):
        return await transcribe(model=model, audio=audio, filename=filename, api_key=plain)
    return call


async def run_transcribe(
    *,
    project: ProjectRow,
    audio: bytes,
    filename: str,
    workflow: str | None,
    key_tier: str = "auto",
) -> TranscribeOutcome | None:
    """Audio → text, walking the 'transcription' chain, rotating keys within each
    provider. None → no key anywhere (503); TranscribeFailed → every provider
    errored (502). `key_tier` "paid"/"free" restricts every pick to that key tier.
    A spent project/global cap moves the rest of the walk to free keys, as in
    run_chat; TranscribeBudgetExhausted when none of them serves."""
    scope = scope_for("transcription")
    require_tier = None if key_tier == "auto" else key_tier
    capped: str | None = None    # window of the project/global cap that blocked a key
    last_error: str | None = None
    any_key_seen = False
    # Same finish-by gate as run_chat: without it a storm walk (13 attempts x
    # 120s) outlasts job_queue's stale-reclaim and a second worker re-runs the
    # paid whisper call.
    finish_by = _now() + _TRANSCRIBE_WALL_DEADLINE_S

    async def failure(reason: str) -> TranscribeFailed:
        if capped is None:
            return TranscribeFailed(reason)
        retryable = key_tier != "paid" and await has_free_key(chain_for("transcription"), scope)
        return TranscribeBudgetExhausted(capped, retryable=retryable,
                                         free_only=free_only(project, capped))

    for provider in chain_for("transcription"):
        # Rotate KEYS within the provider before moving on — one transient 429/
        # timeout must not skip the provider while healthy sibling keys sit idle.
        require_tier = None if key_tier == "auto" else key_tier
        for _ in range(_max_keys(provider)):
            use_model = model_for(provider, "transcription")
            if _now() + _transcribe_call_timeout() > finish_by:
                log.warning("transcription — a %s attempt would end past the "
                            "finish-by deadline; stop starting attempts so the job "
                            "finishes before stale-reclaim (no double-execution)",
                            provider)
                raise await failure(last_error or "transcription deadline reached")
            key = await pick_and_reserve(provider, scope=scope, project_id=project.id,
                                          models=[use_model] if use_model else None,
                                          require_tier=require_tier)
            if key is None:
                break  # no (more) available key for this provider → next provider
            any_key_seen = True
            if not use_model:
                break
            res = await run_attempt(Attempt(
                key=key, project=project, provider=provider, model=use_model,
                capability="transcription", workflow=workflow,
                estimated_cost=(0.0 if key.tier == "free"
                                else estimate_transcription_cost(use_model, len(audio))),
                call=_transcribe_call(use_model, audio, filename),
                cap_flow=Flow.NEXT_KEY,
            ))
            if res.flow is Flow.SUCCESS:
                text = res.payload
                meta = res.meta
                return TranscribeOutcome(
                    text=text, provider=provider, model=use_model,
                    model_served=meta.get("model_served"),
                    cost_usd=meta["cost_usd"], latency_ms=meta["latency_ms"],
                    key_label=key.label, request_id=res.usage_id or 0,
                )
            if res.error is not None:
                last_error = _failure_text(res)
            if isinstance(res.error, UnpricedModelError):
                if require_tier == "paid":
                    break
                require_tier = "free"
            if res.flow is Flow.BUDGET_EXHAUSTED:
                capped = capped or _exhausted_for(res.error).window
                if require_tier is None:
                    require_tier = "free"    # free keys cost nothing: try this provider's
                    continue
                if require_tier == "paid":    # paid only: every other paid key is capped too
                    raise await failure(cap_message(capped))
                break
            if res.flow is Flow.NEXT_PROVIDER:
                break  # deterministic for this audio/model → next provider

    if not any_key_seen:
        return None
    raise await failure(last_error or "all providers failed")
