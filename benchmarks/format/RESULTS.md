# Integer formatting into a string

`out.append_i64(value)` on a warm 64-byte string, 20 000 iterations, pinned to
CPU 0, `-O2`.

| Value | before | after |
|---|---|---|
| `1234567890` (10 digits) | 23 ns | 12 ns |
| `-73` (2 digits) | 7 ns | 7 ns |

The two-digit case is dominated by the call and the capacity check; the
ten-digit case was paying one 64-bit `div` per digit (20-40 cycles each), which
is now one `mul` by the reciprocal `0xCCCCCCCCCCCCCCCD` and a shift. Everything
else about the function is unchanged, including the `INT64_MIN` special case
(`-9223372036854775808` formats correctly and is pinned by
`tests/test_string_io.py`).

# A `Display` body, with and without a literal run

`display.p` times two implementations over 200 000 calls into a warm 96-byte
string, pinned to CPU 0, `-O2`.

| Body | before | after |
|---|---|---|
| `User__fmt` (name, `" ("`, age, `" years old)"`) | 38 ns | 38 ns |
| `Banner__fmt` (four literals in a row, then the count) | 29 ns | 15 ns |

The first body is the one from `examples/display.p`, and it does not move: its
literals are separated by `append_i64`, so there is no run to merge and the
assembly is byte-identical with and without the fold. The second body is what
the pass targets: four consecutive literal appends become one `append_str`, so
the call count drops from five to two and the time with it (1.9x). The win is
the four skipped calls, each with its own capacity check and bounds handling,
not the bytes copied, which are the same.

`stdlib/std/unicode` is the largest run in the tree (14 adjacent literal appends
building the composition table), and every program that imports the module
drops those calls from its startup.

## Reproduce

```
./proteac.py benchmarks/format/benchmark.p -O2 -o /tmp/format_bench
taskset -c 0 /tmp/format_bench
./proteac.py benchmarks/format/display.p -O2 -o /tmp/display_bench
taskset -c 0 /tmp/display_bench
```
