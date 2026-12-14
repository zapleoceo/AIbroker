"""Unknown-outcome holds: the list, the two operator actions, ageing and the dashboard.
Real SQLite accounting; no provider is ever called."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.engine import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import (
    ApiKeyRow,
    AuditLogRow,
    DeepJobRow,
    ProjectRow,
    UsageLogRow,
)
from aibroker.db.vivix_models import VivixJobRow
from aibroker.main import app
from aibroker.routing.budget_admission import admit_ordinary
from aibroker.routing.cost_guard import CostGuardError
from aibroker.services.media_dispatch import RECONCILIATION_REQUIRED
from aibroker.services.unknown_hold_actions import HoldRefused, close_hold
from aibroker.services.unknown_holds import AGED_ACTION, list_holds, mark_aged
from tests import dash_seed as ds

MODELS = {"image": "gemini/gemini-3.1-flash-image", "speech": "gemini/gemini-3.8-flash-tts",
          "video": "gemini/gemini-omni-flash"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
async def base(db):
    async with get_session() as s:
        s.add(ProjectRow(id=1, name="holds-project", project_key_hash="h", project_key_prefix="p",
                         allowed_scopes=["llm:chat"], daily_cost_cap_usd=10,
                         monthly_cost_cap_usd=20))
        s.add(ApiKeyRow(id=1, provider="gemini", label="k", tier="paid", token_encrypted="x",
                        scopes=["llm:image"], daily_cost_cap_usd=10, monthly_cost_cap_usd=20,
                        is_active=True, is_alive=True))


async def seed_hold(job_id: int, kind: str, *, amount: str = "4", age_h: float = 1,
                    status: str = "error", error: str = "outcome unknown", phase: str = "unknown",
                    provider_id: str | None = None, meta: dict | None = None) -> str:
    called = _now() - timedelta(hours=age_h)
    ref = f"00000000-0000-0000-0000-{job_id:012d}"
    today = _now().date()
    async with get_session() as s:
        s.add(DeepJobRow(id=job_id, project_id=1, capability=kind, status=status,
                         error_message=error, started_at=called, request={}, retry_count=0,
                         result_meta=meta))
        s.add(BudgetReservationRow(
            id=ref, api_key_id=1, project_id=1, amount=Decimal(amount), day=called.date(),
            month=called.date().replace(day=1), debit_daily=True, debit_monthly=True,
            state="held"))
        s.add(MediaDispatchRow(job_id=job_id, project_id=1, fingerprint="f", phase=phase,
                               claim=called, key_id=1, reservation_id=ref, model=MODELS[kind],
                               provider_id=provider_id))
        key = await s.get(ApiKeyRow, 1)
        if called.date() == today:
            key.daily_cost_used_usd += float(amount)
            key.daily_reset_at = today
    return ref


async def _rows(ref: str, job_id: int):
    async with get_session() as s:
        return (await s.get(BudgetReservationRow, ref), await s.get(MediaDispatchRow, job_id),
                await s.get(DeepJobRow, job_id), (await s.scalars(select(UsageLogRow))).all())


@pytest.mark.parametrize("kind", ["image", "speech", "video"])
async def test_charge_books_the_held_amount_as_spend_once(kind):
    ref = await seed_hold(1, kind, error="speech_outcome_unknown" if kind == "speech" else "x")

    await close_hold(ref, "charge")

    hold, receipt, job, usage = await _rows(ref, 1)
    assert (hold.state, receipt.phase, receipt.usage_id) == ("settled", "settled", usage[0].id)
    assert [(u.cost_usd, u.capability, u.project_id) for u in usage] == [(4.0, kind, 1)]
    if kind == "speech":    # the client's `unknown` state is read from this message
        assert job.error_message == "speech_outcome_unknown"
    else:
        assert job.error_message.startswith(f"{kind} outcome resolved: billed")
    assert await list_holds() == []
    with pytest.raises(HoldRefused):
        await close_hold(ref, "charge")
    with pytest.raises(HoldRefused):
        await close_hold(ref, "refund")


@pytest.mark.parametrize("kind", ["image", "speech", "video"])
async def test_refund_releases_the_hold_and_books_nothing(kind):
    ref = await seed_hold(1, kind, error="speech_outcome_unknown" if kind == "speech" else "x")

    await close_hold(ref, "refund")

    hold, _receipt, job, usage = await _rows(ref, 1)
    async with get_session() as s:
        key = await s.get(ApiKeyRow, 1)
    assert (hold.state, usage, key.daily_cost_used_usd) == ("released", [], 0)
    if kind == "speech":
        assert job.error_message == "speech_outcome_unknown"
    assert await list_holds() == []
    with pytest.raises(HoldRefused):
        await close_hold(ref, "charge")


async def test_a_video_with_a_provider_receipt_is_reconciled_not_released():
    ref = await seed_hold(1, "video", phase="submitted", provider_id="vid-1",
                          error=RECONCILIATION_REQUIRED)

    [hold] = await list_holds()
    assert hold.provider_ref == "vid-1" and not hold.aged
    for action, words in (("refund", "must be reconciled"), ("charge", "Reconcile it instead")):
        with pytest.raises(HoldRefused, match=words):
            await close_hold(ref, action)
    assert (await _rows(ref, 1))[0].state == "held"


async def test_an_aged_video_receipt_can_be_charged_but_never_released():
    ref = await seed_hold(1, "video", phase="submitted", provider_id="vid-1", age_h=100,
                          error=RECONCILIATION_REQUIRED)
    with pytest.raises(HoldRefused):
        await close_hold(ref, "refund")

    await close_hold(ref, "charge")

    hold, receipt, job, _usage = await _rows(ref, 1)
    assert (hold.state, receipt.phase) == ("settled", "settled")
    assert job.error_message != RECONCILIATION_REQUIRED      # no later reconciliation pass


async def test_a_kept_accepted_response_blocks_the_refund():
    await seed_hold(1, "video", meta={"provider_responses": [{"method": "POST", "status": 200}]})
    [hold] = await list_holds()
    assert hold.charge_blocked is None and "accepted" in hold.refund_blocked[0]


async def test_holds_of_running_jobs_and_deleted_keys():
    await seed_hold(1, "video", status="running")
    ref = await seed_hold(2, "image")
    async with get_session() as s:
        await s.delete(await s.get(ApiKeyRow, 1))

    [hold] = await list_holds()

    assert hold.ref == ref and hold.charge_blocked and hold.refund_blocked


async def test_an_old_hold_is_aged_still_limited_and_logged_once(writable_audit_log):
    fresh = await seed_hold(1, "image", amount="1")
    old = await seed_hold(2, "image", amount="8", age_h=24 * 40)   # an earlier day and month
    assert {h.ref: h.aged for h in await list_holds()} == {fresh: False, old: True}
    async with get_session() as s:
        key, project = await s.get(ApiKeyRow, 1), await s.get(ProjectRow, 1)

    assert await mark_aged() == 1
    assert await mark_aged() == 0

    async with get_session() as s:
        logged = (await s.scalars(select(AuditLogRow.target).where(
            AuditLogRow.action == AGED_ACTION))).all()
    assert logged == [old]
    hold, _receipt, _job, usage = await _rows(old, 2)
    assert (hold.state, usage) == ("held", [])       # nothing refunded, nothing booked
    with pytest.raises(CostGuardError):              # 1 + 8 held + 2 > 10 today
        await admit_ordinary(key, project, 2)


@pytest.mark.parametrize("state", ["unknown", "submitting"])
@pytest.mark.parametrize("action", ["charge", "refund"])
async def test_a_vivix_hold_closes_through_its_own_ledger(action, state):
    async with get_session() as s:
        s.add(ApiKeyRow(id=3, provider="vivix", label="v", tier="paid", token_encrypted="x",
                        account_id="acc", scopes=["llm:video"], is_active=True, is_alive=True))
        s.add(VivixJobRow(id="7", project_id="1", account_id="acc", api_key_id=3, version=0,
                          reserved_usd=Decimal("2"), settled_usd=Decimal(0),
                          body={"state": state, "model": "v1", "broker_key_id": 3,
                                "ceiling_usd": "2"}))
    [hold] = await list_holds()
    assert (hold.ref, hold.kind, hold.amount) == ("vivix-7", "vivix", Decimal("2"))

    await close_hold("vivix-7", action)

    async with get_session() as s:
        row = await s.get(VivixJobRow, "7")
        usage = (await s.scalars(select(UsageLogRow))).all()
    expected = 2.0 if action == "charge" else 0.0
    assert (row.body["state"], float(row.reserved_usd), float(row.settled_usd)) == (
        "settled", 0.0, expected)
    assert [u.cost_usd for u in usage] == [expected]
    assert await list_holds() == []


def _client(**kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test", **kw)


async def test_the_dashboard_lists_holds_and_audits_both_outcomes(writable_audit_log):
    blocked = await seed_hold(1, "video", phase="submitted", provider_id="vid-9", age_h=100,
                              status="done")
    open_ = await seed_hold(2, "image")
    own = {"Origin": f"https://{get_settings().PUBLIC_HOST}"}
    async with _client(cookies=ds.cookies()) as c:
        page = await c.get("/dashboard/holds")
        overview = await c.get("/dashboard")
        foreign = await c.post(f"/dashboard/holds/{open_}/charge",
                               headers={"Origin": "https://evil.example"})
        refused = await c.post(f"/dashboard/holds/{blocked}/refund", headers=own)
        charged = await c.post(f"/dashboard/holds/{open_}/charge", headers=own)
    async with _client() as anonymous:
        login = await anonymous.get("/dashboard/holds")

    assert page.status_code == 200
    for text in ("holds-project", "vid-9", MODELS["image"], "estimate / not reconciled",
                 f"/dashboard/holds/{open_}/refund", "must be reconciled"):
        assert text in page.text
    assert "money holds with unknown outcome" in overview.text
    assert (login.status_code, foreign.status_code) == (303, 403)
    assert refused.status_code == 303 and "flash=%21" in refused.headers["location"]
    assert charged.status_code == 303 and "charged" in charged.headers["location"]
    async with get_session() as s:
        rows = (await s.execute(select(AuditLogRow.actor, AuditLogRow.action,
                                       AuditLogRow.target))).all()
    actor = f"tg:{get_settings().OWNER_TELEGRAM_ID}"
    assert (actor, "hold.refund_refused", blocked) in rows
    assert (actor, "hold.charge", open_) in rows
