"""Broker jobs request rules exposed in the model catalog and used at submit."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

from aibroker.agent.subscription_job import response_format_problem
from aibroker.providers.registry import ModelSpec

DEFAULT_MAX_TOKENS = 1024
DEFAULT_TEMPERATURE = 0.7
JOB_MAX_TOKENS_MIN = 1
JOB_MAX_TOKENS_MAX = 16384
JOB_TEMPERATURE_MIN = 0.0
JOB_TEMPERATURE_MAX = 2.0
# Bound the assembled message prompt by resources, not a character count that
# rejects valid multi-message jobs before the provider can apply its own context limit.
# The API proxy separately caps /v1/jobs HTTP requests at 28 MiB. CLI runners
# can append attachment filenames after this check; neither cap guarantees a
# provider will accept the request within its own context window.
SUBSCRIPTION_PROMPT_MAX_BYTES = 3_000_000
SUBSCRIPTION_ROLES = ("system", "user", "assistant")
SUBSCRIPTION_RESPONSE_FORMATS = ("json_object", "json_schema")
JOB_CAPABILITIES = frozenset({
    "chat:fast", "chat:smart", "chat:sales", "chat:code", "chat:edit",
    "chat:deep", "chat:batch", "structured", "prefilter", "translate", "vision",
})


class _Message(Protocol):
    role: str
    content: str | list[dict[str, Any]] | None
    tool_calls: list[dict[str, Any]] | None
    tool_call_id: str | None


class _JobBody(Protocol):
    messages: Sequence[_Message]
    max_tokens: int
    temperature: float
    response_format: dict[str, Any] | None
    tools: list[Any] | None
    tool_choice: Any
    stream: bool | None
    no_shell: bool


def job_request_contract(spec: ModelSpec, tools_supported: bool | None) -> dict[str, Any] | None:
    """Document Broker acceptance, not unverified upstream model limits."""
    if not spec.capabilities & JOB_CAPABILITIES:
        return None
    if spec.pricing == "subscription":
        return {
            "max_tokens": {"default": DEFAULT_MAX_TOKENS,
                           "accepted": {"const": DEFAULT_MAX_TOKENS}, "forwarded": False},
            "temperature": {"default": DEFAULT_TEMPERATURE,
                            "accepted": {"const": DEFAULT_TEMPERATURE}, "forwarded": False},
            "message_roles": [*SUBSCRIPTION_ROLES, "tool"] if tools_supported else list(SUBSCRIPTION_ROLES),
            "message_content": (["text", "image_data_url"] if "vision" in spec.capabilities
                                else ["text"]),
            "tools": tools_supported,
            "tool_history": bool(tools_supported),
            "stream": False,
            "response_format_types": list(SUBSCRIPTION_RESPONSE_FORMATS),
            "json_schema_refs": False,
            "max_prompt_chars": None,
            "max_prompt_bytes": SUBSCRIPTION_PROMPT_MAX_BYTES,
        }
    return {
        "max_tokens": {"default": DEFAULT_MAX_TOKENS,
                       "accepted": {"minimum": JOB_MAX_TOKENS_MIN,
                                    "maximum": JOB_MAX_TOKENS_MAX}, "forwarded": True},
        "temperature": {"default": DEFAULT_TEMPERATURE,
                        "accepted": {"minimum": JOB_TEMPERATURE_MIN,
                                     "maximum": JOB_TEMPERATURE_MAX}, "forwarded": True},
        "message_roles": None,
        "message_content": None,
        "tools": tools_supported,
        "tool_history": None,
        "stream": None,
        "response_format_types": None,
        "json_schema_refs": None,
        "max_prompt_chars": None,
        "max_prompt_bytes": None,
    }


# Subscription providers whose CLI receives image input as real files (Codex `--image`, Claude a
# scoped `Read(inputs/**)`); which exact models may use it is AGENT_SUBSCRIPTION_VISION_VERIFIED_MODELS.
VISION_PROVIDERS = ("codex-sub", "claude-sub")


def text_only_problem(body: _JobBody, subscription_pin: bool) -> str | None:
    """Why a job may not use a text-only lane (chat:batch): no client tools or tool history, no
    image / media parts (text parts only) and no subscription pin (the lane picks the
    subscription itself). None = acceptable."""
    if body.tools or body.tool_choice is not None:
        return "text_only_lane: tools are not accepted on this capability"
    if subscription_pin:
        return "text_only_lane: omit `model`; this capability chooses the subscription itself"
    for m in body.messages:
        if m.role == "tool" or m.tool_calls or m.tool_call_id:
            return "text_only_lane: tool history is not accepted on this capability"
        if isinstance(m.content, list) and any(
                not isinstance(part, dict) or part.get("type") != "text" for part in m.content):
            return "text_only_lane: image or media input is not accepted on this capability"
    return None


def subscription_request_problem(body: _JobBody, capability: str, provider: str) -> str | None:
    """Reject controls that the Claude/Codex CLI route cannot apply."""
    if body.no_shell and provider != "codex-sub":
        return "unsupported_for_subscription_model: no_shell"
    if body.no_shell and body.tools:        # reserved for the configured named-queue handoff
        return "unsupported_for_subscription_model: no_shell with tools"
    if body.tools and capability == "vision":
        return "unsupported_for_subscription_model: tools on vision"
    if body.tools and provider not in ("codex-sub", "claude-sub"):
        return "unsupported_for_subscription_model: tools"
    if body.stream:
        return "unsupported_for_subscription_model: stream"
    with_tools = bool(body.tools)
    if any((m.role not in (*SUBSCRIPTION_ROLES, "tool") if with_tools
            else m.role not in SUBSCRIPTION_ROLES or bool(m.tool_calls or m.tool_call_id))
           or not (isinstance(m.content, str | list) or
                   (with_tools and m.role == "assistant" and m.content is None and m.tool_calls))
           or (isinstance(m.content, list) and provider not in VISION_PROVIDERS)
           for m in body.messages):
        return "unsupported_for_subscription_model: tool history or image input"
    if capability == "vision" and provider not in VISION_PROVIDERS:
        return "unsupported_for_subscription_model: vision"
    if problem := response_format_problem(body.response_format):
        return problem
    if body.temperature != DEFAULT_TEMPERATURE or body.max_tokens != DEFAULT_MAX_TOKENS:
        return "unsupported_for_subscription_model: temperature or max_tokens"
    return None


def subscription_prompt_problem(prompt: str) -> str | None:
    try:
        byte_count = len(prompt.encode("utf-8"))
    except UnicodeEncodeError:
        return "subscription prompt contains invalid Unicode"
    return (f"subscription prompt exceeds {SUBSCRIPTION_PROMPT_MAX_BYTES} UTF-8 bytes"
            if byte_count > SUBSCRIPTION_PROMPT_MAX_BYTES else None)
