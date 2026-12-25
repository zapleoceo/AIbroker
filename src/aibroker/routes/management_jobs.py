"""Run a model or a generation for a chosen project with a management key, and read the result.

A launch is the project's own `/v1` submit: its scopes, cost caps, request cap and queues apply
unchanged. The project key is neither needed nor returned."""
from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Path, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aibroker.auth import ProjectCtx
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, ProjectRow
from aibroker.providers.vivix_inputs import NamedVivixRequest, VivixJobRequest
from aibroker.routes.images import ImageJobRequest, images_submit
from aibroker.routes.jobs_control import CancelResponse, jobs_cancel
from aibroker.routes.management import _require
from aibroker.routes.proxy import (
    ChatRequest,
    JobSubmitResponse,
    VideoJobRequest,
    jobs_poll,
    jobs_submit,
    video_submit,
)
from aibroker.routing.queues import NAME_RE
from aibroker.services.deep_jobs import find_by_idempotency_key
from aibroker.services.job_media import link_valid, load_media, media_url
from aibroker.telemetry.management_actor import management_actor

log = logging.getLogger(__name__)
router = APIRouter(prefix="/management/projects/{project_id}", include_in_schema=False)
media_router = APIRouter(include_in_schema=False)

_MAX_ID = 2**63 - 1
_INLINE_FILE_CHARS = 100_000
_ProjectId = Annotated[int, Path(gt=0, le=_MAX_ID)]
_JobId = Annotated[int, Path(gt=0, le=_MAX_ID)]
# Required: after an unclear answer the same key finds the first job instead of paying twice.
_Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1)]
_Queue = Annotated[str | None, Query(pattern=NAME_RE.pattern)]


async def _project(project_id: int, *, launch: bool = False) -> ProjectCtx:
    async with get_session() as db:
        row = await db.get(ProjectRow, project_id)
    if row is None:
        raise HTTPException(404, "Project not found")
    if launch and not row.is_active:
        raise HTTPException(409, "Project is disabled")
    return ProjectCtx(project=row, actor=management_actor())


async def _journal(action: str, target: str, **metadata: Any) -> None:
    async with get_session() as db:
        db.add(AuditLogRow(actor=management_actor(), action=action, target=target, metadata_=metadata))


async def _forgotten_job(project_id: int, key: str) -> str | None:
    """The journal target of a job this key already started and the queue has since deleted (a
    finished job is kept JOB_RETENTION_DAYS, the journal a year). None: no such job, or it is there."""
    async with get_session() as db:
        target = await db.scalar(select(AuditLogRow.target).where(
            AuditLogRow.action == "job.accepted", AuditLogRow.target.like(f"project:{project_id} job:%"),
            AuditLogRow.metadata_["idempotency_key"].as_string() == key).limit(1))
    return target if target and await find_by_idempotency_key(project_id, key) is None else None


async def _start(project_id: int, kind: str, key: str, **details: Any) -> ProjectCtx:
    """The project to launch for. Journaled before the submit: no paid job without a record."""
    ctx = await _project(project_id, launch=True)
    try:
        forgotten = await _forgotten_job(project_id, key)
        if forgotten is not None:
            raise HTTPException(409, f"This Idempotency-Key already started a run ({forgotten}) and its "
                                     "result is no longer stored. Nothing was started: a new run needs a new key")
        await _journal("job.submit", f"project:{project_id}", kind=kind, idempotency_key=key[:128],
                       **{k: v for k, v in details.items() if v is not None})
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not journal the launch; nothing was started") from exc
    return ctx


async def _accepted(ctx: ProjectCtx, key: str, submitted: JobSubmitResponse | JSONResponse) -> dict[str, Any]:
    """The job id. A replayed key answers with the job as it is now."""
    replayed = isinstance(submitted, JSONResponse)
    job_id = json.loads(submitted.body)["job_id"] if replayed else submitted.job_id
    try:
        await _journal("job.accepted", f"project:{ctx.project.id} job:{job_id}", replayed=replayed,
                       idempotency_key=key)
    except SQLAlchemyError:     # the job exists: an error here would invite a second paid launch
        log.exception("job %d was accepted but not journaled", job_id)
    if replayed:
        return {**await _result(ctx, job_id), "replayed": True}
    return {"job_id": job_id, "status": "pending", "poll_after_s": submitted.poll_after_s}


async def _result(ctx: ProjectCtx, job_id: int, wait: float = 0) -> dict[str, Any]:
    """The poll answer with media as a link: a clip does not fit an agent's context."""
    job = await jobs_poll(job_id, Response(), wait, ctx)
    data = job.model_dump(mode="json", exclude_none=True)
    clip = data.pop("video_base64", None)
    image = data.pop("image_base64", None)
    if clip or image:
        data["result_url"] = media_url(job_id)
    for item in data.get("files") or []:
        if len(item.get("content_b64") or "") > _INLINE_FILE_CHARS:
            item["content_b64"], item["content_omitted"] = None, True
    return data


@router.post("/jobs", status_code=202, dependencies=[_require("jobs:run")])
async def console_job_run(project_id: _ProjectId, body: ChatRequest, response: Response, key: _Key,
                          capability: Annotated[str | None, Query(max_length=30)] = None,
                          queue: _Queue = None) -> dict[str, Any]:
    ctx = await _start(project_id, "chat", key, capability=capability, queue=queue, model=body.model)
    return await _accepted(ctx, key, await jobs_submit(body, response, capability, queue, key, None, ctx))


@router.post("/video-jobs", status_code=202, dependencies=[_require("jobs:run")])
async def console_video_run(project_id: _ProjectId,
                            body: VideoJobRequest | VivixJobRequest | NamedVivixRequest,
                            response: Response, key: _Key, queue: _Queue = None) -> dict[str, Any]:
    ctx = await _start(project_id, "video", key, queue=queue, provider=body.provider,
                       model=getattr(body, "model", None))
    return await _accepted(ctx, key, await video_submit(body, response, ctx, key, queue))


@router.post("/image-jobs", status_code=202, dependencies=[_require("jobs:run")])
async def console_image_run(project_id: _ProjectId, body: ImageJobRequest, response: Response,
                            key: _Key) -> dict[str, Any]:
    ctx = await _start(project_id, "image", key, model=body.model)
    return await _accepted(ctx, key, await images_submit(body, response, key, None, ctx))


@router.get("/jobs/{job_id}", dependencies=[_require("jobs:read")])
async def console_job_result(project_id: _ProjectId, job_id: _JobId,
                             wait: Annotated[float, Query(ge=0, le=25)] = 0) -> dict[str, Any]:
    return await _result(await _project(project_id), job_id, wait)


@router.post("/jobs/{job_id}/cancel", dependencies=[_require("jobs:run")])
async def console_job_cancel(project_id: _ProjectId, job_id: _JobId) -> CancelResponse:
    ctx = await _project(project_id)
    await _journal("job.cancel", f"project:{project_id} job:{job_id}")
    return await jobs_cancel(job_id, ctx)


@media_router.get("/media/jobs/{job_id}", response_class=Response)
async def job_media(job_id: _JobId, expires: int,
                    signature: Annotated[str, Query(pattern="^[a-f0-9]{64}$")]) -> Response:
    """The clip or image of one job, by the signed link of `console_job_result`."""
    media = await load_media(job_id) if link_valid(job_id, expires, signature) else None
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if media is None:
        raise HTTPException(404, "Link expired or result unavailable", headers=headers)
    return Response(media.data, media_type=media.mime_type, headers=headers)
