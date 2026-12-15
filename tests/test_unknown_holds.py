"""Unknown-outcome holds: the list, the operator's confirmed actions, ageing and the dashboard.
Real SQLite accounting; no provider is ever called."""
from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text

from aibroker.auth import generate_project_key, hash_project_key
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
from aibroker.routes import dashboard_holds
from aibroker.routing.budget_admission import admit_ordinary
from aibroker.routing.cost_guard import CostGuardError
from aibroker.services import unknown_hold_actions as actions
from aibroker.services.media_dispatch import (
    RECONCILIATION_REQUIRED,
    RESOLVED_NO_SUBMISSION,
    claim_media_resume,
    media_fingerprint,
)
from aibroker.services.unknown_hold_actions import close_hold
from aibroker.services.unknown_hold_confirmation import HoldRefused
from aibroker.services.unknown_holds import AGED_ACTION, list_holds, mark_aged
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


async def close(ref: str, action: str, *, amount: str | None = None, currency: str = "USD",
                reference: str = "INV-100", operator: int | None = 42):
    default = "1.5" if action == "charge" else "0"
    return await close_hold(ref, action, operator=operator, currency=currency,
                            amount=default if amount is None else amount, reference=reference)


async def _closings() -> list[AuditLogRow]:
    async with get_session() as s:
        return list((await s.scalars(select(AuditLogRow).where(
            AuditLogRow.action.in_(("hold.charge", "hold.refund"))))).all())


async def _untouched(ref: str, job_id: int = 1) -> None:
    hold, receipt, _job, usage = await _rows(ref, job_id)
    assert (hold.state, receipt.usage_id, usage, await _closings()) == ("held", None, [], [])


@pytest.mark.parametrize("kind", ["image", "speech", "video"])
async def test_charge_books_the_confirmed_amount_with_its_evidence(kind):
    ref = await seed_hold(1, kind, error="speech_outcome_unknown" if kind == "speech" else "x")

    await close(ref, "charge", amount="1.25", reference="INV-2026/77")

    hold, receipt, job, usage = await _rows(ref, 1)
    async with get_session() as s:
        key = await s.get(ApiKeyRow, 1)
    assert (hold.state, receipt.phase, receipt.usage_id) == ("settled", "settled", usage[0].id)
    assert [(u.cost_usd, u.capability, u.project_id) for u in usage] == [(1.25, kind, 1)]
    assert key.daily_cost_used_usd == pytest.approx(1.25)        # not the 4 that were held
    if kind == "speech":    # the client's `unknown` state is read from this message
        assert job.error_message == "speech_outcome_unknown"
    else:
        assert job.error_message == f"{kind} outcome resolved: billed"
    [row] = await _closings()
    assert (row.actor, row.action, row.target) == ("tg:42", "hold.charge", "inv-2026/77")
    meta = row.metadata_
    assert meta == {"hold": ref, "job_id": 1, "project_id": 1, "kind": kind,
                    "amount_usd": "1.25", "currency": "USD", "reference": "INV-2026/77",
                    "operator": 42}       # identifiers and figures, nothing else
    assert row.ip is None
    assert await list_holds() == []


@pytest.mark.parametrize("kind", ["image", "speech", "video"])
async def test_refund_releases_the_hold_and_books_nothing(kind):
    ref = await seed_hold(1, kind, error="speech_outcome_unknown" if kind == "speech" else "x")

    await close(ref, "refund", reference="ticket-9")

    hold, _receipt, job, usage = await _rows(ref, 1)
    async with get_session() as s:
        key = await s.get(ApiKeyRow, 1)
    assert (hold.state, usage, key.daily_cost_used_usd) == ("released", [], 0)
    if kind == "speech":
        assert job.error_message == "speech_outcome_unknown"
    else:
        assert job.error_message == RESOLVED_NO_SUBMISSION
    [row] = await _closings()
    assert (row.action, row.target, row.metadata_["amount_usd"]) == ("hold.refund", "ticket-9", "0")
    assert await list_holds() == []


@pytest.mark.parametrize("kind", ["image", "speech", "video"])
@pytest.mark.parametrize(("action", "amount", "outcome"), [
    ("charge", "1.337", "outcome resolved: billed"), ("refund", "0", RESOLVED_NO_SUBMISSION)])
