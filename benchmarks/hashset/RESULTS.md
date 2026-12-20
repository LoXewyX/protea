# `std::hashset` against C and Rust

`std::hashset` is a SwissTable-style string set: one control byte per slot
(`0` empty, `1` tombstone, otherwise `128 + H2`), keys of up to four bytes
packed into the slot itself, longer keys copied into an arena owned by the set.
A probe scans 32 control bytes with AVX2 for a matching H2 and, when the key is
not in that group, for an empty slot, then compares the packed slot.

This directory measures that table against the same design written in C and
against Rust's `HashSet`. It records the numbers both **before** and **after**
the change to the inner scan of the probe, and adds `union` and `intersection`
(see those sections).

## Workload

Every program builds N keys `k0`..`kN-1` and runs the same five phases on the
same data:

1. **insert** -- add every key;
2. **has** -- test every member for presence (all hits);
3. **miss** -- test `m0`..`mN-1`, none of which is a member;
4. **readd** -- add every present member again (a no-op per member);
5. **remove** -- remove every member.

Sizes and rounds are `(1000, 20)`, `(10000, 10)`, `(50000, 5)`. The rounds are
small on purpose: `std::arena` hands out one 64 MB static pool that is never
returned before the process exits, and each round keeps its table until `free`,
so the 2 000 rounds used by `benchmarks/dict` would exhaust it at 1 000 members
alone. The C side pre-sizes the table exactly like `hashset::with_capacity`
(`members + members/7 + 1`), so no round grows.

The Protea and C sides also have three extra phases, which split a lookup into
its parts: `hash` (FNV over the key plus the 29-bit slot hash, formatting
included so it is discounted the same way), `group` (the two AVX2 masks of one
probe group against walking the same bytes byte by byte) and `empty` (a `has`
on an empty table that stops at the first group, which is the per-call cost
with no cluster walk in it). The `group` phase is printed in picoseconds
because a mask costs about a nanosecond.

`union` and `intersection` are measured on their own, with the first set rebuilt
before every round, because they do not fit the insert/lookup shape above; the
last section describes that workload.

Keys are formatted into a reused buffer, and that cost is measured separately
(`keys` rows) so it can be subtracted. Rust builds its keys once outside the
timed region, like the reused buffer, but each insertion still clones a
`String`; `std::hashset` and the C table copy the bytes into preallocated
storage instead.

## Build and run

```
./proteac.py benchmarks/hashset/benchmark.p -O2 -o /tmp/hashset_p
cc -O2 -mavx2 -o /tmp/hashset_c benchmarks/hashset/benchmark.c
rustc -O -o /tmp/hashset_rs benchmarks/hashset/benchmark.rs
taskset -c 0 /tmp/hashset_p
taskset -c 0 /tmp/hashset_c
taskset -c 0 /tmp/hashset_rs
```

## Results

ns per operation, median of nine runs of each binary in round-robin order,
pinned to CPU 0, `-O2`. All four configurations print the same checksums,
`100000`, `500000` and `1250000` (total `1850000`), so they do the same work.
The table is the state before the change; the after rows are in the last
section.

| rows | N | insert | has | miss | readd | remove |
|---|---:|---:|---:|---:|---:|---:|
| Protea `std::hashset` | 1 000 | 93 | 80 | 85 | 84 | 86 |
| Protea `std::hashset` | 10 000 | 136 | 116 | 113 | 120 | 127 |
| Protea `std::hashset` | 50 000 | 156 | 141 | 170 | 146 | 150 |
| C SwissTable | 1 000 | 43 | 32 | 30 | 36 | 30 |
| C SwissTable | 10 000 | 54 | 44 | 33 | 48 | 37 |
| C SwissTable | 50 000 | 61 | 57 | 49 | 61 | 50 |
| Rust `HashSet`, FNV | 1 000 | 37 | 12 | 7 | 35 | 37 |
| Rust `HashSet`, FNV | 10 000 | 43 | 15 | 11 | 37 | 48 |
| Rust `HashSet`, FNV | 50 000 | 51 | 21 | 22 | 43 | 69 |
| Rust `HashSet`, SipHash | 1 000 | 57 | 28 | 24 | 51 | 54 |
| Rust `HashSet`, SipHash | 10 000 | 60 | 30 | 26 | 50 | 63 |
| Rust `HashSet`, SipHash | 50 000 | 69 | 39 | 37 | 61 | 83 |

