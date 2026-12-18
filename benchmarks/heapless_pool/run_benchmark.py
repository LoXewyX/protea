#!/usr/bin/env python3
"""Measure the static array/string pool.

Three comparisons run here:

- single-threaded, locked shared pool versus an unlocked shared pool, which
  isolates the cost of the spinlock on the pre-shard allocator;
- four threads using the per-thread shards, versus four threads that cannot
  identify a static stack and therefore serialize on the shared pool. Both
  perform the same allocation count, so the ratio is the shard speedup.

Temporary standard-library copies carry the modifications (lock removal, or a
zero thread-stack hint); the checked-in runtime is never edited. Every process
is pinned with taskset when the host allows it. Each program reports its own
monotonic interval, so process startup is excluded.

With ``--check`` the run enforces regression floors and exits non-zero when one
fails, which is what CI invokes through ``make bench-pools``. Thresholds are
deliberately loose relative to the reference measurements (about 10.6x shard
speedup and +50% lock overhead) so that slower or noisier hosts do not cause
false failures while a lost shard path or a pathological lock still does.
"""

from __future__ import annotations

import argparse
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = Path(__file__).resolve().parent
DEFAULT_RUNS = 7
WARMUPS = 2
SINGLE_ROUNDS = 2_000_000
THREAD_ROUNDS = 250_000
THREADS = 4
SINGLE_ALLOCATIONS = 2 * SINGLE_ROUNDS
THREADED_ALLOCATIONS = 2 * THREADS * THREAD_ROUNDS

LOCK_BLOCK = """    xor r8d, r8d
.static_alloc_spin:
    mov eax, 1
    xchg eax, [rel array_static_lock]
    test eax, eax
    jz .static_alloc_locked
    pause
    inc r8d
    cmp r8d, 64
    jb .static_alloc_spin
    mov rax, protea_thread_yield
    test rax, rax
    jz .static_alloc_shared
    call rax
    jmp .static_alloc_shared
"""
LOCK_RELEASE = "    mov dword [rel array_static_lock], 0\n"
THREAD_STACK_HINT = "extern protea_thread_stacks:weak\n"
NO_THREAD_STACK_HINT = "%define protea_thread_stacks 0\n"
FORCE_SHARED_HINT = "extern protea_pool_force_shared:weak\n"
FORCE_SHARED_DEFINE = "%define protea_pool_force_shared 1\n"


def available_cpus() -> list[int]:
    try:
        return sorted(os.sched_getaffinity(0))
    except AttributeError:
        return list(range(os.cpu_count() or 1))


def _sibling_cpus(cpu: int) -> set[int]:
    path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {cpu}
    siblings: set[int] = set()
    for part in text.split(","):
        if "-" in part:
            first, last = part.split("-", 1)
            siblings.update(range(int(first), int(last) + 1))
        else:
            siblings.add(int(part))
    return siblings or {cpu}


def benchmark_cpus() -> list[int]:
    """Prefer one logical CPU per physical core.

    The first N logical CPUs are often SMT siblings, which makes four threads
    contend for two cores and understates the shard speedup. Keep the allowed
    order but skip siblings; fall back to logical CPUs when the host has fewer
    than THREADS physical cores.
    """
    cpus = available_cpus()
    physical: list[int] = []
    seen: set[int] = set()
    for cpu in cpus:
        key = min(_sibling_cpus(cpu))
        if key in seen:
            continue
        seen.add(key)
        physical.append(cpu)
    return physical if len(physical) >= THREADS else cpus


def build(source: Path, output: Path, std_path: Path | None = None) -> None:
    command = [
        sys.executable,
        str(ROOT / "proteac.py"),
        str(source),
        "-O2",
        "-o",
        str(output),
    ]
    if std_path is not None:
        command.extend(["--std-path", str(std_path)])
    subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True)


def patched_std(destination: Path, *, unlock: bool = False, shared_only: bool = False) -> None:
    shutil.copytree(ROOT / "stdlib", destination)
    array_asm = destination / "std" / "array" / "array.asm"
    text = array_asm.read_text(encoding="utf-8")
    if unlock:
        if LOCK_BLOCK not in text:
            raise SystemExit("unexpected array.asm lock layout while removing the lock")
        text = text.replace(LOCK_BLOCK, "").replace(LOCK_RELEASE, "")
    if shared_only:
        if THREAD_STACK_HINT not in text:
            raise SystemExit("unexpected array.asm layout while disabling the shards")
        if FORCE_SHARED_HINT not in text:
            raise SystemExit("unexpected array.asm layout while forcing the shared pool")
        text = text.replace(THREAD_STACK_HINT, NO_THREAD_STACK_HINT)
        text = text.replace(FORCE_SHARED_HINT, FORCE_SHARED_DEFINE)
    array_asm.write_text(text, encoding="utf-8")


def run_once(executable: Path, cpus: list[int]) -> list[str]:
    prefix = ["taskset", "-c", ",".join(str(cpu) for cpu in cpus)] if cpus else []
    completed = subprocess.run(
        [*prefix, str(executable)],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )
    fields = completed.stdout.split()
    if not fields:
        raise SystemExit(f"{executable} printed no timing")
    return fields


def elapsed_ms(executable: Path, cpus: list[int]) -> float:
    return int(run_once(executable, cpus)[0]) / 1_000_000


def measure(executable: Path, cpus: list[int], runs: int) -> list[float]:
    for _ in range(WARMUPS):
        elapsed_ms(executable, cpus)
    return [elapsed_ms(executable, cpus) for _ in range(runs)]


