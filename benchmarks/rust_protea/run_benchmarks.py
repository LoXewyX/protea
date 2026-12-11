#!/usr/bin/env python3
"""Build and compare Rust/Protea optimization workloads on Linux x86-64."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TARGET = HERE / "target"
# Suite-to-suite drift came mostly from the same benchmark landing on a
# performance core in one run and an efficiency core in the next, so workloads
# that do not place their own threads are pinned. Multi-threaded workloads need
# room for their workers and get both P-cores (CPUs 0 and 2 on this host).
# Single-threaded ones get a single logical P-core instead of the `0,2` pair:
# the pair let the process migrate between two physical cores (a source of
# run-to-run variance) while the E-core alternative cost up to 2x speed and
# flipped several ratios. SMT-sibling contention (`constant-division` 4.5-7.9 ms,
# up to 16% MAD) remains a measurement issue handled with `--pin 4` or sibling
# isolation, not by giving up the core.
DEFAULT_PIN_CPUS = "0,2"
C_OPT_FLAGS = ("-O3",)
SMT_SIBLINGS_PATH = "/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"
THREAD_SPAWN_MARKERS = (
    "thread::spawn", "thread::join", "thread::pin_cpu", "std::thread",
    "pthread_create", "task::pool", "std::async",
)
WORKLOADS = {
    "tail-recursive-sum": {
        "rust": HERE / "benchmark_tail_recursive_sum.rs",
        "protea": HERE / "benchmark_tail_recursive_sum.p",
        "checksum": 2_341_325_580_707_438_496,
        "description": "1M independent tail-recursive triangular sums with varying 50M..51M inputs",
    },
    "recurrence": {
        "rust": HERE / "benchmark.rs",
        "protea": HERE / "benchmark.p",
        "checksum": 2_852_019_822_306_277_376,
        "description": "4,096 independent 100M-step affine recurrences (Protea uses O(log n) affine exponentiation)",
    },
    "constant-division": {
        "rust": HERE / "benchmark_division.rs",
        "protea": HERE / "benchmark_division.p",
        "checksum": 68_000_000,
        "description": "signed constant division/remainder plus non-inlined function calls",
    },
    "array-range": {
        "rust": HERE / "benchmark_array.rs",
        "protea": HERE / "benchmark_array.p",
        "checksum": 1_963_520_000,
        "description": "repeated fixed-array range traversal and reduction",
    },
    "loop-invariant": {
        "rust": HERE / "benchmark_invariant.rs",
        "protea": HERE / "benchmark_invariant.p",
        "checksum": 1_813_231_650_597_248,
        "description": "loop-invariant scalar arithmetic in a 20M-iteration accumulation loop",
    },
    "function-calls": {
        "rust": HERE / "benchmark_calls.rs",
        "protea": HERE / "benchmark_calls.p",
        "checksum": 5_500_001_730_000_000,
        "description": "10M non-inlined two-argument calls with scalar arithmetic at the call site",
    },
    "common-subexpression": {
        "rust": HERE / "benchmark_cse.rs",
        "protea": HERE / "benchmark_cse.p",
        "checksum": 4_175_310_997_484_872_816,
        "description": "repeated multiply-add subexpression consumed twice per stateful 5M-iteration loop",
    },
    "branching": {
        "rust": HERE / "benchmark_branching.rs",
        "protea": HERE / "benchmark_branching.p",
        "checksum": 7_376_928,
        "description": "branch-heavy scalar loop with bit tests and three hot paths",
    },
    "bitmix": {
        "rust": HERE / "benchmark_bitmix.rs",
        "protea": HERE / "benchmark_bitmix.p",
        "checksum": -7_755_028_274_581_573_727,
        "description": "xorshift-style shifts, XORs, multiplication, and wrapping accumulation",
    },
    "dynamic-array": {
        "rust": HERE / "benchmark_dynamic.rs",
        "protea": HERE / "benchmark_dynamic.p",
        "checksum": 1_999_996_276_224,
        "description": "dynamic-array construction, owned iteration, XOR mixing, and automatic cleanup",
    },
    "slot-table": {
        "rust": HERE / "benchmark_slab_map.rs",
        "protea": HERE / "benchmark_slab.p",
        "checksum": 333_004_398_887,
        "description": "20,000 rounds of spawning 512 entities, reading each one through a stable handle, and despawning them (std::slab vs Rust HashMap)",
    },
    "slot-table-pairs": {
        "rust": HERE / "benchmark_slab_pairs.rs",
        "protea": HERE / "benchmark_slab.p",
        "checksum": 333_004_398_887,
        "description": "Same entity-table churn against the identical generational slot table hand-written in Rust (the design's ceiling)",
    },
    "binary-tree": {
        "rust": HERE / "benchmark_tree.rs",
        "protea": HERE / "benchmark_tree.p",
        "checksum": -5_552_509_426_315_130_416,
        "description": "800 rounds building and recursively summing a 65,535-node fixed-array binary tree (depth 15) entirely on the stack",
    },
    "binary-tree-pool": {
        "rust": HERE / "benchmark_tree.rs",
        "protea": HERE / "benchmark_tree_pool.p",
        "checksum": -5_552_509_426_315_130_416,
        "description": "800 rounds building and summing a 65,535-node binary tree in a reserved struct pool with stable push references",
    },
    "string-concat": {
        "rust": HERE / "benchmark_string_concat.rs",
        "protea": HERE / "benchmark_string_concat.p",
        "checksum": 27_200_113,
        "description": "200,000 UTF-8 string appends into a geometrically grown buffer",
    },
    "string-concat-reserved": {
        "rust": HERE / "benchmark_string_concat_reserved.rs",
        "protea": HERE / "benchmark_string_concat_reserved.p",
        "checksum": 27_200_113,
        "description": "200,000 UTF-8 string appends with equal pre-reserved output capacity",
    },
    "register-pressure": {
        "rust": HERE / "benchmark_register_pressure.rs",
        "protea": HERE / "benchmark_register_pressure.p",
        "checksum": -4_329_707_022_258_827_072,
        "description": "8M-iteration loop with four independent carried states and mixed shifts/XORs",
    },
    "recursive-loop": {
        "rust": HERE / "benchmark_recursive_loop.rs",
        "protea": HERE / "benchmark_recursive_loop.p",
        "checksum": 3_338_033_484_201_498_988,
        "description": "recursive walk whose 8-iteration loop body calls the function again, keeping four carried values live across the call",
    },
    "nqueens": {
        "rust": HERE / "benchmark_nqueens.rs",
        "protea": HERE / "benchmark_nqueens.p",
        "checksum": 365_596,
        "description": "one exhaustive 14x14 N-Queens search with recursive bitmask backtracking (27,358,553 nodes)",
    },
    "tak": {
        "rust": HERE / "benchmark_tak.rs",
        "protea": HERE / "benchmark_tak.p",
        "checksum": 12,
        "description": "Tak(30,22,11): three recursive calls per node plus a tail call, with no memory traffic",
    },
    "ackermann": {
        "rust": HERE / "benchmark_ackermann.rs",
        "protea": HERE / "benchmark_ackermann.p",
        "checksum": 8_189,
        "description": "Ackermann(3,10): nested non-tail recursion with two base cases and no memory traffic",
    },
    "fib": {
        "rust": HERE / "benchmark_fib.rs",
        "protea": HERE / "benchmark_fib.p",
        "checksum": 39_088_169,
        "description": "Fib(38): two non-tail recursive calls per non-base node, keeping the first result live across the second, with no memory traffic",
    },
    "nested-loops": {
        "rust": HERE / "benchmark_nested.rs",
        "protea": HERE / "benchmark_nested.p",
        "checksum": 380_872_878_528,
        "description": "6M-iteration nested scalar loops with two induction variables and mixed arithmetic",
    },
    "nested-loops-low": {
        "rust": HERE / "benchmark_nested.rs",
        "protea": HERE / "benchmark_nested_low.p",
        "args": ["--low"],
        "checksum": 23_773_568,
        "description": "10,000 nested scalar iterations for measuring low-trip-count overhead",
    },
    "threads": {
        "rust": HERE / "benchmark_threads.rs",
        "protea": HERE / "benchmark_threads.p",
        "checksum": 1_024,
        "pin": "0,1,2,3",
        "clock": "monotonic wall clock",
        "description": "1,024 native thread creations, joins, and no-op task bodies",
    },
    "task-pool": {
        "rust": HERE / "benchmark_task_pool.rs",
        "protea": HERE / "benchmark_task_pool.p",
        "checksum": 1_024,
        "clock": "monotonic wall clock",
        "description": "1,024 no-op tasks submitted to a reusable Protea worker pool versus a Rust worker pool",
    },
    "async-spawn": {
        "rust": HERE / "benchmark_async.rs",
        "protea": HERE / "benchmark_async.p",
        "checksum": 1_024,
        "pin": "0,1,2,3",
        "clock": "monotonic wall clock",
        "description": "Protea async facade (currently OS threads) versus Rust std::thread lifecycle",
    },
    "async-await": {
        "rust": HERE / "benchmark_async_await.rs",
        "protea": HERE / "benchmark_async_await.p",
        "c": HERE / "benchmark_async_await.c",
        "checksum": 1_024,
        "pin": "0,1,2,3",
        "clock": "monotonic wall clock",
        "description": "1,024 tasks spawned and awaited through each language's async facility: Protea std::async (OS thread per task), Rust async fn on a std-only executor, and C stackful coroutines over ucontext",
    },
    "channel-mpmc-throughput": {
        "rust": HERE / "benchmark_channel.rs",
        "protea": HERE / "benchmark_channel.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through a generic MPMC channel (Protea channel::new) vs Rust sync_channel (MPSC); apples-to-oranges, see channel-mpsc-throughput for the fair comparison",
    },
    "channel-small-throughput": {
        "rust": HERE / "benchmark_channel_small.rs",
        "protea": HERE / "benchmark_channel_small.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through a bounded channel with a 128-slot ring, whose derived tail publication stride is 32 between the 16 of the 64-slot default and the 64 of the 256-slot workload",
    },
    "channel-medium-throughput": {
        "rust": HERE / "benchmark_channel_medium.rs",
        "protea": HERE / "benchmark_channel_medium.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through a bounded channel with a 256-slot ring, where the derived tail publication stride is 64 and still below its cap",
    },
    "channel-capped-throughput": {
        "rust": HERE / "benchmark_channel_capped.rs",
        "protea": HERE / "benchmark_channel_capped.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through a bounded channel with a 512-slot ring, the smallest capacity whose derived tail publication stride reaches the 128-value cap",
    },
    "channel-large-throughput": {
        "rust": HERE / "benchmark_channel_large.rs",
        "protea": HERE / "benchmark_channel_large.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through a bounded channel with a 4096-slot ring, so the capacity-scaled tail publication stride stays measured",
    },
    "channel-mpmc-roundtrip": {
        "rust": HERE / "benchmark_channel_roundtrip.rs",
        "protea": HERE / "benchmark_channel_roundtrip.p",
        "checksum": 339_998_300_000,
        "description": "200,000 send/receive pairs on one thread; isolates uncontended MPMC lock and ring cost",
    },
    "channel-capacity-1": {
        "rust": HERE / "benchmark_channel_capacity1.rs",
        "protea": HERE / "benchmark_channel_capacity1.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values over a bounded MPMC channel with capacity one; stresses full/empty handoff",
    },
    "channel-mpsc-throughput": {
        "rust": HERE / "benchmark_channel_mpsc.rs",
        "protea": HERE / "benchmark_channel_mpsc.p",
        "checksum": 169_998_300_000,
        "pin": "0,2,3",
        "clock": "monotonic wall clock",
        "description": "200,000 values from two producers to one consumer; uses the specialized single-consumer MPSC receive path",
    },
    "channel-mpsc-generic-control": {
        "rust": HERE / "benchmark_channel_mpsc.rs",
        "protea": HERE / "benchmark_channel_mpsc_generic.p",
        "checksum": 169_998_300_000,
        "pin": "0,2,3",
        "clock": "monotonic wall clock",
        "description": "Same two-producer/one-consumer workload using Protea's general MPMC send/receive API as a same-run control",
    },
    "channel-mpmc-2p2c-throughput": {
        "rust": HERE / "benchmark_channel_mpmc_2p2c.rs",
        "protea": HERE / "benchmark_channel_mpmc_2p2c.p",
        "checksum": 169_998_300_000,
        "pin": "0,1,2,3",
        "clock": "monotonic wall clock",
        "description": "200,000 values through a 64-slot generic MPMC channel with two producers and two consumers; Rust uses a hand-written bounded MPMC ring",
    },
    "channel-mpsc-affinity-p-balanced-mpsc": {
        "rust": HERE / "benchmark_channel_mpsc_affinity_p_balanced.rs",
        "protea": HERE / "benchmark_channel_mpsc_affinity_p_balanced_mpsc.p",
        "checksum": 169_998_300_000,
        "placement": True,
        "clock": "monotonic wall clock",
        "description": "P-core placement: producers on separate physical P-cores; consumer on CPU 1 (SMT sibling of CPU 0); specialized MPSC API",
    },
    "channel-mpsc-affinity-p-balanced-generic": {
        "rust": HERE / "benchmark_channel_mpsc_affinity_p_balanced.rs",
        "protea": HERE / "benchmark_channel_mpsc_affinity_p_balanced_generic.p",
        "checksum": 169_998_300_000,
        "placement": True,
        "clock": "monotonic wall clock",
        "description": "P-core placement: producers on separate physical P-cores; consumer on CPU 1 (SMT sibling of CPU 0); generic MPMC API",
    },
    "channel-mpsc-affinity-p-producers-together-mpsc": {
        "rust": HERE / "benchmark_channel_mpsc_affinity_p_producers_together.rs",
        "protea": HERE / "benchmark_channel_mpsc_affinity_p_producers_together_mpsc.p",
        "checksum": 169_998_300_000,
        "placement": True,
        "clock": "monotonic wall clock",
        "description": "P-core placement: both producers share P-core 0; consumer on P-core 1; specialized MPSC API",
    },
    "channel-mpsc-affinity-p-producers-together-generic": {
        "rust": HERE / "benchmark_channel_mpsc_affinity_p_producers_together.rs",
        "protea": HERE / "benchmark_channel_mpsc_affinity_p_producers_together_generic.p",
        "checksum": 169_998_300_000,
        "placement": True,
        "clock": "monotonic wall clock",
        "description": "P-core placement: both producers share P-core 0; consumer on P-core 1; generic MPMC API",
    },
    "channel-mpsc-affinity-e-distributed-mpsc": {
        "rust": HERE / "benchmark_channel_mpsc_affinity_e_distributed.rs",
        "protea": HERE / "benchmark_channel_mpsc_affinity_e_distributed_mpsc.p",
        "checksum": 169_998_300_000,
        "placement": True,
        "clock": "monotonic wall clock",
        "description": "E-core placement: each worker pinned to a distinct E-core; specialized MPSC API",
    },
    "channel-mpsc-affinity-e-distributed-generic": {
        "rust": HERE / "benchmark_channel_mpsc_affinity_e_distributed.rs",
        "protea": HERE / "benchmark_channel_mpsc_affinity_e_distributed_generic.p",
        "checksum": 169_998_300_000,
        "placement": True,
        "clock": "monotonic wall clock",
        "description": "E-core placement: each worker pinned to a distinct E-core; generic MPMC API",
    },
    "channel-spsc-throughput": {
        "rust": HERE / "benchmark_channel_spsc.rs",
        "protea": HERE / "benchmark_channel_spsc.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through a bounded single-producer/single-consumer channel",
    },
    "channel-spsc-try-throughput": {
        "rust": HERE / "benchmark_channel_spsc_try.rs",
        "protea": HERE / "benchmark_channel_spsc_try.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through a bounded SPSC channel using nonblocking try_send/try_recv spin loops",
    },
    "channel-spsc-custom-ring-throughput": {
        "rust": HERE / "benchmark_channel_spsc_ring.rs",
        "protea": HERE / "benchmark_channel_spsc_ring.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through equivalent bounded SPSC rings; Protea uses close-independent try-send to match Rust's externally managed ring lifetime",
    },
    "channel-spsc-custom-ring-large-throughput": {
        "rust": HERE / "benchmark_channel_spsc_ring_large.rs",
        "protea": HERE / "benchmark_channel_spsc_ring_large.p",
        "checksum": 3_399_999_830_000_000,
        "clock": "monotonic wall clock",
        "description": "20 million values through equivalent bounded SPSC rings; Rust uses a custom Acquire/Release ring and Protea uses close-independent spsc_try_send plus spsc_try_recv",
    },
    "channel-spsc-spin-throughput": {
        "rust": HERE / "benchmark_channel_spsc_ring.rs",
        "protea": HERE / "benchmark_channel_spsc_spin.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values through equivalent busy-waiting SPSC rings; Protea uses close-independent fused spin operations, matching Rust's fixed-count ring lifetime",
    },
    "channel-spsc-spin-large-throughput": {
        "rust": HERE / "benchmark_channel_spsc_spin_large.rs",
        "protea": HERE / "benchmark_channel_spsc_spin_large.p",
        "checksum": 3_399_999_830_000_000,
        "clock": "monotonic wall clock",
        "description": "20 million values through equivalent busy-waiting SPSC rings; compares fused close-independent Protea operations with Rust's cached Acquire/Release ring",
    },
    "channel-spsc-large-throughput": {
        "rust": HERE / "benchmark_channel_spsc_large.rs",
        "protea": HERE / "benchmark_channel_spsc_large.p",
        "checksum": 3_399_999_830_000_000,
        "clock": "monotonic wall clock",
        "description": "20 million scalar values through a bounded SPSC channel",
    },
    "channel-spsc-batch-throughput": {
        "rust": HERE / "benchmark_channel_spsc_batch.rs",
        "protea": HERE / "benchmark_channel_spsc_batch.p",
        "checksum": 107_100_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values transferred 64 at a time through an SPSC ring",
    },
    "channel-spsc-batch-large-throughput": {
        "rust": HERE / "benchmark_channel_spsc_batch_large.rs",
        "protea": HERE / "benchmark_channel_spsc_batch_large.p",
        "checksum": 10_710_000_000,
        "clock": "monotonic wall clock",
        "description": "20 million values transferred in batches of 64 through a four-batch (256-value) SPSC ring",
    },
    "channel-batch-throughput": {
        "rust": HERE / "benchmark_channel_batch.rs",
        "protea": HERE / "benchmark_channel_batch.p",
        "checksum": 339_998_300_000,
        "clock": "monotonic wall clock",
        "description": "200,000 values transferred in batches of 64 through bounded channels",
    },
    "conditionals-if": {
        "rust": HERE / "benchmark_conditionals_if.rs",
        "protea": HERE / "benchmark_conditionals_if.p",
        "checksum": -5_706_370_437_842_960_047,
        "description": "20M-iteration eight-way if/else chain over a data-dependent xorshift selector",
    },
    "conditionals-match-dense": {
        "rust": HERE / "benchmark_conditionals_match_dense.rs",
        "protea": HERE / "benchmark_conditionals_match_dense.p",
        "checksum": -5_706_370_437_842_960_047,
        "description": "same selector and arm values as conditionals-if, expressed as a match over eight contiguous keys",
    },
    "conditionals-match-sparse": {
        "rust": HERE / "benchmark_conditionals_match_sparse.rs",
        "protea": HERE / "benchmark_conditionals_match_sparse.p",
        "checksum": -5_706_370_437_842_960_047,
        "description": "same arm values as conditionals-match-dense with keys 12,500 apart, so no small jump table is possible",
    },
    "loops-while": {
        "rust": HERE / "benchmark_loops_while.rs",
        "protea": HERE / "benchmark_loops_while.p",
        "checksum": -4_011_241_784_611_184_830,
        "description": "100,000 traversals of a 1,024-element array with a loop-carried recurrence, driven by while",
    },
    "loops-for-range": {
        "rust": HERE / "benchmark_loops_for_range.rs",
        "protea": HERE / "benchmark_loops_for_range.p",
        "checksum": -4_011_241_784_611_184_830,
        "description": "same traversal as loops-while, driven by for index in 0..1024",
    },
    "loops-for-in": {
        "rust": HERE / "benchmark_loops_for_in.rs",
        "protea": HERE / "benchmark_loops_for_in.p",
        "checksum": -4_011_241_784_611_184_830,
        "description": "same traversal as loops-while, driven by for value in values",
    },
    "binary-operators": {
        "rust": HERE / "benchmark_binary_ops.rs",
        "protea": HERE / "benchmark_binary_ops.p",
        "checksum": 52_390_972_416,
        "description": "20M-iteration loop mixing modulo, bitwise AND/OR/XOR, and shifts; modulo by powers of two is strength-reduced to bitwise AND",
    },
    "waitgroup-fan-in": {
        "rust": HERE / "benchmark_waitgroup.rs",
        "protea": HERE / "benchmark_waitgroup.p",
        "checksum": 512,
        "pin": "0,1,2,3",
        "clock": "monotonic wall clock",
        "description": "128 four-worker completion fan-ins using Protea waitgroup versus Rust Barrier",
    },
    "sync-mutex-contention": {
        "rust": HERE / "benchmark_sync_mutex.rs",
        "protea": HERE / "benchmark_sync_mutex.p",
        "checksum": 250_000,
        "pin": "0,1,2,3",
        "clock": "monotonic wall clock",
        "description": "250,000 contended lock/increment/unlock rounds on one mutex from four threads plus the main thread",
    },
    "sync-rwlock-readers": {
        "rust": HERE / "benchmark_sync_rwlock.rs",
        "protea": HERE / "benchmark_sync_rwlock.p",
        "checksum": 400_000,
        "pin": "0,1,2,3",
        "clock": "monotonic wall clock",
        "description": "400,000 read-lock/unlock rounds on one shared rwlock from three threads plus the main thread, each summing the guarded value",
    },
    "sync-condvar-handoff": {
        "rust": HERE / "benchmark_sync_condvar.rs",
        "protea": HERE / "benchmark_sync_condvar.p",
        "checksum": 40_000,
        "pin": "0,2",
        "clock": "monotonic wall clock",
        "description": "20,000 mutex-plus-condvar hand-offs ping-ponged between the main thread and one worker",
    },
    "process-spawn-wait": {
        "rust": HERE / "benchmark_process_spawn.rs",
        "protea": HERE / "benchmark_process_spawn.p",
        "checksum": 200,
        "clock": "monotonic wall clock",
        "description": "200 sequential /bin/sh -c true spawn plus wait cycles; both sides pay the same shell exec",
    },
}


def run_checked(command: list[str], *, cwd: Path = ROOT) -> None:
    subprocess.run(command, cwd=cwd, check=True)


def parse_result(stdout: str, language: str) -> tuple[int, int]:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    try:
        if language == "rust":
            values = dict(line.split("=", 1) for line in lines if "=" in line)
            return int(values["elapsed_ns"]), int(values["checksum"])
        if len(lines) < 2:
            raise ValueError("expected two integer output lines")
        return int(lines[-2]), int(lines[-1])
    except (KeyError, ValueError) as exc:
        raise RuntimeError(f"Could not parse {language} output: {stdout!r}") from exc


def taskset_prefix(pin: str | None) -> list[str]:
    return ["taskset", "-c", pin] if pin else []


def parse_cpu_list(text: str) -> list[int]:
    """Expand a kernel CPU list such as '0-3,6' into individual CPU numbers."""
    cpus: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        start, _, end = part.partition("-")
        cpus.extend(range(int(start), int(end or start) + 1))
    return cpus


def smt_siblings(cpu: int) -> set[int]:
    """Logical CPUs sharing ``cpu``'s physical core; empty if unknown."""
    try:
        with open(SMT_SIBLINGS_PATH.format(cpu=cpu), encoding="ascii") as handle:
            return set(parse_cpu_list(handle.read()))
    except (OSError, ValueError):
        return set()


