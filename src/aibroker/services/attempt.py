"""The ONE key-attempt template.

Every capability (chat, vision, embedding, transcription, decision) runs a single
attempt the same way:

    reserve cost -> decrypt key -> call -> quality gate
        -> atomically settle reservation and usage -> update cache affinity

with ONE error path (model-unavailable / penalize / size learning / booking).
A runner supplies only what differs: the `call` closure, an optional `check`
gate and a few flags. The runners (services/llm_service.py) own the walk over
keys and providers; this module owns what happens to a single key.
"""
from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import Any

from aibroker.config import get_settings
from aibroker.crypto import decrypt
from aibroker.db.engine import get_session
from aibroker.db.models import ApiKeyRow, ProjectRow
from aibroker.providers.context_limits import is_too_large_error
from aibroker.providers.cost import bills_on_free_key, has_known_price
from aibroker.providers.observations import record_too_large
from aibroker.providers.provider_errors import (
    billed_usage_of,
    classify_provider_error,
    http_status_of,
    is_model_unavailable,
    is_request_rejected,
    is_timeout,
    rejection_message,
    with_billed_usage,
)
from aibroker.providers.public_errors import scrub_secrets as _scrub_secrets
from aibroker.providers.registry import model_spec
from aibroker.routing import (
    CostGuardError,
    affinity,
    circuit,
    release_cost,
    reserve_cost,
    scope_for,
)
from aibroker.routing.model_cooldown import mark_model_cooldown
from aibroker.routing.selector import mark_cooldown, mark_dead, record_usage
from aibroker.services.project_gate import check_queued_attempt, note_call_sent
from aibroker.telemetry import audit
from aibroker.telemetry.request_context import current_request_id

log = logging.getLogger(__name__)

_COOLDOWN = timedelta(minutes=5)


@dataclass
class PaidCall:
    """True once a paid call went out and may be billed. A failed call resets it, unless its
    error says `may_still_bill` (no answer, but the provider may charge); media with a
    dispatch fence is excluded (its receipt rules decide what may be re-run)."""
    sent: bool = False


# Bound per claimed job by the queue. Mutable, so child tasks mark the same object.
paid_call: ContextVar[PaidCall | None] = ContextVar("aibroker_paid_call", default=None)


class Flow(Enum):
    """Verdict of one key attempt — how the runner's walk proceeds."""
    NEXT_KEY = auto()
    NEXT_PROVIDER = auto()
    BUDGET_EXHAUSTED = auto()  # project/global cap spent — abort the whole walk
    REQUEST_REJECTED = auto()  # provider 400 on the request itself: no key rotation
    SUCCESS = auto()


def may_be_billed(key: ApiKeyRow, model: str) -> bool:
    """Can a call of `model` on this key cost money: a paid-tier key, or a free key on a
    model the provider charges for anyway."""
    return key.tier != "free" or bills_on_free_key(model)


def _billed_cost(key: ApiKeyRow, meta: dict[str, Any], *, model: str | None = None) -> float:
    """What we actually owe the provider for this call.

    Free-tier keys normally bill $0 because their plan absorbs usage. OpenRouter
    is the exception: its keys marked free can still route registry-priced paid
    models, which must count against the project's money cap.
    """
    model_id = model or meta.get("model")
    charged_openrouter = bills_on_free_key(model_id if isinstance(model_id, str) else None)
    # An OpenRouter key marked `free` can still serve a paid model and debit
    # prepaid credits. The model's confirmed price must count against caps.
    return 0.0 if key.tier == "free" and not charged_openrouter else meta["cost_usd"]


# Strong references to in-flight usage writes: the event loop keeps only weak
# ones, and shield() leaves the inner task running when its awaiter is cancelled.
_usage_writes: set[asyncio.Task[Any]] = set()


