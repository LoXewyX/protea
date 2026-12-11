# `std::dict` against `std::map`, C and Rust

`std::map` keeps a JSON document as its live representation: every `set`, `get`
and `remove` validates the whole text and copies it, so a lookup is O(n) in the
member count. `std::dict` is the same idea without the document: an
open-addressing table of string keys to string values, with keys and values
copied into an arena owned by the map, so a lookup is O(1) expected and touches
one slot.

This directory measures both on the same workload, and the table against the
equivalent C and Rust containers.

## Workload

Every program builds N members with keys `k0`..`kN-1`, then runs the same five
phases on the same data:

1. **insert** -- `set(k<i>, "v<i>")` for every key;
2. **lookup** -- read every value back and add its byte length to a checksum;
3. **update** -- `set(k<i>, "value-<i>")`, a longer value for every key;
4. **has** -- test every key for presence;
5. **miss** -- read `m0`..`mN-1`, none of which is present.

`std::map` gets only the insert and lookup rows at 1000 members: with O(n)
operations the rest of the matrix is hours of scanning, and the point is already
made. The C `TextMap` is the same JSON representation without the validation
pass, so it shows what the representation costs by itself.

Keys are formatted into a reused buffer, as in `benchmarks/containers`, and that
cost is measured separately (`keys` rows) so it can be subtracted from the rest.
Rust builds its keys once outside the timed region, like the reused buffer, but
each insertion still clones a `String` and formats its value. `std::dict` and
the C table copy the bytes into preallocated storage instead.

## Build and run

```
./proteac.py benchmarks/dict/benchmark.p -O2 -o /tmp/dict_p
cc -O2 -o /tmp/dict_c benchmarks/dict/benchmark.c
rustc -O -o /tmp/dict_rs benchmarks/dict/benchmark.rs
taskset -c 0 /tmp/dict_p
taskset -c 0 /tmp/dict_c
taskset -c 0 /tmp/dict_rs
```

## Results

ns per operation, median of four runs (the first run of each binary is
discarded as warm-up), pinned to CPU 0, `-O2`. All six programs print the same
checksums, `9780000`, `29445000` and `33889000`, so they do the same work.

| rows | N | insert | lookup | update | has | miss |
|---|---:|---:|---:|---:|---:|---:|
| Protea `std::dict` | 1 000 | 66 | 54 | 72 | 35 | 26 |
| Protea `std::dict` | 10 000 | 72 | 64 | 79 | 43 | 36 |
| Protea `std::dict` | 50 000 | 77 | 74 | 85 | 50 | 35 |
| C table | 1 000 | 25 | 12 | 25 | 12 | 18 |
| C table | 10 000 | 34 | 21 | 33 | 21 | 32 |
| C table | 50 000 | 40 | 22 | 38 | 22 | 40 |
| Rust `HashMap`, FNV | 1 000 | 57 | 7 | 45 | 7 | 3 |
| Rust `HashMap`, FNV | 10 000 | 58 | 8 | 50 | 8 | 5 |
| Rust `HashMap`, FNV | 50 000 | 64 | 12 | 60 | 12 | 11 |
| Rust `HashMap`, SipHash | 1 000 | 59 | 13 | 49 | 14 | 9 |
| Rust `HashMap`, SipHash | 10 000 | 62 | 15 | 55 | 15 | 11 |
| Rust `HashMap`, SipHash | 50 000 | 70 | 21 | 68 | 21 | 18 |
| Protea `std::map` | 1 000 | 20 786 | 38 736 | -- | -- | -- |
| C JSON text map | 1 000 | 3 078 | 3 128 | -- | -- | -- |

Key formatting baseline, included in every row above:

| rows | N | format |
|---|---:|---:|
| Protea | 1 000 / 10 000 / 50 000 | 27 / 27 / 28 |
| C | 1 000 / 10 000 / 50 000 | 10 / 12 / 14 |

### The same workload through the two Protea containers

At 1 000 members, `std::dict` answers a lookup in **54 ns** where `std::map`
takes **38 736 ns**: 717x, because the JSON map scans and validates the
document for every read while the table probes one slot. Inserting the same
1 000 members costs 66 ns each instead of 20 786 ns each (315x), and the gap
grows with N: the JSON map is O(n) per operation, so at 10 000 members a single
`get` costs about 400 µs, while the table stays at 64 ns.

The insert row is also where the old design hurt most: building the JSON map
copies the growing document once per member (O(n^2) bytes in total), so it costs
20.8 ms per 1 000-member map. The table copies each key and value once.

### Against C and Rust

`std::dict` is **2.6x to 4.5x** the C table on the same design and hasher
(insert 66 vs 25 ns, lookup 54 vs 12 ns, `has` 35 vs 12 ns at 1 000 members).
Part of that is the measurement baseline: formatting the key costs 27 ns here
against 10 ns in C, and that is inside every row. Subtracting it, the container
itself costs 39 ns per insert against 15 ns in C, and 8 ns for a `has` probe
against 2 ns.

The remaining gap is in the byte work: C copies keys and values with `memcpy`
and compares them with `memcmp`, which the compiler turns into one or two
wide loads, while `std::dict` copies through `String::push` and compares byte by
byte. `dict` also has no way to hand back a borrowed view, so `get`/`get_into`
copy the value into a `String`; Rust's `HashMap::get` returns `&String` and
never touches the bytes. That is why the Rust lookup row (7-12 ns) is so much
lower even though its insert row (57-64 ns) is close to Protea's, where each
insert allocates.

Rust with SipHash, the default hasher, is 2-3 ns per lookup slower than the same
code with FNV, which is the size of the hash gap and nothing else: at these key
lengths the hasher is a small part of the cost.

### What is left

- `dict` has no `from_json`, so loading a document is still a `std::map` job
  (build there, read here) or a member-by-member loop.
- A `Dict` owns one arena and `remove` does not repack it; churned keys leave
  their bytes behind until `clear`, growth or `free`.
- Values are strings. Numeric payloads need formatting at the call site, which
  is why `std::hashmap` still exists for `i64` values.

## 2026-12-10: hot-path pass

Measured on the current tree on a different host from the table above
(`taskset -c 2`, `-O2`, median of three runs), so only the deltas are
comparable. `find` and `key_equals` now read the hash, key-start and
key-length words directly from the handle instead of calling three region
helpers per probe, `key_equals` is `@nonnull` and compares four bytes per trip,
`hash_string` is `@nonnull`, and the sentinel fixup is folded into `find`.

| `std::dict` | N | insert | lookup | update | has | miss |
|---|---:|---:|---:|---:|---:|---:|
| before | 1 000 | 140 | 106 | 149 | 71 | 48 |
| after | 1 000 | 137 | 93 | 137 | 59 | 47 |
| before | 10 000 | 157 | 128 | 172 | 89 | 68 |
| after | 10 000 | 156 | 112 | 154 | 74 | 70 |
| before | 50 000 | 167 | 143 | 183 | 94 | 61 |
| after | 50 000 | 168 | 123 | 173 | 80 | 61 |

Checksums are unchanged. The table still spends most of a lookup on the call
boundaries and on touching the split hash/key-start/key-length regions; the C
table wins on both.
