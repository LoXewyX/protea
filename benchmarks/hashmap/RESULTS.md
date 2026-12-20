# std::map versus std::hashmap

Both containers hold the same N keys (decimal strings `k0..kN-1`, built into a
reused buffer so the formatting cost is identical and included in every row)
and run the same four phases: insert every key, read every key back, overwrite
every key, remove every key. `-O2`, 5 rounds per size, pinned to CPU 0, median
of five interleaved runs.

| Container | Members | insert | lookup | update | remove |
|---|---:|---:|---:|---:|---:|
| `std::map` | 1 000 | 1 491 ns | 190 ns | 365 ns | 268 ns |
| `std::hashmap` | 1 000 | 101 ns | 94 ns | 92 ns | 94 ns |
| `std::hashmap` | 10 000 | 113 ns | 112 ns | 109 ns | 110 ns |
| `std::hashmap` | 50 000 | 149 ns | 144 ns | 133 ns | 128 ns |

`std::hashmap` keeps the table itself as the representation (open addressing,
3/4 load factor, keys packed into one arena allocation), so its cost is nearly
flat from 1 000 to 10 000 members and the growth to 50 000 is memory latency,
not extra work per operation. `std::map` is a JSON document that keeps the
members inline: at 1 000 members an insert costs ~15x the hash map's, an update
~4x, a remove ~3x and a read ~2x, and those grow with the document.

Earlier versions of the table above recorded 40 ns per operation for
`std::hashmap` and 22-47 000 ns for `std::map` at 1 000 members. Those rows
describe implementations that are no longer in the tree (the current
`std::map` replaces member text in place instead of re-serializing, and the
current `std::hashmap` is a different file), and they cannot be reproduced with
this benchmark any more. The numbers above come from the binary built from this
tree and agree with `benchmarks/containers/RESULTS.md`, which records
100/98/96/99 for the same 1 000-member `std::hashmap`; the C baseline of that
directory still reproduces to within 2 ns today (61/43/48/63 measured against
61/45/49/65 recorded), so the machine has not drifted. Whether the ~100 ns rows
are a regression from the ~40 ns ones cannot be checked: both `stdlib/std/hashmap/`
and `stdlib/std/map/` are untracked files with no history to diff against.

The 50 000 row is the largest that fits the shared 64 MB arena pool
(`std::arena` never returns storage before the process exits), which is why the
benchmark stops there and why each phase frees its table.

## Against Rust and C

`benchmarks/containers` runs the same four phases on `std::hashmap`, a C
open-addressing table with the same design and a Rust `HashMap` (with FNV-1a,
the hash `std::hashmap` uses, and with its default SipHash-1-3), with matching
checksums. At 50 000 members a hit costs ~130 ns here against 43-45 ns in C and
50-95 ns in Rust; `benchmarks/containers/RESULTS.md` has the full tables and the
analysis, including a C copy of the `std::map` representation for comparison.

## The H2 ordering does not apply here

`std::hashset` gained from putting its H2 mask first and its empty mask second,
so a hit costs one AVX2 compare per group. `std::hashmap` has no version of
that to reorder: it stores the **full hash** in a slot word (`0` empty, `-1`
tombstone) and probes one slot at a time, and `find` already compares the stored
hash before touching the key bytes, which is the same cheap-filter-first
ordering the hashset change was after.

The vector analogue -- four slot words at a time with
`avx2_cmpeq_mask_i64x4`, one compare for the hash and one for the empty word --
was implemented and measured (both builds back to back, nine runs each, pinned
to CPU 0, same checksum `6504845000`):

| N | lookup scalar | lookup 4-lane | remove scalar | remove 4-lane |
|---|---:|---:|---:|---:|
| 1 000 | 97 | 99 | 96 | 97 |
| 10 000 | 113 | 116 | 113 | 113 |
| 50 000 | 142 | 173 | 130 | 150 |

It is neutral at 1 000 and 10 000 members and clearly worse at 50 000, because a
four-lane group costs two intrinsic call sequences (~2.5 ns each, measured in
`benchmarks/hashset`) while the scalar probe it replaces is one load and one
compare per slot against a table at 3/4 load, where a cluster is two or three
slots long. It was reverted; `find` is unchanged.

## Map operations on their own

`std::map` used to re-serialize the whole object on every update and remove;
it now replaces the value text in place, which is what took its 1 000-member
rows from tens of microseconds down to the 190-365 ns in the table above (the
history of that change is in `benchmarks/map/RESULTS.md`). With both containers
in their current form the comparison is the one at the top of this file: at
1 000 members a `std::map` insert costs ~15x the hash map's, an update ~4x, a
remove ~3x and a read ~2x.

## Reproduce

```
./proteac.py benchmarks/hashmap/benchmark.p -O2 -o /tmp/hashmap_bench
taskset -c 0 /tmp/hashmap_bench
```

Each line ends in ns per operation for that phase; `checksum` guards against
dead-code removal. The `std::map` row comes from the same binary, so both
containers run under the same CPU state.

## 2026-12-19: `allocate` zeroes whole words

`prof` on the 50 000-member binary put 21 % of cycles in the byte loop that
zeroes a new table in `allocate`: `mov byte [r15], al` plus the bounds load,
the null check of the storage pointer and the counter, ten instructions per
byte. The table is 8-byte aligned and every size is a multiple of 8, so one
`mov qword` clears eight bytes.

The loop now steps `*i64` and only walks the leftover bytes (none in practice,
the tail keeps the function correct for an unusual capacity). Same source and
two compiler revisions of the same tree, pinned to one core, seven alternating
runs (`-O2`), median, ns per operation:

| Members | Phase | before | after |
|---|---|---:|---:|
| 1 000 | insert | 65 | 65 |
| 1 000 | lookup | 53 | 50 |
| 10 000 | insert | 84 | 78 |
| 10 000 | lookup | 72 | 63 |
| 10 000 | update | 79 | 70 |
| 10 000 | remove | 71 | 62 |
| 50 000 | insert | 86 | 81 |
| 50 000 | lookup | 74 | 68 |

Every `checksum` line is unchanged (`6504845000`). The reliable part is the
work count: whole-program `perf stat -e instructions:u` moves **1.03 G ->
0.71 G** (-31 %) and `cycles:u` 152 M -> 139 M (-9 %). The 1 000 and 50 000 rows
are inside the run-to-run scatter of this host, so they are not a speedup; the
10 000 rows read 10-12 % better but a phase that only reads the table should
not care, which is why the instruction count and not those rows is the claim.
`benchmarks/dict` has the same loop and the same change: 48.40 G -> 48.27 G
(-0.26 %), wall clock flat, checksums `29445000` and `33889000` unchanged.
