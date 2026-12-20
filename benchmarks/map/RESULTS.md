# `std::map`, `std::hashmap` and `std::btree` against C and Rust

1000 integer members, 20 rounds, pinned to CPU 0, `-O2`, median of nine runs.
Insert grows a fresh container one key at a time, lookup reads every key back,
update overwrites every key, remove deletes every key. Every phase builds its
key strings, so the formatting and allocation of the key are included. The
JSON, hashmap and btree sections run the same four phases on the same keys, so
their columns are directly comparable.

| Operation | ns per operation |
|---|---:|
| insert (absent key) | 1 472 |
| lookup (`get_i64`) | 294 |
| update (present key) | 463 |
| remove | 362 |

Nine runs landed at insert 1 393-1 550, lookup 283-299, update 436-537 and
remove 343-418; the first run of a session is slower while the core ramps, so
the median is used rather than the minimum.

`checksum 9990020` on every run: the values read back over the 20 000 lookups
(499 500 per round, so 9 990 000), plus one per round that finds the map empty
after the removals, so a silently failing `remove` cannot hide.

The two historical sections later in this file describe the changes that got
these numbers down, each measured against an interleaved build of the tree at
the time. Their absolute figures are not reproducible any more -- the map has since
been rewritten and now keeps a member index (`index_ensure`/`index_find`), so
an update or a remove no longer rescans the document -- but the ratios in each
table are what that change bought.

Earlier work made insertion 1.86x faster: `set_raw`/`try_set_raw`/`remove` no
longer validate the map twice. They called `is_map` (one full pass over the
growing document) and then `json::has_key` (a second full pass plus the key
search); `json::field_status` answers "invalid document", "key absent" and "key
present" in a single pass, which is what `add_null` already used.

A map is a canonical JSON object kept as text, so it is a small canonical
container, not a hash table: in the same session `std::hashmap` measures
99/94/95/91 ns for the same four phases, 15x faster to insert and about 3-5x
faster on the other phases. Use `std::hashset` or `std::hashmap` when the
container is an index rather than a document.

## Against C and Rust

`benchmark.c` implements the same canonical JSON object in one buffer and
finds a member with `strstr`; it has neither the validation pass nor the member
index. It also implements `HashMap`, an open-addressing string-to-i64 table
with the same FNV-1a hash, 2048 slots and 3/4 load rule as `std::hashmap`.
`benchmark.rs` has the same `TextMap` over a `String`, a
`HashMap<String, i64, FnvHasher>` with an FNV-1a hasher (Rust's `Hash for str`
also mixes a terminator byte), and `BTreeMap<String, i64>`, the standard ordered
map and the closest standard-library container to `std::btree`. C has no
standard ordered map, so there is no C btree row. All programs format keys into
a reused buffer inside
the timed region and print `checksum 9990020` for every section; the rows below
come from the same nine interleaved runs as the table above.

| Implementation | insert | lookup | update | remove |
|---|---:|---:|---:|---:|
| Protea `std::map` (JSON) | 1 472 | 294 | 463 | 362 |
| Protea `std::hashmap` | 99 | 94 | 95 | 91 |
| Protea `std::btree` | 381 | 313 | 313 | 306 |
| C JSON text map, no validation or index | 1 674 | 1 667 | 1 647 | 148 |
| C hash table, FNV-1a | 33 | 31 | 36 | 32 |
| Rust `TextMap`, no validation or index | 4 661 | 4 645 | 4 637 | 191 |
| Rust `HashMap`, FNV-1a | 59 | 27 | 66 | 52 |
| Rust `BTreeMap<String, i64>` | 335 | 169 | 182 | 135 |

The C text map pays one full document scan per insert, lookup and update, so
all three rows cost about 1.6 us; `std::map` answers a lookup 5.7x faster and an
update 3.6x faster because it keeps a member index, while insertion is nearly a
wash (1.47 us against 1.67 us). Removal is the exception: the benchmark removes
`k0`..`k999` in order, so C's `strstr` always hits the first member and shifts
the shrinking tail, while `std::map` also maintains its index. That row is not
a like-for-like scan comparison.

Rust's `TextMap` is 2.8x the C one on insertion and lookup. Both scan the same
bytes; the difference is `str::find` on a `String` against glibc's `strstr`,
plus `insert_str`/`replace_range` shifting the text. The representation, not
the map, is doing the work.