def spawns_threads(config: dict[str, object]) -> bool:
    """Whether any implementation of a workload creates its own threads."""
    for key in ("rust", "protea", "c"):
        if key not in config:
            continue
        try:
            source = Path(config[key]).read_text(encoding="utf-8")
        except OSError:
            continue
        if any(marker in source for marker in THREAD_SPAWN_MARKERS):
            return True
    return False


def smt_free_cpu(allowed: list[int]) -> int | None:
    """First allowed CPU whose physical core is not shared with an SMT sibling."""
    for cpu in allowed:
        if smt_siblings(cpu) == {cpu}:
            return cpu
    return None


def p_core_cpu(allowed: list[int]) -> int | None:
    """First allowed CPU that is a (shared) P-core, for single-threaded speed."""
    for cpu in allowed:
        if len(smt_siblings(cpu)) > 1:
            return cpu
    return allowed[0] if allowed else None


def resolve_pin(args: argparse.Namespace, config: dict[str, object]) -> str | None:
    """CPU list to pin the benchmark process to, or None to leave placement alone."""
    if args.pin == "none":
        return None
    if args.pin != "auto":
        return args.pin
    if "pin" in config:
        return config["pin"]
    if config.get("placement"):
        return None
    allowed = sorted(os.sched_getaffinity(0))
    if not spawns_threads(config):
        # Keep P-core speed (the E-core default cost up to 2x and flipped
        # several ratios). Pin to a single P-core to avoid migration between
        # two physical cores; SMT-sibling contention is a measurement issue,
        # handled with --isolate / --stat, not by giving up the core.
        cpu = p_core_cpu(allowed)
        if cpu is not None:
            return str(cpu)
    requested = [int(cpu) for cpu in DEFAULT_PIN_CPUS.split(",")]
    if all(cpu in allowed for cpu in requested):
        return DEFAULT_PIN_CPUS
    fallback = allowed[:2]
    return ",".join(str(cpu) for cpu in fallback) if fallback else None