def _usage_write_done(task: asyncio.Task[Any], *, key_id: int, project_id: int | None,
                      model: str) -> None:
    """Drop the reference and surface a failure: after a cancel nobody awaits the
    task, so its exception would otherwise vanish and the billed call go unbooked
    without a trace."""
    _usage_writes.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("record_usage failed for key %s project %s model %s — a billed call "
                  "is missing from usage_log", key_id, project_id, model, exc_info=exc)


async def _release_reservation(key: ApiKeyRow, estimated_cost: float,
                               reservation_id: str | None) -> None:
    """Refund a reserve_cost reservation. Shielded from cancellation (a client
    disconnect cancelling the request mid-refund must still finish it) and never
    raises: a failed refund only leaves the daily counter conservatively high —
    it must not mask the real outcome of the attempt it is cleaning up after.

    Only a cancellation without a billable result uses this path. Ordinary
    errors settle with zero-cost usage; answered calls settle their actual cost.
    A failed refund leaves a durable hold for explicit reconciliation."""
    try:
        task = asyncio.ensure_future(release_cost(api_key=key, estimated_cost=estimated_cost,
                                                  reservation_id=reservation_id))
        _usage_writes.add(task)
        task.add_done_callback(functools.partial(
            _usage_write_done, key_id=key.id, project_id=None, model="reservation-refund"))
        await asyncio.shield(task)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("release_cost failed for key %s - durable reservation of $%.4f retained",
                      key.id, estimated_cost)


async def _penalize(key: ApiKeyRow, exc: Exception, *, capability: str | None = None,
                    model: str | None = None) -> str:
    """Cooldown on rate-limit, mark dead on auth error. Returns the error kind.
    `capability` scopes the timeout circuit-breaker (see routing/circuit).
    `model` is the model the failed call used: a quota metered per (key, model)
    (gemini's per-day free tier) parks only that pair, not the whole key — see
    routing/model_cooldown."""
    kind = classify_provider_error(exc, key.provider)
    # Short human-readable reason surfaced on the dashboard (what killed it / when
    # a cooldown ends) — scrubbed of anything key-shaped first.
    reason = _scrub_secrets(str(exc))[:200]
    timed_out = is_timeout(exc)
    if timed_out:
        # Feed the selection-side circuit-breaker so a bulk-timing-out provider
        # is soft-skipped and this hung key isn't re-pinned by affinity.
        circuit.note_timeout(key.provider, key.id,
                             scope=scope_for(capability) if capability else None)
    if kind == "rate_limit":
        # Cooldown resolved by the provider's own signal — retry-after hint >
        # daily quota (until UTC midnight) > adaptive backoff. One session for
        # the whole penalty (adaptive COUNT + cooldown UPDATE).
        from aibroker.routing.cooldown import cooldown_until, is_model_scoped_quota
        model_scoped = bool(model) and is_model_scoped_quota(key.provider, str(exc))
        async with get_session() as s:
            try:
                until = await cooldown_until(key.id, key.provider, str(exc),
                                             session=s, is_timeout=timed_out)
            except Exception:
                # A failed statement aborts the tx on Postgres — roll back so
                # the fallback UPDATE below can still land in this session.
                await s.rollback()
                until = datetime.now(UTC) + _COOLDOWN
            if model_scoped:
                await mark_model_cooldown(key.id, model, until, reason, session=s)
            else:
                await mark_cooldown(key.id, until, reason, session=s)
    elif kind == "auth":
        await mark_dead(key.id, reason)
        # Traffic-side deaths must be traceable: the monitor alerts on ITS
        # deaths; this path books its own.
        await audit(actor="system:llm_service", action="key.dead",
                    target=f"key:{key.id}",
                    metadata={"provider": key.provider, "label": key.label,
                              "capability": capability, "reason": reason})
    return kind


class UnpricedModelError(RuntimeError):
    """A paid-tier call refused because nothing prices its model."""

    public_message = True   # the broker's own text: public_error passes it through

    def __init__(self, model: str) -> None:
        self.model = model
        super().__init__(f"model {model!r} has no price, so no cost cap could apply to it: "
                         "paid call refused (REFUSE_UNPRICED_PAID_CALLS)")


