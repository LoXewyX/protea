# Heap-free array/string pool benchmark

These runs measure two things about the heap-free pool in `stdlib/std/array.asm`:
what the spinlock on the shared region costs, and whether per-thread shards
remove the serialization when several threads allocate at once. A Rust
implementation with the same layout and workload is included so the absolute
numbers and the shard speedup can be compared across languages.

## Method

- `benchmark_single.p`: 2,000,000 rounds of `array::new<i64>(2)` plus one
  in-capacity `push`. Each round performs two static-pool allocations (32-byte
  header, 16-byte element block), so the run performs 4,000,000 allocations and
  reserves 96 MiB of the shared 256 MiB pool.
- `benchmark_threads.p`: four threads, 250,000 rounds each, same allocation
  shape (2,000,000 allocations total). Each thread reserves 11.4 MiB, which
  stays inside its 16 MiB per-thread shard.
- `benchmark_pool.rs` mirrors the same data structure rather than using `Vec`
  or the system allocator: 256 MiB shared region, sixteen 16 MiB shards, the
  same 32-byte header, two allocations per round, a spinlock around the shared
  cursor, and one `push`. It is compiled in four modes (locked, unlocked,
  sharded, forced-shared) so the branches disappear exactly as in the Protea
  variants.
- The "unlocked" Protea build uses a temporary copy of `stdlib/` with the spinlock
  acquisition and both release stores removed from the shared path. The
  "shared" build replaces the weak `protea_thread_stacks` hint with `0`, so no
  thread maps to a shard and every allocation serializes on the shared locked
  pool. The checked-in runtime is never modified, and the runner verifies the
  single-thread checksum.
- The program reports its own `CLOCK_MONOTONIC` interval, so process startup is
  excluded. Processes are pinned with `taskset`: CPU 0 for the single-thread
  runs, CPUs 0-3 for the four-thread runs, matching the repository's
  concurrency workloads. A mask spanning mixed E-cores produced far more
  variance on this host.
- Every run does two warm-ups and seven or nine measured repetitions;
  consecutive pairs alternate language order. The tables report the median.

## Results

Host: Linux x86-64, Intel Core Ultra 5 125U (2 P-cores + 8 E-cores, 14 logical
CPUs), 2026-12-01. The gate column is one `make bench-pools` run; the comparison
column is a nine-run invocation of `run_rust_comparison.py`.

| Measurement | Gate run | Comparison run |
|---|---:|---:|
| Single thread, locked (ms) | 56.70 | 56.42 |
| Single thread, unlocked (ms) | 46.29 | 45.57 |
| Locked cost per allocation (ns) | 14.17 | 14.11 |
| Unlocked cost per allocation (ns) | 11.57 | 11.39 |
| Spinlock cost | +22.5% (+2.60 ns) | +23.8% (+2.71 ns) |
| Four threads, shards (ms) | 16.48 | 15.81 |
| Four threads, shared locked (ms) | 150.69 | 142.50 |
| Shard speedup | 9.15x | 9.01x |
| Four-thread shard throughput | 121.4 M allocations/s | 126.5 M allocations/s |

### Equivalent Rust implementation

Nine measured repetitions, same pinning and alternating order:

| Measurement | Protea | Rust | Protea/Rust |
|---|---:|---:|---:|
| Single thread, locked (ms) | 56.42 | 52.96 | 1.07x |
| Single thread, unlocked (ms) | 45.57 | 33.36 | 1.37x |
| Lock cost per allocation (ns) | 2.71 | 4.90 | 0.55x |
| Four threads, shards (ms) | 15.81 | 7.01 | 2.26x |
| Four threads, shared locked (ms) | 142.50 | 132.75 | 1.07x |
| Spinlock overhead | +23.8% | +58.7% | — |
| Shard speedup | 9.01x | 18.94x | — |
| Shard throughput | 126.5 M/s | 285.3 M/s | 0.44x |

## Interpretation

- The spinlock itself is cheap in Protea: about 2.6-2.7 ns per allocation,
  or +22-24% over the unlocked shared path. Rust's `AtomicBool` swap/release
  pair costs about 4.9 ns per allocation (+58.7%). Protea's lower percentage
  comes from a slower unlocked baseline, not from a slower lock.
- Protea has **not** matched Rust on the sharded path. Four sharded threads
  complete the same 2,000,000 allocations in ~15.8 ms against ~7.0 ms for Rust,
  so Protea is 2.26x slower; its internal shard speedup is 9.0x against 19.0x
  for Rust. Single-thread locked and forced-shared runs are much closer (1.07x),
  so the remaining gap is concentrated in per-thread allocation throughput.
- The largest avoidable cost was diagnostic accounting, not the allocator:
  every constructor used to execute `lock inc qword [array_allocations]`,
  serializing all threads on one cache line even when they allocated from
  different shards. The current runtime accounts a thread on a padded
  per-shard counter (with a main-thread counter and a locked fallback for
  threads without a shard), and `allocation_count()`/`growth_count()` sum the
  slots. This moved four-thread shards from ~46 ms to ~16 ms and the speedup
  from ~3.5x to ~9.0x while keeping the counters exact in the single-thread
  tests.
- The remaining difference is real runtime/codegen work. Protea still calls
  `array_static_alloc` twice per round, performs the weak-symbol/RSP shard
  lookup on each call, updates counters, and emits an `array_free` call when
  the loop-local array is dropped (the runtime free is a no-op, but the call
  remains). The Rust counterpart passes the shard index directly and has no
  destructor. Removing the counter calls alone lowers Protea to ~12.5 ms, still
  above Rust, so the gap is not only instrumentation.
- The main thread, threads that land on stack slots 8-31, and threads whose
  16 MiB shard is exhausted still allocate from the shared locked pool. Shard
  cursors are bump pointers that are not reclaimed when a thread exits, so
  threads that reuse a stack slot consume that slot's shard cumulatively; once
  it fills, they fall back to the shared pool. This matches the bump-only
  design of every other heap-free pool.
- The unlocked four-thread configuration without shards is not measured: it
  hands overlapping blocks to different threads, which is exactly what
  `test_array_pool_is_thread_safe` detects.

## CI regression gate

`make bench-pools` (run by CI after the test suite and the example check) calls
`run_benchmark.py --check`. The gate uses paired medians, so it compares shards
against the shared pool on the same host in the same invocation rather than
against these absolute numbers. It fails when:

- the four-thread shard speedup drops below **3x** (current reference: ~9x), or
- uncontended shared-lock overhead exceeds **150%** (current reference:
  +22-24%).

Both thresholds are far looser than the current measurements so slower or
noisier runners keep passing, while a lost shard path (speedup near 1x) or a
pathological lock still fails. Override them with `--min-shard-speedup`,
`--max-lock-overhead`, and adjust repetitions with `--runs`.

## Reproduce

```sh
python benchmarks/heapless_pool/run_benchmark.py
python benchmarks/heapless_pool/run_rust_comparison.py
make bench-pools
```

The scripts print the tables above and fail if a checksum is wrong. Re-run them
on the target host before quoting these numbers elsewhere.
