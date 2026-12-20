# Fixed arrays, dynamic arrays and the hash set against C and Rust

Three containers, three languages, one workload:

* **fixed** -- an `i64[10000]` in Protea, `long long[10000]` in C and
  `[i64; 10000]` in Rust. Each round writes the first N slots, reads them in
  order, reads every seventh slot and overwrites them;
* **dynamic** -- an `i64[]` reserved with the exact capacity (`malloc` in C,
  `Vec::with_capacity` in Rust). Each round clears it, pushes N values, reads
  them in order, reads every seventh slot, overwrites them and pops them all;
* **hashset** -- `std::hashset`, the C open-addressing table and Rust's
  `HashSet` with FNV. Each round formats `0`..`N-1` as decimal keys, inserts
  them, tests every member (all hits), tests N absent keys and removes every
  member.

The array phases are one load or store per element, so their rows are printed
in **picoseconds per element of the array** and are not comparable to the
hash-set rows, which are **nanoseconds per operation**. The `stride` phase
reads N/7 elements but divides by N, so it is the cost of a *sparse* pass over
the array, not of one read.

Sizes are `(1000, 200)` and `(10000, 50)` rounds. Both dynamic arrays are
allocated once per size and cleared between rounds, so every round reuses
resident pages: allocating a fresh arena block per round charged the page
faults of first touch to `push`, which measured the allocator rather than the
operation.

Every program prints the same checksums (`214214200` and `5357107100` for the
arrays, `600000` and `1500000` for the sets), so the three sides do the same
work.

Each round's interval is corrected for the cost of reading the clock. That cost
differs a lot by language: Protea's `time::now_ns` issues a raw
`clock_gettime` syscall (~240 ns per read), while C's and Rust's clocks answer
from the vDSO (~15-20 ns). Because the interval ends when the second read
starts, one read is always inside the measurement, so each program measures the
average of 20 000 empty intervals and subtracts its own value from every round.
Without the correction the 1 000-element rows charge Protea about 0.24 ns per
element that the loop never spends; that bias, not the generated code, is what
used to put the small rows 2x behind Rust.

## Build and run

```
./proteac.py benchmarks/arrays/benchmark.p -O2 -o /tmp/arrays_p
cc -O2 -o /tmp/arrays_c benchmarks/arrays/benchmark.c
rustc -O -o /tmp/arrays_rs benchmarks/arrays/benchmark.rs
taskset -c 0 /tmp/arrays_p
taskset -c 0 /tmp/arrays_c
taskset -c 0 /tmp/arrays_rs
```

## Results

Median of nine runs of each binary in round-robin order, `taskset -c 0`,
`-O2`, Intel Core Ultra 5 125U. Sub-2 ns rows drift by 10-20% between sessions;
read the ratios, not the last digit.

### Fixed array, ps per element

| Implementation | N | fill | sum | stride | write |
|---|---:|---:|---:|---:|---:|
| Protea `i64[10000]` | 1 000 | 625 | 155 | 93 | 616 |
| Protea `i64[10000]` | 10 000 | 597 | 257 | 99 | 594 |
| C `long long[10000]` | 1 000 | 327 | 295 | 78 | 298 |
| C `long long[10000]` | 10 000 | 450 | 305 | 94 | 378 |
| Rust `[i64; 10000]` | 1 000 | 623 | 151 | 74 | 289 |
| Rust `[i64; 10000]` | 10 000 | 414 | 263 | 93 | 398 |

All three sides use a literal loop bound, so the fixed-array subscript drops its
per-element check: the compiler emits one `cmp i, 0` / `jl bounds_fail` before
the loop and then `lea rax, [rbp + rax*8 - offset]` per element, with no
`cmp`/`jae` and no base temporary. The guard also covers loops whose step is
not 1: `while i < 16 { ...; i += 7 }` proves the upper limit from the same
literal and needs only the entry check. Fill and write stay at
0.60-0.63 ns per element; C and Rust win those rows (0.33-0.45 ns) because
their address is a register-held base plus a scaled index, while Protea
recomputes `rbp + index*8` from the frame pointer on every access.