@dataclass(frozen=True)
class Rejection:
    """A billed-but-unusable answer found by a quality gate (`Attempt.check`)."""
    error_kind: str
    flow: Flow
    http_status: int = 200
    note: Callable[[], None] | None = None  # side effect, e.g. circuit.note_empty_body
    log_message: str = ""


@dataclass
class Attempt:
    """Everything one attempt needs. `call(plain_key)` performs the provider call
    and returns `(payload, meta)`; `check(payload, meta)` may veto the result."""
    key: ApiKeyRow
    project: ProjectRow
    provider: str
    model: str
    capability: str
    workflow: str | None
    call: Callable[[str], Awaitable[tuple[Any, dict[str, Any]]]]
    estimated_cost: float = 0.0
    est_tokens: int = 0                     # >0 enables self-learning of size ceilings
    check: Callable[[Any, dict[str, Any]], Rejection | None] | None = None
    cap_flow: Flow = Flow.NEXT_PROVIDER     # verdict for a PER-KEY cap block
    reserve: bool = True                    # False: $0 call that must not be refused by a cap
    penalize: bool = True                   # False: book the error but never cool/kill the key
    pinned_model: str | None = None         # part of the affinity key
    prefix: str = ""                        # prompt-prefix fingerprint (affinity key)
    note_affinity: bool = True
    reservation_id: str | None = field(default=None, init=False)
    media_dispatch: Any = None
    recovered_reservation: str | None = None


@dataclass
class AttemptResult:
    flow: Flow
    payload: Any = None
    meta: dict[str, Any] = field(default_factory=dict)
    usage_id: int | None = None
    error: Exception | None = None          # the exception behind a non-SUCCESS flow
    provider: str = ""                      # who was asked (client-facing failure text)
    rejection: str | None = None            # error_kind of a quality-gate veto (EmptyBody...)


# classify_provider_error verdict -> usage_log.status (init.sql vocabulary).
_STATUS_BY_KIND = {"rate_limit": "rate_limit", "auth": "auth_fail"}


def _hold_stays(a: Attempt, exc: BaseException) -> bool:
    """A billable call that got no answer but may still be charged: its hold is not settled
    at $0 or released, it stays until the outcome is resolved (services/image_unknown)."""
    return getattr(exc, "may_still_bill", False) and may_be_billed(a.key, a.model)


async def _record_error(
    *, key: ApiKeyRow, project: ProjectRow, provider: str, model: str,
    capability: str, workflow: str | None, exc: Exception,
    reservation_id: str | None = None,
) -> None:
    """Book a failed attempt in usage_log. An answerless attempt books $0
    (the reservation is fully released, except under _hold_stays): it must not consume admission budget
    reserved for ANSWERS; real upstream timeout spend is reconciled against the
    provider invoice out-of-band (2026-07-12 / 07-16). An attempt the provider
    answered with usage but no usable result (`billed_usage_of`) books that usage.

    `http_status` is the status the provider REALLY returned (None when the
    exception carries none: timeouts, network errors). It used to be fabricated
    from our classification (rate_limit -> 429) so adaptive_cooldown could count
    429 rows (fix 2026-07-10) — that corrupted reporting. The escalation signal
    now rides `status` (ok|rate_limit|auth_fail|error): cooldown counts
    `status = 'rate_limit'` rows (plus legacy http_status=429 rows)."""
    kind = classify_provider_error(exc, provider)
    billed = billed_usage_of(exc)
    await record_usage(
        api_key_id=key.id, project_id=project.id, lease_id=None,
        provider=provider, model=model, capability=capability,
        workflow=workflow,
        tokens_in=billed["tokens_in"] if billed else 0,
        tokens_out=billed["tokens_out"] if billed else 0,
        cost_usd=_billed_cost(key, billed, model=model) if billed else 0.0,
        latency_ms=None, status=_STATUS_BY_KIND.get(kind, "error"),
        error_kind=type(exc).__name__, http_status=http_status_of(exc),
        request_id=current_request_id(),
        reservation_id=reservation_id,
    )


