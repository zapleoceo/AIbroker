"""Sample Linux host and cgroup v2 counters without application setup. See docs/deploy-ops.md."""
from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")


def _cgroup_number(name: str, key: str = "") -> int | None:
    """One number of a cgroup (v2); None where it cannot be read."""
    try:
        text = (CGROUP / name).read_text("ascii")
        return int(text if not key else dict(line.split() for line in text.splitlines())[key])
    except (OSError, ValueError, KeyError):
        return None


@dataclass(frozen=True)
class Snapshot:
    ticks: int
    idle: int
    ram: int
    cpu_usec: int | None
    memory: int | None
    taken: float


def snapshot(group: Path) -> Snapshot:
    with (PROC / "stat").open(encoding="ascii") as stream:
        label, *fields = stream.readline().split()
    # guest and guest_nice already count towards user and nice. Exclude iowait from busy.
    ticks = [int(field) for field in fields[:8]]
    if label != "cpu" or len(ticks) < 5 or min(ticks) < 0:
        raise ValueError
    mem = {}
    for line in (PROC / "meminfo").read_text("ascii").splitlines():
        name, _, value = line.partition(":")
        if name in {"MemTotal", "MemAvailable"}:
            number, unit = value.split()
            if unit != "kB":
                raise ValueError
            mem[name] = int(number)
    if not 0 <= mem["MemAvailable"] <= mem["MemTotal"]:
        raise ValueError
    cpu = _cgroup_number(str(group / "cpu.stat"), "usage_usec")
    taken = time.monotonic()
    return Snapshot(sum(ticks), ticks[3] + ticks[4], (mem["MemTotal"] - mem["MemAvailable"]) * 1024,
                    cpu, _cgroup_number(str(group / "memory.current")), taken)


def metrics(a: Snapshot, b: Snapshot) -> dict[str, float | None]:
    total, idle = b.ticks - a.ticks, b.idle - a.idle
    seconds = b.taken - a.taken
    cores = None
    if seconds > 0 and a.cpu_usec is not None and b.cpu_usec is not None and 0 <= a.cpu_usec <= b.cpu_usec:
        cores = (b.cpu_usec - a.cpu_usec) / (seconds * 1_000_000)
    return {
        "host_busy_pct": 100 * (total - idle) / total if total > 0 and 0 <= idle <= total else None,
        "host_used_bytes": b.ram,
        "group_cpu_cores": cores,
        "group_memory_bytes": b.memory if b.memory is not None and b.memory >= 0 else None,
    }


def summarize(series: list[float]) -> dict[str, float]:
    if not series:
        return {"valid": 0}
    ordered = sorted(series)
    n = len(series)
    return {"valid": n, "min": ordered[0], "mean": sum(series) / n,
            "p95": ordered[(95 * n - 1) // 100], "max": ordered[-1]}


def collect(group: Path, samples: int, interval: int) -> None:
    previous = snapshot(group)
    values: dict[str, list[float]] = {}
    for index in range(1, samples + 1):
        time.sleep(interval)
        current = snapshot(group)
        row = metrics(previous, current)
        for key, value in row.items():
            series = values.setdefault(key, [])
            if value is not None:
                series.append(value)
        print(json.dumps({"sample": index, "utc": datetime.now(UTC).isoformat(),
                          "seconds": current.taken - previous.taken, **row}), flush=True)
        previous = current
    summary = {key: summarize(series) for key, series in values.items()}
    print(json.dumps({"samples": samples, "summary": summary}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", type=Path, default=Path("."), help="relative to /sys/fs/cgroup")
    parser.add_argument("--samples", type=int, default=60)
    parser.add_argument("--interval", type=int, default=5, help="seconds")
    args = parser.parse_args()
    if args.group.anchor or ".." in args.group.parts:
        parser.error("use a relative cgroup path without parent traversal")
    if not 1 <= args.samples <= 86400 or not 1 <= args.interval <= 3600:
        parser.error("expected 1..86400 samples and 1..3600 seconds")
    try:
        collect(args.group, args.samples, args.interval)
    except (OSError, ValueError, KeyError):
        parser.exit(1, "Cannot read Linux host counters or write samples. Discard this window.\n")


if __name__ == "__main__":
    main()