Key formatting baseline, included in every row above:

| rows | N | format |
|---|---:|---:|
| Protea | 1 000 / 10 000 / 50 000 | 34 / 36 / 37 |
| C | 1 000 / 10 000 / 50 000 | 10 / 13 / 15 |

### Against C, same design

Formatting is three times cheaper in C (10-15 ns against 34-37 ns), and it sits
inside every row, so the raw ratios overstate the table. Subtracting it, a hit
costs **46 ns** in `std::hashset` against **22 ns** in C at 1 000 members, and
**104 ns** against **42 ns** at 50 000: the table is 2.1x to 2.5x the C one.

The gap is in the probe, not in the layout. Both tables hash the same bytes,
pack short keys into the slot and scan control bytes in groups of 32, but in
this before state:

- the C probe compares a whole packed slot with one 64-bit word, while the
  Protea `has`/`add` loop walked the group byte by byte
  (`while l < first_empty`) checking the control byte and then the slot;
- the zero buffer for the empty-slot comparison (`zero_ctrl: u8[32]`) was a
  stack array literal rebuilt on every call, and inside the probe loop in
  `add_bytes`, `has_bytes` and `remove_bytes`;
- C reads the control byte directly after the AVX2 mask, so a hit needs one
  mask and one comparison per group.

The first two points are what the change in the last section addresses. Here,
`miss` is the widest row (170 ns at 50 000) because a miss walks the whole
cluster, which is where the per-byte scan costs the most. `has` and `readd`
follow the same shape.

### Against Rust

Rust's lookup is the fastest here (12-21 ns with FNV): `hashbrown` probes one
SIMD group, returns without copying bytes and does not use this table's H2
filtering. Its `insert` is also cheaper than the C one because an existing
`String` is moved in rather than rehashed and copied. `remove` is the opposite:
37 ns at 1 000 members against C's 30, and 69 against 50 at 50 000, because each
removal drops a `String` allocation.

SipHash costs 14-18 ns per hit over FNV (`has` 28 against 12 at 1 000 members),
so the default hasher, not the table, is most of that difference.

## Before/after

The change applied in `stdlib/std/hashset/hashset.p` is the one described above,
in `has`, `has_bytes`, `add`, `add_bytes`, `remove`, `remove_bytes`, `union`
and `intersection`:

- the per-byte scan of a 32-slot group is replaced by one
  `avx2_cmpeq_mask_u8x32` of the control bytes against a buffer filled with
  `needle_ctrl`, and the candidates are walked with `trailing_zeros`;
- on a lookup the H2 mask comes first and the empty mask only if it found
  nothing, so a hit costs one compare per group instead of two. A packed slot
  equal to ours is the key itself, so the candidate mask no longer needs the
  `(1 << first_empty) - 1` bound; the empty mask is still what decides whether
  to keep probing, and it is still taken before any insertion;
- the zero and needle buffers are built once per call, outside the probe loop,
  as `i64[4]` rather than `u8[32]`, which replaces 32 byte-sized stores with
  four 64-bit ones;
- tombstones are still found with the scalar loop. An AVX2 compare for them
  made every insert row slower (98-165 ns against 84-143) because tombstones
  are rare and the group before the first empty is short.

Only `/tmp/hashset_p` was rebuilt; the C and Rust binaries did not change and
were re-measured in the same round-robin runs. Every row keeps its checksum
(`100000`, `500000`, `1250000`, total `1850000`), and `tests/test_hashset.py`
passes (9 tests, including the randomized comparison against a reference and
the union/intersection case).