async def test_the_tenant_sees_the_outcome_but_none_of_the_operators_figures(
        kind, action, amount, outcome):
    ref = await seed_hold(1, kind, error="speech_outcome_unknown" if kind == "speech" else "x")
    key = generate_project_key()
    async with get_session() as s:
        project = await s.get(ProjectRow, 1)
        project.project_key_hash = hash_project_key(key)
        project.allowed_scopes = ["llm:chat", "llm:image", "llm:video", "llm:speech"]
        (await s.get(DeepJobRow, 1)).labels = {"run": "r1"}

    await close(ref, action, amount=amount, reference="SECREF-77", operator=987654321)

    auth = {"X-Project-Key": key}
    async with _client() as c:
        views = [await c.post("/v1/jobs/wait", json={"ids": [1], "wait": 0}, headers=auth),
                 await c.get("/v1/jobs?label.run=r1", headers=auth),
                 # speech is typed: the generic poll does not serve it
                 await c.get("/v1/speech/jobs/1" if kind == "speech" else "/v1/jobs/1",
                             headers=auth)]
    assert [v.status_code for v in views] == [200] * len(views)
    seen = " ".join(f"{v.text} {dict(v.headers)}" for v in views)
    assert ("speech_outcome_unknown" if kind == "speech" else outcome) in seen
    for private in ("SECREF", "secref", "1.337", "987654321", "USD"):
        assert private not in seen
    [row] = await _closings()                    # ...all of which the audit row keeps
    meta = row.metadata_
    assert (meta["reference"], meta["amount_usd"], meta["operator"]) == (
        "SECREF-77", amount, 987654321)


@pytest.mark.parametrize(("action", "bad", "words"), [
    ("charge", {"currency": ""}, "currency"), ("charge", {"currency": "EUR"}, "currency"),
    ("charge", {"currency": "usd"}, "currency"), ("charge", {"amount": ""}, "amount"),
    ("charge", {"amount": "-1"}, "amount"), ("charge", {"amount": "1e3"}, "amount"),
    ("charge", {"amount": "1,5"}, "amount"), ("charge", {"amount": "NaN"}, "amount"),
    ("charge", {"amount": "0.00"}, "above 0"), ("refund", {"amount": "0.01"}, "confirmed amount 0"),
    ("refund", {"amount": ""}, "amount"), ("charge", {"reference": ""}, "invoice or ticket"),
    ("refund", {"reference": "  x "}, "invoice or ticket"),
    ("refund", {"reference": "INV-" + "1" * 37}, "invoice or ticket"),
    ("charge", {"reference": "INV 100"}, "invoice or ticket"),
    ("charge", {"reference": "Dear John, your card was charged 5"}, "invoice or ticket"),
    ("charge", {"reference": "your-card-was-charged-5"}, "invoice or ticket"),
    ("charge", {"reference": "yourcardending1234"}, "invoice or ticket"),
    ("refund", {"reference": "no-digits"}, "invoice or ticket"),
    ("refund", {"reference": "\u0441\u0447\u0451\u0442-5"}, "invoice or ticket"),
    ("refund", {"reference": "INV-5\nJohn"}, "invoice or ticket"),
    ("charge", {"operator": 0}, "user id"), ("refund", {"operator": None}, "user id"),
])
async def test_bad_or_missing_operator_input_changes_nothing(action, bad, words):
    ref = await seed_hold(1, "image")

    with pytest.raises(HoldRefused, match=words):
        await close(ref, action, **bad)

    await _untouched(ref)


async def test_a_repeated_submit_and_a_second_operator_book_once():
    ref = await seed_hold(1, "image")

    results = await asyncio.gather(
        close(ref, "charge"), close(ref, "charge"),
        close(ref, "charge", operator=43, reference="INV-200"), return_exceptions=True)

    assert sum(not isinstance(r, Exception) for r in results) == 1
    assert all(isinstance(r, HoldRefused) for r in results if isinstance(r, Exception))
    assert len((await _rows(ref, 1))[3]) == 1 and len(await _closings()) == 1
    with pytest.raises(HoldRefused):
        await close(ref, "refund", reference="INV-300")


@pytest.mark.parametrize("kind", ["image", "speech"])
@pytest.mark.parametrize(("first", "second"), [
    ("charge", "charge"), ("charge", "refund"), ("refund", "charge"), ("refund", "refund")])
async def test_a_stale_page_cannot_close_a_hold_again(monkeypatch, kind, first, second):
    ref = await seed_hold(1, kind)
    stale = await list_holds()
    await close(ref, first, reference="INV-1")

    async def old_list():
        return stale

    monkeypatch.setattr(actions, "list_holds", old_list)
    for reference in ("INV-1", "INV-2"):       # the same input again, and another operator's
        with pytest.raises(HoldRefused):
            await close(ref, second, reference=reference, operator=43)

    assert len((await _rows(ref, 1))[3]) == (first == "charge")
    assert len(await _closings()) == 1