`std::btree` improved by folding the key comparison into the search: the binary
search now compares the candidate key itself and returns whether it matched, so
`get`, `set` and `remove` no longer pay a second comparison per level, and the
byte comparison runs in a `@nonnull` helper, which drops the per-byte pointer
null checks. Measured on the same nine interleaved runs as everything else, ns
per operation: insert 440 -> 381, lookup 395 -> 313, update 394 -> 313, remove
391 -> 306, with the checksum still `9990020`. Rust's `BTreeMap` remains 1.9x
faster on a lookup because its key comparison is an inlined `memcmp` against
Protea's loop behind a call, and because the arena node walk pays a null check
and a frame slot (`is_leaf`, `node_count`, `key_pointer`) per level.

`BTreeMap` is the fair ordered-map comparison for the JSON column: it needs no
document text, no validation and no member index, so it inserts 4.4x faster,
reads 1.7x faster, updates 2.5x faster and removes 2.7x faster than `std::map`
at 1 000 members. The JSON document is what the remaining cost buys; the text
maps grow linearly with the member count at every operation, while the trees
stay logarithmic.

The hashmap columns remove the document from the comparison. The C table is
the fastest at 31-36 ns; Rust pays key cloning on insert and update (59 and
66 ns) but reads in 27 ns, and Protea costs 91-99 ns across the four phases,
about 3x the C table. That is the same gap `benchmarks/containers` reports:
Protea's per-byte FNV loop and key formatting in `String` cost more than the C
version, while the table itself does the same open-addressing work. The JSON
map is 3-15x slower than the Protea hashmap, which is the price of keeping a
canonical document.

`std::btree` is an order-8 B-tree with byte-wise key comparisons and keys
copied into arena-backed chunks; Rust's `BTreeMap` uses a larger fanout and a
highly tuned node layout. Protea's tree inserts in 440 ns against 335 ns
(1.3x slower), reads in 401 against 169 (2.4x), updates in 412 against 182
(2.3x) and removes in 399 against 135 (3.0x). Against the JSON map the tree
inserts 3.3x faster and updates 1.1x faster, but its O(log n) lookup is 1.4x
slower and its remove 1.1x slower than the map's O(1) index at this size. The
JSON map still wins when the value is the document; the tree wins when the map
is only an ordered index.

## Reproduce

```
./proteac.py benchmarks/map/benchmark.p -O2 -o /tmp/map_bench
cc -O2 -o /tmp/map_bench_c benchmarks/map/benchmark.c
rustc -O -o /tmp/map_bench_rs benchmarks/map/benchmark.rs
taskset -c 0 /tmp/map_bench
taskset -c 0 /tmp/map_bench_c
taskset -c 0 /tmp/map_bench_rs
```

The three commands run the JSON, hashmap and btree sections and print
`insert`, `lookup`, `update` and `remove` in ns per operation for each, plus
`checksum 9990020` in every section. The before/after columns in the historical
sections come from builds of the tree at the time those changes landed, which
the current tree no longer contains.

## `{key: value}` literals

A map literal is a declaration initializer:

```
var person: String = {name: "ada", age: 36, developer: true};
```

When every value is a constant, the compiler renders the whole object to one
compact JSON text and the declaration becomes one copy of that text; the member
index is built on the first lookup or mutation that needs it -- no `set` call
and no per-member validation of a growing document. A literal that mentions a
runtime value keeps the old lowering (`map::new()` plus one `map::set` per
member), because the text has to be assembled at run time.

`benchmarks/map/literal.p` builds the same twelve members three ways, 2 000
maps each, pinned, `-O2`, median of ten runs:

| How the map is built | ns per map |
|---|---:|
| `{...}` literal, all values constant | **360** |
| `map::new()` + twelve `map::set` calls | 18 500 |
| `{...}` literal with one runtime value | 19 100 |

The literal is about 51x faster than the same members inserted one at a time.
The gap is the twelve per-member calls: each `set` builds the member, validates
the whole document it is about to grow (so n insertions scan O(n^2) bytes) and
maintains the index, while the literal is copied once. `Map` is arena-backed
and `arena::free` returns the top block, so `map::free` (which releases entries,
then buckets, then text) lets the next map reuse the space; a bare
`map::new()` + `map::free()` measures ~130 ns/map, down from ~1 000 before the
empty-map path stopped initializing the index twice, reserving entries eagerly
and leaving every block allocated until exit. That is ~650 instructions and
177 core cycles per map, and 25 000 create/free pairs now take 71 page faults
instead of 1 926 because the arena reuses the same pages. The 60 ns this table reported
before the member-index rewrite is now about 6x away rather than 150x: the
literal allocates only its text block.

The index of a literal is lazy, so one construction-only pass does not pay for
it. Reading the twelve members back once (`m["id"]` through `m["rate"]`) builds
the index on the first read and measures ~7.6 µs/map including the build,
against ~360 ns for construction alone. The third row is the fallback, and it exists to
keep the comparison honest: one variable is enough to lose the constant path.

