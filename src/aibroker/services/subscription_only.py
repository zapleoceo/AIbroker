"""`key_tier: "subscription"` of POST /v1/jobs: only a subscription (claude-sub, codex-sub, opencode-sub) may see the payload.

The restriction is stored with the job (`request.key_tier`, `request.subscription_models`) and
survives a hand-off in `client_job.fallback_request`. Admission (routes/proxy.py) refuses a job no
subscription could serve; the dispatcher (job_queue._run_subscription_only) decides again at every
claim from the queue version active then. Neither ever falls back to an API key.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, NamedTuple

from aibroker.agent.opencode_qa import is_opencode
from aibroker.agent.subscription_input import subscription_messages
from aibroker.agent.subscription_job import prompt_for_messages
from aibroker.db.models import ProjectRow
from aibroker.providers.job_contract import subscription_prompt_problem
from aibroker.providers.subscriptions import subscription_model
from aibroker.routing.queues import SUBSCRIPTION_PROVIDERS, QueueVersion
from aibroker.services import subscription_chain, subscription_primary

# The 409 `error.type` at submit and the `error_code` of a job that ended without a subscription.
UNAVAILABLE = "subscription_only_unavailable"


class SubscriptionRoutes(NamedTuple):
    models: tuple[str, ...]                      # exact ids, in order
    budgets: dict[str, int] | None               # seconds per queue step; None = the lane's own
    proofs: subscription_chain.AccountProofs


def check_models(models: list[str]) -> None:
    """ValueError unless every id is an exact subscription id of the catalog."""
    if not models:
        raise ValueError("subscription_models is empty")
    if unknown := [m for m in models if subscription_model(m) is None]:
        raise ValueError(f"subscription_models: not subscription catalog ids: {unknown}")


async def routes(project: ProjectRow, capability: str, req: dict[str, Any],
                 queue: QueueVersion | None) -> SubscriptionRoutes:
    """The subscription models this request may use: the subscription steps of a route queue, else
    the project's list for the lane, cut to the client's `subscription_models`. A `follow_latest`
    step whose own model is listed runs exactly that model, not a newer one of its family."""
    if queue is None or queue.legacy:
        listed = subscription_primary.primary_models(project.id, capability)
        return SubscriptionRoutes(subscription_chain.allowed_models(req, listed), None, {})
    exact = req.get("subscription_models") or ()
    steps = [replace(s, follow_latest=False) if s.model in exact else s
             for s in queue.steps if s.provider in SUBSCRIPTION_PROVIDERS]
    proofs = await subscription_chain.queue_model_proofs(project, steps)
    models, budgets = subscription_chain.queue_subscription_routes(
        project, steps, subscription_chain.tried_models(req) or frozenset(), proofs)
    return SubscriptionRoutes(subscription_chain.allowed_models(req, models), budgets, proofs)


def request_problem(req: dict[str, Any], models: tuple[str, ...]) -> str | None:
    """Why a subscription CLI cannot take this request at all (None: it can)."""
    if problem := subscription_chain.request_problem(req):
        return problem
    try:
        messages, attachments = subscription_messages(list(req["messages"]))
    except ValueError as exc:
        return str(exc)
    # OpenCode takes only text: the hand-off leaves its steps out for an image.
    seeing = [m for m in models if not is_opencode(m)]
    if attachments and not (seeing and all((spec := subscription_model(m)) and "vision" in spec.capabilities
                                           for m in seeing)):
        return "image input, no vision"
    return subscription_prompt_problem(prompt_for_messages(messages, req.get("response_format")))


def route_problem(project: ProjectRow, found: SubscriptionRoutes) -> str | None:
    """Why no allowed model is configured for the project (quota and load are not looked at)."""
    if not found.models:
        return "no allowed subscription step"
    if not any(subscription_chain.route_configured(project, m, found.proofs.get(m, frozenset()))
               for m in found.models):
        return "no allowed subscription is configured for this project"
    return None
