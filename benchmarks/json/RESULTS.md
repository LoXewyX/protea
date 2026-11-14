# Protea std::json throughput

Validation plus typed access on one fixed document: each round calls
`json::valid` once, reads four top-level fields (`string_value`, `i64_value`,
`f64_value`, `bool_value`) and two dotted paths (`string_at`, `i64_at`).
The checksum is `4,460,000` in every build.

- Date: 2026-11-14
- CPU: Intel Core Ultra 5 125U (14 logical CPUs), Linux 7.3.3-1-cachyos
- Workload: 20,000 rounds, one 273-byte document per round
- Build: `./proteac.py benchmarks/json/benchmark.p -O2 -o /tmp/json_bench`
- Final measurements pinned with `taskset -c 0`; the previous and final
  binaries were run interleaved in the same loop.

| Stage | Median | Runs (ms) | Conditions |
|---|---:|---|---|
| Before the optimization pass | 4,304 ms | 4,129 / 4,356 / 4,304 | unpinned, 3 runs |
| Single-pass validation, allocation-free key matching, preallocated strings | 975 ms | 1,666 / 975 / 959 | unpinned, 3 runs; the first includes cold start |
| Previous binary (no direct byte scanning) | 947 ms | 938 / 945 / 956 / 947 / 953 | pinned, interleaved |
| Final `-O2` | 751 ms | 743 / 753 / 751 / 821 / 749 | pinned, interleaved |
| Final `-O3` | 750 ms | 756 / 750 / 747 / 752 / 749 | pinned |

- Overall: 4,304 ms → 751 ms, about **5.7x** (the baseline is unpinned, so
  treat this as the end-to-end scale of the pass).
- Strictly comparable step: the previous binary at 947 ms → 751 ms, about
  **1.26x** for direct byte scanning.
- `-O3` does not improve on `-O2` for this workload.

## What changed

- Top-level field accessors validate the document in the same pass that
  locates the field: `field_span` checks the remaining members and trailing
  whitespace, so they no longer run `valid` a second time.
- Object keys are compared as raw bytes. A key is decoded only when its raw
  length differs and it contains an escape.
- `copy_span`, `decode_string`, `escape`, and `quote` reserve their final
  capacity with `string::new(capacity)` instead of growing byte by byte.
- Scanning loops load bytes through the source pointer after their explicit
  bounds checks instead of calling `byte_at` per byte; `f64` parsing reads
  each digit once.
- Small helpers use `inline fn`; the measured effect of that change alone was
  about 0.7%.

## Reproduce

```sh
./proteac.py benchmarks/json/benchmark.p -O2 -o /tmp/json_bench
taskset -c 0 /tmp/json_bench
```

The output is two lines: the checksum and the elapsed milliseconds.