The text is byte-identical to what the `set` calls produce (`{"id":1,...}`), so
a literal-derived map is an ordinary map -- `set`, `remove`, `json::i64_value`
and the dotted path readers all work on it. Keys may be identifiers or quoted
strings; a key is escaped as JSON, and `null`, `true`, `false`, integers,
fractions and negative numbers are accepted as constant values.

```
./proteac.py benchmarks/map/literal.p -O2 -o /tmp/map_literal
taskset -c 0 /tmp/map_literal
```

# In-place replacement and removal (2026-12-05)

`set_raw`, `try_set_raw` and `remove` used to rebuild the whole object for an
existing key: `rebuild_set`/`rebuild_remove` parsed the document again and
appended every member into a fresh `String`. `json::field_bounds` now returns
the value span from the single validating pass the map already ran, and the map
copies the text before and after that span (`replace_span`), or around the
member and one separator (`remove_span`). Keys are never re-encoded, other
members are copied byte for byte, and the temporary copy is freed instead of
leaking (the rebuild paths leaked one full document copy per update).

Same 1 000-member map, same program, interleaved builds of the same tree,
pinned to CPU 0, `-O2`, per operation, as measured when the change landed:

| Operation | before | after |
|---|---:|---:|
| insert (absent key) | ~22 000 ns | ~22 000 ns |
| lookup (`has`/`get`) | 45 489 ns | 42 957 ns |
| update (present key) | 304 119 ns | **46 321 ns** (6.6x) |
| remove | 158 863 ns | **21 498 ns** (7.4x) |

At that point the remaining cost was the validating scan (`field_bounds` alone
measured ~41 000 ns on the full document), which this change did not touch.
Today that scan is gone from the mutation path -- the member index answers the
same question -- and the current figures at the top of this file are 463 ns for
an update and 362 ns for a remove.

## Reproduce

```
./proteac.py benchmarks/map/benchmark.p -O2 -o /tmp/map_bench
taskset -c 0 /tmp/map_bench
```

The JSON phases still run in `benchmarks/map/benchmark.p`, which now also runs
the hashmap and btree sections; every `checksum` line must read `9990020`.

## 2026-12-19: Protea `std::hashmap` after the assembly probe

The hashmap row in the table above (99/94/95/91) predates the assembly probe in
`stdlib/std/hashmap/hashmap.asm`. A fresh build of the same benchmark, three
pinned `-O2` runs, now prints `hashmap insert 62 ns/op, lookup 61 ns/op,
update 69 ns/op, remove 61 ns/op` with the same `checksum 9990020` (medians:
62/62/69/62). The C and Rust rows were not measured in that session, so only the
Protea row should be compared this way; the A/B is in
`benchmarks/containers/RESULTS.md`.

## 2026-12-19: field counters as one memory update

`ref.field += 1` used to stage the address, load, add and store back through a
temporary; the new codegen fold emits `inc qword [reg + offset]`. A whole-program
`perf stat -e instructions:u` on the same binary pair (same source, two
compiler revisions) reads **551 489 314 -> 543 387 007** (-1.5%). Twelve
alternating pinned runs of each binary put every `json`, `hashmap` and `btree`
row inside the run-to-run scatter of this host (+/- 2-5%, with the sign of the
small deltas flipping when the run order is reversed), so no row is claimed as
faster. `std::hashmap` reads 62/62/69/64 ns and the checksum is still `9990020`.

## 2026-12-19: inlining the `inline fn` getters that take a reference

`std::map` keeps its entry words behind `map: &Map`, and every access went
through a helper such as `entry_word(map, entry, 2)`. Those helpers were
declared `inline fn`, but the inliner only accepted scalar parameters, so each
probe built a frame and reloaded the handle from the stack. The inliner now
accepts a reference parameter when the body is one expression of pure loads
(`docs/codegen-audit.md`, 14), and every `entry_*`/`bucket_word` call in this
benchmark is gone: the getters expand to `mov`/`lea` plus the index arithmetic.

Same source, two compiler revisions of the same tree, pinned to one core, five
alternating runs (`-O2`); every `checksum` line is still `9990020`:

| Phase | before | after |
|---|---:|---:|
| `json insert` | 1 423 | 1 410 |
| `json lookup` | 218 | 204 |
| `json update` | 380 | 360 |
| `json remove` | 306 | 266 |

ns per operation, median of five. A whole-program
`perf stat -e instructions:u` pair reads **549 303 299 -> 532 054 833**
(-2.5%). The `hashmap` and `btree` rows do not move: `std::hashmap` probes
through assembly, and `btree` has no `inline fn` getters left to expand.
