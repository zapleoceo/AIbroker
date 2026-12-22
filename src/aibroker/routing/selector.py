"""Atomic LRU + availability-aware key picker.

Uses `SELECT ... FOR UPDATE SKIP LOCKED` so multiple broker replicas can
pick concurrently without race. Touch last_used_at inside the same TX
to advance the LRU.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.db.engine import get_session
from aibroker.db.models import ApiKeyRow
from aibroker.db.resilience import retry_stale_statement, retry_terminal_write
from aibroker.providers.model_table import key_slot
from aibroker.providers.registry import cache_sticky_providers
from aibroker.routing import circuit, shared_state
from aibroker.routing.affinity import _affinity_for_shared

log = logging.getLogger(__name__)

# Free provider soft-skipped when this many of its keys are in timeout-cooldown
# — the whole pool is degraded, so fail the chain over cheaply rather than send
# another ~60s answerless call (2026-07-16 free-pool timeout storm).
_TIMEOUT_STORM_MIN_KEYS = 2

# Cache-sticky providers (per-key prompt cache + paid high-throughput API) are a
# ProviderSpec flag — see registry.cache_sticky_providers().


# Explicit RETURNING column list (never a star projection): behind pgbouncer's server-side
# prepared statements a star projection changes result type after ADD COLUMN and
# Postgres cannot re-plan it (InvalidCachedStatementError, prod 2026-10-13).
_KEY_COLS = ", ".join(c.name for c in ApiKeyRow.__table__.columns)


class SelectionError(Exception):
    """No usable api_key for the (provider, scope) request."""


# A key's "daily" counters (daily_used, daily_cost_used_usd) never reset via
# any cron — nothing in the codebase writes daily_reset_at forward. Confirmed
# on prod: a key created 2026-06-26 had daily_used=51,921 six days later
# (~8.6k/day) with daily_reset_at still NULL — so "daily_limit"/"daily_cost_cap"
# were actually "lifetime limit", locking a key out forever the first time it
# was ever crossed rather than resetting the next day.
#
# Fix: lazy, self-healing reset — every READ and WRITE of these two columns
# treats them as 0 if `daily_reset_at IS DISTINCT FROM CURRENT_DATE` (works for
# NULL too), and every WRITE stamps `daily_reset_at = CURRENT_DATE`. No cron
# dependency; the counter heals itself the next time the key is touched after
# midnight UTC. Shared here (not duplicated) so pick_and_reserve's read-side
# check, record_usage's write-side increment, and cost_guard.reserve_cost's
# admission check can never drift out of sync on what "fresh" means.
FRESH_DAILY_USED_SQL = (
    "(CASE WHEN k.daily_reset_at IS DISTINCT FROM CURRENT_DATE "
    "THEN 0 ELSE k.daily_used END)"
)
FRESH_DAILY_COST_SQL = (
    "(CASE WHEN k.daily_reset_at IS DISTINCT FROM CURRENT_DATE "
    "THEN 0 ELSE k.daily_cost_used_usd END)"
)

# Monthly counter (monthly_cost_used_usd): same lazy self-healing reset, keyed on
# the UTC calendar month. `monthly_reset_at` stores the FIRST DAY of the month the
# counter belongs to; any other value (incl. NULL — every pre-migration-019 row,
# whose counter was a never-reset lifetime sum) reads 0 and the next write stamps
# the current month. The month start is a BOUND PARAMETER (`:month_start`, from
# `month_start_utc()`), not a SQL function — date_trunc is Postgres-only and this
# fragment is also exercised on SQLite. Every statement embedding these fragments
# must therefore pass `month_params()`.
FRESH_MONTHLY_COST_SQL = (
    "(CASE WHEN k.monthly_reset_at IS DISTINCT FROM :month_start "
    "THEN 0 ELSE k.monthly_cost_used_usd END)"
)
# Key-level monthly admission for the pick: no cap, or still under the cap. Mirrors
# the daily predicate exactly — a key-level cap is about that key, so cap 0 excludes
# the key whatever its tier ("free providers only" is the project-level rule, handled
# in cost_guard.reserve_cost).
MONTHLY_CAP_OK_SQL = (
    f"(k.monthly_cost_cap_usd IS NULL OR {FRESH_MONTHLY_COST_SQL} < k.monthly_cost_cap_usd)"
)


def month_start_utc() -> date:
    """First day of the current UTC calendar month (the monthly-reset boundary)."""
    return datetime.now(UTC).date().replace(day=1)


def month_params() -> dict[str, object]:
    return {"month_start": month_start_utc()}


# Effective ∞ for an uncapped saturation axis (paid / unknown provider).
_INF = "999999999999"

# The 4-axis saturation verdict needs an aggregate over today's usage_log
# slice (30-60k rows). Computing it inline on EVERY pick (~60-100k picks/day)
# made the hot path O(day-rows × picks); staleness is harmless — a key crosses
# 95% of a DAILY quota once a day, not once a second. With the shared layer the
# staleness compounds up to ~2×TTL (~30s): a worker whose local TTL just
# expired can adopt a shared verdict another worker computed almost a full TTL
# ago, then keep it for its own TTL. In-process: per uvicorn worker, no Redis
# dependency, worst case each worker recomputes once per TTL.
_SATURATION_TTL_S = 15.0
_saturated: dict[str, Any] = {"ids": frozenset(), "fetched_at": float("-inf")}

# Cache affinity (key pin + route pin) lives in routing/affinity.py.


def invalidate_saturation_cache() -> None:
    _saturated["fetched_at"] = float("-inf")


def _quota_values_sql() -> str:
    """VALUES rows for the defaults CTE — one (provider, req, tok) per seed."""
    from aibroker.providers.registry import quotas

    def q(v: int | None) -> str:
        return str(int(v)) if v else "NULL"

    return ",\n          ".join(
        f"('{p}', {q(quota.req_per_day)}, {q(quota.tok_per_day)})"
        for p, quota in quotas().items()
    )


def _saturation_order_params(
    saturated: frozenset[int], affinity_id: int | None,
    timed_out: frozenset[int] = frozenset(),
) -> dict[str, object]:
    """Bind params for the pick ORDER BY. saturated_ids/timed_out_ids are never
    empty — asyncpg needs a concrete bigint[] — and -1 matches no real key id."""
    return {
        "saturated_ids": list(saturated) or [-1],
        "timed_out_ids": list(timed_out) or [-1],
        "aff": affinity_id if affinity_id is not None else -1,
    }


async def _saturated_key_ids() -> frozenset[int]:  # pragma: no cover — Postgres-only, exercised by tests/test_selector.py
    now = time.monotonic()
    if now - _saturated["fetched_at"] < _SATURATION_TTL_S:
        return _saturated["ids"]
    # Local TTL expired — another worker may have computed the verdict within
    # the same window: take it from the shared store before hitting the DB.
    shared = await shared_state.get_saturated()
    if shared is not None:
        _saturated["ids"] = shared
        _saturated["fetched_at"] = now
        return shared
    # Saturation per axis = today's usage ≥ 95% of the effective cap, resolved
    # manual_* > discovered_* > PROVIDER_QUOTAS seed. Four axes: requests,
    # total tokens, input, output — the corp Gemini case (3M in / 80k out) is
    # exactly why in/out are separate: its 80k output cap saturates long
    # before the 3M input cap.
    stmt = text(
        f"""
        WITH defaults(provider, req_def, tok_def) AS (VALUES
          {_quota_values_sql()}
        ),
        toks_today AS (
            SELECT api_key_id,
                   COALESCE(SUM(tokens_in + tokens_out), 0) AS toks,
                   COALESCE(SUM(tokens_in), 0)  AS toks_in,
                   COALESCE(SUM(tokens_out), 0) AS toks_out,
                   COUNT(*) AS reqs
            FROM usage_log
            -- Sargable half-open bound on the bare created_at column (uses
            -- ix_usage_created_at); a ::date cast would force a full seq scan.
            WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
              AND created_at <  date_trunc('day', now() AT TIME ZONE 'UTC') + INTERVAL '1 day'
              AND api_key_id IS NOT NULL
            GROUP BY api_key_id
        )
        SELECT k.id FROM api_keys k
        JOIN toks_today t   ON t.api_key_id = k.id
        LEFT JOIN defaults d ON d.provider  = k.provider
        WHERE t.reqs >= COALESCE(k.manual_req_limit, k.discovered_req_limit, d.req_def, {_INF}) * 0.95
           OR t.toks >= COALESCE(k.manual_tok_limit, k.discovered_tok_limit, d.tok_def, {_INF}) * 0.95
           OR t.toks_in  >= COALESCE(k.manual_tok_in_limit, {_INF}) * 0.95
           OR t.toks_out >= COALESCE(k.manual_tok_out_limit, {_INF}) * 0.95
        """
    )
    async with get_session() as s:
        ids = frozenset((await s.execute(stmt)).scalars().all())
    _saturated["ids"] = ids
    _saturated["fetched_at"] = now
    await shared_state.set_saturated(ids, _SATURATION_TTL_S)
    return ids


@retry_stale_statement
async def _exec_key_stmt(stmt, params: dict[str, object]):  # pragma: no cover — Postgres-only pick path
    """Run one pick UPDATE in its own session/transaction (so a stale-statement
    retry starts fresh) and return the first row mapping, or None."""
    async with get_session() as s:
        return (await s.execute(stmt, params)).mappings().first()


async def pick_and_reserve(
    provider: str,
    scope: str,
    *,
    require_tier: str | None = None,
    project_id: int | None = None,
    models: Sequence[str] | None = None,
    only_key_id: int | None = None,
) -> ApiKeyRow | None:
    """Pick the best available key for `provider` that supports `scope`.

    'Available' = is_active AND is_alive AND not in cooldown AND under per-key
    daily cost cap (if set). Returns None if nothing fits — caller walks the
    capability chain to the next provider.

    Ordering: non-reserve keys first (is_reserve ASC), saturated keys pushed
    back, then project→key cache affinity as a tie-break, then random(). A
    reserved key (is_reserve=True) is therefore picked only when every shared
    key in its (provider, scope) group is exhausted — the Coach safety net.

    `models` (optional) = every model this request could be served with on the
    key. A key is skipped when it has an active per-(key, model) cooldown
    (api_key_model_cooldowns, see routing/model_cooldown) for ALL of them — one
    exhausted gemini model no longer parks the whole key, only the key that has
    no model left to try. Omit to ignore per-model cooldowns.

    `only_key_id` asks for exactly that key (the route-affinity attempt: the key a
    request family last succeeded on) — same availability filters, no rotation;
    None when that key is unavailable, so the caller falls back to a normal pick.

    The returned row already has last_used_at advanced — so concurrent picks
    in another replica will see a different LRU order.
    """
    # Circuit-breaker: a free provider whose pool is timing out in bulk is
    # soft-skipped with NO call sent, so the chain fails over cheaply instead of
    # burning another ~60s answerless call. Applies to any non-paid pick — both
    # a normal free walk (require_tier None) AND the free-only tail after a paid
    # budget downgrade (require_tier "free"): a timeout storm coinciding with a
    # spent cap is exactly when we must NOT feed answerless calls to a storming
    # free pool. Only the guaranteed-answer PAID escalation is exempt (it must
    # not be starved by a transient storm). 2026-07-19 review.
    if require_tier != "paid" and provider in circuit.providers_in_timeout_storm(
            _TIMEOUT_STORM_MIN_KEYS, scope=scope):
        return None

    slot = key_slot(provider)
    conds = [
        "k.provider = :provider" if slot is None else "k.id = :key_slot",
        "k.is_active = TRUE",
        "k.is_alive = TRUE",
        "k.scopes ? :scope",
        "(k.cooldown_until IS NULL OR k.cooldown_until < now())",
        f"(k.daily_cost_cap_usd IS NULL OR {FRESH_DAILY_COST_SQL} < k.daily_cost_cap_usd)",
        MONTHLY_CAP_OK_SQL,
        f"(k.daily_limit = 0 OR {FRESH_DAILY_USED_SQL} < k.daily_limit)",
    ]
    params: dict[str, object] = {"provider": provider, "scope": scope, **month_params()}
    if slot is not None:
        params["key_slot"] = slot
    if require_tier == "free":
        # "trial" keys (free credits, e.g. NVIDIA) cost nothing either: a free pass that
        # skipped them left trial-only providers unreachable by pinned walks (2026-11-21).
        conds.append("k.tier IN ('free', 'trial')")
    elif require_tier:
        conds.append("k.tier = :tier")
        params["tier"] = require_tier
    if models:
        wanted = sorted(set(models))
        conds.append(
            "(SELECT COUNT(*) FROM api_key_model_cooldowns c "
            " WHERE c.api_key_id = k.id AND c.model = ANY(CAST(:cd_models AS text[])) "
            "   AND c.cooldown_until > now()) < :cd_n"
        )
        params["cd_models"] = wanted
        params["cd_n"] = len(wanted)
    saturated = await _saturated_key_ids()  # pragma: no cover — Postgres-only glue, covered by tests/test_selector.py
    timed_out = circuit.recent_timeout_key_ids()  # pragma: no cover — same
    affinity_id = await _affinity_for_shared(project_id, provider)  # pragma: no cover — same
    # Don't let cache-affinity pin to a key that just hung — a warm prompt cache
    # isn't worth re-hitting a degraded key (2026-07-16 storm).
    if affinity_id is not None and affinity_id in timed_out:  # pragma: no cover — same
        affinity_id = None

    where = " AND ".join(conds)

    if only_key_id is not None:  # pragma: no cover — Postgres-only, exercised by test_selector.py
        exact = text("UPDATE api_keys AS k SET last_used_at = now() "
                     f"WHERE k.id = :only AND ({where}) RETURNING {_KEY_COLS}")
        erow = await _exec_key_stmt(exact, {**params, "only": only_key_id})
        return _hydrate_key_row(erow) if erow is not None else None

    # Cache-sticky fast path (2026-07-20): for deepseek/anthropic, pin ALL of the
    # project's traffic to the affinity key so its PER-KEY prompt cache stays hot.
    # The normal SKIP-LOCKED pick below scatters a concurrent burst across keys
    # and lets the affinity pin flip to a cold one — measured deepseek smart
    # cache hit ~50% (dragged by cold starts) vs ~80% on a continuously-warm key,
    # and a warm deepseek input token is 50x cheaper. No LRU/SKIP LOCKED here:
    # concurrent picks serialize on the one row and all get it (paid API, no RPM
    # limit). Falls through to the normal pick when the pinned key is unavailable
    # (cooled, or per-key cost cap spent). Excluded for require_tier="free": these
    # are paid-tier keys.
    if provider in cache_sticky_providers() and affinity_id is not None and require_tier != "free":  # pragma: no cover — Postgres-only, exercised by test_selector.py
        sticky = text(f"UPDATE api_keys AS k SET last_used_at = now() "  # pragma: no cover
                      f"WHERE k.id = :aff AND ({where}) RETURNING {_KEY_COLS}")  # pragma: no cover
        srow = await _exec_key_stmt(sticky, {**params, "aff": affinity_id})  # pragma: no cover
        if srow is not None:  # pragma: no cover
            return _hydrate_key_row(srow)  # pragma: no cover

    params.update(_saturation_order_params(saturated, affinity_id, timed_out))  # pragma: no cover — same
    # 2026-06-28 (random + soft saturation skip), 2026-07-12 (TTL cache + affinity):
    #   1. is_reserve  — non-reserve first; Coach reserve last.
    #   2. saturated   — keys ≥95% on any daily quota axis (verdict from the
    #      TTL-cached _saturated_key_ids, no per-pick usage_log aggregate) are
    #      pushed to the back. Still soft: picked if every peer is also full.
    #   3. timed_out   — keys that hung within the last ~2min sink below their
    #      healthy siblings, so a fresh key of the same provider is preferred
    #      over re-hitting one that just wasted a ~60s answerless call. Soft
    #      (peer of saturation): picked if every sibling also just hung.
    #   4. affinity    — the key that last successfully served this (project,
    #      provider) wins ties, keeping its provider-side prompt cache warm.
    #      Never overrides reserve/saturation/WHERE filters — tie-break only.
    #   5. random()    — rotation within the bucket. No LRU, no daily_used
    #      sort — those caused one key per workload to monopolise its slot
    #      while others sat idle.
    stmt = text(
        f"""
        UPDATE api_keys SET last_used_at = now()
        WHERE id = (
            SELECT k.id FROM api_keys k
            WHERE {where}
            ORDER BY
                k.is_reserve,
                COALESCE(k.id = ANY(CAST(:saturated_ids AS bigint[])), FALSE),
                COALESCE(k.id = ANY(CAST(:timed_out_ids AS bigint[])), FALSE),
                (k.id = :aff) DESC,
                random()
            LIMIT 1
            FOR UPDATE OF k SKIP LOCKED
        )
        RETURNING {_KEY_COLS}
        """
    )

    row = await _exec_key_stmt(stmt, params)
    if row is None:
        return None
    return _hydrate_key_row(row)  # pragma: no cover — Postgres-only pick path


async def has_free_key(providers: Sequence[str], scope: str) -> bool:
    """Is there a live free-tier key for `scope`? Cooling or out of quota for today still
    counts: it can serve a later attempt."""
    slots = [slot for p in providers if (slot := key_slot(p)) is not None]
    async with get_session() as s:
        rows = await s.scalars(select(ApiKeyRow.scopes).where(
            or_(ApiKeyRow.provider.in_(providers), ApiKeyRow.id.in_(slots)), ApiKeyRow.tier == "free",
            ApiKeyRow.is_active.is_(True), ApiKeyRow.is_alive.is_(True)))
        return any(scope in (scopes or []) for scopes in rows)


def _hydrate_key_row(row) -> ApiKeyRow:  # pragma: no cover — Postgres row → ORM-like
    return ApiKeyRow(
        id=row["id"],
        provider=row["provider"],
        label=row["label"],
        tier=row["tier"],
        scopes=row["scopes"],
        token_encrypted=row["token_encrypted"],
        account_id=row["account_id"],
        is_active=row["is_active"],
        is_alive=row["is_alive"],
        is_reserve=row["is_reserve"],
        daily_limit=row["daily_limit"],
        daily_used=row["daily_used"],
        daily_cost_cap_usd=row["daily_cost_cap_usd"],
        daily_cost_used_usd=row["daily_cost_used_usd"],
        monthly_cost_cap_usd=row["monthly_cost_cap_usd"],
        monthly_cost_used_usd=row["monthly_cost_used_usd"],
        total_cost_usd=row["total_cost_usd"],
        daily_reset_at=row["daily_reset_at"],
        monthly_reset_at=row["monthly_reset_at"],
        cooldown_until=row["cooldown_until"],
        error_count=row["error_count"],
        last_used_at=row["last_used_at"],
        last_alive_check_at=row["last_alive_check_at"],
        notes=row["notes"],
        created_at=row["created_at"],
    )


async def mark_cooldown(
    api_key_id: int,
    until: datetime,
    reason: str | None = None,
    *,
    session: AsyncSession | None = None,
) -> None:
    # cooldown_until is a naive UTC TIMESTAMP; asyncpg rejects tz-aware values
    # ("can't subtract offset-naive and offset-aware"). Callers pass UTC-aware
    # datetimes — normalise to naive UTC here so prod (asyncpg) doesn't blow up.
    if until.tzinfo is not None:
        until = until.astimezone(UTC).replace(tzinfo=None)
    stmt = text("UPDATE api_keys SET cooldown_until = :u, error_count = error_count + 1, "
                "last_error = :reason WHERE id = :id")
    params = {"u": until, "id": api_key_id, "reason": (reason or "")[:200] or None}
    # `session` lets _penalize land the whole penalty (adaptive COUNT + this
    # UPDATE) in one session/transaction instead of one session per statement.
    if session is not None:
        await session.execute(stmt, params)
        return
    async with get_session() as s:
        await s.execute(stmt, params)


async def mark_dead(api_key_id: int, reason: str | None = None) -> None:
    async with get_session() as s:
        await s.execute(
            text("UPDATE api_keys SET is_alive = FALSE, error_count = error_count + 1, "
                 "last_error = :reason WHERE id = :id"),
            {"id": api_key_id, "reason": (reason or "")[:200] or None},
        )


def _recover_set_sql(status: str, error_kind: str | None) -> str:
    """SQL SET-fragment that wipes stale failure state after a genuinely
    successful call, else empty. A success proves the key healthy RIGHT NOW, so
    clear last_error/error_count/cooldown_until inline rather than waiting up to
    MONITOR_INTERVAL_S for the monitor probe (2026-07-11) — a rate-limited key
    that recovered otherwise kept showing "жив" + a phantom last_error. Only a
    real success (status ok, no error_kind) resets; error rows keep their state.
    Pure + module-level so the SQLite quality gate covers the branch — the
    record_usage UPDATE it feeds is Postgres-only (integration job)."""
    if status == "ok" and error_kind is None:
        return ", last_error = NULL, error_count = 0, cooldown_until = NULL"
    return ""


# usage_log columns added by later migrations. Each is (column, bind param); a
# column the live schema does not have yet is dropped from the INSERT (the row
# still HAS to be written — it feeds the daily cost caps) and warned about once.
_OPTIONAL_USAGE_COLS: tuple[tuple[str, str], ...] = (
    ("model_served", "ms"),     # migration 011
    ("request_id", "rq"),       # migration 015
    ("key_tier", "kt"),         # migration 032 (copied from api_keys.tier, no param)
)
# Optional columns whose value is an expression rather than a bound parameter.
_USAGE_COL_EXPR = {"key_tier": "(SELECT tier FROM api_keys WHERE id = :k)"}


def _insert_sql(*, missing: frozenset[str] = frozenset()) -> str:
    """The usage_log INSERT, minus any optional column the schema lacks."""
    cols = ["api_key_id", "project_id", "lease_id", "provider", "model"]
    vals = [":k", ":p", ":l", ":pr", ":m"]
    for col, param in _OPTIONAL_USAGE_COLS:
        if col not in missing:
            cols.append(col)
            vals.append(_USAGE_COL_EXPR.get(col, f":{param}"))
    cols += ["capability", "workflow", "tokens_in", "tokens_out", "cache_read_tokens",
             "cache_write_tokens", "cost_usd", "latency_ms", "status", "error_kind",
             "http_status", "created_at"]
    vals += [":c", ":w", ":ti", ":to", ":cr", ":cw", ":co", ":lm", ":s", ":e", ":h", ":booked_at"]
    return (f"INSERT INTO usage_log ({', '.join(cols)}) "
            f"VALUES ({', '.join(vals)}) RETURNING id")


# Optional columns found missing at runtime (code deployed before the migration).
_missing_usage_cols: set[str] = set()


_UNDEFINED_COLUMN_SQLSTATE = "42703"


def _missing_optional_columns(exc: BaseException) -> set[str]:
    """Which OPTIONAL usage_log columns an INSERT error says are missing; empty
    for anything else. Postgres reports SQLSTATE 42703 (undefined_column) on
    `orig.sqlstate`/`pgcode` (or the asyncpg error in `__cause__`); SQLite has no
    SQLSTATE, so there the "no such column" text is the only signal. Connection
    loss, lock timeouts, a different missing column are transient / other bugs and
    must not flip the process-lifetime flag."""
    orig = getattr(exc, "orig", None) or exc
    msg = str(orig).lower()
    cols = {col for col, _ in _OPTIONAL_USAGE_COLS}
    for src in (orig, getattr(orig, "__cause__", None)):
        code = getattr(src, "sqlstate", None) or getattr(src, "pgcode", None)
        if code:
            if code != _UNDEFINED_COLUMN_SQLSTATE:
                return set()
            return {c for c in cols if c in msg} or cols
    if any(s in msg for s in ("no such column", "undefined column", "has no column named")):
        return {c for c in cols if c in msg}
    return set()


def _is_missing_model_served(exc: BaseException) -> bool:
    return "model_served" in _missing_optional_columns(exc)


@retry_terminal_write
async def record_usage(
    *,
    api_key_id: int,
    project_id: int | None,
    lease_id: str | None,
    provider: str,
    model: str | None,
    model_served: str | None = None,
    request_id: str | None = None,
    capability: str | None,
    workflow: str | None,
    tokens_in: int,
    tokens_out: int,
    cost_usd: float,
    latency_ms: int | None,
    status: str,
    error_kind: str | None,
    http_status: int | None,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    reservation_id: str | None = None,
    media_dispatch=None,
) -> int:
    """Insert usage_log row + update counters on the api_key.

    cache_read_tokens/cache_write_tokens default to 0 — only anthropic chat
    calls populate them today (see providers/prompt_cache.py
    apply_prompt_cache); every other call site (embed, transcribe)
    /v1/usage self-report) has no cache concept and leaves them at 0.

    Returns the new row's id — the broker-side request ID. Threaded back
    through the outcome dataclasses and returned to the caller in the API
    response (`request_id`) so both sides can find the same call in their own
    logs / this dashboard's project detail table."""
    params = {
        "k": api_key_id, "p": project_id, "l": lease_id, "pr": provider,
        "m": model, "ms": model_served, "rq": request_id, "c": capability, "w": workflow,
        "ti": tokens_in, "to": tokens_out,
        "cr": cache_read_tokens, "cw": cache_write_tokens,
        "co": cost_usd, "lm": latency_ms,
        "s": status, "e": error_kind, "h": http_status,
    }
    recover_sql = _recover_set_sql(status, error_kind)
    update_sql = (
        "UPDATE api_keys AS k "
        f"SET daily_used = {FRESH_DAILY_USED_SQL} + 1, "
        f"    daily_cost_used_usd = {FRESH_DAILY_COST_SQL} + :co, "
        "    daily_reset_at = CURRENT_DATE, "
        f"    monthly_cost_used_usd = {FRESH_MONTHLY_COST_SQL} + :co, "
        "    monthly_reset_at = :month_start, "
        f"    total_cost_usd = total_cost_usd + :co{recover_sql} "
        "WHERE k.id = :k"
    ).replace("CURRENT_DATE", ":booking_day")
    async def _write(missing: frozenset[str]) -> int:
        insert_sql = _insert_sql(missing=missing)
        dropped = {param for col, param in _OPTIONAL_USAGE_COLS if col in missing}
        p = {k: v for k, v in params.items() if k not in dropped}
        async with get_session() as s:
            from aibroker.routing.budget_ledger import booking_reservation, budget_now, lock_budget
            await lock_budget(s)
            # PostgreSQL CURRENT_DATE/now() are fixed at transaction start, before
            # a possible midnight lock wait. Bind one fresh UTC booking timestamp.
            booked_at = budget_now()
            p["booked_at"] = booked_at
            upd_p = {**p, "booking_day": booked_at.date(),
                     "month_start": booked_at.date().replace(day=1)}
            reservation = None
            if reservation_id is not None:
                reservation = await booking_reservation(s, reservation_id, params)
                if reservation.state == "settled":
                    if media_dispatch is not None:
                        await media_dispatch.finalize(s, int(reservation.usage_id))
                    return int(reservation.usage_id)
            if s.bind.dialect.name == "postgresql":  # pragma: no cover — Postgres-only, exercised by tests/test_selector.py
                # One round-trip: data-modifying CTE folds the INSERT and the
                # counter UPDATE into a single statement (2026-07-16).
                # record_usage runs once per attempt at 60-100k picks/day — the
                # second statement was half this hot path's DB chatter.
                usage_id = (await s.execute(
                    text(f"WITH ins AS ({insert_sql}), "
                         f"upd AS ({update_sql} RETURNING 1) "
                         "SELECT id FROM ins"),
                    upd_p,
                )).scalar_one()
            else:
                # SQLite (test gate) allows only SELECT in a WITH clause — a
                # data-modifying CTE is a syntax error there. Same statements,
                # same session/transaction, just two round-trips.
                usage_id = (await s.execute(text(insert_sql), p)).scalar_one()
                await s.execute(text(update_sql), upd_p)
            if reservation is not None:
                reservation.state = "settled"
                reservation.usage_id = int(usage_id)
            if media_dispatch is not None:
                await media_dispatch.finalize(s, int(usage_id))
        return int(usage_id)

    missing = frozenset(_missing_usage_cols)
    try:
        return await _write(missing)
    except (ProgrammingError, OperationalError) as e:
        named = _missing_optional_columns(e)
        if not named:
            # A transient blip (dropped connection, deadlock, statement timeout)
            # must NOT permanently disable a column for the process lifetime —
            # let it reach retry_terminal_write's backoff instead.
            raise
        # A later migration (011 model_served / 015 request_id) is not applied.
        # This row funds the daily cost caps, so it must still be written: drop
        # the missing optional columns and warn once.
        _missing_usage_cols.update(named)
        log.warning(
            "usage_log optional column(s) %s missing (%s) — recording without them; "
            "apply infra/sql/migrations/011, 015 and 032 (stays off until process restart)",
            sorted(_missing_usage_cols), e,
        )
        return await _write(frozenset(_missing_usage_cols))
