"""A `?queue=` submit the broker refuses before any job exists, with a machine-readable body.

The body keeps FastAPI's `detail` text (older clients match on it) and adds
`error: {type, stage}`: `queue_absent` (404) or `queues_off` (503), `stage` always `before_job`.
A client may retry the same call on its old `capability=` route only on these two; no other
refusal means "no job was created". `subscription_only_unavailable` (409) uses the same body: no
subscription model may serve a `key_tier: "subscription"` job, so nothing was stored or sent.
"""
from __future__ import annotations

from fastapi import HTTPException

STAGE_BEFORE_JOB = "before_job"
QUEUE_ABSENT = "queue_absent"
QUEUES_OFF = "queues_off"


class QueueRefused(HTTPException):
    def __init__(self, status_code: int, detail: str, kind: str) -> None:
        super().__init__(status_code, detail)
        self.kind = kind

    def body(self) -> dict[str, object]:
        return {"detail": self.detail, "error": {"type": self.kind, "stage": STAGE_BEFORE_JOB}}