@pytest.mark.parametrize("second", ["charge", "refund"])
@pytest.mark.parametrize("early_check", [True, False])
async def test_one_reference_closes_one_hold(monkeypatch, second, early_check):
    one, two = await seed_hold(1, "image"), await seed_hold(2, "image")
    await close(one, "charge", reference="Inv-55")
    if not early_check:     # two operators at once: only the check in the transaction is left
        async def passes(_confirmed):
            return None

        monkeypatch.setattr(actions, "check_reference_free", passes)

    with pytest.raises(HoldRefused, match="already closed another hold"):
        await close(two, second, reference=" inv-55 ")

    hold, receipt, job, usage = await _rows(two, 2)
    async with get_session() as s:
        key = await s.get(ApiKeyRow, 1)
    assert (hold.state, receipt.phase, job.error_message) == ("held", "unknown", "outcome unknown")
    assert len(usage) == 1 and len(await _closings()) == 1
    assert key.daily_cost_used_usd == pytest.approx(1.5 + 4)


@pytest.mark.parametrize("age_h", [1, 100, 24 * 400])
@pytest.mark.parametrize(("status", "error"), [
    ("error", RECONCILIATION_REQUIRED), ("done", "x"), ("error", "gave up")])
async def test_a_provider_reference_is_never_charged_or_released(age_h, status, error):
    ref = await seed_hold(1, "video", phase="submitted", provider_id="vid-1", age_h=age_h,
                          status=status, error=error)

    [hold] = await list_holds()
    assert hold.provider_ref == "vid-1" and hold.aged == (age_h >= 72)
    for action in ("charge", "refund"):
        with pytest.raises(HoldRefused, match="Cannot be charged or refunded here"):
            await close(ref, action)
    assert (await _rows(ref, 1))[0].state == "held"
    assert await _closings() == []


async def test_a_receipt_stored_after_the_page_loaded_still_blocks(monkeypatch):
    ref = await seed_hold(1, "video")
    stale = await list_holds()
    async with get_session() as s:
        (await s.get(MediaDispatchRow, 1)).provider_id = "vid-late"

    async def old_list():
        return stale

    monkeypatch.setattr(actions, "list_holds", old_list)
    for action in ("charge", "refund"):
        with pytest.raises(HoldRefused, match="Cannot be charged or refunded here"):
            await close(ref, action)
    await _untouched(ref)


@pytest.mark.parametrize("age_h", [1, 100])
async def test_a_kept_accepted_response_blocks_both_actions(age_h):
    ref = await seed_hold(1, "video", age_h=age_h,
                          meta={"provider_responses": [{"method": "POST", "status": 200}]})
    for action in ("charge", "refund"):
        with pytest.raises(HoldRefused, match="accepted"):
            await close(ref, action)
    await _untouched(ref)


async def test_holds_of_running_jobs_and_deleted_keys():
    await seed_hold(1, "video", status="running")
    ref = await seed_hold(2, "image")
    async with get_session() as s:
        await s.delete(await s.get(ApiKeyRow, 1))

    [hold] = await list_holds()

    assert hold.ref == ref and hold.charge_blocked and hold.refund_blocked


async def test_an_old_hold_is_only_labelled_still_limited_and_logged_once():
    fresh = await seed_hold(1, "image", amount="1")
    old = await seed_hold(2, "image", amount="8", age_h=24 * 40)   # an earlier day and month
    holds = {h.ref: h for h in await list_holds()}
    assert {r: h.aged for r, h in holds.items()} == {fresh: False, old: True}
    assert holds[fresh].charge_blocked == holds[old].charge_blocked       # age decides nothing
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


async def _seed_vivix(job_id: str = "7", **body) -> None:
    async with get_session() as s:
        if await s.get(ApiKeyRow, 3) is None:
            s.add(ApiKeyRow(id=3, provider="vivix", label="v", tier="paid", token_encrypted="x",
                            account_id="acc", scopes=["llm:video"], is_active=True,
                            is_alive=True))
        s.add(VivixJobRow(id=job_id, project_id="1", account_id="acc", api_key_id=3, version=0,
                          reserved_usd=Decimal("2"), settled_usd=Decimal(0),
                          body={"model": "v1", "broker_key_id": 3, "ceiling_usd": "2", **body}))