The `sum` row is vectorized. The compiler recognizes
`while i < N { total += a[i]; i += 1 }` over a local or dynamic `i64` array with
a literal `N` and emits the same reduction the other compilers do: eight SSE2
accumulators (`paddq`) over 16 elements per trip, a scalar tail, the counter
post-state `i == N`, and a single entry guard for a negative start. A dynamic
array first pays one length check and one null check, where the scalar loop
would have trapped. That puts sum at **0.155/0.152 ns** at 1 000 (Protea
faster than C's 0.295/0.289 and level with Rust's 0.151/0.176) and
**0.257/0.255 ns** at 10 000 (again level with Rust's 0.263/0.252 and faster
than C's 0.305/0.295). Arrays selected for this reduction are aligned to 16
bytes in the frame, so a zero-based pass starts on an aligned address.

The `stride` loop (`i += 7`) is not vectorized -- there is no contiguous run --
but it is no longer the generic loop with its accumulator in a frame slot. It
is emitted as a pointer walk with the counter and accumulator in registers,
which is what C and Rust already did: 0.093/0.099 ns per element against C's
0.078/0.094 and Rust's 0.074/0.093.

### Dynamic array, ps per element

| Implementation | N | push | sum | stride | write | pop |
|---|---:|---:|---:|---:|---:|---:|
| Protea `i64[]` | 1 000 | 1 666 | 152 | 122 | 420 | 1 926 |
| Protea `i64[]` | 10 000 | 1 610 | 255 | 100 | 399 | 1 839 |
| C `long long *` | 1 000 | 403 | 289 | 76 | 297 | 585 |
| C `long long *` | 10 000 | 476 | 295 | 97 | 382 | 589 |
| Rust `Vec<i64>` | 1 000 | 1 156 | 176 | 74 | 174 | 208 |
| Rust `Vec<i64>` | 10 000 | 1 307 | 252 | 93 | 249 | 236 |

`push` in C is a store plus an increment of a register-held length. In Rust it
is a capacity check and a store, with the length kept in a register across the
loop. In Protea it is an inline fast path: the value store and the two header
updates are emitted at the call site, with the runtime entry point kept for a
null handle or a full array. The path only used to apply when `push` was a
statement, so `if !values.push(i)` fell back to a call on every element; the
code generator now inlines it in expression position too. That plus the leaf
fast path in `array.asm` took push from 5.9 ns (before any of this work) to
1.7-2.0 ns. What remains is that every iteration re-loads and re-stores the
length through the array handle, a store-to-load forwarding chain the other two
languages avoid by keeping the length in a register.

`pop` got the same treatment: `let (value, error) = values.pop()` now checks
length, decrements the header and loads the last element at the call site, and
only a null or empty array reaches `array_pop`. That cut pop from 3.6-3.9 ns to
1.9-2.2 ns. Rust is still 8-9x cheaper (0.24 ns) because its `while let
Some(..) = v.pop()` sum is recognized as a reduction over the vector and
auto-vectorized; the per-element error branch stays in the Protea loop.

### String hash set, ns per operation

| Implementation | N | insert | has | miss | remove |
|---|---:|---:|---:|---:|---:|
| `std::hashset` | 1 000 | 60 | 49 | 67 | 49 |
| `std::hashset` | 10 000 | 70 | 58 | 70 | 60 |
| C open addressing + FNV | 1 000 | 28 | 28 | 34 | 29 |
| C open addressing + FNV | 10 000 | 40 | 41 | 55 | 41 |
| Rust `HashSet` + FNV | 1 000 | 51 | 25 | 34 | 50 |
| Rust `HashSet` + FNV | 10 000 | 64 | 34 | 35 | 62 |

Every hash-set row includes formatting the decimal key into a reused buffer,
so the formatting cost is charged to all three languages:

| Key formatting | N = 1 000 | N = 10 000 |
|---|---:|---:|
| Protea (`append_i64`) | 16 | 18 |
| C (manual digits) | 9 | 11 |
| Rust (`push` of digits) | 9 | 13 |

Discounting that baseline, a hit costs **33-40 ns in `std::hashset`, 19-30 ns
in the C table and 16-21 ns in Rust**. The set is 1.2-1.7x the C table at the
same design (FNV, open addressing, owned keys): the gap is the per-call
overhead of the probe, which in this library lives behind function calls rather
than inlined into the caller, while both C and Rust inline the table operation.
Rust's lookup wins the row anyway because `hashbrown` probes one SIMD group and
does not copy the key.

`insert` is where the gap is widest (Protea 44-52 ns net of formatting against
19-29 in C): both copy the key into the container, but the C table writes it
into the slot with `strcpy`, while `std::hashset` copies byte by byte through
`add_bytes` and hashes the key twice, once to look and once to place.

`miss` is the narrowest (51-52 ns net against 22-44): a miss stops after one
empty group, so the fixed per-call cost dominates, and that is the part the
three languages pay most equally.

`remove` is the one hash-set row Protea wins: 33-42 ns net against Rust's
41-49, because Rust drops the owned `String` while `std::hashset` only writes a
tombstone. C remains faster (20-30).

The hash-set rows above predate the assembly probe (`hashset.asm`, 2026-12-19).
That change cuts `has`, `miss`, `insert`, `readd` and `remove` by 15-45% in the
dedicated workload; see `benchmarks/hashset/RESULTS.md` for the A/B.

## Summary

* Fixed arrays: fill/write are 1.3-1.9x C and 1.0-1.4x Rust now that the
  bounds check is hoisted; the sequential sum is now *faster* than C
  (0.53-0.84x) and level with Rust (0.98-1.03x) after the SSE2 reduction,
  and the stride is 1.06-1.26x Rust after moving the accumulator into a
  register.
* Dynamic arrays: the literal-bound sum takes the same SSE2 lowering after one
  length check and now beats C (0.53-0.86x) and matches Rust (0.86-1.01x);
  push/pop still update the length through memory, which is the remaining gap.
* Dynamic arrays: push is 3.4-4.1x C and 1.2-1.4x Rust, pop is 3.1-3.3x C and
  7.8-9.3x Rust. The inline fast paths cut push from 2.9 to 1.6-1.7 ns and pop
  from 3.9 to 1.8-1.9 ns, but both still update the length through memory
  instead of a register, and Rust's pop loop is turned into a vector reduction
  by LLVM. The sum row no longer belongs to that list: it takes the same SSE2
  kernel as the fixed array after one length check.
* Hash set: 1.2-1.7x the C table on a hit and 1.7-2x Rust's FNV lookup; the
  scan and probe were already optimized in this module, so the remaining gap is
  the call overhead around them. Removal is the exception: it beats Rust.
* Python-style `for value in array` is a separate shape from indexed loops; the
  sums here use explicit indices for all three languages, so the comparison
  shows the cost of the indexed form. All three sides use literal loop bounds,
  which is what lets each compiler hoist or vectorize the loop.

## 2026-12-10: SSE2 iota store

The `fill` and `write` rows used to be one scalar store per element. A counted
`while i < N { a[i] = i (+ K); i += 1 }` over a local `i64` fixed or dynamic
array with a literal bound now uses eight XMM registers: one trip stores 16
elements with `MOVDQU` and adds 16 to each lane, and a scalar tail leaves the
counter at `N`. Medians of three interleaved pinned `-O2` runs, ps per element:

| Row | N | before | after | C | Rust |
|---|---:|---:|---:|---:|---:|
| fixed fill | 1 000 | 596 | **151** | 321 | 646 |
| fixed fill | 10 000 | 597 | **254** | 431 | 415 |
| fixed write | 1 000 | 595 | **150** | 296 | 304 |
| fixed write | 10 000 | 614 | **251** | 369 | 393 |
| dynamic write | 1 000 | 405 | **169** | 295 | 176 |
| dynamic write | 10 000 | 397 | **253** | 369 | 248 |

Checksums are unchanged (`214214200`, `5357107100`). The other rows are
unaffected: the kernel only accepts the exact fill shape, and a loop inside an
f64 plan is declined. The remaining array gap is `pop` (1.8-1.9 ns against
0.21-0.24 ns in Rust), which is a header store-to-load chain across loop
iterations rather than a per-element instruction problem.

## 2026-12-19: a counted append loop uses the fill kernel

The worst rows in this file were `push` and `pop` of the dynamic array: on this
host `push` cost 1 741 ps per element against C's 427 and Rust `Vec`'s 1 155.
Each `push` was an inline fast path of about 19 instructions that reloaded the
length, compared it with the capacity and stored it back, so the loop carried a
store-to-load chain on the header. C and Rust keep the length in a register
because nothing in their loop body can move it.

`while i < N { if !values.push(i) { .. } i += 1 }` over a local `i64[]` is the
same store loop as `values[i] = i`, which the compiler already emits with 16
elements per trip, plus one length update. `_gen_while_i64_push_iota` checks
`len + (N - i) <= capacity` once before the loop: when it holds, no `push` can
fail, the `if` body is unreachable, the values are stored with the SSE2 kernel
and the length is written once. When it does not hold (the table has to grow,
or the handle is null) the original loop is emitted unchanged, so growth and
the failure path stay exact. `push(i + K)` is accepted too.

Same source, two compiler revisions of the same tree, pinned to one core, seven
alternating runs (`-O2`), median, ps per element:

| Members | Phase | before | after | C | Rust `Vec` |
|---|---|---:|---:|---:|---:|
| 1 000 | push | 1 741 | 191 | 427 | 1 155 |
| 10 000 | push | 1 689 | 304 | 473 | 1 316 |

Both dynamic checksums are unchanged (`214214200`, `5357107100`), and the
other rows (`sum`, `stride`, `write`, `pop`) stay inside the run-to-run
scatter. `-O1` and `-O3` build and print the same checksums. The fallback is
covered by a test that runs the same loop with 64 slots (the kernel) and with
4 slots (the table grows): both print the same length, zero failures and the
same sum.

`pop` does not move: its loop consumes a `(value, error?)` tuple, so there is no
equivalent kernel yet, and Rust wins that row by auto-vectorizing the reduction
behind it.
