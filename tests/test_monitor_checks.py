"""monitor's stack checks (2026-09-07): backup freshness, queue backlog. Pure
parts are tested directly; the DB edge is patched at the boundary."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from aibroker import monitor
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow


def test_backup_is_fresh_decision():
    now = 1_000_000.0
    assert monitor.backup_is_fresh(now - 3600, now, max_age_h=36)
    assert not monitor.backup_is_fresh(now - 40 * 3600, now, max_age_h=36)
    assert not monitor.backup_is_fresh(None, now, max_age_h=36)


def test_newest_dump_mtime_picks_the_youngest(tmp_path):
    (tmp_path / "2026-09-05").mkdir()
    (tmp_path / "2026-09-07").mkdir()
    old = tmp_path / "2026-09-05" / "aibroker.dump"
    new = tmp_path / "2026-09-07" / "aibroker.dump"
    old.write_bytes(b"x")
    new.write_bytes(b"y")
    import os
    os.utime(old, (1_000, 1_000))
    os.utime(new, (2_000, 2_000))
    assert monitor._newest_dump_mtime(str(tmp_path)) == 2_000
    assert monitor._newest_dump_mtime(str(tmp_path / "missing")) is None


async def test_check_backup_freshness_alerts_when_stale(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_BACKUP_DIR", str(tmp_path))   # empty dir → no dump
    alert, recover = AsyncMock(), AsyncMock()
    with patch.object(monitor, "alert", alert), patch.object(monitor, "recover", recover):
        await monitor.check_backup_freshness()
    alert.assert_awaited_once()
    assert alert.await_args.args[0] == "backup:stale"
    recover.assert_not_awaited()


async def test_check_backup_freshness_disabled_when_unset(monkeypatch):
    monkeypatch.delenv("MONITOR_BACKUP_DIR", raising=False)
    alert = AsyncMock()
    with patch.object(monitor, "alert", alert):
        await monitor.check_backup_freshness()
    alert.assert_not_awaited()


async def _queued(job_id: int, status: str = "pending", age_min: int = 120,
                  due_min: int | None = None, waits: int = 0) -> None:
    """A subscription run of `age_min`, due `due_min` from now after `waits` quota waits."""
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        if await s.get(ProjectRow, 1) is None:
            s.add(ProjectRow(id=1, name="queue-check", project_key_hash="h", project_key_prefix="p"))
            await s.flush()
        s.add(DeepJobRow(id=job_id, project_id=1, capability="agent:codex", status=status, request={},
                         created_at=now - timedelta(minutes=age_min),
                         run_after=None if due_min is None else now + timedelta(minutes=due_min)))
        await s.flush()
        s.add(AgentRunRow(run_id=job_id, project_id=1, capability="agent:codex", task_id="jobs",
                          account_id="owner", quota_waits=waits))


async def _backlog() -> str | None:
    alert, recover = AsyncMock(), AsyncMock()
    with patch.object(monitor, "alert", alert), patch.object(monitor, "recover", recover):
        await monitor.check_queue_backlog()
    assert alert.await_count + recover.await_count == 1
    return alert.await_args.args[1] if alert.await_count else None


@pytest.mark.parametrize("job", [
    {"waits": 6, "due_min": 29},                          # just parked again, half an hour at a time
    {"waits": 6, "due_min": -1},                          # its time came, the worker is about to take it
    {"waits": 6, "due_min": -1, "status": "running"},     # the short attempt between two waits
    {"waits": 1, "due_min": 3 * 24 * 60},                 # the CLI named a reset days ahead
    {"age_min": 10},
    {"status": "done"},
])
async def test_queue_backlog_is_silent_about_a_known_wait(job):
    await _queued(1, **job)
    assert await _backlog() is None


@pytest.mark.parametrize("job", [
    {},
    {"status": "running"},
    {"waits": 2, "due_min": -40},                         # its time came, no worker took it
    {"waits": 1, "due_min": -40, "status": "running"},    # it hangs after the wait
    {"due_min": 20},                                      # postponed, but not for a quota
])
async def test_queue_backlog_alerts_on_a_stuck_job_during_a_subscription_pause(job):
    await _queued(1, waits=1, due_min=20)                 # the pause: this one only waits
    await _queued(2, **job)
    assert "1 job(s) stuck" in (await _backlog() or "")


def _compose_monitor_service() -> str:
    import re
    from pathlib import Path
    compose = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text(
        encoding="utf-8").replace("\r\n", "\n")
    m = re.search(r"^  monitor:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n)", compose, re.S | re.M)
    assert m, "monitor service not found in docker-compose.yml"
    return "\n".join(ln for ln in m.group(1).splitlines() if not ln.strip().startswith("#"))


def test_compose_monitor_has_no_local_dump_age_check():
    """Owner 2026-10-25: the aibroker dump goes to the NAS stream, so the local
    "no fresh aibroker.dump under /backups" warning is removed. The check stays
    in code but is disabled by an unset MONITOR_BACKUP_DIR; mounts and groups
    are deliberately left as they were (no access change in this fix)."""
    service = _compose_monitor_service()
    assert "MONITOR_BACKUP_DIR" not in service
    assert "MONITOR_INTERVAL_S" in service        # the other monitor inputs stay


def test_monitor_loop_keeps_the_other_checks():
    import inspect
    source = inspect.getsource(monitor)
    assert "check_queue_backlog, check_backup_freshness" in source


def test_newest_dump_mtime_falls_back_to_child_dir_mtime_when_unreadable(tmp_path):
    """REGRESSION: the dump dirs are root:verabackup 750 and the monitor is
    unprivileged — it can list the root but not enter the date dirs, so the
    first live tick reported "none found" and paged a false backup:stale.
    A fresh date directory must count as a fresh backup."""
    import os
    d = tmp_path / "2026-09-07"
    d.mkdir()
    os.utime(d, (5_000, 5_000))
    # No readable *.dump anywhere → newest child mtime is the signal.
    assert monitor._newest_dump_mtime(str(tmp_path)) == 5_000
