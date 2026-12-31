"""The public Stepan site's one text-only subscription contract."""
from __future__ import annotations

from typing import Any

from fastapi import Request

from aibroker.db.models import ProjectRow

PROJECT = "stepan-public"
SCOPE = "stepan.public"
MODEL = "gpt-6.1-sol"
PIN = f"codex-sub/{MODEL}"
CAPABILITY = "chat:fast"


def configured(project: ProjectRow) -> bool:
    return (project.name == PROJECT and project.allowed_scopes == [SCOPE]
            and project.daily_cost_cap_usd == 0 and project.monthly_cost_cap_usd in (None, 0)
            and project.agent_enabled and project.agent_models == [MODEL]
            and project.agent_accounts == ["owner"])


def text_only(body: Any) -> bool:
    # Check the wire object before Pydantic can coerce booleans or discard unknown fields.
    if (not isinstance(body, dict)
            or set(body) != {"messages", "workflow", "model", "key_tier", "strict_provider", "no_shell"}
            or body["workflow"] != SCOPE or body["model"] != PIN or body["key_tier"] != "subscription"
            or body["strict_provider"] is not True or body["no_shell"] is not True):
        return False
    messages = body["messages"]
    if not isinstance(messages, list) or len(messages) < 2:
        return False
    for i, msg in enumerate(messages):
        roles = ("system",) if i == 0 else ("user", "assistant")
        if (not isinstance(msg, dict) or set(msg) != {"role", "content"} or msg["role"] not in roles
                or not isinstance(msg["content"], str) or not msg["content"].strip()):
            return False
    return messages[-1]["role"] == "user"


async def permitted(request: Request) -> bool:
    path = request.url.path
    query = request.query_params.multi_items()
    job_id = request.path_params.get("job_id")
    if request.method == "GET" and job_id and path == f"/v1/jobs/{job_id}":
        return not query or (len(query) == 1 and query[0][0] == "wait")
    return (request.method == "POST" and path == "/v1/jobs" and query == [("capability", CAPABILITY)]
            and "idempotency-key" not in request.headers and "x-trace-id" not in request.headers
            and text_only(await request.json()))


def matches_job(capability: str, req: dict[str, Any]) -> bool:
    """Check the limited request fields in a poll JobView, including the broker-only marker."""
    client = req.get("client_job") or {}
    return (capability == "agent:codex"
            and req.get("account_id") == "owner" and req.get("model") == MODEL
            and client.get("stepan_public") is True and client.get("capability") == CAPABILITY
            and client.get("workflow") == SCOPE and client.get("model") == PIN
            and client.get("provider") == "codex-sub" and client.get("key_tier") == "subscription"
            and client.get("strict_provider") is True and client.get("no_shell") is True
            and not any(client.get(k) for k in ("tools", "tool_choice", "terminal_tools", "route",
                                               "response_format", "subscription_first", "fallback_request",
                                               "subscription_models", "confirm_video_model", "sniffer_direct_tools")))


def valid_handoff(capability: str, req: dict[str, Any]) -> bool:
    return (matches_job(capability, req) and req.get("task_id") == "jobs"
            and req.get("run_mode") == "autonomous" and req.get("accept_paid_continuation_risk") is False
            and req.get("allowed_tools") == [] and req.get("attachments") == []
            and not any(req.get(k) for k in ("queue", "session_id", "profile", "project_key")))
