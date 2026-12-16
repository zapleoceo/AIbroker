"""The owner can use the original dashboard inside the console without write CORS."""
from __future__ import annotations

import os

from fastapi.testclient import TestClient
from sqlalchemy import select

from aibroker.agent.account_choices import ACCOUNT_CHOICES
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginSessionRow, ApiKeyRow, AuditLogRow, ProjectRow
from aibroker.main import app
from tests import dash_seed as ds

client = TestClient(app)
FRAME = {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-site"}
HOST = "https://my.zapleo.com"


def test_projects_link_to_console_has_no_project_or_session_data():
    link = f'href="{HOST}/#broker-admin" rel="noreferrer"'
    path = "/dashboard/projects"
    assert link in ds.get(client, path + "?range=all").text
    assert link not in ds.get(client, path, headers=FRAME).text
    assert link not in client.get(path, follow_redirects=False).text
    assert link not in client.get("/").text


def test_frame_is_owner_only_and_limited_to_full_pages():
    ds.seed(ds.project(name="Demo"))
    path = "/dashboard/projects"
    default = "frame-ancestors 'none'"
    for response in (
        client.get(path, headers=FRAME, follow_redirects=False),
        client.get("/login", headers=FRAME),
        client.get(path, headers={**FRAME, "X-Admin-Key": get_settings().ADMIN_KEY}),
        ds.get(client, path),
        ds.get(client, path, headers={**FRAME, "Sec-Fetch-Site": "cross-site"}),
        ds.get(client, "/dashboard/usage", headers=FRAME),
        ds.get(client, "/dashboard/projects/new", headers=FRAME),
    ):
        assert response.headers["content-security-policy"] == default
        assert "data-console=" not in response.text
    settings = ds.get(client, "/dashboard/settings", headers=FRAME)
    for link in ("/docs", "/"):
        assert f'href="{link}" target="_blank" rel="noopener noreferrer"' in settings.text
    for url, site in ((path, "same-site"), (path + "/1?tab=settings", "same-origin")):
        page = ds.get(client, url, headers={**FRAME, "Sec-Fetch-Site": site})
        assert page.status_code == 200
        assert page.headers["content-security-policy"] == f"frame-ancestors {HOST}"
        assert page.headers["x-frame-options"] == "DENY"
        assert "access-control-allow-origin" not in page.headers
        assert f'data-console="{HOST}" data-section="projects"' in page.text
        assert "no-store" in page.headers["cache-control"]


def test_form_requires_owner_and_broker_origin_and_audits_budget_edit():
    ds.seed(ds.project(name="Demo", daily_cost_cap_usd=1))
    edit = "/dashboard/projects/1/edit"
    data = {"name": "Demo", "allowed_scopes": ["llm:chat"], "daily_cost_cap_usd": "3"}
    headers = {**FRAME, **ds.same_origin(), "Sec-Fetch-Site": "same-origin"}
    assert client.post(edit, data=data, headers=headers).status_code == 401
    assert client.post(edit, data=data, cookies=ds.cookies(),
                       headers={**headers, "Origin": HOST}).status_code == 403

    async def check(cap: int, edits: int) -> None:
        async with get_session() as session:
            project = await session.get(ProjectRow, 1)
            assert project.daily_cost_cap_usd == cap
            # The audit insert uses Postgres JSONB and a BIGSERIAL primary key.
            if "sqlite" not in os.environ["DATABASE_URL"]:
                rows = (await session.scalars(select(AuditLogRow).where(
                    AuditLogRow.action == "project.edit"))).all()
                assert len(rows) == edits
                if rows:
                    assert rows[0].actor == "dashboard" and rows[0].target == "Demo"
                    assert rows[0].metadata_["cap"] == cap

    ds.run(check(1, 0))
    result = client.post(edit, data=data, headers=headers, cookies=ds.cookies(), follow_redirects=False)
    assert result.status_code == 303
    ds.run(check(3, 1))


def test_key_and_subscription_actions_stay_in_owner_session():
    ds.seed(ds.key(label="demo"))
    account = ACCOUNT_CHOICES[0]
    login = f"/dashboard/subscriptions/{account.provider}/{account.account_id}/login"
    toggle = "/dashboard/keys/1/disable"
    headers = {**FRAME, **ds.same_origin(), "Sec-Fetch-Site": "same-origin"}

    def submit(path: str) -> None:
        assert client.post(path, cookies=ds.cookies(), headers={**headers, "Origin": HOST}).status_code == 403
        result = client.post(path, cookies=ds.cookies(), headers=headers, follow_redirects=False)
        assert result.status_code == 303

    async def check(active: bool, state: str) -> int:
        async with get_session() as session:
            assert (await session.get(ApiKeyRow, 1)).is_active is active
            row = (await session.scalars(select(AgentLoginSessionRow))).one()
            assert row.state == state
            if active and "sqlite" not in os.environ["DATABASE_URL"]:
                actions = set(await session.scalars(select(AuditLogRow.action)))
                assert {"key.disabled", "key.enabled", "subscription.relogin",
                        "subscription.relogin.cancel"} <= actions
            return row.id

    submit(toggle)
    submit(login)
    session_id = ds.run(check(False, "requested"))
    submit(toggle)
    submit(f"/dashboard/subscriptions/login/{session_id}/cancel")
    ds.run(check(True, "cancelled"))
