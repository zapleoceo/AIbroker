"""Observe agent attribution on authenticated inference attempts without affecting routing."""
from __future__ import annotations

import hashlib
import re
from typing import Any

import structlog
from fastapi import Request

from aibroker.db.models import ProjectRow

_PROJECTS = {"vera", "sniffer-bot"}
_MULTIPART = {"/v1/transcribe", "/v1/transcribe/jobs", "/v1/transcribe/keyed-jobs"}
_SUBMITS = _MULTIPART | {
    "/v1/jobs", "/v1/agent/runs", "/v1/embed", "/v1/deep", "/v1/decisions",
    "/v1/speech", "/v1/speech/jobs", "/v1/speech/stream", "/v1/voice/reply",
    "/v1/images/jobs", "/v1/video/jobs",
}


def _tag(value: Any) -> str | None:
    # Like job_meta.log_tag, never log client-controlled strings verbatim.
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode("utf8", "replace")).hexdigest()[:16]


def _observe(project: ProjectRow, path: str, headers: Any, body: dict[str, Any], query: Any) -> None:
    labels = body.get("metadata" if path == "/v1/embed" else "labels")
    labels = labels if isinstance(labels, dict) else {}
    agent, version = labels.get("agent"), labels.get("prompt_version")
    h_agent, h_version = headers.get("x-agent-id"), headers.get("x-prompt-version")
    if agent is None and version is None:
        agent, version = h_agent, h_version
    if (h_agent is not None and h_agent != agent) or (h_version is not None and h_version != version):
        state = "conflict"
    elif not agent or not version:
        state = "missing"
    elif (not isinstance(agent, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{1,63}", agent)
          or not isinstance(version, str) or not re.fullmatch("[0-9]{1,20}", version)):
        state = "invalid"
    else:
        state = "present"
    fields = {}
    if path == "/v1/transcribe":
        fields = {f"has_{k}": isinstance(body.get(k), str) and bool(body[k].strip())
                  for k in ("context", "task", "prompt")}
    elif path == "/v1/embed":
        fields = {f"has_{k}": isinstance(labels.get(k), str) and bool(labels[k].strip())
                  for k in ("context", "task")}
    structlog.get_logger().info(
        "agent_attribution_shadow", project_id=project.id, endpoint=path, state=state,
        agent_tag=_tag(agent), version_tag=_tag(version),
        workflow_tag=_tag(body.get("workflow") or query.get("workflow")),
        queue_tag=_tag(query.get("queue")), capability_tag=_tag(query.get("capability")), **fields,
    )


async def observe_submit(project: ProjectRow, request: Request) -> None:
    """Check only authenticated model POST attempts. Never consume a multipart stream."""
    try:
        if project.name not in _PROJECTS or request.method != "POST":
            return
        path = request.url.path
        if path not in _SUBMITS:
            return
        # FastAPI already parsed JSON before running the project dependency.
        if path == "/v1/transcribe":
            # FastAPI has already parsed and cached the upload. Do not read the file.
            form = await request.form()
            body = {key: form.get(key) for key in ("context", "task", "prompt")}
        else:
            body = {} if path in _MULTIPART else await request.json()
        _observe(project, path, request.headers, body if isinstance(body, dict) else {}, request.query_params)
    except Exception:  # noqa: BLE001 - observation failures cannot change a response
        return


def observe_live(project: ProjectRow, headers: Any, workflow: str | None) -> None:
    """Attribute a live session once, after authentication and the initial frame."""
    try:
        if project.name in _PROJECTS:
            _observe(project, "/v1/live", headers, {"workflow": workflow}, {})
    except Exception:  # noqa: BLE001 - keep the streaming path independent of telemetry
        return
