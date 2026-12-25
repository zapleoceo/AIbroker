"""A finished clip or image by a signed link, for readers that hold no project key.

The link is bound to one job and expires. It carries no credential: only a signature."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from typing import NamedTuple

from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow

LINK_TTL_S = 3600
MEDIA_CAPABILITIES = {"video": "video/mp4", "image": "image/png"}


class JobMedia(NamedTuple):
    data: bytes
    mime_type: str


def _signature(job_id: int, expires: int) -> str:
    message = f"job-media:{job_id}:{expires}".encode()
    return hmac.new(get_settings().INTERNAL_SECRET.encode(), message, hashlib.sha256).hexdigest()


def media_url(job_id: int) -> str:
    expires = int(time.time()) + LINK_TTL_S
    return (f"https://{get_settings().PUBLIC_HOST}/media/jobs/{job_id}"
            f"?expires={expires}&signature={_signature(job_id, expires)}")


def link_valid(job_id: int, expires: int, signature: str) -> bool:
    return expires >= time.time() and hmac.compare_digest(_signature(job_id, expires), signature)


async def load_media(job_id: int) -> JobMedia | None:
    async with get_session() as db:
        row = (await db.execute(
            select(DeepJobRow.capability, DeepJobRow.result_text, DeepJobRow.result_meta).where(
                DeepJobRow.id == job_id, DeepJobRow.status == "done",
                DeepJobRow.capability.in_(MEDIA_CAPABILITIES)))).one_or_none()
    if row is None or not row.result_text:
        return None
    try:
        data = base64.b64decode(row.result_text, validate=True)
    except (ValueError, binascii.Error):
        return None
    mime = (row.result_meta or {}).get("mime_type")
    known = isinstance(mime, str) and mime.startswith(("video/", "image/"))
    return JobMedia(data, mime if known else MEDIA_CAPABILITIES[row.capability])
