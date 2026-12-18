"""Server-to-server management. Disabled until a dedicated digest and scopes are set."""
from __future__ import annotations

import hashlib
import hmac
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response

from aibroker.config import get_settings
from aibroker.services import console_ops, console_runs, provider_keys
from aibroker.services import project_limits as projects
from aibroker.services.project_limits import LimitsPatch, management_projects, update_project_limits

router = APIRouter(prefix="/management", include_in_schema=False)
_SCOPES = {"projects:read", "projects:write", "limits:write", "keys:read", "keys:write", "runs:read",
           "subscriptions:read", "subscriptions:write", "audit:read"}
_ID = Annotated[int, Path(gt=0, le=2**63 - 1)]
_VERSION = Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")]


def _require(scope: str):
    async def check(request: Request, response: Response) -> None:
        settings = get_settings()
        digest = settings.CONSOLE_MANAGEMENT_KEY_SHA256
        scopes = {s.strip() for s in settings.CONSOLE_MANAGEMENT_SCOPES.split(",") if s.strip()}
        if not re.fullmatch("[a-f0-9]{64}", digest) or not scopes or not scopes <= _SCOPES:
            raise HTTPException(503, "Project management unavailable")
        keys = request.headers.getlist("x-console-key")
        if (len(keys) != 1 or not re.fullmatch("[a-f0-9]{64}", keys[0])
                or not hmac.compare_digest(hashlib.sha256(keys[0].encode()).hexdigest(), digest)):
            raise HTTPException(401, "Unauthorized")
        if scope not in scopes:
            raise HTTPException(403, "Not permitted")
        response.headers["Cache-Control"] = "no-store"

    return Depends(check)


@router.get("/projects", dependencies=[_require("projects:read")])
async def console_projects() -> list[dict]:
    return await management_projects()


@router.patch("/projects/{project_id}/limits", dependencies=[_require("limits:write")])
async def console_limits(project_id: Annotated[int, Path(gt=0, le=2**63 - 1)], body: LimitsPatch) -> dict:
    return await update_project_limits(project_id, body)


@router.get("/settings", dependencies=[_require("projects:read")])
async def console_settings() -> dict:
    return projects.instance_settings()


@router.post("/projects", status_code=201, dependencies=[_require("projects:write")])
async def console_project_create(body: projects.ProjectCreate) -> dict:
    return await projects.create_project(body)


@router.get("/projects/{project_id}", dependencies=[_require("projects:read")])
async def console_project(project_id: _ID) -> dict:
    return await projects.project_detail(project_id)


@router.patch("/projects/{project_id}", dependencies=[_require("projects:write")])
async def console_project_update(project_id: _ID, body: projects.ProjectPatch) -> dict:
    return await projects.update_project(project_id, body)


@router.post("/projects/{project_id}/rotate-key", dependencies=[_require("projects:write")])
async def console_project_rotate(project_id: _ID, version: _VERSION) -> dict:
    return await projects.rotate_project_key(project_id, version)


@router.delete("/projects/{project_id}", status_code=204, dependencies=[_require("projects:write")])
async def console_project_delete(project_id: _ID, version: _VERSION) -> Response:
    await projects.delete_project(project_id, version)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/keys/catalogue", dependencies=[_require("keys:read")])
async def console_key_catalogue() -> list[dict]:
    return provider_keys.key_catalogue()


@router.get("/keys", dependencies=[_require("keys:read")])
async def console_keys() -> list[dict]:
    return await provider_keys.list_keys()


@router.post("/keys", status_code=201, dependencies=[_require("keys:write")])
async def console_key_create(body: provider_keys.KeyCreate) -> dict:
    return await provider_keys.create_key(body)


@router.patch("/keys/{key_id}", dependencies=[_require("keys:write")])
async def console_key_update(key_id: _ID, body: provider_keys.KeyPatch) -> dict:
    return await provider_keys.update_key(key_id, body)


@router.delete("/keys/{key_id}", status_code=204, dependencies=[_require("keys:write")])
async def console_key_delete(key_id: _ID,
                             version: Annotated[str, Query(pattern=provider_keys.VERSION)]) -> Response:
    await provider_keys.delete_key(key_id, version)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/keys/{key_id}/test", dependencies=[_require("keys:write")])
async def console_key_test(key_id: _ID) -> dict:
    return await provider_keys.test_key(key_id)


@router.get("/runs", dependencies=[_require("runs:read")])
async def console_runs_list(request: Request) -> dict:
    return await console_runs.list_runs(request.query_params)


@router.get("/runs/filters", dependencies=[_require("runs:read")])
async def console_run_filters() -> dict:
    return await console_runs.run_filters()


@router.get("/runs.csv", dependencies=[_require("runs:read")])
async def console_runs_export(request: Request) -> Response:
    return Response(await console_runs.runs_csv(request.query_params), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="aibroker-requests.csv"',
                             "Cache-Control": "no-store"})


@router.get("/runs/{ref}", dependencies=[_require("runs:read")])
async def console_run(ref: Annotated[str, Path(pattern=r"^(job-)?[0-9]{1,19}$")]) -> dict:
    detail = await console_runs.run_detail(ref)
    if detail is None:
        raise HTTPException(404, "Request not found")
    return detail


@router.get("/subscriptions", dependencies=[_require("subscriptions:read")])
async def console_subscriptions() -> list[dict]:
    return await console_ops.subscription_accounts()


@router.post("/subscriptions/{provider}/{account_id}/login", dependencies=[_require("subscriptions:write")])
async def console_login_start(provider: Annotated[str, Path(max_length=32)],
                              account_id: Annotated[str, Path(max_length=64)]) -> dict:
    return await console_ops.start_login(provider, account_id)


@router.post("/subscriptions/login/{session_id}/code", dependencies=[_require("subscriptions:write")])
async def console_login_code(session_id: _ID, body: console_ops.LoginCode) -> dict:
    return await console_ops.submit_login_code(session_id, body)


@router.post("/subscriptions/login/{session_id}/cancel", dependencies=[_require("subscriptions:write")])
async def console_login_cancel(session_id: _ID) -> dict:
    return await console_ops.cancel_login(session_id)


@router.get("/holds", dependencies=[_require("runs:read")])
async def console_holds() -> dict:
    return await console_ops.holds()


@router.get("/audit", dependencies=[_require("audit:read")])
async def console_audit(before: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
                        actor: Annotated[str | None, Query(max_length=100)] = None,
                        action: Annotated[str | None, Query(max_length=50)] = None) -> dict:
    return await console_ops.audit_entries(before, actor or None, action or None)
