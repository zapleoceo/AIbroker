"""The model list for the owner console: list, add, probe, switch on and off (services/model_admin.py)."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Request

from aibroker.auth import client_ip
from aibroker.routes.management import _require
from aibroker.routes.management_secret import SecretManagementRoute
from aibroker.services import model_admin, nightly_catalog

router = APIRouter(prefix="/management/models", include_in_schema=False,
                   dependencies=[_require("providers:manage")], route_class=SecretManagementRoute)
ProviderName = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{1,39}$")]


@router.get("")
async def console_models() -> dict[str, Any]:
    return await model_admin.list_models()


@router.post("", status_code=201)
async def console_model_add(body: model_admin.ModelIn, request: Request) -> dict[str, Any]:
    return await model_admin.add_model(body, client_ip(request))


@router.patch("")
async def console_model_edit(body: model_admin.ModelPatch, request: Request) -> dict[str, Any]:
    return await model_admin.edit_model(body, client_ip(request))


@router.post("/probe")
async def console_model_probe(body: model_admin.ProbeIn, request: Request) -> dict[str, Any]:
    return await model_admin.probe_model(body.id, client_ip(request))


@router.put("/providers/{name}")
async def console_model_provider_save(name: ProviderName, body: model_admin.ProviderIn,
                                      request: Request) -> dict[str, Any]:
    return await model_admin.save_provider(name, body, client_ip(request))


@router.get("/refresh")
async def catalog_refresh_status() -> dict[str, Any]:
    return await nightly_catalog.status()


@router.post("/refresh")
async def catalog_refresh_now() -> dict[str, Any]:
    return await nightly_catalog.run(manual=True)


@router.post("/refresh/{version}/rollback")
async def catalog_refresh_rollback(version: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")]) -> dict[str, Any]:
    result = await nightly_catalog.rollback_activations(version)
    if result["status"] == "version_conflict":
        raise HTTPException(409, "Catalog receipt has changed")
    return result
