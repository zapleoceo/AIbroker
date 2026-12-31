"""HTTP auth dependencies.

Two headers:
- X-Admin-Key: bootstrap secret from env, full CRUD over projects/keys
- X-Project-Key: per-project key (hashed in DB), scoped access
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from fastapi import Header, HTTPException, Request, status
from sqlalchemy import select

from aibroker import stepan_public
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ProjectRow
from aibroker.services.agent_attribution import observe_submit

# ─── Project key generation/verification ────────────────────────────────────


def generate_project_key(prefix: str = "aib_prj_") -> str:
    """Return a fresh project key — give to client, store hash only."""
    return prefix + secrets.token_urlsafe(32)


def hash_project_key(key: str) -> str:
    """Constant-time-safe hash (sha256 — sufficient for high-entropy random keys)."""
    return hashlib.sha256(key.encode()).hexdigest()


def client_ip(request: Request) -> str:
    """Real client IP for audit rows. Behind Cloudflare+nginx,
    `request.client.host` is the proxy — the original address is the FIRST
    entry of X-Forwarded-For (later entries are the proxies that appended)."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


# ─── FastAPI dependencies ───────────────────────────────────────────────────


@dataclass
class AdminCtx:
    actor: str = "admin"


@dataclass
class ProjectCtx:
    project: ProjectRow
    actor: str

    def has_scope(self, scope: str) -> bool:
        return scope in (self.project.allowed_scopes or [])


class StepanTextCtx(ProjectCtx):
    """Only issued for the dedicated key and the two checked jobs operations."""


async def require_admin(
    x_admin_key: str | None = Header(None, alias="X-Admin-Key"),
) -> AdminCtx:
    # Bytes, not str: compare_digest raises TypeError on non-ASCII str (a 500).
    if not x_admin_key or not hmac.compare_digest(
        x_admin_key.encode(), get_settings().ADMIN_KEY.encode()
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-Admin-Key required",
        )
    return AdminCtx()


async def project_by_key(plaintext: str) -> ProjectRow | None:
    """The active project owning this key (HTTP routes and the /v1/live WebSocket)."""
    h = hash_project_key(plaintext)
    async with get_session() as s:
        project = (
            await s.execute(
                select(ProjectRow).where(
                    ProjectRow.project_key_hash == h, ProjectRow.is_active.is_(True)
                )
            )
        ).scalar_one_or_none()
    if (project and (project.name == stepan_public.PROJECT
                     or stepan_public.SCOPE in (project.allowed_scopes or []))
            and not stepan_public.configured(project)):
        return None
    return project


async def require_project(
    request: Request,
    x_project_key: str | None = Header(None, alias="X-Project-Key"),
) -> ProjectCtx:
    if not x_project_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-Project-Key required",
        )
    proj = await project_by_key(x_project_key)
    if proj is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid project key"
        )
    if proj.name == stepan_public.PROJECT:
        if not await stepan_public.permitted(request):
            raise HTTPException(403, "only public Stepan text jobs are available")
        return StepanTextCtx(project=proj, actor=f"project:{proj.name}")
    await observe_submit(proj, request)
    return ProjectCtx(project=proj, actor=f"project:{proj.name}")
