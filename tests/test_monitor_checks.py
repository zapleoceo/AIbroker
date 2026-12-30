"""monitor's stack checks (2026-09-07): backup freshness. Pure parts are tested
directly; the edge is patched at the boundary."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from aibroker import monitor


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


def test_monitor_has_no_queue_age_alarm():
    """Owner 2026-12-30: the "N job(s) stuck pending/running" alarm is removed. Developer runs
    legitimately last for hours, so job age says nothing about a hang."""
    assert not hasattr(monitor, "check_queue_backlog")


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