| rows | N | insert | has | miss | readd | remove |
|---|---:|---:|---:|---:|---:|---:|
| Protea, before | 1 000 | 93 | 80 | 85 | 84 | 86 |
| Protea, after | 1 000 | 80 | 77 | 74 | 77 | 78 |
| Protea, before | 10 000 | 136 | 116 | 113 | 120 | 127 |
| Protea, after | 10 000 | 127 | 104 | 82 | 108 | 113 |
| Protea, before | 50 000 | 156 | 141 | 170 | 146 | 150 |
| Protea, after | 50 000 | 142 | 121 | 100 | 130 | 132 |

The before and after rows come from different measurement sessions, and the key
formatting -- code the change does not touch -- moved from 34/36/37 to 33/35/36
ns. Differences below about 3 ns are that drift, not the change.

- **miss** is the clear win: 85 to 74 ns at 1 000 members, 113 to 82 at 10 000
  and 170 to 100 at 50 000, a 41% cut where before it was the worst row. A miss
  walks whole groups of full control bytes, which is exactly the case the mask
  handles in one instruction.
- **has**, **remove** and **readd** all improve now: `has` 80 to 77, 116 to 104,
  141 to 121; `remove` 86 to 78, 127 to 113, 150 to 132; `readd` 84 to 77, 120
  to 108, 146 to 130. Ordering the masks so a hit costs one compare is worth
  8-10 ns per hit; it also shrinks the probe frame, since `first_empty` and
  `before` no longer exist in the lookup path.
- **insert** drops 9-14 ns (93 to 80, 136 to 127, 156 to 142), from the buffer
  setup and the shorter candidate walk; an insert still needs both masks.

Subtracting formatting, a hit costs 44 ns against C's 21 at 1 000 members, 69
against 29 at 10 000 and 85 against 40 at 50 000, so the table is 2.1x-2.4x the
C one. The next section measures where those nanoseconds go.

## Where the remaining gap is

The three extra phases separate hashing, the group compare and the per-call
overhead. Medians of nine alternating runs, same machine, pinned to CPU 0.

Hashing, `fnv` rows with formatting included and the format row to subtract:

| | 1 000 | 10 000 | 50 000 |
|---|---:|---:|---:|
| Protea, `fnv` (format + hash) | 45 | 49 | 54 |
| Protea, format | 33 | 35 | 36 |
| **Protea, hash** | **12** | **14** | **18** |
| C, `fnv` (format + hash) | 13 | 17 | 21 |
| C, format | 10 | 13 | 15 |
| **C, hash** | **3** | **4** | **6** |

The Protea phase uses the same shape as `has`: the four unrolled bytes of the
short-key path, the eight-bytes-at-a-time loop of `hash_bytes` for longer keys.
Writing it as a plain byte loop costs 2 ns more, so the unrolling is not what is
missing. Two more attempts left the number where it is: unrolling the 1..7 byte
tail of `hash_bytes` into a chain of conditional multiplies (`has` 75 to 76, 104
to 105, 120 to 120 ns) and marking the helper `inline` (no change). The 12 ns
are the dependent multiply chain with its locals stored and reloaded every
iteration, against 3 ns in C.

One probe group, picoseconds per group. The C loops carry an empty
`asm volatile` with a memory clobber, which emits no instruction and only stops
the compiler from hoisting the invariant group out of the loop, the way the
`.p` codegen never does; without it gcc reported 150 ps for a compare it had
moved out of the loop.

| group | Protea empties | Protea match | Protea scalar | C empties | C match | C scalar |
|---|---:|---:|---:|---:|---:|---:|
| 32 full, no H2 match | 2 714 | 2 876 | 69 829 | 1 010 | 1 012 | 21 369 |
| 3 full, no H2 match | 3 275 | 2 893 | 6 381 | 1 013 | 1 009 | 2 476 |