def paired_measure(first: Path, second: Path, cpus: list[int], runs: int) -> tuple[list[float], list[float]]:
    first_samples: list[float] = []
    second_samples: list[float] = []
    for index in range(runs):
        order = (first, second) if index % 2 == 0 else (second, first)
        for executable in order:
            elapsed = elapsed_ms(executable, cpus)
            if executable == first:
                first_samples.append(elapsed)
            else:
                second_samples.append(elapsed)
    return first_samples, second_samples


def median_min_max(samples: list[float]) -> tuple[float, float, float]:
    return statistics.median(samples), min(samples), max(samples)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--runs",
        type=int,
        default=DEFAULT_RUNS,
        help=f"measured repetitions per configuration (default {DEFAULT_RUNS})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit non-zero when a regression threshold is violated",
    )
    parser.add_argument(
        "--min-shard-speedup",
        type=float,
        default=3.0,
        help="minimum four-thread shard speedup over the shared pool (default 3.0)",
    )
    parser.add_argument(
        "--max-lock-overhead",
        type=float,
        default=150.0,
        help="maximum uncontended shared-lock overhead in percent (default 150)",
    )
    args = parser.parse_args()
    runs = max(3, args.runs)

    cpus = benchmark_cpus()
    single_cpus = cpus[:1]
    threaded_cpus = cpus[:THREADS]

    with tempfile.TemporaryDirectory(prefix="protea-pool-bench-") as temp:
        work = Path(temp)
        unlocked_std = work / "lib_unlocked"
        shared_std = work / "lib_shared_only"
        single_std = work / "lib_single"
        patched_std(unlocked_std, unlock=True, shared_only=True)
        patched_std(shared_std, shared_only=True)
        patched_std(single_std, shared_only=True)

        single_locked = work / "single_locked"
        single_unlocked = work / "single_unlocked"
        threaded_shards = work / "threaded_shards"
        threaded_shared = work / "threaded_shared"
        build(BENCH / "benchmark_single.p", single_locked, single_std)
        build(BENCH / "benchmark_single.p", single_unlocked, unlocked_std)
        build(BENCH / "benchmark_threads.p", threaded_shards)
        build(BENCH / "benchmark_threads.p", threaded_shared, shared_std)

        checksum = run_once(single_locked, single_cpus)
        if len(checksum) != 2 or int(checksum[1]) != SINGLE_ROUNDS:
            raise SystemExit(f"unexpected single-thread checksum: {checksum}")

        locked_samples, unlocked_samples = paired_measure(single_locked, single_unlocked, single_cpus, runs)
        shard_samples, shared_samples = paired_measure(threaded_shards, threaded_shared, threaded_cpus, runs)

    locked = median_min_max(locked_samples)
    unlocked = median_min_max(unlocked_samples)
    shards = median_min_max(shard_samples)
    shared = median_min_max(shared_samples)

    locked_ns = locked[0] * 1_000_000 / SINGLE_ALLOCATIONS
    unlocked_ns = unlocked[0] * 1_000_000 / SINGLE_ALLOCATIONS
    overhead = (locked[0] - unlocked[0]) / unlocked[0] * 100.0
    shard_rate = THREADED_ALLOCATIONS / (shards[0] / 1000.0)
    shared_rate = THREADED_ALLOCATIONS / (shared[0] / 1000.0)
    speedup = shared[0] / shards[0]

    print("Static array/string pool benchmark")
    print(f"  host CPUs: {len(cpus)}")
    print(f"  pinning: single {single_cpus or 'none'}, four threads {threaded_cpus or 'none'}")
    print(f"  runs: {runs} measured, {WARMUPS} warm-up, consecutive pairs alternate order")
    print()
    print(
        f"  single thread, locked:   {locked[0]:8.2f} ms  "
        f"(min {locked[1]:.2f}, max {locked[2]:.2f})  "
        f"{locked_ns:.2f} ns/allocation"
    )
    print(
        f"  single thread, unlocked: {unlocked[0]:8.2f} ms  "
        f"(min {unlocked[1]:.2f}, max {unlocked[2]:.2f})  "
        f"{unlocked_ns:.2f} ns/allocation"
    )
    print(
        f"  spinlock cost: {overhead:+.1f}% "
        f"({locked_ns - unlocked_ns:+.2f} ns/allocation, "
        f"{SINGLE_ALLOCATIONS} allocations)"
    )
    print()
    print(
        f"  four threads, shards:    {shards[0]:8.2f} ms  "
        f"(min {shards[1]:.2f}, max {shards[2]:.2f})  "
        f"{shard_rate / 1e6:.2f} M allocations/s"
    )
    print(
        f"  four threads, shared:    {shared[0]:8.2f} ms  "
        f"(min {shared[1]:.2f}, max {shared[2]:.2f})  "
        f"{shared_rate / 1e6:.2f} M allocations/s"
    )
    print(f"  shard speedup: {speedup:.2f}x over the shared locked pool ({THREADED_ALLOCATIONS} allocations)")

    if not args.check:
        return 0

    failures: list[str] = []
    if speedup < args.min_shard_speedup:
        failures.append(f"four-thread shard speedup {speedup:.2f}x is below the {args.min_shard_speedup:.2f}x floor")
    if overhead > args.max_lock_overhead:
        failures.append(
            f"uncontended lock overhead {overhead:+.1f}% is above the {args.max_lock_overhead:.1f}% ceiling"
        )
    for failure in failures:
        print(f"  REGRESSION: {failure}")
    print(
        "  regression check: "
        + ("PASS" if not failures else "FAIL")
        + f" (min shard speedup {args.min_shard_speedup:.2f}x, "
        f"max lock overhead {args.max_lock_overhead:.1f}%)"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
