"""Operator-only: move a project's PENDING subscription agent jobs (text, no tools, no images) to
the chat:batch lane, so they leave a limited subscription account and take the batch rotation
(another subscription, then gemini free, then gemini paid under the project's $ cap).

Dry run by default (prints counts and job ids only, never prompt text); `--apply` writes.

Usage (inside the api container):
    python -m aibroker.scripts.reroute_to_batch --project 21
    python -m aibroker.scripts.reroute_to_batch --project 21 --apply [--max-tokens 8192]

Each job keeps its id (the client's poll URL does not change). A job a worker claims meanwhile is
left alone (the update is guarded on status = pending). The stored prompt is the one the agent run
would have used (system + messages + the JSON-shape instruction), sent as one user message with
the job's original response_format; the subscription route forced max_tokens to 1024, so the API
walk gets `--max-tokens` instead.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update

from aibroker.db import close_engine, get_session, init_engine
from aibroker.db.models import AgentRunRow, DeepJobRow
from aibroker.providers.job_contract import DEFAULT_TEMPERATURE
from aibroker.services.deep_jobs import build_request

TARGET = "chat:batch"
AGENT_CAPABILITIES = ("agent:codex", "agent:claude")


def batch_request(req: dict[str, Any], max_tokens: int) -> dict[str, Any] | None:
    """The chat:batch request for one stored agent job request, or None when it cannot move
    (client tools, image attachments, a subscription-first handoff, no prompt)."""
    client = req.get("client_job")
    prompt = req.get("prompt")
    if (not isinstance(client, dict) or client.get("tools") or client.get("subscription_first")
            or req.get("attachments") or not isinstance(prompt, str) or not prompt):
        return None
    return build_request(
        messages=[{"role": "user", "content": prompt}], model=None, max_tokens=max_tokens,
        temperature=DEFAULT_TEMPERATURE, response_format=client.get("response_format"),
        workflow=client.get("workflow"), extra={"rerouted_from": client.get("model")})


async def reroute(project_id: int, *, apply: bool, max_tokens: int) -> tuple[list[int], list[int]]:
    """-> (job ids moved or movable, job ids left as they are)."""
    async with get_session() as s:
        rows = (await s.execute(
            select(DeepJobRow.id, DeepJobRow.request)
            .where(DeepJobRow.project_id == project_id,
                   DeepJobRow.capability.in_(AGENT_CAPABILITIES),
                   DeepJobRow.status == "pending", DeepJobRow.cancel_requested.is_(False))
            .order_by(DeepJobRow.id))).all()
    moved: list[int] = []
    kept: list[int] = []
    for job_id, req in rows:
        new = batch_request(req or {}, max_tokens)
        if new is None:
            kept.append(job_id)
            continue
        if not apply:
            moved.append(job_id)
            continue
        async with get_session() as s:
            res = await s.execute(
                update(DeepJobRow)
                .where(DeepJobRow.id == job_id, DeepJobRow.status == "pending",
                       DeepJobRow.capability.in_(AGENT_CAPABILITIES))
                .values(capability=TARGET, request=new, retry_count=0, started_at=None,
                        error_message=None, run_after=datetime.now(UTC).replace(tzinfo=None),
                        result_meta={"rerouted_from": (req.get("client_job") or {}).get("model")})
                .execution_options(synchronize_session=False))
            if not res.rowcount:
                kept.append(job_id)
                continue
            # no quota wait left on the run row: the worker's quota-deadline sweep must not end
            # the moved job; the row itself is reused if the batch lane hands the job back to a
            # subscription (its event log continues)
            await s.execute(update(AgentRunRow).where(AgentRunRow.run_id == job_id)
                            .values(quota_waits=0))
        moved.append(job_id)
    return moved, kept


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", type=int, required=True)
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--max-tokens", type=int, default=8192)
    args = ap.parse_args(argv)
    await init_engine()
    try:
        moved, kept = await reroute(args.project, apply=args.apply, max_tokens=args.max_tokens)
    finally:
        await close_engine()
    verb = "moved" if args.apply else "would move"
    print(f"project {args.project}: {verb} {len(moved)} job(s) to {TARGET}: {moved}")
    print(f"left as they are: {len(kept)} job(s): {kept}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(asyncio.run(main()))
