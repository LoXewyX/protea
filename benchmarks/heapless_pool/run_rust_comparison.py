#!/usr/bin/env python3
"""Compare the static array/string pool against an equivalent Rust pool.

Both sides use the same layout and workload: a 256 MiB shared bump region,
sixteen 16 MiB shards, a 32-byte array header, two allocations per round, and
the same four-thread split. The Rust source is compiled four times (locked,
unlocked, sharded, forced-shared) so the lock and shard branches disappear at
compile time just as they do in the Protea variants.

Run with ``--runs N``; the default is seven measured repetitions after two
warm-ups, alternating the two languages to reduce drift.
"""
from __future__ import annotations

import argparse
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

BENCH = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH))
import run_benchmark as pool  # noqa: E402

RUST_SOURCE = BENCH / "benchmark_pool.rs"
RUST_FLAGS = [
    "rustc", "--edition=2021", "-C", "opt-level=3", "-C", "codegen-units=1",
    "-C", "target-cpu=x86-64", "-C", "panic=abort", "-A", "static_mut_refs",
]


def build_rust(output: Path, *modes: str) -> None:
    subprocess.run(
        [*RUST_FLAGS, *[f"--cfg={mode}" for mode in modes],
         str(RUST_SOURCE), "-o", str(output)],
        check=True, capture_output=True, text=True,
    )


def stats(samples: list[float]) -> tuple[float, float, float]:
    return statistics.median(samples), min(samples), max(samples)


def line(label: str, protea: list[float], rust: list[float]) -> None:
    p_med, p_min, p_max = stats(protea)
    r_med, r_min, r_max = stats(rust)
    print(
        f"  {label:24} Protea {p_med:8.3f} ms (min {p_min:7.3f})  "
        f"Rust {r_med:8.3f} ms (min {r_min:7.3f})  "
        f"Protea/Rust {p_med / r_med:5.2f}x"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=pool.DEFAULT_RUNS)
    args = parser.parse_args()
    runs = max(3, args.runs)
    cpus = pool.benchmark_cpus()
    single_cpus = cpus[:1]
    threaded_cpus = cpus[:pool.THREADS]

    with tempfile.TemporaryDirectory(prefix="protea-rust-pool-") as temp:
        work = Path(temp)
        std_locked = work / "lib_locked"
        std_unlocked = work / "lib_unlocked"
        std_shared = work / "lib_shared"
        pool.patched_std(std_locked, shared_only=True)
        pool.patched_std(std_unlocked, unlock=True, shared_only=True)
        pool.patched_std(std_shared, shared_only=True)

        p_locked = work / "p_locked"
        p_unlocked = work / "p_unlocked"
        p_shards = work / "p_shards"
        p_shared = work / "p_shared"
        pool.build(BENCH / "benchmark_single.p", p_locked, std_locked)
        pool.build(BENCH / "benchmark_single.p", p_unlocked, std_unlocked)
        pool.build(BENCH / "benchmark_threads.p", p_shards)
        pool.build(BENCH / "benchmark_threads.p", p_shared, std_shared)

        r_locked = work / "r_locked"
        r_unlocked = work / "r_unlocked"
        r_shards = work / "r_shards"
        r_shared = work / "r_shared"
        build_rust(r_locked)
        build_rust(r_unlocked, "pool_unlocked")
        build_rust(r_shards, "pool_threads")
        build_rust(r_shared, "pool_threads", "pool_shared")

        for executable in (p_locked, p_unlocked):
            fields = pool.run_once(executable, single_cpus)
            if len(fields) != 2 or int(fields[1]) != pool.SINGLE_ROUNDS:
                raise SystemExit(f"unexpected Protea checksum: {fields}")
        for executable in (r_locked, r_unlocked):
            fields = pool.run_once(executable, single_cpus)
            if len(fields) != 2 or int(fields[1]) != pool.SINGLE_ROUNDS:
                raise SystemExit(f"unexpected Rust checksum: {fields}")

        locked_p, locked_r = pool.paired_measure(
            p_locked, r_locked, single_cpus, runs
        )
        unlocked_p, unlocked_r = pool.paired_measure(
            p_unlocked, r_unlocked, single_cpus, runs
        )
        shards_p, shards_r = pool.paired_measure(
            p_shards, r_shards, threaded_cpus, runs
        )
        shared_p, shared_r = pool.paired_measure(
            p_shared, r_shared, threaded_cpus, runs
        )

    print("Heap-free pool: Protea vs equivalent Rust implementation")
    print(f"  host CPUs: {len(pool.available_cpus())}  single pin: {single_cpus}  "
          f"threads pin: {threaded_cpus}")
    print(f"  runs: {runs} measured, {pool.WARMUPS} warm-up, alternating order\n")
    line("single, locked", locked_p, locked_r)
    line("single, unlocked", unlocked_p, unlocked_r)
    line("four threads, shards", shards_p, shards_r)
    line("four threads, shared", shared_p, shared_r)

    p_lock = (statistics.median(locked_p) / statistics.median(unlocked_p) - 1) * 100
    r_lock = (statistics.median(locked_r) / statistics.median(unlocked_r) - 1) * 100
    p_speedup = statistics.median(shared_p) / statistics.median(shards_p)
    r_speedup = statistics.median(shared_r) / statistics.median(shards_r)
    print("\n  lock overhead:  "
          f"Protea +{p_lock:5.1f}%  Rust +{r_lock:5.1f}%")
    print("  shard speedup:  "
          f"Protea {p_speedup:5.2f}x  Rust {r_speedup:5.2f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