async def _book_failed_attempt(a: Attempt, exc: Exception) -> None:
    """The row that settles a failed attempt's hold. If an unbilled row cannot be written the
    hold is released instead: a held reservation counts against the caps with no expiry. A
    billed one keeps the hold, like any answered call. Under _hold_stays the row settles
    nothing and its failure changes nothing."""
    kept = _hold_stays(a, exc)
    try:
        await _record_error(key=a.key, project=a.project, provider=a.provider, model=a.model,
                            capability=a.capability, workflow=a.workflow, exc=exc,
                            reservation_id=None if kept else a.reservation_id)
    except Exception:
        if kept:
            log.exception("could not book the unanswered call on key %s - hold retained",
                          a.key.id)
            return
        if a.reservation_id is not None and billed_usage_of(exc) is None:
            await _release_reservation(a.key, a.estimated_cost, a.reservation_id)
        raise


async def _handle_call_error(a: Attempt, exc: Exception) -> Flow:
    """Classify a failed call, penalize the key, book it, return the walk verdict."""
    try:
        return await _failure_verdict(a, exc)
    finally:
        # Whatever happened above (a DB error while cooling the key, a cancel): book it.
        await _shield_booking(_book_failed_attempt(a, exc), a)


async def _failure_verdict(a: Attempt, exc: Exception) -> Flow:
    """What to do with the key and the walk after a failed call."""
    # Model gone/unprovisioned (404): a MODEL problem, not a KEY one — this key's
    # other models work and sibling keys run the same dead model. Do NOT penalize
    # the key; move to the next provider.
    if is_model_unavailable(exc):
        log.warning("provider %s model %s unavailable (%s) — next provider request_id=%s: %s",
                    a.provider, a.model, type(exc).__name__, current_request_id(),
                    _scrub_secrets(str(exc))[:600])
        return Flow.NEXT_PROVIDER
    # The provider refused the request itself (400 / INVALID_ARGUMENT: schema,
    # payload). Not the key's fault - no penalty - and its sibling keys would refuse
    # it the same way, so the walk leaves this provider (2026-11-22).
    if is_request_rejected(exc, a.provider):
        log.warning("provider %s rejected the request (model %s, key %s) request_id=%s: %s",
                    a.provider, a.model, a.key.label, current_request_id(),
                    _scrub_secrets(rejection_message(exc)))
        return Flow.REQUEST_REJECTED
    kind = (await _penalize(a.key, exc, capability=a.capability, model=a.model)) if a.penalize else \
        classify_provider_error(exc, a.provider)
    # Self-learn the size ceiling: a provider that rejects the prompt as too big
    # is skipped for prompts >= this size next time (no hardcoded cap).
    if a.est_tokens and is_too_large_error(exc):
        await record_too_large(a.provider, a.est_tokens)
        log.info("learned: %s rejects ~%d tok prompts request_id=%s: %s", a.provider,
                 a.est_tokens, current_request_id(), _scrub_secrets(str(exc))[:600])
        return Flow.NEXT_PROVIDER  # bigger keys won't help
    log.warning("provider %s key %s failed (%s) request_id=%s: %s", a.provider, a.key.label,
                kind, current_request_id(), _scrub_secrets(str(exc))[:600])
    return Flow.NEXT_KEY


async def _block_on_cap(a: Attempt, e: CostGuardError) -> Flow:
    await audit(actor=f"project:{a.project.name}", action="cap_block",
                target=f"provider={a.provider}", metadata={"reason": str(e)})
    # Book the block exactly like every other failed attempt (error, CapBlock,
    # 402, $0) so cap-blocked picks show in the usage view, not only in audit_log.
    await record_usage(
        api_key_id=a.key.id, project_id=a.project.id, lease_id=None,
        provider=a.provider, model=a.model, capability=a.capability,
        workflow=a.workflow, tokens_in=0, tokens_out=0, cost_usd=0.0,
        latency_ms=None, status="error", error_kind="CapBlock",
        http_status=402, request_id=current_request_id(),
    )
    # A project/global cap blocks EVERY paid provider identically, so walking on is
    # futile spend — abort the walk. A per-key cap is local: the runner decides.
    if e.kind in ("project", "global"):
        return Flow.BUDGET_EXHAUSTED
    return a.cap_flow