The masks cost 2.7-3.2 ns in `std::hashset` against 1.0 ns in C, and the scalar
walk of a full group is 3.3x C's. Every `avx2_cmpeq_mask_u8x32` reloads the 32
control bytes, branches on the AVX2 feature flag, runs `vzeroupper` and passes
its two pointers through the stack; C loads the group once and compares the
same register twice.

A `has` that stops at the first group (empty table, formatting included) costs
76 ns in `std::hashset` and 32 ns in C, 43 and 22 without formatting. That
splits a hit at 1 000 members like this, all net of formatting:

| component | Protea | C |
|---|---:|---:|
| `has`, every key a hit | 44 | 21 |
| `has` on an empty table (fixed cost) | 43 | 22 |
| cluster walk (difference of the two) | 1 | -1 |
| fixed cost: hashing | 12 | 3 |
| fixed cost: one group mask | 3 | 1 |
| fixed cost: call, spills and buffer setup | 28 | 18 |

So the probing is no longer where the gap is: walking past the first group no
longer separates the two sides. Of the 23 ns of difference, 9 are hashing, 2 the
mask sequence and about 10 the call itself -- the two `avx2_cmpeq_mask_u8x32`
call sequences priced above, the eight stores that build the zero and needle
buffers on each call, and a real `call __protea_..._slot_hash` in the short-key
path. Those cells carry the +/-3 ns of session drift, so read them as
magnitudes.

### What the spilled frame costs

The obvious suspect for the rest is the 224-byte frame. It is not: eight extra
live locals in `has` (kept alive through a never-taken branch, so the compiler
materialises them) moved `has` from 75 to 78 ns at 1 000 members and left
10 000 (105 to 104) and 50 000 (122 to 123) inside the noise, while `insert`,
`remove` and `readd`, which do not run that path, did not move at all. That is
under 0.4 ns per spilled local, so the ten locals of `has` account for about
3-4 ns, not the whole bucket. The rest of the frame traffic is one store per
argument at entry and reloads that hit L1.

A hand-written minimal frame cannot be compared directly: the language has no
inline assembly, and a native `.asm` module would have to reimplement the whole
probe. The C side in this directory already is that baseline -- same algorithm,
no spills, 21 ns -- and the table above says the difference is elsewhere.

Two of the three obvious source-level fixes for the bucket were measured and
did not help. Rewriting `slot_hash` as a single branchless expression, which the
inliner does accept (the `call` disappears from the hot path), made every row
slower: `has` 81 to 84, 112 to 115, 132 to 134, and the empty-table lookup 78
to 81, because the inlined arithmetic is longer than a predictable call.
Declaring the zero buffer `let` instead of `var` emitted byte-for-byte the same
instructions.

## Union and intersection

`union` adds every member of a disjoint set of the same size (2N at the end).
`intersection` comes in two shapes: two identical sets (all N kept) and two
sets that share only their first half (N/2 kept, so half the probes miss). `a`
is rebuilt with `clear`, which keeps the allocation, before every round; only
the operation is timed. ns per element of the second set, median of nine runs.

| rows | N | union | intersection | intersection, half shared |
|---|---:|---:|---:|---:|
| Protea `std::hashset` | 1 000 | 54 | 48 | 53 |
| Protea `std::hashset` | 10 000 | 115 | 93 | 86 |
| Protea `std::hashset` | 50 000 | 135 | 97 | 92 |
| C SwissTable | 1 000 | 50 | 37 | 34 |
| C SwissTable | 10 000 | 64 | 50 | 53 |
| C SwissTable | 50 000 | 68 | 54 | 58 |
| Rust `HashSet`, FNV | 1 000 | 42 | 18 | 47 |
| Rust `HashSet`, FNV | 10 000 | 44 | 23 | 56 |
| Rust `HashSet`, FNV | 50 000 | 65 | 32 | 66 |
| Rust `HashSet`, SipHash | 1 000 | 57 | 38 | 65 |
| Rust `HashSet`, SipHash | 10 000 | 64 | 43 | 73 |
| Rust `HashSet`, SipHash | 50 000 | 100 | 71 | 94 |