@pytest.mark.parametrize("state", ["unknown", "submitting"])
@pytest.mark.parametrize(("action", "booked"), [("charge", 1.5), ("refund", 0.0)])
async def test_a_vivix_hold_closes_through_its_own_ledger(action, booked, state):
    await _seed_vivix(state=state)
    [hold] = await list_holds()
    assert (hold.ref, hold.kind, hold.amount) == ("vivix-7", "vivix", Decimal("2"))

    await close("vivix-7", action)

    async with get_session() as s:
        row = await s.get(VivixJobRow, "7")
        usage = (await s.scalars(select(UsageLogRow))).all()
    assert (row.body["state"], float(row.reserved_usd), float(row.settled_usd)) == (
        "settled", 0.0, booked)
    assert [u.cost_usd for u in usage] == [booked]
    assert row.body["billing_evidence"].startswith("INV-100: ")
    assert [Decimal(r.metadata_["amount_usd"]) for r in await _closings()] == [Decimal(str(booked))]
    assert await list_holds() == []
    with pytest.raises(HoldRefused):
        await close("vivix-7", action)


async def test_vivix_keeps_the_reference_and_receipt_rules(monkeypatch):
    await _seed_vivix(state="unknown")
    await _seed_vivix("8", state="unknown")
    await _seed_vivix("9", state="unknown", task_id="task-9")
    for action in ("charge", "refund"):
        with pytest.raises(HoldRefused, match="Cannot be charged or refunded here"):
            await close("vivix-9", action)
    await close("vivix-7", "charge")

    async def passes(_confirmed):
        return None

    monkeypatch.setattr(actions, "check_reference_free", passes)
    with pytest.raises(HoldRefused, match="already closed another hold"):
        await close("vivix-8", "charge")

    async with get_session() as s:
        row = await s.get(VivixJobRow, "8")
        usage = (await s.scalars(select(UsageLogRow))).all()
    assert (row.body["state"], float(row.reserved_usd), len(usage)) == ("unknown", 2.0, 1)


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


async def test_a_reconcilable_hold_names_the_step_and_that_step_works():
    await _seed_reconcilable()

    [hold] = await list_holds()

    assert not hold.undetermined and hold.charge_blocked == hold.refund_blocked
    assert "POST /admin/media/jobs/1/reconcile" in hold.refund_blocked[0]
    async with get_session() as s:
        claim = (await s.get(DeepJobRow, 1)).started_at
    assert (await claim_media_resume(1, 1, claim)).status == "running"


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

    assert hold.undetermined and hold.charge_blocked == hold.refund_blocked
    message = hold.refund_blocked[0]
    assert "Undetermined: " in message and why in message and "Next step: " in message
    assert step in message
    for action in ("charge", "refund"):
        with pytest.raises(HoldRefused, match=why):
            await close(ref, action)
    async with get_session() as s:
        assert (await s.get(BudgetReservationRow, ref)).state == "held"


async def test_an_accepted_call_without_an_id_and_a_vivix_task_are_undetermined():
    await seed_hold(1, "video", meta={"provider_responses": [{"method": "POST", "status": 200}]})
    await _seed_vivix("9", state="unknown", task_id="task-9")

    holds = {h.kind: h for h in await list_holds()}

    assert all(h.undetermined for h in holds.values())
    assert "no id was stored" in holds["video"].charge_blocked[0]
    assert "no operator reconciliation for Vivix" in holds["vivix"].charge_blocked[0]
    assert all("Next step: " in h.refund_blocked[0] for h in holds.values())


async def test_a_replay_after_a_lost_acknowledgement_books_once(monkeypatch):
    ref = await seed_hold(1, "image")
    real = actions.record_usage

    async def twice(**kw):
        first = await real(**kw)
        assert await real(**kw) == first
        return first

    monkeypatch.setattr(actions, "record_usage", twice)

    await close(ref, "charge")

    assert len((await _rows(ref, 1))[3]) == 1 and len(await _closings()) == 1


@pytest.mark.parametrize("number", [
    "INV-2026-0042", "INV-2026/77", "5123456789", "TICKET#4821", "in_1NXk2bAb", "INV-55-L2"])
async def test_ordinary_invoice_and_ticket_numbers_are_accepted(number):
    ref = await seed_hold(1, "image")

    await close(ref, "refund", reference=f"  {number} ")

    [row] = await _closings()
    assert (row.target, row.metadata_["reference"]) == (number.lower(), number)