async def _refuse_unpriced(a: Attempt) -> AttemptResult:
    """Book the refusal like a cap block ($0, visible in the usage view). No provider
    request, no hold, no key penalty; NEXT_KEY because a free sibling may serve it."""
    error = UnpricedModelError(a.model)
    log.warning("provider %s key %s: %s", a.provider, a.key.label, error)
    await record_usage(
        api_key_id=a.key.id, project_id=a.project.id, lease_id=None,
        provider=a.provider, model=a.model, capability=a.capability,
        workflow=a.workflow, tokens_in=0, tokens_out=0, cost_usd=0.0,
        latency_ms=None, status="error", error_kind="UnpricedModel",
        http_status=None, request_id=current_request_id(),
    )
    return AttemptResult(Flow.NEXT_KEY, error=error, provider=a.provider)


async def _record_rejection(a: Attempt, rej: Rejection, meta: dict[str, Any]) -> None:
    await _shield_booking(record_usage(
        api_key_id=a.key.id, project_id=a.project.id, lease_id=None,
        provider=a.provider, model=a.model, capability=a.capability,
        workflow=a.workflow,
        tokens_in=meta.get("tokens_in", 0),
        tokens_out=meta.get("tokens_out", 0),
        cost_usd=meta.get("cost_usd", 0.0),
        cache_read_tokens=meta.get("cache_read_tokens", 0),
        cache_write_tokens=meta.get("cache_write_tokens", 0),
        latency_ms=meta.get("latency_ms"), status="error",
        error_kind=rej.error_kind, http_status=rej.http_status,
        request_id=current_request_id(),
        reservation_id=a.reservation_id,
    ), a)
    if rej.note:
        rej.note()
    if rej.log_message:
        log.warning(rej.log_message)


