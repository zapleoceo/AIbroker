"""Admin API — CRUD over projects + api_keys. X-Admin-Key required."""
from __future__ import annotations

import contextlib
import math
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from aibroker.auth import (
    AdminCtx,
    client_ip,
    generate_project_key,
    hash_project_key,
    require_admin,
)
from aibroker.crypto import encrypt
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, ProjectRow
from aibroker.providers.registry import get_spec, provider_names
from aibroker.routes.dashboard_scopes import _KNOWN_SCOPES, _PROJECT_SCOPES
from aibroker.routing.chains import usable_scopes_for_provider
from aibroker.telemetry import audit

# include_in_schema=False (2026-10-02): keeps the public /openapi.json to the
# client API; the admin endpoints are documented on the landing page / docs/api.md.
router = APIRouter(tags=["admin"], dependencies=[Depends(require_admin)],
                   include_in_schema=False)


def _reject_bad_grant(scopes: list[str], known: tuple[str, ...],
                      **caps: float | None) -> None:
    """422 for what the dashboard forms refuse: a scope outside `known`, or a cost cap that is
    not a finite number >= 0 (a NaN cap never trips `>=`, i.e. no cap at all). Checked here, not
    on the pydantic models: their 422 echoes the input, and NaN / inf cannot be serialised."""
    if any(scope not in known for scope in scopes):
        raise HTTPException(422, f"unknown scope; known: {', '.join(known)}")
    for field, cap in caps.items():
        if cap is not None and not (math.isfinite(cap) and cap >= 0):
            raise HTTPException(422, f"{field} must be a finite number >= 0")


class MediaResumeRequest(BaseModel):
    project_id: int
    expected_claim: datetime


@router.get("/media/jobs/{job_id}/reconcile")
async def media_reconciliation_state(job_id: int, project_id: int,
                                     _: AdminCtx = Depends(require_admin)) -> dict:
    from aibroker.services.deep_jobs import get_job

    job = await get_job(job_id, project_id)
    if job is None or job.capability != "video":
        raise HTTPException(404, "video job not found")
    return {"job_id": job_id, "project_id": project_id, "status": job.status,
            "reason": job.error_message, "expected_claim": job.started_at}


@router.post("/media/jobs/{job_id}/reconcile")
async def reconcile_media(job_id: int, body: MediaResumeRequest, request: Request,
                          _: AdminCtx = Depends(require_admin)) -> dict:
    from aibroker.services.job_queue import _execute_guarded
    from aibroker.services.media_dispatch import MediaUnknown, claim_media_resume, media_wait

    try:
        job = await claim_media_resume(job_id, body.project_id, body.expected_claim)
    except MediaUnknown as exc:
        raise HTTPException(409, str(exc)) from exc
    try:
        await audit(actor="admin", action="media.reconcile", target=str(job_id),
                    metadata={"project_id": body.project_id}, ip=client_ip(request))
        await _execute_guarded(job)
    finally:
        # A failed/cancelled request never grants an automatic retry. A crash is
        # handled by stale recovery using the persisted manual-running marker.
        await media_wait(job.id, job.started_at)
    return await media_reconciliation_state(job_id, body.project_id, _)


class MediaNoSubmissionRequest(BaseModel):
    project_id: int
    evidence: str = Field(min_length=3, max_length=200,
                          description="How the provider confirmed no submission exists")


@router.post("/media/jobs/{job_id}/resolve-no-submission")
async def resolve_media_no_submission(job_id: int, body: MediaNoSubmissionRequest,
                                      request: Request,
                                      _: AdminCtx = Depends(require_admin)) -> dict:
    """Close an `unknown` media job without a provider receipt once the provider confirms no
    such submission exists; releases its budget hold. Refused for anything with a receipt."""
    from aibroker.services.media_dispatch import MediaUnknown, resolve_unknown_without_submission

    try:
        result = await resolve_unknown_without_submission(job_id, body.project_id, body.evidence)
    except MediaUnknown as exc:
        await audit(actor="admin", action="media.resolve_no_submission_refused",
                    target=str(job_id), metadata={"project_id": body.project_id,
                                                  "reason": str(exc)}, ip=client_ip(request))
        raise HTTPException(409, str(exc)) from exc
    await audit(actor="admin", action="media.resolve_no_submission", target=str(job_id),
                metadata={"project_id": body.project_id, "evidence": body.evidence,
                          "reservation_id": result["reservation_id"],
                          "reservation_state": result["reservation_state"]},
                ip=client_ip(request))
    return result


class MediaBilledRequest(BaseModel):
    project_id: int
    evidence: str = Field(min_length=3, max_length=200,
                          description="Where the provider's charge for this call was seen")