def _client(**kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test", **kw)


async def test_the_dashboard_requires_the_operator_and_their_figures(monkeypatch):
    refusals: list[dict] = []
    real = dashboard_holds.audit

    async def spy(**kw):      # SQLite cannot read back audit()'s JSONB cast
        refusals.append(kw)
        await real(**kw)

    monkeypatch.setattr(dashboard_holds, "audit", spy)
    blocked = await seed_hold(1, "video", phase="submitted", provider_id="vid-9", age_h=100,
                              status="done")
    open_ = await seed_hold(2, "image")
    own = {"Origin": f"https://{get_settings().PUBLIC_HOST}"}
    admin_key = {"X-Admin-Key": get_settings().ADMIN_KEY}
    form = {"amount": "2.5", "currency": "USD", "reference": "INV-7"}
    url = f"/dashboard/holds/{open_}/charge"
    async with _client(cookies=ds.cookies()) as c:
        page = await c.get("/dashboard/holds")
        overview = await c.get("/dashboard")
        foreign = await c.post(url, data=form, headers={"Origin": "https://evil.example"})
        bare = await c.post(url, headers=own)
        refused = await c.post(f"/dashboard/holds/{blocked}/refund",
                               data={**form, "amount": "0"}, headers=own)
        typed = await c.post(url, data={**form, "reference": "Dear John, card 4242"}, headers=own)
        charged = await c.post(url, data=form, headers=own)
    async with _client() as anonymous:
        login = await anonymous.get("/dashboard/holds")
        keyed = await anonymous.post(url, data=form, headers=admin_key)

    assert page.status_code == 200
    for fragment in ("holds-project", "vid-9", MODELS["image"], "estimate / not reconciled",
                 url, 'name="reference"', 'name="currency"', "Cannot be charged or refunded here",
                 "undetermined", "Next step:"):
        assert fragment in page.text
    assert f"/dashboard/holds/{blocked}/" not in page.text      # no form for a referenced hold
    assert "money holds with unknown outcome" in overview.text
    assert (login.status_code, foreign.status_code) == (303, 403)
    for response in (bare, refused, keyed, typed):
        assert response.status_code == 303 and "flash=%21" in response.headers["location"]
    assert "user+id" in keyed.headers["location"]
    assert charged.status_code == 303 and "2.5+USD" in charged.headers["location"]
    assert [u.cost_usd for u in (await _rows(open_, 2))[3]] == [2.5]
    async with get_session() as s:
        rows = (await s.execute(select(AuditLogRow.actor, AuditLogRow.action,
                                       AuditLogRow.target))).all()
    assert len(refusals) == 4 and all(set(r["metadata"]) == {"reason"} for r in refusals)
    assert "John" not in str(refusals) and "4242" not in str(refusals)
    actor = f"tg:{get_settings().OWNER_TELEGRAM_ID}"
    assert (actor, "hold.charge_refused", open_) in rows
    assert (actor, "hold.refund_refused", blocked) in rows
    assert ("admin", "hold.charge_refused", open_) in rows
    assert (actor, "hold.charge", "inv-7") in rows


@pytest.mark.parametrize("first", ["charge", "refund"])
@pytest.mark.parametrize("second", ["charge", "refund"])
async def test_reference_survives_audit_expiry(first, second):
    one = await seed_hold(1, "image")
    two = await seed_hold(2, "image")
    await close(one, first, reference="Inv-55")
    async with get_session() as s:
        row = (await s.scalars(select(AuditLogRow).where(
            AuditLogRow.target == "inv-55"))).one()
        await s.delete(row)
    assert not await _closings()

    with pytest.raises(HoldRefused, match="already closed another hold"):
        await close(two, second, reference=" inv-55 ")
    hold, receipt, _, usage = await _rows(two, 2)
    assert (hold.state, receipt.phase, len(usage)) == ("held", "unknown", int(first == "charge"))
    await close(two, second, reference="Inv-56")


@pytest.mark.parametrize(("endpoint", "amount", "state"), [
    ("resolve-billed", "0.75", "settled"), ("resolve-no-submission", "0", "released")])
async def test_admin_resolution_requires_named_confirmation_and_shared_reference(endpoint, amount, state):
    ref = await seed_hold(1, "image")
    other = await seed_hold(2, "image")
    url = f"/admin/media/jobs/1/{endpoint}"
    admin = {"X-Admin-Key": get_settings().ADMIN_KEY}
    own = {**admin, "Origin": f"https://{get_settings().PUBLIC_HOST}"}
    data = {"project_id": 1, "amount": amount, "currency": "USD", "reference": "INV-740"}
    async with _client() as client:
        assert (await client.post(url, headers=own, json=data)).status_code == 401
        client.cookies.update(ds.cookies())
        assert (await client.post(url, json=data)).status_code == 401
        assert (await client.post(url, headers=admin, json=data)).status_code == 403
        old = await client.post(url, headers=own, json={"project_id": 1, "evidence": "private text"})
        assert old.status_code == 422 and "private text" not in old.text
        for invalid in ({"currency": "EUR"}, {"amount": "0" if amount != "0" else "1"},
                        {"reference": "private text"}, {"project_id": 2}):
            assert (await client.post(url, headers=own, json={**data, **invalid})).status_code == 409
        await _untouched(ref)
        ok = await client.post(url, headers=own, json=data)
        assert ok.status_code == 200 and ok.json()["reservation_state"] == state
        assert (await client.post(url, headers=own, json=data)).status_code == 409
    hold, _, job, usage = await _rows(ref, 1)
    assert hold.state == state and "INV-740" not in job.error_message
    assert [u.cost_usd for u in usage] == ([0.75] if state == "settled" else [])
    [audit] = await _closings()
    assert audit.actor == f"tg:{get_settings().OWNER_TELEGRAM_ID}"
    with pytest.raises(HoldRefused, match="already closed another hold"):
        await close(other, "charge", reference=" inv-740 ")


async def test_admin_keeps_video_and_receipt_restrictions():
    ref = await seed_hold(1, "video")
    blocked = await seed_hold(2, "video", provider_id="accepted")
    headers = {"X-Admin-Key": get_settings().ADMIN_KEY,
               "Origin": f"https://{get_settings().PUBLIC_HOST}"}
    data = {"project_id": 1, "amount": "1", "currency": "USD", "reference": "INV-741"}
    async with _client(cookies=ds.cookies(), headers=headers) as client:
        assert (await client.post("/admin/media/jobs/1/resolve-billed", json=data)).status_code == 409
        data["amount"] = "0"
        assert (await client.post("/admin/media/jobs/2/resolve-no-submission", json=data)).status_code == 409
        await _untouched(blocked, 2)
        assert (await client.post("/admin/media/jobs/1/resolve-no-submission", json=data)).status_code == 200
    assert (await _rows(ref, 1))[0].state == "released"


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL", "").startswith("postgres"),
                    reason="PostgreSQL migration")