async def run_attempt(a: Attempt) -> AttemptResult:
    """Run one key attempt to a verdict (see module docstring)."""
    await check_queued_attempt(a.project.id)   # before the hold and the provider call
    a.reservation_id = a.recovered_reservation
    if a.reserve:
        if ((a.key.tier == "paid" or bills_on_free_key(a.model)) and get_settings().REFUSE_UNPRICED_PAID_CALLS
                and not has_known_price(a.model)):
            return await _refuse_unpriced(a)
        try:
            spec = model_spec(a.model)
            a.reservation_id = await reserve_cost(api_key=a.key, project=a.project,
                               estimated_cost=a.estimated_cost,
                               known_free_model=spec is not None and spec.pricing == "free")
        except CostGuardError as e:
            return AttemptResult(await _block_on_cap(a, e), error=e, provider=a.provider)
    mark = paid_call.get() or PaidCall()
    sent_before = mark.sent
    try:
        # decrypt INSIDE the try: it runs after reserve_cost, so a failure here
        # must release the reservation like any other attempt failure.
        if a.media_dispatch is not None:
            a.media_dispatch.bind(a.key, a.reservation_id, a.model)
        plain = decrypt(a.key.token_encrypted)
        if a.media_dispatch is None and may_be_billed(a.key, a.model):
            mark.sent = True
        note_call_sent()
        payload, meta = await a.call(plain)
        meta["cost_usd"] = _billed_cost(a.key, meta, model=a.model)
    except BaseException as e:  # noqa: BLE001 — classify, cool the key, try next
        fenced = a.media_dispatch is not None and await a.media_dispatch.started()
        # A create the provider refused and documents as unbilled is an ordinary failure.
        refused = fenced and getattr(e, "unbilled_rejection", False)
        if fenced and not refused:
            from aibroker.services.media_dispatch import MediaUnknown
            await a.media_dispatch.uncertain()
            if not isinstance(e, Exception):
                raise
            raise MediaUnknown("media result uncertain; hold retained, no key rotation") from e
        if isinstance(e, Exception) and not getattr(e, "may_still_bill", False):
            mark.sent = sent_before    # no answer: left to the normal retry budget
        # The attempt is over however it ends — fully release the reservation so
        # an answerless call (incl. a paid timeout) consumes NO admission budget,
        # unless the provider may still charge for it (_hold_stays).
        # A transport can attest a cancelled call was already in flight.
        if not isinstance(e, Exception):
            if isinstance(e, asyncio.CancelledError) and (receipt := billed_usage_of(e)) is not None:
                # Transport obtained an authoritative final receipt during cancellation.
                # Settle with the ordinary shielded error booking, without key penalty;
                # if booking fails the paid reservation remains held.
                billed = with_billed_usage(RuntimeError("provider call cancelled after final receipt"), receipt)
                try:
                    await _shield_booking(_book_failed_attempt(a, billed), a)
                except Exception:
                    log.exception("cancelled billed call could not be booked; hold retained")
                raise
            if a.reservation_id is not None and not _hold_stays(a, e):
                await _release_reservation(a.key, a.estimated_cost, a.reservation_id)
            raise
        flow = await _handle_call_error(a, e)
        if refused:
            # After the $0 booking, so that a crash in between leaves the job fenced.
            await a.media_dispatch.reopen()
        return AttemptResult(flow, error=e, provider=a.provider)
    # Keep the hold through the quality gate and booking. record_usage swaps it
    # for real spend atomically; a failure leaves a conservative durable hold.

    if a.check is not None and (rej := a.check(payload, meta)) is not None:
        await _record_rejection(a, rej, meta)
        return AttemptResult(rej.flow, payload=payload, meta=meta, rejection=rej.error_kind,
                             provider=a.provider)

    # The provider already answered and billed: a client disconnect cancelling the
    # request here must not drop the ledger row. The write runs as its own task, so
    # a cancel raises here immediately but the write still completes in the
    # background (cancellation does not wait for it).
    existing_usage = (await a.media_dispatch.booked(meta["cost_usd"])
                      if a.media_dispatch is not None else None)
    usage_id = existing_usage if existing_usage is not None else await _shield_booking(record_usage(
        api_key_id=a.key.id, project_id=a.project.id, lease_id=None,
        provider=a.provider, model=a.model, model_served=meta.get("model_served"),
        capability=a.capability, workflow=a.workflow,
        tokens_in=meta.get("tokens_in", 0), tokens_out=meta.get("tokens_out", 0),
        cost_usd=meta["cost_usd"],
        cache_read_tokens=meta.get("cache_read_tokens", 0),
        cache_write_tokens=meta.get("cache_write_tokens", 0),
        latency_ms=meta.get("latency_ms"), status="ok", error_kind=None,
        http_status=200, request_id=current_request_id(),
        reservation_id=a.reservation_id,
        media_dispatch=a.media_dispatch,
    ), a)
    # A success re-pins the request family AND (project, provider) to what just
    # worked, so the NEXT request lands where the provider-side cache is warm.
    if a.note_affinity:
        await affinity.note_success(a.project.id, a.workflow, a.capability,
                                    a.pinned_model, a.provider, a.model, a.key.id,
                                    prefix=a.prefix)
    return AttemptResult(Flow.SUCCESS, payload=payload, meta=meta, usage_id=usage_id,
                         provider=a.provider)


async def _shield_booking(write: Awaitable[int], a: Attempt) -> int:
    task = asyncio.ensure_future(write)
    _usage_writes.add(task)
    task.add_done_callback(functools.partial(
        _usage_write_done, key_id=a.key.id, project_id=a.project.id, model=a.model))
    return await asyncio.shield(task)