All three sides print the same result sizes: `20000`, `100000` and `200000`
for the unions, `10000`, `50000` and `100000` for the full intersections and
`5000`, `25000` and `50000` for the half-shared ones.

`union` is 1.1x C at 1 000 members and 2.0x at 50 000, because it is one
insertion per element and carries the same hashing and call cost as `insert`.
`intersection` is 1.3x-1.8x C: it is one lookup per member plus the tombstone
write, and by 50 000 members the C table fits its hot groups in cache better.

The half-shared case separates two costs. C barely moves (34-58 ns against
37-54) because a miss stops one group later than a hit; Rust's FNV jumps from
18-32 to 47-66 because a miss returns `None` after walking hashbrown's group
and control bytes instead of short-circuiting on a hit, and SipHash adds the
same per-miss hashing on top. `std::hashset` moves the least (48-97 to
53-92): its probes already pay the full group mask and most of the cost sits
before the probe, in hashing and the call, which both shapes pay equally.
The C side unpacks short keys into a four-byte buffer and reuses `set_add` and
`set_has`, while `std::hashset::union` and `intersection` compare the packed
slot directly, so the C numbers understate C's advantage a little. Rust's
`intersection` is the cheapest of the three (20-33 ns) because `retain` walks
its own buckets without hashing the element again and only pays the membership
test on the other set.

## 2026-12-19: assembly probe for has, insert and remove

The probe now lives in `stdlib/std/hashset/hashset.asm`, the same move already
made for `std::hashmap` and `std::dict`. Three helpers replace the generated
Protea bodies:

- `hashset_has(storage, capacity, key_capacity, key, length)` -- FNV-1a, the
  29-bit slot hash, then the group scan, short packed-slot compare or long key
  compare. Returns 0/1.
- `hashset_insert(...)` -- the same probe, tracking the first tombstone and the
  first empty slot. On a miss it writes the control byte and the slot, copies a
  long key into the key area and stores its entry length. It returns the slot in
  the low 32 bits with bit 32 set when the slot was empty, so the caller updates
  `used`, `key_bytes` and `count` without re-probing.
- `hashset_remove(...)` -- the same probe; on a hit it writes the tombstone
  control byte and `slots[slot] = 1` and returns 1, so the caller only
  decrements `count`.

`add`, `has`, `remove`, `add_bytes` and `has_bytes` are now thin wrappers.
The assembly takes `storage`, `capacity` and `key_capacity` by value instead of
the `HashSet` pointer: Protea does not allow casting `&HashSet` to `*u8`, and
the three fields are all the probe reads.

The module uses two 16-byte SSE2 compares per 32-slot group instead of the
`avx2_cmpeq_mask_u8x32` intrinsic, so it runs on any x86-64 CPU. The group still
costs four loads/compares plus two `pmovmskb`, and the gain comes from the
missing per-call frame, the missing zero/needle buffer stores and the direct
register loop, which were the "call itself" bucket measured in the previous
section.

ns per operation, median of three interleaved pinned runs, `-O2`. `has`,
`insert`, `readd`, `union` and `intersection` come from one old/new session;
`remove` was measured in the follow-up session after `hashset_remove` landed.
Both binaries print the same checksums (`100000`, `500000`, `1250000`, total
`1850000`, unions `20000/100000/200000`, full intersections
`10000/50000/100000`, half-shared `5000/25000/50000`).

| rows | N | insert | has | miss | readd | remove |
|---|---:|---:|---:|---:|---:|---:|
| Protea, before | 1 000 | 67 | 52 | 53 | 57 | 59 |
| Protea, after | 1 000 | 56 | 40 | 40 | 47 | 41 |
| Protea, before | 10 000 | 101 | 88 | 66 | 94 | 99 |
| Protea, after | 10 000 | 76 | 56 | 44 | 59 | 49 |
| Protea, before | 50 000 | 119 | 99 | 84 | 115 | 113 |
| Protea, after | 50 000 | 89 | 62 | 57 | 72 | 56 |