@dataclass(frozen=True)
class ProcessMetrics:
    elapsed_ns: int
    checksum: int
    process_ns: int
    cpu_ns: int
    max_rss_kib: int


def _read_vm_hwm_kib(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def run_child(
    command: list[str], *, sample_rss: bool = False
) -> tuple[subprocess.CompletedProcess[str], int, int]:
    """Run a child, returning its output, CPU time, and peak RSS.

    CPU time comes from ``wait4`` and includes every thread. ``ru_maxrss`` is
    not usable directly: a forked child inherits the parent's high-water mark,
    so even ``/bin/true`` reports the runner's resident set. RSS sampling is
    opt-in so timed runs pay no sampler-thread overhead; memory runs enable it
    and read VmHWM from /proc while the child lives.
    """
    baseline_rss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    with tempfile.TemporaryFile(mode="w+") as stdout_file, tempfile.TemporaryFile(
        mode="w+"
    ) as stderr_file:
        process = subprocess.Popen(
            command, text=True, stdout=stdout_file, stderr=stderr_file
        )
        peak = 0
        try:
            if sample_rss:
                # Poll from this thread: a Python sampler thread may not be
                # scheduled before a 1-5 ms benchmark exits, which previously
                # recorded taskset's tiny pre-exec RSS. WNOHANG lets us sample
                # and reap without racing Popen's own wait.
                while True:
                    done, status, usage = os.wait4(process.pid, os.WNOHANG)
                    if done:
                        break
                    peak = max(peak, _read_vm_hwm_kib(process.pid))
                    time.sleep(0.0001)
            else:
                _, status, usage = os.wait4(process.pid, 0)
        except BaseException:
            process.kill()
            process.wait()
            raise
        process.returncode = os.waitstatus_to_exitcode(status)
        stdout_file.seek(0)
        stderr_file.seek(0)
        completed = subprocess.CompletedProcess(
            command, process.returncode, stdout_file.read(), stderr_file.read()
        )
    if completed.returncode != 0:
        raise subprocess.CalledProcessError(
            completed.returncode, command, output=completed.stdout, stderr=completed.stderr
        )
    cpu_ns = int((usage.ru_utime + usage.ru_stime) * 1_000_000_000)
    max_rss_kib = peak if sample_rss and peak else max(
        0, int(usage.ru_maxrss) - baseline_rss_kib
    )
    return completed, cpu_ns, max_rss_kib


def run_once(
    executable: Path, language: str, argv: list[str] | None = None,
    pin: str | None = None,
) -> ProcessMetrics:
    before = time.perf_counter_ns()
    completed, cpu_ns, max_rss_kib = run_child(
        [*taskset_prefix(pin), str(executable), *(argv or [])], sample_rss=False
    )
    process_ns = time.perf_counter_ns() - before
    elapsed_ns, checksum = parse_result(completed.stdout, language)
    return ProcessMetrics(elapsed_ns, checksum, process_ns, cpu_ns, max_rss_kib)


def measure_peak_rss_kib(
    executable: Path, language: str, argv: list[str], pin: str | None = None
) -> tuple[int, int]:
    """Run once and return sampled peak RSS in KiB plus the checksum."""
    completed, _cpu_ns, max_rss_kib = run_child(
        [*taskset_prefix(pin), str(executable), *argv], sample_rss=True
    )
    _elapsed_ns, checksum = parse_result(completed.stdout, language)
    return max_rss_kib, checksum


def summarize(name: str, values: list[int]) -> None:
    median = statistics.median(values)
    mad = statistics.median(abs(value - median) for value in values)
    spread = (100.0 * mad / median) if median else 0.0
    print(
        f"{name:16} median {median / 1_000_000:10.3f} ms  "
        f"min {min(values) / 1_000_000:10.3f} ms  "
        f"max {max(values) / 1_000_000:10.3f} ms  MAD {spread:5.1f}%"
    )


def central_value(values: list[int], stat: str) -> int:
    """Central tendency used for the reported ratio (median, min, or trimmed)."""
    if stat == "min":
        return min(values)
    if stat == "trimmed":
        ordered = sorted(values)
        keep = max(1, int(len(ordered) * 0.8))
        return int(statistics.median(ordered[:keep]))
    return int(statistics.median(values))


@contextmanager
def isolated_siblings(pin: str | None, enabled: bool):
    """Offline the SMT siblings of the pinned CPUs for the duration (needs root)."""
    restored: list[tuple[Path, str]] = []
    if enabled and pin:
        siblings: set[int] = set()
        for cpu in parse_cpu_list(pin):
            siblings |= smt_siblings(cpu) - {cpu}
        for sibling in sorted(siblings):
            path = Path(f"/sys/devices/system/cpu/cpu{sibling}/online")
            try:
                original = path.read_text().strip()
                if original != "0":
                    path.write_text("0")
                    restored.append((path, original))
            except OSError as exc:
                print(f"Warning: could not isolate CPU {sibling}: {exc}", file=sys.stderr)
    try:
        yield
    finally:
        for path, original in restored:
            try:
                path.write_text(original)
            except OSError as exc:
                print(f"Warning: could not restore {path}: {exc}", file=sys.stderr)


def run_workload(
    name: str,
    config: dict[str, object],
    rustc: str,
    cc: str | None,
    args: argparse.Namespace,
) -> tuple[float, float, float, float]:
    rust_source = Path(config["rust"])
    protea_source = Path(config["protea"])
    c_source = Path(config["c"]) if "c" in config else None
    if c_source is not None and cc is None:
        raise SystemExit(f"Missing required tool for {name}: cc (C compiler)")
    expected_checksum = int(config["checksum"])
    run_args = [str(value) for value in config.get("args", [])]
    pin = resolve_pin(args, config)
    rust_exe = TARGET / f"benchmark-{name}-rust"
    protea_exe = TARGET / f"benchmark-{name}-protea"
    c_exe = TARGET / f"benchmark-{name}-c"

    # Protea uses `@` for attributes everywhere (including the Rust reference
    # implementations). rustc only understands `#[...]`, so preprocess the
    # source here, keeping the canonical `@` form in the repository.
    rust_preprocessed = TARGET / f"benchmark-{name}-rust.rs"
    rust_text = rust_source.read_text(encoding="utf-8")
    converted_lines = []
    for line in rust_text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("@"):
            indent = line[:len(line) - len(stripped)]
            newline = "\n" if line.endswith("\n") else ""
            body = stripped.rstrip("\n").rstrip()
            converted_lines.append(f"{indent}#[{body[1:]}]{newline}")
        else:
            converted_lines.append(line)
    rust_preprocessed.write_text("".join(converted_lines), encoding="utf-8")

    print(f"\n=== {name} ===")
    print(str(config["description"]))
    print(f"Process CPU affinity: {pin or 'unmanaged'}")
    print("Building Rust (optimized, x86-64 baseline)...")
    run_checked([
        rustc, "--edition=2021", "-C", "opt-level=3", "-C", "codegen-units=1",
        "-C", "target-cpu=x86-64", "-C", "panic=abort",
        str(rust_preprocessed), "-o", str(rust_exe),
    ])

    print("Building Protea (-O3, x86-64 baseline)...")
    # Most benchmarks use std::thread/std::channel, which need the mmap-backed
    # runtime. Stack-only workloads opt out explicitly.
    protea_command = [
        sys.executable, str(ROOT / "proteac.py"), str(protea_source),
        "-O3", "--cpu", "baseline",
    ]
    if args.std_path is not None:
        protea_command.extend(["--std-path", str(args.std_path)])
    protea_command.extend(["-o", str(protea_exe)])
    run_checked(protea_command)

    if c_source is not None:
        print(f"Building C ({cc} {' '.join(C_OPT_FLAGS)})...")
        run_checked([str(cc), *C_OPT_FLAGS, str(c_source), "-o", str(c_exe)])

    with isolated_siblings(pin, args.isolate):
        executables = [("Rust", rust_exe, "rust"), ("Protea", protea_exe, "protea")]
        if c_source is not None:
            executables.append(("C", c_exe, "c"))
        labels = [label for label, _exe, _language in executables]
        samples: dict[str, list[int]] = {label: [] for label in labels}
        checksums: dict[str, set[int]] = {label: set() for label in labels}
        process_samples: dict[str, list[int]] = {label: [] for label in labels}
        cpu_samples: dict[str, list[int]] = {label: [] for label in labels}
        rss_samples: dict[str, list[int]] = {label: [] for label in labels}

        for _ in range(args.warmups):
            for label, exe, language in executables:
                sample = run_once(exe, language, run_args, pin=pin)
                checksums[label].add(sample.checksum)

        paired_ratios: list[float] = []
        for run_index in range(args.runs):
            order = executables if run_index % 2 == 0 else list(reversed(executables))
            pair: dict[str, int] = {}
            for label, exe, language in order:
                sample = run_once(exe, language, run_args, pin=pin)
                samples[label].append(sample.elapsed_ns)
                process_samples[label].append(sample.process_ns)
                cpu_samples[label].append(sample.cpu_ns)
                checksums[label].add(sample.checksum)
                pair[label] = sample.elapsed_ns
            if pair.get("Rust", 0):
                paired_ratios.append(pair["Protea"] / pair["Rust"])

        for label in labels:
            found = checksums[label]
            if len(found) != 1:
                raise SystemExit(f"Non-deterministic checksum(s) for {name}/{label}: {found}")
            checksum = next(iter(found))
            if checksum != expected_checksum:
                raise SystemExit(
                    f"Checksum mismatch for {name}/{label}: {checksum}, "
                    f"expected={expected_checksum}"
                )

        clock_description = str(config.get("clock", "per-thread CPU clock; excludes scheduler wait"))
        print(f"\nTimed workload ({clock_description}):")
        for label in labels:
            summarize(label, samples[label])
        rust_central = central_value(samples["Rust"], args.stat)
        protea_central = central_value(samples["Protea"], args.stat)
        label = {"median": "medians", "min": "mins", "trimmed": "trimmed medians"}.get(args.stat, "medians")
        if rust_central:
            print(f"Ratio of {label}: {protea_central / rust_central:.3f}x (above 1.0 means Protea took longer)")
            if "C" in samples:
                c_central = central_value(samples["C"], args.stat)
                print(f"Ratio of {label} (C/Rust): {c_central / rust_central:.3f}x (above 1.0 means C took longer)")
        print(f"Median paired ratio: {statistics.median(paired_ratios):.3f}x")

        print("\nWhole-process wall time (includes process startup and output):")
        for label in labels:
            summarize(label, process_samples[label])
        wall_ratio = central_value(process_samples["Protea"], args.stat) / central_value(
            process_samples["Rust"], args.stat
        )
        print(f"Matching checksum: {expected_checksum}")

        # RSS sampling runs after timing so the sampler cannot steal time from
        # the measured workload. One run is always collected; --memory-runs
        # requests more samples.
        for _ in range(1 + args.memory_runs):
            for label, exe, language in executables:
                rss_kib, checksum = measure_peak_rss_kib(exe, language, run_args, pin=pin)
                if checksum != expected_checksum:
                    raise SystemExit(
                        f"Memory-run checksum mismatch for {name}/{label}: {checksum}"
                    )
                rss_samples[label].append(rss_kib)

        print("\nResource usage (whole process; CPU can exceed 100% across threads):")
        for label in labels:
            cpu_percent = statistics.median(
                100.0 * cpu_ns / process_ns
                for cpu_ns, process_ns in zip(cpu_samples[label], process_samples[label])
                if process_ns
            )
            peak_rss_mib = max(rss_samples[label]) / 1024.0
            print(f"{label:16} CPU {cpu_percent:6.1f}%  peak RSS {peak_rss_mib:8.2f} MiB")

        if args.memory_runs:
            print("\nAdditional peak resident memory samples (sampled VmHWM):")
            for label in labels:
                print(
                    f"{label:16} median {statistics.median(rss_samples[label]):8.0f} KiB  "
                    f"min {min(rss_samples[label]):8d} KiB  max {max(rss_samples[label]):8d} KiB"
                )
        rust_cpu_ns = statistics.median(cpu_samples["Rust"])
        protea_cpu_ns = statistics.median(cpu_samples["Protea"])
        cpu_usage_ratio = protea_cpu_ns / rust_cpu_ns if rust_cpu_ns else 1.0
        rust_rss = max(rss_samples["Rust"])
        protea_rss = max(rss_samples["Protea"])
        rss_ratio = protea_rss / rust_rss if rust_rss and protea_rss else 1.0
        return protea_central / rust_central, wall_ratio, cpu_usage_ratio, rss_ratio


def run_ab(
    name: str,
    config: dict[str, object],
    binaries: tuple[Path, Path],
    args: argparse.Namespace,
) -> tuple[float, float]:
    """Time two Protea builds of one workload against each other.

    The Rust binary is not involved: this mode exists to A/B a codegen change
    with the same interleaved, pinned protocol (and the same checksum check),
    so a one- or two-percent change is not buried in session-to-session drift.
    """
    expected_checksum = int(config["checksum"])
    run_args = [str(value) for value in config.get("args", [])]
    pin = resolve_pin(args, config)
    labels = ("A", "B")
    executables = [
        (label, Path(binary), "protea") for label, binary in zip(labels, binaries)
    ]

    print(f"\n=== {name} (A/B) ===")
    print(str(config["description"]))
    print(f"Process CPU affinity: {pin or 'unmanaged'}")
    for label, executable, _ in executables:
        print(f"{label}: {executable}")

    with isolated_siblings(pin, args.isolate):
        samples: dict[str, list[int]] = {label: [] for label in labels}
        process_samples: dict[str, list[int]] = {label: [] for label in labels}
        cpu_samples: dict[str, list[int]] = {label: [] for label in labels}
        rss_samples: dict[str, list[int]] = {label: [] for label in labels}
        checksums: dict[str, set[int]] = {label: set() for label in labels}

        for _ in range(args.warmups):
            for label, executable, language in executables:
                sample = run_once(executable, language, run_args, pin=pin)
                checksums[label].add(sample.checksum)

        paired_ratios: list[float] = []
        for run_index in range(args.runs):
            order = executables if run_index % 2 == 0 else list(reversed(executables))
            pair: dict[str, int] = {}
            for label, executable, language in order:
                sample = run_once(executable, language, run_args, pin=pin)
                samples[label].append(sample.elapsed_ns)
                process_samples[label].append(sample.process_ns)
                cpu_samples[label].append(sample.cpu_ns)
                checksums[label].add(sample.checksum)
                pair[label] = sample.elapsed_ns
            if pair.get("A", 0):
                paired_ratios.append(pair["B"] / pair["A"])

        for label in labels:
            found = checksums[label]
            if len(found) != 1:
                raise SystemExit(f"Non-deterministic checksum(s) for {name}/{label}: {found}")
            checksum = next(iter(found))
            if checksum != expected_checksum:
                raise SystemExit(
                    f"Checksum mismatch for {name}/{label}: {checksum}, "
                    f"expected={expected_checksum}"
                )

        clock_description = str(config.get("clock", "per-thread CPU clock; excludes scheduler wait"))
        print(f"\nTimed workload ({clock_description}):")
        for label in labels:
            summarize(label, samples[label])
        label = {"median": "medians", "min": "mins", "trimmed": "trimmed medians"}.get(
            args.stat, "medians"
        )
        first = central_value(samples["A"], args.stat)
        second = central_value(samples["B"], args.stat)
        ratio = second / first if first else 1.0
        print(f"Ratio of {label} (B/A): {ratio:.3f}x (above 1.0 means B took longer)")
        print(f"Median paired ratio (B/A): {statistics.median(paired_ratios):.3f}x")
        print(f"Matching checksum: {expected_checksum}")
        for _ in range(1 + args.memory_runs):
            for label, executable, language in executables:
                rss_kib, checksum = measure_peak_rss_kib(
                    executable, language, run_args, pin=pin
                )
                if checksum != expected_checksum:
                    raise SystemExit(
                        f"Memory-run checksum mismatch for {name}/{label}: {checksum}"
                    )
                rss_samples[label].append(rss_kib)
        print("\nResource usage (whole process; CPU can exceed 100% across threads):")
        for label in labels:
            cpu_percent = statistics.median(
                100.0 * cpu_ns / process_ns
                for cpu_ns, process_ns in zip(cpu_samples[label], process_samples[label])
                if process_ns
            )
            peak_rss_mib = max(rss_samples[label]) / 1024.0
            print(f"{label:16} CPU {cpu_percent:6.1f}%  peak RSS {peak_rss_mib:8.2f} MiB")

        first_process = central_value(process_samples["A"], args.stat)
        second_process = central_value(process_samples["B"], args.stat)
        wall_ratio = second_process / first_process if first_process else 1.0
        return ratio, wall_ratio


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=11, help="measured runs per executable (default: 11)")
    parser.add_argument("--warmups", type=int, default=3, help="warm-up runs per executable (default: 3)")
    parser.add_argument(
        "--memory-runs", type=int, default=0,
        help="additional peak-RSS runs per executable (default: 0)",
    )
    parser.add_argument(
        "--workload", choices=[*WORKLOADS, "all"], default="recurrence",
        help="benchmark to run; 'all' runs every configured workload",
    )
    parser.add_argument(
        "--std-path", type=Path, default=None,
        help="optional alternate Protea standard-library root (for isolated runtime experiments)",
    )
    parser.add_argument(
        "--pin", default="auto",
        help="CPU list passed to taskset; 'auto' (default) pins single-threaded workloads "
             "to one logical P-core, multi-threaded ones to "
             f"CPUs {DEFAULT_PIN_CPUS}, and 'none' disables pinning",
    )
    parser.add_argument(
        "--stat", choices=["median", "min", "trimmed"], default="min",
        help="central tendency used for the reported ratio: median (default), min "
             "(interference-free, recommended for noisy SMT hosts), or trimmed (drop the "
             "slowest 20%%)",
    )
    parser.add_argument(
        "--ab", nargs=2, type=Path, metavar=("A", "B"), default=None,
        help="skip the Rust build and time two Protea binaries of --workload against "
             "each other, reporting the paired B/A ratio (for A/B-ing a codegen change)",
    )
    parser.add_argument(
        "--isolate", action="store_true",
        help="offline the SMT siblings of the pinned CPUs for the run (requires root); "
             "restores them on exit. Gives P-core speed with E-core-like stability",
    )
    args = parser.parse_args()
    if args.runs < 1 or args.warmups < 0 or args.memory_runs < 0:
        parser.error("--runs must be >= 1; --warmups and --memory-runs must be >= 0")
    if args.ab is not None:
        if args.workload == "all":
            parser.error("--ab times two builds of one workload; pass a specific --workload")
        unavailable = [str(path) for path in args.ab if not path.is_file()]
        if unavailable:
            parser.error("--ab binaries not found: " + ", ".join(unavailable))
    names = list(WORKLOADS) if args.workload == "all" else [args.workload]
    needs_c = any("c" in WORKLOADS[name] for name in names)
    needed_tools = ("taskset",) if args.ab is not None else ("rustc", "nasm", "ld")
    if args.ab is None and needs_c:
        needed_tools = (*needed_tools, "cc")
    tool_paths = {name: shutil.which(name) for name in needed_tools}
    missing = [name for name, path in tool_paths.items() if path is None]
    if missing:
        raise SystemExit(
            "Missing required tools: " + ", ".join(missing) +
            ". Install Rust, NASM, GNU binutils, and a C compiler (cc) before running the benchmark."
        )
    if not (ROOT / "proteac.py").is_file():
        raise SystemExit(f"Protea compiler not found: {ROOT / 'proteac.py'}")
    if args.pin not in ("auto", "none"):
        try:
            selected = [int(cpu) for cpu in args.pin.split(",")]
        except ValueError:
            parser.error("--pin expects a comma-separated CPU list, 'auto', or 'none'")
        unavailable = [cpu for cpu in selected if cpu not in set(os.sched_getaffinity(0))]
        if unavailable:
            parser.error(f"--pin lists CPUs unavailable to this process: {unavailable}")
    if args.pin != "none" and shutil.which("taskset") is None:
        parser.error("--pin requires taskset (util-linux); pass '--pin none' to disable")

    TARGET.mkdir(parents=True, exist_ok=True)
    print(f"Host: {platform.platform()} ({platform.machine()})")
    print(f"Measured runs: {args.runs}; warm-ups: {args.warmups}")
    pin_summary = {
        "none": "disabled",
        "auto": "auto (one logical P-core for single-threaded workloads, "
                f"{DEFAULT_PIN_CPUS} otherwise) except workloads that place their own threads",
    }.get(args.pin, f"CPUs {args.pin}")
    print(f"CPU pinning: {pin_summary}")
    ratios: list[tuple[float, float, float, float]] = []
    for name in names:
        config = WORKLOADS[name]
        if args.ab is not None:
            run_ab(name, config, (args.ab[0], args.ab[1]), args)
            continue
        for key in ("rust", "protea", "c"):
            if key in config and not Path(config[key]).is_file():
                raise SystemExit(f"Benchmark source missing: {config[key]}")
        ratios.append(
            run_workload(name, config, tool_paths["rustc"], tool_paths.get("cc"), args)
        )

    if len(ratios) > 1:
        cpu_geomean = math.exp(sum(math.log(cpu) for cpu, _wall, _cpu_use, _rss in ratios) / len(ratios))
        wall_geomean = math.exp(sum(math.log(wall) for _cpu, wall, _cpu_use, _rss in ratios) / len(ratios))
        cpu_use_geomean = math.exp(
            sum(math.log(cpu_use) for _cpu, _wall, cpu_use, _rss in ratios) / len(ratios)
        )
        rss_geomean = math.exp(
            sum(math.log(rss) for _cpu, _wall, _cpu_use, rss in ratios) / len(ratios)
        )
        cpu_wins = sum(cpu <= 1.0 for cpu, _wall, _cpu_use, _rss in ratios)
        wall_wins = sum(wall <= 1.0 for _cpu, wall, _cpu_use, _rss in ratios)
        print("\nAggregate efficiency (geometric mean; Protea/Rust):")
        print(f"CPU workload ratio: {cpu_geomean:.3f}x ({cpu_wins}/{len(ratios)} workloads <= Rust)")
        print(f"Whole-process ratio: {wall_geomean:.3f}x ({wall_wins}/{len(ratios)} workloads <= Rust)")
        print("\nAggregate resource use (geometric mean; Protea/Rust):")
        print(f"CPU utilization ratio: {cpu_use_geomean:.3f}x")
        print(f"Peak RSS ratio: {rss_geomean:.3f}x")

    print("\nNote: these are targeted microbenchmarks, not a general language ranking.")
    print("MAD is median absolute deviation as a percentage of each median; lower is more stable.")
    print("Resource usage is whole-process CPU time / wall time (can exceed 100%) "
          "and sampled peak RSS (VmHWM; very short runs may under-sample, "
          "with rusage fallback).")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Command failed ({exc.returncode}): {exc.cmd}") from exc
