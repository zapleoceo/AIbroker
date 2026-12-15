"""Read-only hold overview and reconciliation guidance on an isolated database."""
from __future__ import annotations

import hashlib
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
    DeepJobRow,
    ProjectRow,
    UsageLogRow,
)
from aibroker.db.vivix_models import VivixJobRow
from aibroker.main import app
from aibroker.routing.budget_admission import admit_ordinary
from aibroker.routing.cost_guard import CostGuardError
from aibroker.services.media_dispatch import (
    RECONCILIATION_REQUIRED,
    media_fingerprint,
)
from aibroker.services.unknown_holds import list_holds
from tests import dash_seed as ds

MODELS = {"image": "gemini/gemini-3.1-flash-image", "speech": "gemini/gemini-3.8-flash-tts",
          "video": "gemini/gemini-omni-flash"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
async def base(writable_audit_log):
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


async def test_holds_of_running_jobs_and_deleted_keys():
    await seed_hold(1, "video", status="running")
    ref = await seed_hold(2, "image")
    async with get_session() as s:
        await s.delete(await s.get(ApiKeyRow, 1))

    [hold] = await list_holds()

    assert hold.ref == ref and "deleted" in hold.guidance[0]


async def test_an_old_hold_is_only_labelled_and_still_limited():
    fresh = await seed_hold(1, "image", amount="1")
    old = await seed_hold(2, "image", amount="8", age_h=24 * 40)   # an earlier day and month
    holds = {h.ref: h for h in await list_holds()}
    assert {r: h.aged for r, h in holds.items()} == {fresh: False, old: True}
    assert holds[fresh].guidance == holds[old].guidance       # age decides nothing
    async with get_session() as s:
        key, project = await s.get(ApiKeyRow, 1), await s.get(ProjectRow, 1)

    hold, _receipt, _job, usage = await _rows(old, 2)
    assert (hold.state, usage) == ("held", [])       # nothing refunded, nothing booked
    with pytest.raises(CostGuardError):              # 1 + 8 held + 2 > 10 today
        await admit_ordinary(key, project, 2)


async def _seed_vivix(job_id: str = "7", **body) -> None:
    async with get_session() as s:
        if await s.get(ApiKeyRow, 3) is None:
            s.add(ApiKeyRow(id=3, provider="vivix", label="v", tier="paid", token_encrypted="x",
                            account_id="acc", scopes=["llm:video"], is_active=True,
                            is_alive=True))
        s.add(VivixJobRow(id=job_id, project_id="1", account_id="acc", api_key_id=3, version=0,
                          reserved_usd=Decimal("2"), settled_usd=Decimal(0),
                          body={"model": "v1", "broker_key_id": 3, "ceiling_usd": "2", **body}))


_REQUEST = {"video": {"provider": "gemini", "prompt": "p"}}


async def _seed_reconcilable() -> str:
    ref = await seed_hold(1, "video", phase="submitted", provider_id="vid-1",
                          error=RECONCILIATION_REQUIRED)
    async with get_session() as s:
        key, project = await s.get(ApiKeyRow, 1), await s.get(ProjectRow, 1)
        key.account_id, key.scopes = "acc", ["llm:video"]
        project.allowed_scopes = ["llm:video"]
        (await s.get(DeepJobRow, 1)).request = _REQUEST
        receipt = await s.get(MediaDispatchRow, 1)
        receipt.fingerprint = media_fingerprint(1, _REQUEST)
        receipt.account_id = "acc"
        receipt.key_fingerprint = hashlib.sha256(b"x").hexdigest()
    return ref


async def test_reconciliation_guidance_does_not_claim_the_job():
    await _seed_reconcilable()

    [hold] = await list_holds()

    assert not hold.undetermined
    assert "POST /admin/media/jobs/1/reconcile" in hold.guidance[0]
    async with get_session() as s:
        assert (await s.get(DeepJobRow, 1)).status == "error"


@pytest.mark.parametrize(("broken", "why", "step"), [
    ("job_gone", "job row is gone", "ask the provider"),
    ("not_waiting", "not waiting for reconciliation", "ask the provider"),
    ("fingerprint", "does not match", "ask the provider"),
    ("project", "project is disabled", "re-enable it"),
    ("key_off", "original provider key", "restore that key"),
    ("key_gone", "original provider key", "restore that key"),
])
async def test_a_referenced_hold_without_a_working_path_stays_held_and_says_why(
        broken, why, step):
    ref = await _seed_reconcilable()
    async with get_session() as s:
        job, key = await s.get(DeepJobRow, 1), await s.get(ApiKeyRow, 1)
        if broken == "job_gone":
            await s.delete(job)
        elif broken == "not_waiting":
            job.error_message = "gave up"
        elif broken == "fingerprint":
            (await s.get(MediaDispatchRow, 1)).fingerprint = "other"
        elif broken == "project":
            (await s.get(ProjectRow, 1)).is_active = False
        elif broken == "key_off":
            key.is_active = False
        else:
            await s.delete(key)

    [hold] = await list_holds()

    assert hold.undetermined
    message = hold.guidance[0]
    assert "Undetermined: " in message and why in message and "Next step: " in message
    assert step in message
    async with get_session() as s:
        assert (await s.get(BudgetReservationRow, ref)).state == "held"


async def test_an_accepted_call_without_an_id_and_a_vivix_task_are_undetermined():
    await seed_hold(1, "video", meta={"provider_responses": [{"method": "POST", "status": 200}]})
    await _seed_vivix("9", state="unknown", task_id="task-9")

    holds = {h.kind: h for h in await list_holds()}

    assert all(h.undetermined for h in holds.values())
    assert "no id was stored" in holds["video"].guidance[0]
    assert "no operator reconciliation for Vivix" in holds["vivix"].guidance[0]
    assert all("Next step: " in h.guidance[0] for h in holds.values())


def _client(**kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test", **kw)


async def test_dashboard_is_read_only_and_requires_authentication():
    await seed_hold(1, "video", phase="submitted", provider_id="vid-9", age_h=100,
                    status="done")
    ref = await seed_hold(2, "image")
    async with _client(cookies=ds.cookies()) as client:
        page = await client.get("/dashboard/holds")
        overview = await client.get("/dashboard")
        for action in ("charge", "refund"):
            response = await client.post(f"/dashboard/holds/{ref}/{action}",
                                         headers={"Origin": f"https://{get_settings().PUBLIC_HOST}"})
            assert response.status_code in (404, 405)
    async with _client() as anonymous:
        login = await anonymous.get("/dashboard/holds")
    assert login.status_code == 303 and login.headers["location"] == "/login"
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    for text in ("holds-project", "vid-9", MODELS["image"], "estimate / not reconciled",
                 "read-only", "undetermined", "Next step:"):
        assert text in page.text
    assert "/dashboard/holds/" not in page.text
    assert "money holds with unknown outcome" in overview.text
    hold, receipt, _, usage = await _rows(ref, 2)
    assert (hold.state, receipt.phase, usage) == ("held", "unknown", [])


async def test_empty_list():
    async with _client(cookies=ds.cookies()) as client:
        assert "No unknown holds" in (await client.get("/dashboard/holds")).text
