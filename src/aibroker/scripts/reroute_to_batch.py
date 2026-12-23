"""Operator-only: move a project's PENDING subscription agent jobs (text, no tools, no images) to
the chat:batch lane, so they leave a limited subscription account and take the batch rotation
(another subscription, then gemini free, then gemini paid under the project's $ cap).

Dry run by default (prints counts and job ids only, never prompt text); `--apply` writes.

Usage (inside the api container):
    python -m aibroker.scripts.reroute_to_batch --project 21
    python -m aibroker.scripts.reroute_to_batch --project 21 --apply [--max-tokens 8192]

Each job keeps its id (the client's poll URL does not change). The move re-reads the job under a
row lock: one a worker claimed, a cancel requested, or another project's, or one whose request
changed meanwhile is decided again from its current state (left alone when it no longer qualifies).
The moved job gets batch priority. The stored prompt is the one the agent run
would have used (system + messages + the JSON-shape instruction), sent as one user message with
the job's original response_format and temperature (`client_job.temperature`; older jobs did not
keep it and get the default); the subscription route forced max_tokens to 1024, so the API walk
gets `--max-tokens` instead.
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
from aibroker.routing.key_tier import SUBSCRIPTION_ONLY
from aibroker.services.deep_jobs import PRIORITY_BATCH, build_request

TARGET = "chat:batch"
AGENT_CAPABILITIES = ("agent:codex", "agent:claude")


def batch_request(req: dict[str, Any], max_tokens: int) -> dict[str, Any] | None:
    """The chat:batch request for one stored agent job request, or None when it cannot move
    (client tools, image attachments, a subscription-first handoff, no prompt, or a client that
    allows subscriptions only)."""
    client = req.get("client_job")
    prompt = req.get("prompt")
    if (not isinstance(client, dict) or client.get("tools") or client.get("subscription_first")
            or client.get("key_tier") == SUBSCRIPTION_ONLY
            or req.get("attachments") or not isinstance(prompt, str) or not prompt):
        return None
    temperature = client.get("temperature")
    return build_request(
        messages=[{"role": "user", "content": prompt}], model=None, max_tokens=max_tokens,
        temperature=(temperature if isinstance(temperature, int | float)
                     and not isinstance(temperature, bool) else DEFAULT_TEMPERATURE),
        response_format=client.get("response_format"),
        workflow=client.get("workflow"),
        # an explicit key tier of the client (client_job.key_tier, stored at submit) stays: a
        # "free" job never reaches a paid key, and any tier keeps it off the subscription leg
        extra={"rerouted_from": client.get("model"),
               **({"key_tier": client["key_tier"]} if client.get("key_tier") else {})})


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
        if batch_request(req or {}, max_tokens) is None:
            kept.append(job_id)
            continue
        if not apply:
            moved.append(job_id)
            continue
        async with get_session() as s:
            # Re-read under a row lock and decide from the CURRENT row: the listing above may be
            # stale (claimed, cancelled, re-handed off with another request meanwhile).
            job = (await s.execute(
                select(DeepJobRow)
                .where(DeepJobRow.id == job_id, DeepJobRow.project_id == project_id,
                       DeepJobRow.status == "pending",
                       DeepJobRow.capability.in_(AGENT_CAPABILITIES),
                       DeepJobRow.cancel_requested.is_(False))
                .with_for_update())).scalar_one_or_none()
            new = batch_request(job.request or {}, max_tokens) if job is not None else None
            if new is None:
                kept.append(job_id)
                continue
            now = datetime.now(UTC).replace(tzinfo=None)
            res = await s.execute(
                update(DeepJobRow)
                # the same conditions again in the write itself: a cancel (or a claim) that
                # lands between the read and the write keeps the job where it is
                .where(DeepJobRow.id == job_id, DeepJobRow.project_id == project_id,
                       DeepJobRow.status == "pending",
                       DeepJobRow.capability.in_(AGENT_CAPABILITIES),
                       DeepJobRow.cancel_requested.is_(False))
                .values(capability=TARGET, request=new, retry_count=0, started_at=None,
                        error_message=None, run_after=now, priority=PRIORITY_BATCH,
                        # lane_since: the batch slot wait counts from the move, not creation
                        result_meta={"rerouted_from": (job.request.get("client_job") or {})
                                     .get("model"), "lane_since": now.isoformat()})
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
