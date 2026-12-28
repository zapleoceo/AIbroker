"""Local synthetic Linux counters only."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aibroker.agent import checks_runner
from aibroker.scripts import resource_baseline as baseline


def test_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    group = tmp_path / "private-name"
    group.mkdir()
    monkeypatch.setattr(checks_runner, "CGROUP", tmp_path)
    monkeypatch.setattr(baseline, "PROC", tmp_path)
    (tmp_path / "meminfo").write_text("MemTotal: 128 kB\nMemAvailable: 32 kB\n")
    (tmp_path / "stat").write_text("cpu 0 0 0 0 0 0 0 0 0 0\n")
    (group / "cpu.stat").write_text("usage_usec 100\n")
    (group / "memory.current").write_text("4096\n")
    ticks = iter([1.0, 3.0, 5.0])

    def advance(interval: int) -> None:
        assert interval == 1
        (tmp_path / "stat").write_text("cpu 20 0 10 50 20 0 0 0 10 0\n")
        (group / "cpu.stat").write_text("usage_usec 3000100\nother 10\n")

    monkeypatch.setattr(baseline, "time", SimpleNamespace(monotonic=ticks.__next__, sleep=advance))
    monkeypatch.setattr(sys, "argv", ["baseline", "--samples", "2", "--interval", "1", "--group", group.name])
    baseline.main()
    out = capsys.readouterr().out
    assert group.name not in out
    first, second, end = map(json.loads, out.splitlines())
    assert first.pop("utc").endswith("+00:00")
    assert first == {"sample": 1, "seconds": 2, "host_busy_pct": 30, "host_used_bytes": 96 * 1024,
                     "group_cpu_cores": 1.5, "group_memory_bytes": 4096}
    assert second["host_busy_pct"] is None
    assert end["samples"] == 2
    assert end["summary"]["host_busy_pct"]["valid"] == 1
    assert end["summary"]["group_cpu_cores"] == {"valid": 2, "min": 0, "mean": 0.75, "p95": 1.5, "max": 1.5}


def test_nearest_rank_and_missing() -> None:
    assert baseline.summarize(list(range(20, 0, -1)))["p95"] == 19
    assert baseline.summarize([]) == {"valid": 0}
    a = baseline.Snapshot(100, 50, 1, 1000, 5, 1)
    for cpu in (None, 5):
        row = baseline.metrics(a, baseline.Snapshot(90, 20, 2, cpu, None, 2))
        assert row == {"host_busy_pct": None, "host_used_bytes": 2,
                       "group_cpu_cores": None, "group_memory_bytes": None}


@pytest.mark.parametrize("args", [["--group", "../private-name"], ["--samples", "0"], ["--interval", "-1"], []])
def test_invalid_inputs(args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "argv", ["baseline", *args])
    monkeypatch.setattr(baseline, "PROC", tmp_path / "private-name")
    with pytest.raises(SystemExit) as exc:
        baseline.main()
    assert exc.value.code == (2 if args else 1)
    assert "private-name" not in capsys.readouterr().err
