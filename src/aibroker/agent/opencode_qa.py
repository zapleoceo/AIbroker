"""What OpenCode Go needs beyond the common rules of a subscription step (docs/opencode-login.md, "Models").

Its models come from the subscription's own list, it reads text only, and in the Office's review chain it is
asked for a verdict in a fixed form. Everything else is services/subscription_chain.py, as for the others.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from aibroker.agent.account_choices import OPENCODE
from aibroker.agent.opencode_runner import MODEL
from aibroker.agent.opencode_runner import PROVIDER as CLI_PROVIDER
from aibroker.providers.subscriptions import subscription_models
from aibroker.routing.queues import QueueVersion, SkippedStep

QUEUE = "agent.office.qa"
WORKFLOW = "office-qa"
QUICK_WORKFLOW = "server-dispatcher"
QUICK_NO_ROUTE = "agent.office.qa has no non-OpenCode step for the dispatcher's second look"
PROJECT = 2                          # Vera
_PREFIX = f"{OPENCODE.provider}/"
# What the caller reads from the answer. A reply without it fails the run, so the next model is asked.
VERDICT_FORMAT: dict[str, Any] = {"type": "json_schema", "json_schema": {"name": "verdict", "schema": {
    "type": "object", "required": ["approved", "reason"],
    "properties": {"approved": {"type": "boolean"}, "reason": {"type": "string", "pattern": r"\S"}}}}}


def is_opencode(model_id: str) -> bool:
    return model_id.startswith(_PREFIX)


def list_unread(model_id: str | None) -> bool:
    """`model_id` can be an OpenCode model and no list has been read yet, so nothing can confirm it. A
    stored chain stays valid then; the step is skipped until the list is there."""
    return (model_id is not None and is_opencode(model_id)
            and MODEL.fullmatch(f"{CLI_PROVIDER}/{model_id.removeprefix(_PREFIX)}") is not None
            and not any(m.provider == OPENCODE.provider for m in subscription_models()))


def for_request(queue: QueueVersion, req: dict[str, Any]) -> QueueVersion:
    """`queue` as this request runs it. The dispatcher's second look shares the review chain and waits under
    9 s, less than the CLI needs to start: it runs the chain without OpenCode."""
    if queue.name != QUEUE or req.get("workflow") != QUICK_WORKFLOW:
        return queue
    skipped = tuple(SkippedStep(s, "dispatcher_quick") for s in queue.steps if s.provider == OPENCODE.provider)
    if not skipped:
        return queue
    left = tuple(s for s in queue.steps if s.provider != OPENCODE.provider)
    removed_ms = sum(s.step.timeout_ms for s in skipped)
    return replace(queue, steps=left, deadline_ms=max(1, queue.deadline_ms - removed_ms),
                   skipped_steps=(*queue.skipped_steps, *skipped))


def verdict_format(project_id: int, req: dict[str, Any]) -> dict[str, Any] | None:
    """The answer format of a PR review; None for every other request, which keeps its own."""
    review = (project_id == PROJECT and req.get("queue") == QUEUE and req.get("workflow") == WORKFLOW
              and (req.get("response_format") or {}).get("type") == "json_object")
    return VERDICT_FORMAT if review else None