async def test_reference_migration_is_repeatable_and_preserves_normalized_audit_targets():
    path = Path(__file__).resolve().parents[1] / "infra/sql/migrations/036_hold_reference_keys.sql"
    sql = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                    if not line.startswith("--"))
    schema = "hold_upgrade_" + uuid4().hex
    async with get_session() as s:
        assert (await s.scalar(text("SELECT current_database()"))).endswith("_test")
        try:
            await s.execute(text(f'CREATE SCHEMA "{schema}"'))
            await s.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            await s.execute(text("CREATE TABLE audit_log (action text, target text)"))
            await s.execute(text("INSERT INTO audit_log VALUES ('hold.charge',' Inv-55 '),"
                                 "('hold.refund','inv-55'), ('hold.charge_refused','inv-66')"))
            for _ in range(2):
                for statement in sql.split(";"):
                    if statement.strip():
                        await s.execute(text(statement))
            assert (await s.scalars(text("SELECT digest FROM hold_reference_keys"))).all() == [
                hashlib.sha256(b"inv-55").hexdigest()]
        finally:
            await s.rollback()


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL", "").startswith("postgres"),
                    reason="Concurrent PostgreSQL transactions")
async def test_racing_confirmations_share_one_key(monkeypatch):
    first = await seed_hold(1, "image")
    second = await seed_hold(2, "image")
    barrier = asyncio.Barrier(2)

    async def both_prechecked(_confirmed):
        await asyncio.wait_for(barrier.wait(), timeout=10)

    monkeypatch.setattr(actions, "check_reference_free", both_prechecked)
    outcomes = await asyncio.gather(
        close(first, "charge", reference="INV-81"),
        close(second, "refund", reference=" inv-81 "), return_exceptions=True)
    assert sum(isinstance(outcome, HoldRefused) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, tuple) for outcome in outcomes) == 1
    assert len(await _closings()) == len(await list_holds()) == 1
    _, _, _, usage = await _rows(first, 1)
    assert len(usage) == int(isinstance(outcomes[0], tuple))