@router.post("/media/jobs/{job_id}/resolve-billed")
async def resolve_media_billed(job_id: int, body: MediaBilledRequest, request: Request,
                               _: AdminCtx = Depends(require_admin)) -> dict:
    """Close an `unknown` image job the provider did bill: the held estimate becomes spend."""
    from aibroker.services.image_unknown import resolve_unknown_billed
    from aibroker.services.media_dispatch import MediaUnknown

    try:
        result = await resolve_unknown_billed(job_id, body.project_id, body.evidence)
    except MediaUnknown as exc:
        await audit(actor="admin", action="media.resolve_billed_refused", target=str(job_id),
                    metadata={"project_id": body.project_id, "reason": str(exc)},
                    ip=client_ip(request))
        raise HTTPException(409, str(exc)) from exc
    await audit(actor="admin", action="media.resolve_billed", target=str(job_id),
                metadata={"project_id": body.project_id, "evidence": body.evidence,
                          "reservation_id": result["reservation_id"],
                          "cost_usd": result["cost_usd"]},
                ip=client_ip(request))
    return result


# ─── Projects ───────────────────────────────────────────────────────────────


class ProjectCreate(BaseModel):
    name: str = Field(min_length=2, max_length=100, pattern=r"^[a-z][a-z0-9_-]*$")
    owner_email: str | None = None
    allowed_scopes: list[str] = Field(default_factory=list)
    daily_cost_cap_usd: float | None = None
    monthly_cost_cap_usd: float | None = None
    notes: str = ""


class ProjectOut(BaseModel):
    id: int
    name: str
    owner_email: str | None
    allowed_scopes: list[str]
    daily_cost_cap_usd: float | None
    monthly_cost_cap_usd: float | None
    is_active: bool
    project_key_prefix: str
    notes: str


class ProjectCreated(ProjectOut):
    project_key: str = Field(description="show ONCE on creation; not retrievable")


@router.post("/projects", response_model=ProjectCreated)
async def create_project(body: ProjectCreate, request: Request,
                          _: AdminCtx = Depends(require_admin)) -> ProjectCreated:
    _reject_bad_grant(body.allowed_scopes, _PROJECT_SCOPES,
                      daily_cost_cap_usd=body.daily_cost_cap_usd,
                      monthly_cost_cap_usd=body.monthly_cost_cap_usd)
    plain = generate_project_key()
    h = hash_project_key(plain)
    async with get_session() as s:
        row = ProjectRow(
            name=body.name,
            owner_email=body.owner_email,
            project_key_hash=h,
            project_key_prefix=plain[:12],
            allowed_scopes=body.allowed_scopes,
            daily_cost_cap_usd=body.daily_cost_cap_usd,
            monthly_cost_cap_usd=body.monthly_cost_cap_usd,
            notes=body.notes,
        )
        s.add(row)
        await s.flush()
        await audit(
            actor="admin", action="project.create", target=body.name,
            metadata={"scopes": body.allowed_scopes},
            ip=client_ip(request),
        )
        return ProjectCreated(
            id=row.id, name=row.name, owner_email=row.owner_email,
            allowed_scopes=row.allowed_scopes,
            daily_cost_cap_usd=row.daily_cost_cap_usd,
            monthly_cost_cap_usd=row.monthly_cost_cap_usd,
            is_active=row.is_active,
            project_key_prefix=row.project_key_prefix,
            notes=row.notes,
            project_key=plain,
        )


@router.get("/projects", response_model=list[ProjectOut])
async def list_projects() -> list[ProjectOut]:
    async with get_session() as s:
        rows = (await s.execute(select(ProjectRow).order_by(ProjectRow.id))).scalars().all()
    return [
        ProjectOut(
            id=r.id, name=r.name, owner_email=r.owner_email,
            allowed_scopes=r.allowed_scopes,
            daily_cost_cap_usd=r.daily_cost_cap_usd,
            monthly_cost_cap_usd=r.monthly_cost_cap_usd,
            is_active=r.is_active,
            project_key_prefix=r.project_key_prefix,
            notes=r.notes,
        )
        for r in rows
    ]


# ─── API keys ───────────────────────────────────────────────────────────────


class ApiKeyCreate(BaseModel):
    provider: str = Field(min_length=2, max_length=50)
    label: str = Field(min_length=1, max_length=100)
    token: str = Field(min_length=8, description="plaintext token; encrypted before storage")
    tier: str = Field(default="free", pattern="^(free|paid|trial)$")
    scopes: list[str] = Field(default_factory=lambda: ["llm:chat"])
    is_reserve: bool = False
    daily_cost_cap_usd: float | None = None
    monthly_cost_cap_usd: float | None = None
    # Manual per-key daily quota override (highest priority over discovered/default).
    # Corp keys with known caps, e.g. Gemini 3M in / 80k out.
    manual_req_limit: int | None = None
    manual_tok_limit: int | None = None
    manual_tok_in_limit: int | None = None
    manual_tok_out_limit: int | None = None
    notes: str = ""


class ApiKeyOut(BaseModel):
    id: int
    provider: str
    label: str
    tier: str
    scopes: list[str]
    is_reserve: bool
    is_active: bool
    is_alive: bool
    daily_used: int
    daily_cost_used_usd: float
    daily_cost_cap_usd: float | None
    cooldown_until: str | None
    last_used_at: str | None
    error_count: int
    notes: str


