#!/usr/bin/env python3
"""Report the syscall cost of one Protea/Rust benchmark pair.

``run_benchmarks.py`` answers "how long"; this answers "how much kernel work".
It runs the two binaries that runner already built under ``strace -f -c`` and
prints their tables side by side, followed by the total and futex call counts.

The binaries must exist; run the matching workload once through
``run_benchmarks.py`` first if they are missing.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = Path(__file__).resolve().parent / "target"

# "  12.34   0.001234   123  4567   8 futex" (with -f the global table keeps
# the same layout). The call count is the fourth column.
CALLS_INDEX = 3


def parse_counts(table: str) -> tuple[int, int]:
    total = -1
    futex = -1
    for line in table.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        name = fields[-1]
        try:
            calls = int(fields[CALLS_INDEX])
        except (IndexError, ValueError):
            continue
        if name == "total":
            total = calls
        elif name == "futex":
            futex = calls
    return total, futex


def report(name: str, binary: Path, runs: int) -> tuple[int, int] | None:
    if not binary.exists():
        print(f"{name}: missing {binary}", file=sys.stderr)
        return None
    if shutil.which("strace") is None:
        print("strace is not installed", file=sys.stderr)
        return None
    with tempfile.TemporaryDirectory(prefix="protea-syscalls-") as temp:
        out = Path(temp) / "strace.txt"
        result = subprocess.run(
            ["strace", "-f", "-c", "-o", str(out), str(binary)],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            print(f"{name}: exit {result.returncode}\n{result.stderr}", file=sys.stderr)
            return None
        table = out.read_text(encoding="utf-8", errors="replace")
    total, futex = parse_counts(table)
    if runs > 1:
        print(f"# {name}: first of {runs} runs shown verbatim")
    print(f"--- {name} ---")
    print(table.rstrip())
    print(f"{name}: total={total} futex={futex}\n")
    return total, futex


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workload",
        default="channel-mpmc-throughput",
        help="workload name as printed by run_benchmarks.py (default: %(default)s)",
    )
    parser.add_argument("--runs", type=int, default=1, help="repetitions per side")
    args = parser.parse_args()

    both: dict[str, tuple[int, int]] = {}
    for name in ("protea", "rust"):
        binary = TARGET / f"benchmark-{args.workload}-{name}"
        counts = report(name, binary, args.runs)
        if counts is not None:
            both[name] = counts

    if {"protea", "rust"} <= both.keys():
        protea_total, protea_futex = both["protea"]
        rust_total, rust_futex = both["rust"]
        print(
            f"summary: {protea_total} syscalls ({protea_futex} futex) for Protea "
            f"against {rust_total} ({rust_futex} futex) for Rust"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