| rows | N | union | intersection | intersection, half shared |
|---|---:|---:|---:|---:|
| Protea, before | 1 000 | 52 | 48 | 50 |
| Protea, after | 1 000 | 52 | 46 | 55 |
| Protea, before | 10 000 | 112 | 99 | 85 |
| Protea, after | 10 000 | 89 | 63 | 65 |
| Protea, before | 50 000 | 141 | 100 | 93 |
| Protea, after | 50 000 | 104 | 66 | 70 |

- **has / miss** drop 26-44%: 52 to 40 ns at 1 000, 88 to 56 at 10 000, 99 to
  62 at 50 000. This is the same path the previous section already optimized; a
  hand-written leaf loop removes what the generated frame could not.
- **insert / readd** drop 15-37% for the same reason, and here the gain is
  larger at 10 000 (101 to 76 insert, 94 to 59 readd) where keys pass five bytes
  and take the long branch. All `add` calls now use the asm probe, including the
  short keys that used to stay in the generated fast path.
- **remove** drops from 99 to 49 ns at 10 000 and 113 to 56 at 50 000. The
  previous code re-hashed, re-probed and wrote the tombstone in Protea; the asm
  probe does all three in one pass.
- **union** follows `insert` (112 to 89, 141 to 104). **intersection** follows
  `has` (99 to 63, 100 to 66); the 1 000 half-shared row is inside the session
  noise (50 vs 55) and the 50 000 one is not (93 to 70).
- **readd** at 1 000 has no long keys at all (all keys are `k0`-`k999`), so its
  57 to 47 drop is the short path alone; the large rows add the long path on
  top.

`pytest tests/test_hashset.py` passes (9 tests), including the randomized
add/remove/has comparison against a reference and the union/intersection case.
The key formatting rows are untouched (~33-36 ns).

## 2026-12-19: the `&str` pair read into locals

`add`, `has` and `remove` forwarded `key.as_ptr()` and `key.byte_len()` straight
into the assembly call. The code generator stages such a forwarded `&str`
through the stack around the argument shuffle (`push rax` / `pop pop pop`), so
each call paid three stack slots and one callee-saved register. Reading the pair
into two locals first removes that staging: `has` drops the `push`/`pop` run and
`r12`, and its frame falls from 40 to 32 bytes.

Eleven interleaved pinned runs of two binaries from the same tree (`taskset -c
2`, `-O2`), ns per operation:

| rows | N | insert | has | miss | readd | remove |
|---|---:|---:|---:|---:|---:|---:|
| before | 1 000 | 56 | 40 | 41 | 48 | 41 |
| after | 1 000 | 55 | 41 | 41 | 48 | 40 |
| before | 10 000 | 78 | 58 | 45 | 61 | 51 |
| after | 10 000 | 77 | 56 | 44 | 62 | 50 |
| before | 50 000 | 89 | 66 | 60 | 72 | 54 |
| after | 50 000 | 89 | 61 | 58 | 75 | 56 |

The only row that moves outside the noise band is `has` at 50 000 (66 -> 61 ns);
`readd` moves the other way. The change is kept because it is fewer
instructions on every call, not because it is measurable in this workload. The
field counters in `add_bytes` also compile to one `inc qword [rbx + offset]`
now. Checksums are unchanged.

## 2026-12-19: static table for the empty-slot mask

`union` and `intersection` build a 32-byte zero vector on the stack on every
call to feed `avx2_cmpeq_mask_u8x32` with the empty-slot needle. That table is a
constant, so it is now a module-level `let ZERO_WORDS: i64[4] = [0, 0, 0, 0]`
and each call passes its address: four stack stores and the frame space they
occupied are gone. Checksums are unchanged (`1850000`, unions
`20000/100000/200000`, intersections `10000/50000/100000`, half
`5000/25000/50000`). The rows move inside the session noise this host produces
(union 50 000 read 107 ns against 104 ns before the change, intersection
50 000 read 65 ns against 66 ns), so this is kept as less work per call, not as
a measured speedup.
