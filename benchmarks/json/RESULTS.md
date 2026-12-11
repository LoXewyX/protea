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

# Parsing once and reading many times

`parse` indexes every value in one pass; the `*_in` accessors resolve a dotted
path against that index instead of validating and scanning the document again.
Same 273-byte document and the same six reads per round as above, pinned to
CPU 0, `-O2`, 20 000 rounds:

| Phase | Time |
|---|---|
| Six re-parsing reads per round (the `*_value`/`*_at` accessors) | 169 ms |
| Six reads against one index (`*_in`) | 19 ms |
| Building the index for the document (`parse` + `release`) | 3 082 ns |

That is 8.8x for the read phase, and the 3.1 us index pays for itself after the
second round of six reads. The benchmark prints the checksum first (identical
for both phases, `8 952 000`), then the three timings in ms, ms and ns.

The absolute numbers in the first table above are from an older run of the same
file; what matters here is that both phases read the same values from the same
document in the same process.

# Path access without a per-segment allocation (2026-12-05)

`path_span` copied every dotted-path segment into a new `String` only to hand
it to `object_member`, so each `json::i64_at(document, "user.name")` allocated
once per segment. `object_member` now takes a key pointer and length and
compares the member bytes in place, with `bytes_equal` for escaped keys, and
the path access allocates nothing. Same benchmark, same six reads per round,
interleaved builds of the same tree, pinned to CPU 0, `-O2`, 20 000 rounds:

| Phase | before | after |
|---|---|---|
| Six re-parsing reads per round | 184-188 ms | 178-182 ms |
| Six reads against one index | 18-19 ms | 18-19 ms |
| Building the index | 2 830-2 985 ns | 2 830-2 985 ns |

The checksum is `8 952 000` on both builds. The improvement is ~2.2%, which is
what the removed allocations are worth here; the scanner itself is unchanged.

# One validation per read and a non-recursive validator (2026-12-05)

`lookup_span` validated the document and then `path_span` walked it with
`scan_value`, which validated every value it skipped, so a dotted read paid two
full validations. Two changes:

- the validator is now one iterative function (`scan_value_flat`) that keeps the
  container stack in a bitmask instead of recursing through
  `scan_value`/`scan_object`/`scan_array`;
- `path_span` runs after `lookup_span`, so its `object_member`/`array_element`
  skip values with `skip_value` (balanced brackets and string ends only) instead
  of re-validating them.

Same 273-byte document, 20 000 rounds of a single accessor, pinned to CPU 0,
`-O2`, interleaved builds of the same tree:

| Accessor | before | after |
|---|---:|---:|
| `string_value("name")` | 20 ms | 17 ms |
| `i64_value("age")` | 19 ms | 18 ms |
| `f64_value("score")` | 19 ms | 18 ms |
| `bool_value("active")` | 20 ms | 18 ms |
| `string_at("user.roles.1")` | 42 ms | 35 ms |
| `i64_at("stats.values.1")` | 49 ms | 37 ms |

Top-level reads stay within one validation, so they only gain the cheaper
scanner (~10-15%); dotted reads lose the second full pass and gain ~17-24%.
`benchmarks/json/benchmark.p` (validation plus six reads per round) goes from
178 ms to 174 ms with the same checksum, and building the `Parsed` index goes
from 3 090 ns to 2 969 ns per document.

Correctness: the flat validator was checked against Python's `json` module on
1 500 randomly generated documents (structured documents with one inserted
character, plus random token strings), with no mismatch; `tests/test_json.py`
covers the grammar, escapes, depth limit, trailing content and the indexed
reads.
