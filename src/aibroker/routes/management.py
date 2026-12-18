"""Server-to-server management. Disabled until a dedicated digest and scopes are set."""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response

from aibroker.config import get_settings
from aibroker.services import provider_keys, provider_prices, vivix_runtime
from aibroker.services.project_limits import LimitsPatch, management_projects, update_project_limits

log = logging.getLogger(__name__)
router = APIRouter(prefix="/management", include_in_schema=False)
_SCOPES = {"projects:read", "limits:write", "keys:read", "keys:write"}
_KEY_ID = Annotated[int, Path(gt=0, le=2**63 - 1)]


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
async def console_key_update(key_id: _KEY_ID, body: provider_keys.KeyPatch) -> dict:
    return await provider_keys.update_key(key_id, body)


@router.delete("/keys/{key_id}", status_code=204, dependencies=[_require("keys:write")])
async def console_key_delete(key_id: _KEY_ID,
                             version: Annotated[str, Query(pattern=provider_keys.VERSION)]) -> Response:
    await provider_keys.delete_key(key_id, version)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/keys/{key_id}/test", dependencies=[_require("keys:write")])
async def console_key_test(key_id: _KEY_ID) -> dict:
    return await provider_keys.test_key(key_id)


@router.get("/prices", dependencies=[_require("keys:read")])
async def console_prices() -> list[dict]:
    return await provider_prices.list_prices()


@router.patch("/prices/{provider}/{model}/{variant}", dependencies=[_require("keys:write")])
async def console_price_update(provider: Annotated[str, Path(max_length=50)],
                               model: Annotated[str, Path(max_length=120)],
                               variant: Annotated[str, Path(max_length=32)],
                               body: provider_prices.PricePatch) -> dict:
    saved = await provider_prices.update_price(provider, model, variant, body)
    if provider == "vivix" and vivix_runtime.get_runtime() is not None:
        from aibroker.services.vivix_a1 import settle_unpriced

        try:
            saved["settled_jobs"] = await settle_unpriced()
        except Exception:  # noqa: BLE001 — the price is saved; settlement retries on the next save
            log.warning("vivix: settling unpriced jobs failed", exc_info=True)
            saved["settled_jobs"] = None
    return saved
