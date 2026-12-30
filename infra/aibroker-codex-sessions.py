#!/usr/bin/env python3
"""Daily cleanup of the Codex CLI sessions of the agent worker (docs/deploy-ops.md "Codex sessions").

Owner decision 2026-12-29: a session goes 24 hours after a successful run and 56 hours after any
other end, counted from its last run in the broker database. A session of an unfinished Office card
stays: its next run may continue it. Without --delete the script only counts."""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from typing import NamedTuple

PG = os.environ.get("AIBROKER_PG_CONTAINER", "aibroker-postgres")
VERA_PG = os.environ.get("VERA_PG_CONTAINER", "vera3-postgres")
WORKER = os.environ.get("AIBROKER_CODEX_CONTAINER", "aibroker-agent-worker-codex")
OK_HOURS, FAILED_HOURS = 24, 56
SESSION_FILE = re.compile(r"((\d+) \S+) (\S*rollout-\S+-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl)")
FIND = 'find "$CODEX_HOME/sessions" -type f -name "rollout-*.jsonl" -printf "%s %T@ %p\\n"'
CHANGED = 3
# Exit 3 unless size and write time are still those of the listing.
REMOVE = f'[ "$(find "$1" -maxdepth 0 -printf "%s %T@")" = "$2" ] || exit {CHANGED}; rm -- "$1"'
DUE = ("due_ok", "due_failed")

# A run can start several sessions (retry, failover): agent_runs keeps the last one, the events keep all.
SESSIONS_SQL = f"""
WITH owned AS (
    SELECT session_id AS sid, run_id FROM agent_runs WHERE session_id IS NOT NULL
    UNION SELECT resume_session_id, run_id FROM agent_runs WHERE resume_session_id IS NOT NULL
    UNION SELECT payload->>'session_id', run_id FROM agent_run_events
          WHERE type = 'session.assigned' AND payload->>'session_id' IS NOT NULL
), seen AS (
    SELECT o.sid, r.outcome,
           r.outcome IS NULL OR j.status IN ('pending', 'running') AS live,
           GREATEST(r.last_event_at, j.completed_at) AS ended,
           CASE WHEN r.executor_project_key IS NOT NULL THEN r.task_id END AS card
    FROM owned o JOIN agent_runs r USING (run_id) JOIN deep_jobs j ON j.id = o.run_id
), last AS (
    SELECT sid, bool_or(live OR ended IS NULL) AS live, max(ended) AS ended,
           (array_agg(outcome ORDER BY ended DESC NULLS LAST))[1] = 'completed' AS ok,
           string_agg(DISTINCT card, ',') AS cards
    FROM seen GROUP BY sid
)
SELECT sid, CASE
    WHEN live THEN 'live'
    WHEN ended >= (now() at time zone 'utc')
        - CASE WHEN ok THEN interval '{OK_HOURS} hours' ELSE interval '{FAILED_HOURS} hours' END
        THEN 'recent'
    WHEN ok THEN 'due_ok' ELSE 'due_failed' END, coalesce(cards, '')
FROM last"""
OPEN_CARDS_SQL = "SELECT task_id FROM room_tasks WHERE status NOT IN ('done', 'cancelled')"


class SessionFile(NamedTuple):
    size: int
    stamp: str   # "size mtime" as find prints it
    path: str


def _docker(*args: str) -> str:
    return subprocess.run(["docker", "exec", *args], check=True, text=True, stdout=subprocess.PIPE).stdout


def _psql(container: str, database: str, sql: str) -> list[str]:
    return _docker(container, "psql", "-v", "ON_ERROR_STOP=1", "-U", database, "-d", database,
                   "-tAc", sql).splitlines()


def known_sessions(only: Iterable[str] = ()) -> dict[str, str]:
    """Session id -> what to do with it, for every session the broker still has a run of."""
    ids = ",".join(f"'{sid}'" for sid in only)   # matched by SESSION_FILE: hex and dashes
    sql = SESSIONS_SQL + (f" WHERE sid IN ({ids})" if ids else "")
    open_cards = set(_psql(VERA_PG, "vera", OPEN_CARDS_SQL))
    known = {}
    for sid, state, cards in (row.split("|", 2) for row in _psql(PG, "aibroker", sql)):
        waits = state in DUE and not open_cards.isdisjoint(cards.split(","))
        known[sid] = "card_open" if waits else state
    return known


def session_files() -> dict[str, SessionFile]:
    """Session id -> its file, for every session of the worker."""
    lines = _docker(WORKER, "sh", "-c", FIND).splitlines()
    return {m[4]: SessionFile(int(m[2]), m[1], m[3]) for line in lines if (m := SESSION_FILE.fullmatch(line))}


def delete(due: dict[str, SessionFile]) -> tuple[int, int]:
    """(deleted, failed). Only files: `codex delete` reads the whole state database for every session.
    A session can be resumed while the cleanup runs, so each one is asked about right before it goes."""
    deleted = failed = 0
    for sid, file in due.items():
        if known_sessions([sid]).get(sid) not in DUE:
            continue
        code = subprocess.run(["docker", "exec", WORKER, "sh", "-c", REMOVE, "sh", file.path, file.stamp],
                              text=True, capture_output=True, check=False).returncode
        if code == 0:
            deleted += 1
        elif code != CHANGED:
            failed += 1
            print(f"failed {sid}: exit {code}", file=sys.stderr)
    return deleted, failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delete", action="store_true", help="really delete; without it only count")
    args = parser.parse_args()
    files, known = session_files(), known_sessions()
    groups: dict[str, list[str]] = {name: [] for name in (*DUE, "recent", "card_open", "live", "unknown")}
    for sid in files:
        groups[known.get(sid, "unknown")].append(sid)
    for name, sids in groups.items():
        print(f"{name}: {len(sids)} sessions, {sum(files[s].size for s in sids) / 2**20:.1f} MiB")
    if not args.delete:
        return 0
    deleted, failed = delete({sid: files[sid] for name in DUE for sid in groups[name]})
    print(f"deleted: {deleted}, failed: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
