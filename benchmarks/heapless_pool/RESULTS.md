# Heap-free array/string pool benchmark

These runs measure two things about the heap-free pool in `lib/std/array.asm`:
what the spinlock on the shared region costs, and whether per-thread shards
remove the serialization when several threads allocate at once.

## Method

- `benchmark_single.p`: 2,000,000 rounds of `array::new<i64>(2)` plus one
  in-capacity `push`. Each round performs two static-pool allocations (32-byte
  header, 16-byte element block), so the run performs 4,000,000 allocations and
  reserves 96 MiB of the shared 256 MiB pool.
- `benchmark_threads.p`: four threads, 250,000 rounds each, same allocation
  shape (2,000,000 allocations total). Each thread reserves 11.4 MiB, which
  stays inside its 16 MiB per-thread shard.
- The "unlocked" build uses a temporary copy of `lib/` with the spinlock
  acquisition and both release stores removed from the shared path; this
  reproduces the allocator from before the lock was added. The "shared" build
  replaces the weak `protea_thread_stacks` hint with `0`, so no thread maps to
  a shard and every allocation serializes on the shared locked pool. The
  checked-in runtime is never modified, and the runner verifies the
  single-thread checksum.
- The program reports its own `CLOCK_MONOTONIC` interval, so process startup is
  excluded. Processes are pinned with `taskset`: CPU 0 for the single-thread
  runs, CPUs 0-3 for the four-thread runs, matching the repository's
  concurrency workloads. A mask spanning mixed E-cores produced far more
  variance on this host.
- Every run does two warm-ups and seven measured repetitions; consecutive pairs
  alternate order. The tables report the median.

## Results

Host: Linux x86-64, Intel Core Ultra 5 125U (2 P-cores + 8 E-cores, 14 logical
CPUs), 2026-11-16. Two consecutive invocations of the runner:

| Measurement | Run 1 | Run 2 |
|---|---:|---:|
| Single thread, locked (ms) | 53.90 | 54.07 |
| Single thread, unlocked (ms) | 35.72 | 36.03 |
| Locked cost per allocation (ns) | 13.47 | 13.52 |
| Unlocked cost per allocation (ns) | 8.93 | 9.01 |
| Spinlock cost | +50.9% (+4.55 ns) | +50.1% (+4.51 ns) |
| Four threads, shards (ms) | 12.52 | 12.39 |
| Four threads, shared locked (ms) | 132.81 | 133.32 |
| Shard speedup | 10.61x | 10.76x |
| Four-thread shard throughput | 159.8 M allocations/s | 161.4 M allocations/s |

Ranges: single-thread locked 53.11-54.97 ms and 52.88-56.07 ms; unlocked
35.57-37.79 ms and 35.50-37.29 ms; four-thread shards 12.33-13.79 ms and
12.10-13.63 ms; four-thread shared 130.95-135.26 ms and 130.97-135.99 ms.
Medians move by about 0.2 ms between runs.

## Interpretation

- The uncontended shared lock still costs about 4.5 ns per allocation
  (+50% over an ~9 ns allocation). That is one `lock xchg` plus one release
  store on a cache line the allocating thread already owns.
- Four threads with shards perform the same 2,000,000 allocations in ~12.5 ms
  instead of ~133 ms, a 10.6-10.8x increase. Each spawned thread takes its own
  shard on the first allocation and never touches the shared lock, so aggregate
  throughput (160 M allocations/s) exceeds the unlocked single-thread rate
  (~111 M allocations/s): the remaining limit is first-touch page faults and
  memory traffic, not synchronization.
- The main thread, threads that land on stack slots 8-31, and threads whose
  16 MiB shard is exhausted still allocate from the shared locked pool. Shard
  cursors are bump pointers that are not reclaimed when a thread exits, so
  threads that reuse a stack slot consume that slot's shard cumulatively; once
  it fills, they fall back to the shared pool. This matches the bump-only
  design of every other heap-free pool.
- The unlocked four-thread configuration without shards is not measured: it
  hands overlapping blocks to different threads, which is exactly what
  `test_default_heap_free_array_pool_is_thread_safe` detects.

## CI regression gate

`make bench-pools` (run by CI after the test suite and the example check) calls
`run_benchmark.py --check`. The gate uses the same paired medians described
above, so it compares shards against the shared pool on the same host in the
same invocation rather than against these absolute numbers. It fails when:

- the four-thread shard speedup drops below **3x** (reference: ~10.3-10.8x), or
- uncontended shared-lock overhead exceeds **150%** (reference: +47-+51%).

Both thresholds are far looser than the reference measurements so slower or
noisier runners keep passing, while a lost shard path (speedup near 1x) or a
pathological lock still fails. Override them with `--min-shard-speedup`,
`--max-lock-overhead`, and adjust repetitions with `--runs`.

## Reproduce

```sh
python benchmarks/heapless_pool/run_benchmark.py
make bench-pools
```

The script prints the table above and fails if the benchmark checksum is wrong.
Re-run it on the target host before quoting these numbers elsewhere.
