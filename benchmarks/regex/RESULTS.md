# std::regex matching paths

A 70-byte pattern (`[a-z]+ ` × 9 then `[0-9]+`, ten classes) against a 49-byte
text that matches it, 2000 matches per row, pinned to CPU 0, `-O2`, median of
three runs.

| Path | ns per match |
|---|---|
| `is_match(text, pattern)` — compiles per call | 35 600 |
| `compile` once + `matches(handle, text)` | 9 100 |
| `compile` once + `find(handle, text)` | 12 400 |
| `let re = /pattern/;` + `matches(&re, text)` | 9 000 |
| `search(text, pattern)` — compiles per call | 38 900 |

Reusing a compiled handle is 3.9x faster than recompiling: the NFA build
(parsing, six growable arrays, a 256-word class mask per class) is about three
quarters of the call.

`matches`/`find` allocate nothing at all — the automaton and the matcher's
scratch set live in one arena block sized at compile time. A `/pattern/`
literal evaluates to `regex::literal("pattern")`, which caches the handle per
pattern pointer, so evaluating the literal again costs a table probe (~100 ns,
inside the noise of the row above) and parses nothing.

Three limits worth knowing:

- Per-call compilation is also what made the old path unusable in a loop. 2000
  `is_match` calls of this pattern exhausted the array pool; the failing `push`
  left the array short and the next `class_masks[base + b]` store hit the bounds
  check and exited 101. A handle allocates once.
- `find` and `matches` share the scratch space stored in the handle, so a
  handle is not reentrant and must not be used from two threads at once.
- The literal cache is module state with 8 slots; a ninth distinct pattern in
  one program is compiled on every evaluation instead of being cached. Do not
  `free` a literal handle — its arena belongs to the cache.

## Reproduce

```
./proteac.py benchmarks/regex/benchmark.p -O2 -o /tmp/regex_bench
taskset -c 0 /tmp/regex_bench
```