@router.post("/keys", response_model=ApiKeyOut)
async def create_key(body: ApiKeyCreate, request: Request) -> ApiKeyOut:
    # Only min/max length was checked, so any string became a provider name and
    # was later rendered into the dashboard (2026-10-02 review).
    spec = get_spec(body.provider)
    if spec is None:
        raise HTTPException(400, f"unknown provider; known: {', '.join(sorted(provider_names()))}")
    if spec.required_key_tier:
        tier = body.tier if "tier" in body.model_fields_set else spec.required_key_tier
        if (tier != spec.required_key_tier or not body.scopes
                or set(body.scopes) - usable_scopes_for_provider(body.provider)):
            raise HTTPException(422, f"Provider requires its own scopes and {spec.required_key_tier} tier")
        body = body.model_copy(update={"tier": tier})
    _reject_bad_grant(body.scopes, _KNOWN_SCOPES,
                      daily_cost_cap_usd=body.daily_cost_cap_usd,
                      monthly_cost_cap_usd=body.monthly_cost_cap_usd)
    async with get_session() as s:
        existing = (
            await s.execute(
                select(ApiKeyRow).where(
                    ApiKeyRow.provider == body.provider, ApiKeyRow.label == body.label
                )
            )
        ).scalar_one_or_none()
        if existing:
            existing.token_encrypted = encrypt(body.token)
            existing.tier = body.tier
            existing.scopes = body.scopes
            existing.is_reserve = body.is_reserve
            existing.daily_cost_cap_usd = body.daily_cost_cap_usd
            existing.monthly_cost_cap_usd = body.monthly_cost_cap_usd
            existing.manual_req_limit = body.manual_req_limit
            existing.manual_tok_limit = body.manual_tok_limit
            existing.manual_tok_in_limit = body.manual_tok_in_limit
            existing.manual_tok_out_limit = body.manual_tok_out_limit
            existing.notes = body.notes
            existing.is_active = True
            existing.is_alive = True
            row = existing
            action = "key.update"
        else:
            row = ApiKeyRow(
                provider=body.provider, label=body.label, tier=body.tier,
                scopes=body.scopes, is_reserve=body.is_reserve,
                token_encrypted=encrypt(body.token),
                daily_cost_cap_usd=body.daily_cost_cap_usd,
                monthly_cost_cap_usd=body.monthly_cost_cap_usd,
                manual_req_limit=body.manual_req_limit,
                manual_tok_limit=body.manual_tok_limit,
                manual_tok_in_limit=body.manual_tok_in_limit,
                manual_tok_out_limit=body.manual_tok_out_limit,
                notes=body.notes,
            )
            s.add(row)
            await s.flush()
            action = "key.create"
        await audit(actor="admin", action=action,
                    target=f"{body.provider}/{body.label}",
                    metadata={"tier": body.tier, "scopes": body.scopes},
                    ip=client_ip(request))
        new_id = row.id
    # Auto-discover real free-tier limits from response headers (best-effort).
    # Outside the txn so a probe failure can't roll back the key.
    from aibroker.providers.auto_discover import discover_and_store
    with contextlib.suppress(Exception):
        await discover_and_store(new_id, body.provider, body.token)
    async with get_session() as s:
        refreshed = await s.get(ApiKeyRow, new_id)
        return _key_out(refreshed)


@router.get("/keys", response_model=list[ApiKeyOut])
async def list_keys(provider: str | None = None) -> list[ApiKeyOut]:
    async with get_session() as s:
        q = select(ApiKeyRow).order_by(ApiKeyRow.provider, ApiKeyRow.id)
        if provider:
            q = q.where(ApiKeyRow.provider == provider)
        rows = (await s.execute(q)).scalars().all()
    return [_key_out(r) for r in rows]


@router.post("/keys/{key_id}/disable")
async def disable_key(key_id: int, request: Request) -> dict:
    async with get_session() as s:
        row = await s.get(ApiKeyRow, key_id)
        if not row:
            raise HTTPException(404, "not found")
        row.is_active = False
        await audit(actor="admin", action="key.disable", target=f"id={key_id}",
                    ip=client_ip(request))
    return {"ok": True}


@router.delete("/keys/{key_id}")
async def delete_key(key_id: int, request: Request) -> dict:
    async with get_session() as s:
        row = await s.get(ApiKeyRow, key_id)
        if not row:
            raise HTTPException(404, "not found")
        await audit(actor="admin", action="key.delete",
                    target=f"{row.provider}/{row.label}",
                    ip=client_ip(request))
        await s.delete(row)
    return {"ok": True}


def _key_out(row: ApiKeyRow) -> ApiKeyOut:
    return ApiKeyOut(
        id=row.id, provider=row.provider, label=row.label, tier=row.tier,
        scopes=row.scopes, is_reserve=row.is_reserve,
        is_active=row.is_active, is_alive=row.is_alive,
        daily_used=row.daily_used,
        daily_cost_used_usd=row.daily_cost_used_usd,
        daily_cost_cap_usd=row.daily_cost_cap_usd,
        cooldown_until=row.cooldown_until.isoformat() if row.cooldown_until else None,
        last_used_at=row.last_used_at.isoformat() if row.last_used_at else None,
        error_count=row.error_count,
        notes=row.notes,
    )
