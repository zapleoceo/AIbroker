"""Console runs across all projects: filters, one card, CSV, and the runs:read scope."""
from __future__ import annotations

import csv
import hashlib
import io
import secrets

import pytest
from fastapi.testclient import TestClient

from aibroker.config import get_settings
from aibroker.main import app
from tests import dash_seed as ds
from tests.test_dashboard_requests import _seed_mixed

client = TestClient(app)


@pytest.fixture
def headers(monkeypatch):
    key = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "runs:read")
    return {"X-Console-Key": key}


def test_scope_and_no_cookie_fallback(headers, monkeypatch):
    assert client.get("/management/runs", cookies=ds.cookies()).status_code == 401
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    for path in ("/management/runs", "/management/runs/filters", "/management/runs.csv", "/management/runs/1"):
        assert client.get(path, headers=headers).status_code == 403


def test_list_filters_and_pages(headers):
    _seed_mixed()
    reply = client.get("/management/runs", params={"range": "all"}, headers=headers)
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    body = reply.json()
    runs = {r["request_id"]: r for r in body["runs"]}
    walk = runs["rq-walk"]
    assert (walk["tries"], walk["state"], walk["provider"], walk["ref"]) == (3, "ok", "gemini", "1")
    assert walk["created_at"].endswith("Z") and body["has_more"] is False and body["page"] == 0
    assert runs["job-12"]["state"] == "failed" and runs["job-12"]["job_error"] == "all providers failed"
    failed = client.get("/management/runs", params={"range": "all", "status": "failed"}, headers=headers).json()
    assert {r["state"] for r in failed["runs"]} == {"failed"}
    only = client.get("/management/runs", params={"range": "all", "project": "2"}, headers=headers).json()
    assert [r["request_id"] for r in only["runs"]] == ["rq-plain"]
    jobs = client.get("/management/runs", params={"range": "all", "type": "job"}, headers=headers).json()
    assert all(r["is_job"] for r in jobs["runs"])
    filters = client.get("/management/runs/filters", headers=headers).json()
    assert {"id": 2, "name": "vera"} in filters["projects"] and "describe" in filters["workflows"]
    assert filters["queue"]["by_status"]["pending"] == 1 and "failed" in filters["statuses"]


def test_card_and_csv(headers):
    _seed_mixed()
    card = client.get("/management/runs/job-12", headers=headers).json()
    assert card["job"]["error_message"] == "all providers failed" and card["summary"]["ref"] == "job-12"
    walk = client.get("/management/runs/1", headers=headers).json()
    assert [a["provider"] for a in walk["attempts"]] == ["groq", "cerebras", "gemini"]
    assert walk["attempts"][0]["error_label"]
    assert client.get("/management/runs/999", headers=headers).status_code == 404
    assert client.get("/management/runs/x1", headers=headers).status_code == 422
    export = client.get("/management/runs.csv", params={"range": "all"}, headers=headers)
    assert export.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(export.text)))
    assert rows[0][0] == "request_id" and len(rows) > 5
