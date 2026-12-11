# Rust vs Protea microbenchmarks

This directory contains independent Rust/Protea workloads. They are
intended to test specific compiler paths, not to rank the languages overall.

## Workloads

| Workload | What it tests | Expected checksum |
|---|---|---:|
| `tail-recursive-sum` | 1M independent tail-recursive triangular sums with varying 50M..51M inputs; Protea uses a proven closed form at `-O3` | `2341325580707438496` |
| `recurrence` | 4,096 independent signed 64-bit affine recurrences, each with about 100M steps; Protea evaluates each affine transform with O(log n) exponentiation at `-O3` | `2852019822306277376` |
| `constant-division` | Signed constant division/remainder and non-inlined function calls | `68000000` |
| `array-range` | Repeated traversal/reduction of a fixed 256-element `i64` array | `1963520000` |
| `loop-invariant` | 20M-iteration accumulation with a scalar expression invariant across the loop | `1813231650597248` |
| `common-subexpression` | Repeated state-dependent multiply-add consumed twice in a 5M-iteration loop; directly exercises CSE | `4175310997484872816` |
| `function-calls` | 10M non-inlined two-argument calls with arithmetic arguments | `5500001730000000` |
| `branching` | 20M-iteration branch-heavy loop with a periodic `i & 7` selector | `7376928` |
| `bitmix` | 8M-iteration xorshift-style shift/XOR/multiply loop | `-7755028274581573727` |
| `dynamic-array` | Dynamic-array construction, owned iteration, XOR mixing, and automatic cleanup | `1999996276224` |
| `slot-table` | 20,000 rounds of spawning 512 entities, reading each through its stable `std::slab` handle, and despawning them, against Rust `HashMap<i64, i64>` | `333004398887` |
| `slot-table-pairs` | The same entity-table churn against the identical generational slot table hand-written in Rust, which is the design's ceiling | `333004398887` |
| `string-concat` | 200,000 UTF-8 fragments appended into a geometrically grown string buffer | `27200113` |
| `string-concat-reserved` | Same append workload with 1.6 MB capacity reserved up front in both languages | `27200113` |
| `register-pressure` | 8M iterations with four independent carried states and mixed shifts/XORs | `-4329707022258827072` |
| `recursive-loop` | Recursive walk whose 8-iteration loop body calls itself; four carried values stay live across the call | `3338033484201498988` |
| `nqueens` | One exhaustive 14x14 N-Queens search with recursive bitmask backtracking; 27,358,553 nodes | `365596` |
| `tak` | `Tak(30,22,11)`: three recursive calls per node plus a tail call, with no memory traffic | `12` |
| `ackermann` | `Ackermann(3,10)`: nested non-tail recursion with two base cases and no memory traffic | `8189` |
| `fib` | `Fib(38)`: two non-tail recursive calls per non-base node, keeping the first result live across the second, with no memory traffic | `39088169` |
| `nested-loops` | 6M nested-loop iterations with two induction variables and mixed arithmetic | `380872878528` |
| `nested-loops-low` | 10,000 nested-loop iterations for low-trip-count overhead | `23773568` |
| `threads` | 1,024 native thread creations, joins, and no-op task bodies | `1024` |
| `task-pool` | 1,024 no-op tasks submitted to reusable bounded worker pools | `1024` |
| `async-spawn` | Protea's current async facade versus Rust standard threads | `1024` |
| `async-await` | 1,024 tasks spawned and awaited through each language's async facility: Protea `std::async` (one OS thread per task), Rust `async fn` on a std-only executor, and C stackful coroutines over `ucontext` | `1024` |
| `channel-throughput` | 200,000 values through a bounded producer/consumer channel | `339998300000` |
| `channel-small-throughput` | Same values through a 128-slot ring, whose derived tail publication stride is 32 | `339998300000` |
| `channel-medium-throughput` | Same values through a 256-slot ring, whose derived tail publication stride is 64 | `339998300000` |
| `channel-capped-throughput` | Same values through a 512-slot ring, the smallest capacity whose derived stride reaches its cap | `339998300000` |
| `channel-large-throughput` | Same values through a 4096-slot ring, exercising the capacity-scaled tail publication stride | `339998300000` |
| `channel-mpmc-roundtrip` | 200,000 uncontended send/receive pairs on one thread | `339998300000` |
| `channel-capacity-1` | 200,000 values through a capacity-one channel, stressing full/empty handoff | `339998300000` |
| `channel-mpsc-throughput` | 200,000 values from two producers to one consumer | `169998300000` |
| `channel-mpsc-generic-control` | Same workload using Protea general MPMC API, for direct comparison with specialized MPSC | `169998300000` |
| `channel-mpmc-2p2c-throughput` | 200,000 values through a 64-slot generic MPMC channel with two producers and two consumers; Rust uses a hand-written bounded MPMC ring | `169998300000` |
| `channel-spsc-throughput` | Same transfer through a bounded channel specialized for one producer and one consumer | `339998300000` |
| `channel-spsc-try-throughput` | Nonblocking SPSC try-send/try-recv spin loops compared with Rust `sync_channel::try_send/try_recv` | `339998300000` |
| `channel-spsc-custom-ring-throughput` | Protea nonblocking SPSC ring compared with a Rust custom SPSC ring using padded Acquire/Release indices and caller-managed spinning | `339998300000` |
| `channel-spsc-custom-ring-large-throughput` | Same custom-ring comparison at 20 million values to expose scaling behavior | `3399999830000000` |
| `channel-spsc-spin-throughput` | Fused Protea busy-wait SPSC send/receive compared with the same Rust custom Acquire/Release ring | `339998300000` |
| `channel-spsc-spin-large-throughput` | 20M-value fused busy-wait SPSC comparison against the Rust custom ring | `3399999830000000` |
| `channel-spsc-large-throughput` | 20 million scalar values through the same bounded SPSC channel | `3399999830000000` |
| `channel-spsc-batch-throughput` | 3,125 repeated 64-value transfers through an SPSC ring; Rust sends fixed `[i64; 64]` messages | `107100000` |
| `channel-spsc-batch-large-throughput` | 312,500 repeated 64-value transfers through a four-batch (256-value) SPSC ring | `10710000000` |
| `channel-batch-throughput` | Same 200,000 values transferred 64 at a time; Rust sends fixed `[i64; 64]` messages | `339998300000` |
| `waitgroup-fan-in` | 128 four-worker completion fan-ins versus Rust's standard `Barrier` | `512` |
| `sync-mutex-contention` | 250,000 contended lock/increment/unlock rounds on one mutex from four threads plus the main thread | `250000` |
| `sync-rwlock-readers` | 400,000 read-lock/unlock rounds on one shared rwlock from three threads plus the main thread, each summing the guarded value | `400000` |
| `sync-condvar-handoff` | 20,000 mutex-plus-condvar hand-offs ping-ponged between the main thread and one worker | `40000` |
| `process-spawn-wait` | 200 sequential `/bin/sh -c true` spawn plus wait cycles; both sides pay the same shell exec | `200` |
| `conditionals-if` | 20M-iteration eight-way `if`/`else` chain over a data-dependent xorshift selector | `-5706370437842960047` |
| `conditionals-match-dense` | Same selector and arm values as `conditionals-if` as a `match` over eight contiguous keys | `-5706370437842960047` |
| `conditionals-match-sparse` | Same arm values as `conditionals-match-dense` with keys 12,500 apart, so no small jump table is possible | `-5706370437842960047` |
| `loops-while` | 100,000 traversals of a 1,024-element array with a loop-carried recurrence, driven by `while` | `-4011241784611184830` |
| `loops-for-range` | Same traversal driven by `for index in 0..1024` | `-4011241784611184830` |
| `loops-for-in` | Same traversal driven by `for value in values` | `-4011241784611184830` |
| `binary-operators` | 20M-iteration loop mixing `% 2` parity, `&`, `|`, `^`, and shifts on the induction value | `52390972416` |

Both implementations use wrapping 64-bit arithmetic where required. The
runner verifies that all runs produce the expected matching checksum.

A workload may also declare a third source under the `c` key. It is compiled
with `cc -O3`, timed in the same interleaved rotation as the other two, and
must produce the same checksum, so a C column is reported next to Rust and
Protea plus a `C/Rust` ratio. `async-await` is the only three-language
workload: C has no `async`/`await`, so its implementation uses `ucontext`
stackful coroutines, the closest equivalent in the standard toolchain (and, as
the numbers show, a far cheaper one than a thread per task).

### Interpretation notes

- The three `conditionals-*` workloads isolate the branch construct. They share
  the same 20M-iteration loop, xorshift64 selector, arm values, and dependent
  `total` recurrence; the only difference is whether the selection is written
  as an `if`/`else` chain, a dense `match`, or a `match` whose keys are spread
  far apart. The selector is derived from the loop state rather than `i & mask`,
  so it is unpredictable, cannot be folded, and cannot be grouped by the
  periodic-branch pass. The shared checksum proves all three execute the same
  arithmetic.
- The three `conditionals-*` workloads now exercise the `-O3` branchless
  selection added for pure integer chains: every arm value is evaluated and the
  matching one is chosen with `cmov`, for both `if`/`else` chains and literal
  `match` arms with a wildcard. On a P-core (min of 21 runs, three sessions)
  Protea takes about 35% of Rust's time on all three (0.35x, 0.35x, 0.33x),
  with matching checksums. That is a comparison between a branchless selection
  and Rust's jump-table or compare-chain dispatch under an unpredictable
  xorshift selector; arms with calls, memory access, guards, bindings,
  division, or floats still use the branching path.
- `binary-operators` exercises modulo, bitwise AND/OR/XOR, and shifts in one
  20M-iteration loop. `i % 2` is compared with zero, so the power-of-two
  reduction turns it into a bit test, and the `-O3` unroll-by-two makes each
  half's induction parity statically known: `(i ^ 1) & 1` folds to `1` in the
  even half and to `0` in the odd half. The unrolled hot body drops from 41 to
  34 instructions. On a P-core (min of 21 runs, three sessions) Protea takes
  0.79-0.83x of Rust's time with matching checksums, down from 1.07x before the
  parity fold; later sessions on the same host measured the high end of that
  range while load was higher.
- The three `loops-*` workloads isolate the loop construct. They run the same
  100,000 traversals of the same 1,024-element array with the same loop-carried
  `total = total * 3 + (value ^ (total >> 29))` recurrence, and differ only in
  whether the traversal is a `while`, a `for index in 0..1024` range, or a
  `for value in values` iteration. The recurrence is a true dependency chain,
  so neither compiler can vectorize or hoist it; this is what the earlier
  reduction-style loop benchmarks could not guarantee.
- `recursive-loop` runs an eight-iteration loop inside a recursive function
  whose body calls the function again, so four carried values must survive the
  call. Protea takes 1.31x Rust's time (min of 9 runs, 1.309x median), down
  from about 2.2x. Two changes account for it: the optimizer stopped hoisting
  one-operation invariants out of loops that contain calls, which freed a
  callee-saved register for the carried values, and a safe `r10` scratch keeps
  the carried `c` in a register instead of storing and reloading it around the
  call. Rust additionally unrolls the fixed trip count.
- `nqueens` runs one exhaustive 14x14 board per process. It deliberately does
  not repeat the same pure recursive call in a loop: LLVM can hoist an
  invariant call out of the loop, which would time one board on the Rust side
  while Protea timed every repetition. The matching checksum covers 365,596
  solutions and the search visits 27,358,553 nodes in both implementations.
- `tak` and `ackermann` each run one recursive call with opaque inputs, so a
  pure result cannot be hoisted or computed at compile time. Both avoid arrays
  and allocation; they isolate call-site staging, callee-saved state, branch
  handling, and tail-call lowering. On the development host Tak takes about
  1.27x Rust's time and Ackermann about 1.19x (min of 15 runs). Reusing the
  frame across small direct self-tail calls accounts for most of Ackermann's
  gain; larger bodies such as Tak keep the ordinary call/return path. LLVM
  turns Rust's Tak recursion into a loop and folds Ackermann's inner call into
  one, so this comparison measures that gap rather than only instruction
  selection.
- `fib` runs one `Fib(38)` tree, about 126 million calls, with both inputs
  opaque. LLVM rewrites the second branch into an accumulated loop, roughly
  halving Rust's call count. Protea now applies the same
  tail-recursion-modulo-addition rewrite to a pure `f(x) = f(a) + f(b)` body;
  before that pass it took 2.22x Rust's time, and now it takes about 1.00x
  (min of 15 runs). This workload guards the new transform and keeps the
  remaining per-call overhead visible.

- `tail-recursive-sum` is an algorithmic-optimization test: Protea recognizes a
  narrow tail-recursive triangular-sum pattern and replaces it with a closed
  form, while the Rust reference executes the recursive formulation. Do not
  treat this workload as a same-algorithm code-generation comparison.
- `channel-spsc-throughput`, `channel-spsc-try-throughput`, and the large
  scalar variant use Protea's dedicated SPSC API but Rust's
  `std::sync::mpsc::sync_channel` with one sender and one receiver. Rust's
  reference therefore has the standard MPSC contract rather than a dedicated
  SPSC queue. `channel-spsc-custom-ring-throughput` and
  `channel-spsc-custom-ring-large-throughput` are the matched custom-ring
  comparisons described below.
- `channel-spsc-custom-ring-throughput` and `channel-spsc-custom-ring-large-throughput` are the algorithm-focused SPSC comparisons at 200,000 and 20 million values. Rust uses a single-producer/single-consumer ring with 64 `MaybeUninit<i64>` slots, separately cache-line-padded monotonic indices, cached remote indices, and Acquire/Release publication. Protea uses its fixed-capacity SPSC ring with the close-independent `spsc_try_send_unchecked` producer operation and nonblocking `spsc_try_recv` consumer operation. Both endpoints spin externally when the ring is full/empty and transfer the same values. The producer retries directly in the `while` condition; the consumer uses a `while true`/`break` retry loop so the compiler emits one copy of the receive fast path and can keep ring metadata preloaded across the nested loop. The large variant is intended to reveal whether the small-workload result survives sustained transfers.
- The Rust implementation's `UnsafeCell` access is justified by the single-producer/single-consumer ownership protocol and its Acquire/Release index handoff.

- The SPSC batch workloads compare Protea's slice-based batch transfer with
  Rust messages whose payload is `[i64; 64]`. They transfer the same scalar
  values and check the same checksum, but the queue/storage APIs differ. The
  batch consumer also exercises Protea's `-O3` fixed-slice SIMD reduction, so
  these results include both channel and consumer-code effects.
- `channel-mpsc-throughput` uses Protea's explicit MPSC API; `channel-mpsc-generic-control` runs the identical Protea workload through `channel::new/send/recv`, providing a same-host control for the specialized path. Both are compared with Rust's standard MPSC channel.
- `channel-throughput` compares Protea's general
  MPMC channel with Rust's standard MPSC channel. They use one and two
  producers respectively, with one consumer; they are API-level comparisons,
  not a comparison of identical internal algorithms.
- `channel-mpmc-2p2c-throughput` is the matched multi-consumer comparison:
  two producers and two consumers on a 64-slot ring, against a hand-written
  bounded MPMC ring in Rust with per-slot sequences and CAS reservation. On
  the reference host (5 runs, min) Protea measured 12.371 ms against Rust's
  30.385 ms (0.407x), with matching checksums. The existing
  `channel-throughput` remains the single-consumer MPMC-vs-MPSC API
  comparison, so it is not the fair MPMC result.
- `channel-large-throughput` repeats that transfer with a 4096-slot ring on
  both sides (Rust `sync_channel(4096)`), so the generic MPMC path keeps a
  shipped workload whose cost depends on the capacity-scaled tail publication
  stride rather than only on the 64-slot default, where the derived stride
  matches the value the fixed-stride tuning already chose.
- `channel-capped-throughput` sits on the boundary of the stride rule: a 512-slot
  ring is the first capacity whose `capacity / 4` equals the 128-value cap, and
  every larger ring is clamped to the same stride, so this workload pins the
  clamp rather than only its result.
- `channel-small-throughput` covers the 128-slot point between the 64-slot
  default and `channel-medium-throughput`, where the derived stride is 32.
  Both 64- and 128-slot rings use the producer-owned sequence fast path, so
  the recycled-sequence handshake no longer penalizes this band. On the
  reference host (`taskset -c 0,2`, 31 runs, min) the three small-ring
  workloads measured 1.255x at 64 slots, 1.160x at 128, and 1.092x at 256;
  the remaining gap is the generic MPMC receiver's per-item HEAD claim against
  Rust's MPSC `sync_channel`, not a ring-layout artifact.
- `channel-medium-throughput` places a 256-slot ring between the smaller rings
  and the capped stride. Its derived stride of 64 is double the 32 of
  `channel-small-throughput` and half the 128 that `channel-capped-throughput`
  and everything larger derive, so the three workloads together pin the
  doubling sequence up to the clamp: a 1024-slot ring would already be clamped
  to 128 and add nothing the large workload does not measure.

## Binary trees (`run_bintrees.py`)

`run_bintrees.py` is the only workload that is not part of `run_benchmarks.py`:
it builds a complete binary tree of depth 19 sixteen times, counts its nodes
recursively, and discards it, matching the Benchmarks Game shape. Four rows are
measured in one interleaved session, and every row must report the same
checksum (`16777200`):

| Row | Layout |
|---|---|
| `Rust Box` | one `Box<Node>` per node, so construction and teardown pay one allocation and one recursive free per node |
| `Rust arena` | `Vec<Node>` arena with `u32` child indices |
| `Protea pool` | `std::array`-backed `Node` pool with `i32` child indices, 8 bytes per node |
| `Protea ptrs` | same pool, but the traversal follows raw pointers instead of indices |
| `Protea implicit` | level-order layout, children of node `i` are `2*i+1` and `2*i+2`, no links stored |

```sh
python3 benchmarks/rust_protea/run_bintrees.py --runs 9 \
    --output benchmarks/rust_protea/results/bintrees.txt
```

The implicit row has no Rust counterpart and no stored links, so it is reported
separately as the structural bound for the host. It is not a language
comparison and never takes part in the linked-layout ratios.

### Measured (Intel Core Ultra 5 125U, `taskset -c 0`, 9 runs, 3 warm-ups)

| Row | median | min | max | MAD |
|---|---:|---:|---:|---:|
| Rust Box | 583.78 ms | 579.45 ms | 587.97 ms | 0.32% |
| Rust arena | 91.17 ms | 90.77 ms | 92.15 ms | 0.42% |
| Protea pool | 77.68 ms | 76.85 ms | 85.04 ms | 0.42% |
| Protea ptrs | 83.25 ms | 81.97 ms | 85.81 ms | 1.03% |
| Protea implicit | 71.32 ms | 70.35 ms | 72.97 ms | 0.98% |

Rust Box is 7.52x slower than the best linked Protea layout and Rust arena
1.17x slower. The implicit layout, which removes the dependent pointer load from
the traversal, is only 8% faster than the best linked layout, so link chasing is
not what separates the two linked implementations on this host: the traversal is
bound by the recursion and by the per-node load itself.

Splitting the timed region in half (temporary build-only and check-only
binaries, median of 5 pinned runs) shows where the difference sits:

| Phase | Protea pool | Rust arena |
|---|---:|---:|
| build (16 trees) | 42.4 ms | 62.6 ms |
| check (recursive count) | 34.4 ms | 27.2 ms |
| total | 77.2 ms | 90.0 ms |

Protea's cursor-reset pool wins 1.48x on construction, while Rust's node-count
traversal is 1.27x faster because it keeps the arena base in a register instead
of reloading it from a global for every node, as described below.

### Why the traversal reloads the base

`Protea pool` reads `nodes_ptr`, an imported global, once per node, and the
`-O3` loop-invariant pass now hoists arithmetic built on a global the program
never writes. Hoisting the bare load was measured and is deliberately not done:
the value still has to live in a frame slot, so the loop trades one RIP-relative
load for one frame load and adds a frame pointer (80.0-80.8 ms against 77.5 ms
median). Anything larger than the load itself, such as a global factor folded
into an expression, is hoisted.

The same measurement explains why the compiler keeps the pool base in a global:
rewriting the benchmark by hand to pass the base as a parameter raises the check
phase from 34.4 ms to 63 ms, because `check` then no longer matches the
tail-recursive-accumulator pattern (the spine loop disappears and every node
pays two real recursive calls). The register-resident base is a code-generation
change (keep a non-escaping pointer local in a callee-saved register across the
recursive call), not an IR one.

## Build and run

Requirements: Linux x86-64, Python 3, Rust (`rustc`), NASM, GNU `ld`, and a C
compiler (`cc`) for the workloads that ship a C implementation. From the
repository root:

Each workload reports whole-process CPU utilization (CPU time divided by wall
time; values above 100% use multiple threads) and sampled peak RSS for both
binaries. The `all` run also prints geometric-mean CPU and peak-RSS ratios.

```sh
# Repeated recurrence benchmark (longer timed interval for stable measurements)
python benchmarks/rust_protea/run_benchmarks.py

# Compare tail-recursive accumulator lowering
python benchmarks/rust_protea/run_benchmarks.py --workload tail-recursive-sum --warmups 3 --runs 15

# Independently measure division or array traversal
python benchmarks/rust_protea/run_benchmarks.py --workload constant-division
python benchmarks/rust_protea/run_benchmarks.py --workload array-range

# Measure loop-invariant code motion
python benchmarks/rust_protea/run_benchmarks.py --workload loop-invariant --warmups 3 --runs 15

# Measure within-expression common-subexpression elimination
python benchmarks/rust_protea/run_benchmarks.py --workload common-subexpression --warmups 3 --runs 15

# Measure call setup and argument staging
python benchmarks/rust_protea/run_benchmarks.py --workload function-calls --warmups 3 --runs 15

# Compare periodic branch folding and bit-mixing arithmetic
python benchmarks/rust_protea/run_benchmarks.py --workload branching --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload bitmix --warmups 3 --runs 15

# Compare ownership, register pressure, and nested-loop lowering
python benchmarks/rust_protea/run_benchmarks.py --workload dynamic-array --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload slot-table --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload slot-table-pairs --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload string-concat --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload string-concat-reserved --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload register-pressure --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload nested-loops --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload nested-loops-low --warmups 3 --runs 15

# Compare recursive backtracking on a demanding N-Queens search
python benchmarks/rust_protea/run_benchmarks.py --workload nqueens --warmups 3 --runs 15

# Compare non-tail recursion, nested calls, and tail-call lowering
python benchmarks/rust_protea/run_benchmarks.py --workload tak --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload ackermann --warmups 3 --runs 15

# Compare two-call tree recursion, where LLVM turns one branch into a loop
python benchmarks/rust_protea/run_benchmarks.py --workload fib --warmups 3 --runs 15

# Compare conditional lowering and loop constructs
python benchmarks/rust_protea/run_benchmarks.py --workload conditionals-if --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload conditionals-match-dense --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload conditionals-match-sparse --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload loops-while --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload loops-for-range --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload loops-for-in --warmups 3 --runs 15

# Compare native threads, the async facade, channels, and waitgroup fan-in
python benchmarks/rust_protea/run_benchmarks.py --workload threads --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload async-spawn --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-mpmc-roundtrip --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-capacity-1 --warmups 2 --runs 7
python benchmarks/rust_protea/run_benchmarks.py --workload channel-mpsc-throughput --warmups 2 --runs 7
python benchmarks/rust_protea/run_benchmarks.py --workload channel-mpsc-generic-control --warmups 2 --runs 7
python benchmarks/rust_protea/run_benchmarks.py --workload channel-mpmc-2p2c-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-try-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-custom-ring-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-custom-ring-large-throughput --warmups 5 --runs 30
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-spin-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-spin-large-throughput --warmups 2 --runs 7
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-large-throughput --warmups 2 --runs 7
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-batch-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload channel-spsc-batch-large-throughput --warmups 2 --runs 7
python benchmarks/rust_protea/run_benchmarks.py --workload channel-batch-throughput --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload waitgroup-fan-in --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload sync-mutex-contention --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload sync-rwlock-readers --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload sync-condvar-handoff --warmups 3 --runs 15
python benchmarks/rust_protea/run_benchmarks.py --workload process-spawn-wait --warmups 3 --runs 15

# Run all configured workloads
python benchmarks/rust_protea/run_benchmarks.py --workload all --warmups 3 --runs 15 --memory-runs 1
```

The runner compiles Rust with `-C opt-level=3 -C target-cpu=x86-64` and Protea
with `-O3 --cpu baseline`. For recurrence, the Rust reference explicitly uses
the same binary-exponentiation algorithm that Protea derives automatically
from the scalar source loop; this keeps the timed algorithms equivalent. The
recurrence workload runs 4,096 calls with iteration counts from 100,000,000
through 100,004,095 so the measured interval is long enough for a useful CPU-time
ratio; each language uses the same sequence of inputs. The runner alternates execution order, uses the Linux
`clock_gettime(CLOCK_THREAD_CPUTIME_ID)` clock in both programs, verifies
checksums, and reports median/min/max, median absolute deviation (MAD), paired
ratios, whole-process wall time, and—when multiple workloads are selected—a
geometric-mean aggregate for CPU and wall-time ratios. `--memory-runs` also
reports peak resident set size for each executable in isolated child processes.
On Linux, peak RSS comes from `getrusage(RUSAGE_CHILDREN)` and is reported in
KiB. A ratio at or below `1.0x` means Protea is no slower than Rust for that
metric.

## Relevant Protea optimizations

- Eligible `-O3` pairs of register-resident `i64` power-neighbor products now use two independent three-operand immediate `IMUL`s and a final `LEA` when both coefficients and the constant addend fit signed 32-bit immediates. Larger coefficients retain interleaved shift/add lowering. This reduces generated instruction count for patterns such as `a * 17 + b * 31 + 11`; native timing still needs confirmation on the target CPU.
- Eligible SPSC try-receive tuple assignments write the payload and availability flag directly into their destination registers. The empty path still writes `(0, false)`, preserving the public API. Eligible try/spin send operations can also consume a stable `i64` payload directly from its callee-saved source register instead of staging it through `RSI`. SPSC endpoints also update their preserved cursor register directly, avoiding temporary cursor copies. In proven preloaded `try_send` conditions, the success path branches directly to the loop exit instead of materializing and re-testing a boolean. These are register-allocation/control-flow code-generation optimizations; confirm their runtime effect with the native benchmark runner.
- A narrowly proven two-parameter tail recursion of the form `n <= 0 ? total :
  accumulate(n - 1, total + n)` becomes the exact triangular-number formula at
  `-O3`. The compiler divides the even factor before multiplication, preserving
  wrapping `i64` results through `INT64_MAX`; other recursive functions retain
  ordinary tail-call lowering.
- Non-power-of-two signed constant `/` and `%` use exact signed magic-multiplier
  sequences instead of `IDIV`. Powers of two use a sign-corrected shift;
  dynamic divisors retain checked `IDIV`.
- Fixed-array `for value in array` loops use direct RBP-relative indexed
  addressing when the induction index is register-backed, avoiding a repeated
  base-address `LEA`. At `-O3`, a large one-statement `i64` sum reduction over
  a fixed array is vectorized with eight SSE2 accumulators (`PADDQ`), sixteen
  values per inner iteration, a horizontal reduction, and a scalar tail. The
  transformation is restricted to a pure accumulator-only loop body.
- Canonical pure `*i64` slice-sum loops are vectorized at `-O3` with eight SSE2
  accumulators and 16 input values per iteration, followed by a scalar tail.
  The matcher requires a zero-initialized index and accumulator, a unit-stride
  pointer-indexed read, and no loop side effects; other forms remain scalar.
  The SPSC batch workloads exercise this path in their 64-element consumers.
- Blocking SPSC send/receive paths publish the ring head/tail with a plain
  aligned store, then read the peer waiter flag hopefully and take the locked
  handoff only when the peer may already be parked. Instead of an `MFENCE`, the
  park uses a bounded `FUTEX_WAIT` timeout (`SPSC_PARK_TIMEOUT_NS`,
  `MPSC_PARK_TIMEOUT_NS`, default 1 ms), so a registration that races the
  hopeful read costs a bounded delay rather than a deadlock. The MPSC per-slot
  sequence store and consumed-position publish follow the same protocol. The nonblocking try and spin paths omit the waiter
  protocol; the opt-in `_unchecked` variants also omit the per-operation
  closed-state load and are suitable only for fixed-count transfers whose
  endpoints remain active until completion. Do not close/free the channel
  concurrently with either endpoint. Scalar SPSC calls use caller-saved
  registers for the channel handle. The general MPMC and specialized MPSC
  senders share the `TAIL`-reservation collision backoff. A producer that
  loses the `TAIL` reservation CMPXCHG backs off `MPSC_SEND_RETRY_PAUSES`
  `PAUSE` instructions (default `64`, `0` disables) before retrying; the delay
  applies only on the collision path. The backoff is independent of
  `MPSC_SEND_ADAPTIVE_SPINS` for full-queue waiting and
  `MPSC_RECV_ADAPTIVE_SPINS` for empty-receive waiting. A 2026-11-26 sweep over
  0/32/64/128/256 found 64 best for the combined affinity workloads: the
  E-core distributed generic pair moved from 1.605x to 1.218x of Rust and the
  P-core producers-together MPSC pair measured 1.295x, within run-to-run noise
  of its 256-PAUSE result. The earlier 256 default was tuned for the
  producer-lock path, not this CAS-collision path. The lock matrix tests
  `1, 2, 4, 8, 16, 32, 48, 64, 96, 128` pauses on P-core and E-core affinity
  placements. It runs two rounds by default and shuffles all pause/placement jobs
  within each round to reduce order-dependent thermal and load bias. Each case
  still uses alternating Rust/Protea sample order. Raw output and a CSV summary
  are written under `benchmarks/rust_protea/mpsc-lock-results/`:

  ```sh
  RUNS=30 WARMUPS=5 ROUNDS=2 bash benchmarks/rust_protea/run_mpsc_lock_matrix.sh
  ```

  Set `SHUFFLE_SEED=1234` to reproduce the job order, `PAUSE_VALUES='16 32 48 64'`
  to test a subset, or `OUTPUT_DIR=/path/to/results` to change the result location.
  The script never changes the checked-in standard library: it builds an isolated
  copy for each pause value and modifies only `MPSC_SEND_LOCK_PAUSES`. Re-run the
  channel benchmarks on the target host before treating any setting as a measured
  throughput improvement. The target-host matrix on 2026-11-12 found the
  E-core ratio nearly flat from 64 through 128 (`1.704x` to `1.699x`);
  P-core measurements were noisier, with 2 and 64 statistically close.
  Use `run_mpsc_lock_confirmation.sh` for four shuffled rounds of 2, 8,
  32, 64, and 128 PAUSE values (30 measured runs and 5 warm-ups each).

### MPSC lock polling-interval experiment

The producer-lock backoff can also be tested as a test-and-test-and-set loop.
`MPSC_SEND_LOCK_PAUSES` remains the maximum pause budget (64 in the current
measured configuration); `MPSC_SEND_LOCK_POLL_INTERVAL` controls how many
`PAUSE` instructions occur between read-only checks of the lock. An interval
equal to the pause budget reproduces the previous fixed-delay loop, while 1,
2, 4, 8, 16, or 32 can notice an unlock earlier without issuing repeated
locked CMPXCHG operations while the lock remains held. The default interval follows the pause budget (64 in the measured
configuration), preserving the previous fixed-delay behavior until the new
matrix is measured. Run:

  ```sh
  RUNS=30 WARMUPS=5 ROUNDS=2 bash benchmarks/rust_protea/run_mpsc_lock_poll_matrix.sh
  ```

The script changes only the poll interval in isolated standard-library copies;
it keeps the 64-PAUSE maximum, full/empty spin budgets at 32, and shuffles all
P-core/E-core jobs each round.
- The recurrence workload exercises Protea's narrow `-O3` affine-recurrence
  exponentiation. The Protea source is the ordinary scalar recurrence; the
  compiler composes `x = x*A+C` by binary exponentiation modulo 2^64, reducing
  100M source iterations to at most 27 transform rounds per call. The timed
  benchmark repeats 4,096 calls with slightly varying counts to avoid measuring
  near the CPU clock's resolution limit. Rust implements that
  same algorithm explicitly for an apples-to-apples code-generation comparison.
  The optimization is conservatively disabled if the state, counter, or loop
  bound is address-taken, or if the final counter value is observed.
- The `loop-invariant` workload checks `-O3` loop-invariant code motion: safe
  scalar arithmetic based only on unchanged local values is computed once in
  the preheader instead of on every iteration.
- The `function-calls` workload also checks `-O3` affine induction strength reduction: `i * 3 + 7` becomes a running value initialized to 7 and incremented by 3 each iteration, avoiding repeated multiply/add work at the call site.
- The `common-subexpression` workload checks basic-block CSE at `-O2`/`-O3`
  by embedding the same pure multiply-add twice in one stateful loop expression.
  The Protea IR should contain one `__protea_cse_` temporary per iteration, and
  the backend should reuse its register directly in both consumers. At `-O3`,
  the counted loop is unrolled by two, the additive reduction is split into
  even/odd accumulators, and affine state is advanced with one two-step update
  rather than keeping an intermediate state in memory. The test
  expression is deliberately not the `(x ^ y) + (x & y)` identity, which is
  simplified earlier than CSE.
- The `branching` workload checks the periodic-bit-branch pass. A counted loop
  whose selector is `i & (2^n-1)` is grouped over one complete period; the
  selector becomes a constant in each unrolled copy and a scalar tail handles
  the remainder. This avoids evaluating all branch paths for every iteration.
- The `bitmix` workload checks direct register arithmetic for shifts, XORs, and
  wrapping multiplication without calls or memory traffic. Its unrolled pair
  also checks the xorshift pipeline that carries the next state step while the
  current state is accumulated.
- The `dynamic-array` workload measures owned dynamic-array setup and iteration
  while the array is automatically released at function exit. At `-O3`, the
  pure `total += value ^ round` traversal uses an SSE2 reduction that loads the
  runtime descriptor once, processes thirty-two values per trip, and handles the
  short scalar tail safely. Non-growing local `i64[]` pushes use an inline store
  with the runtime call retained as the null/full-capacity fallback. Setup is
  inside the timed workload so allocation and cleanup are part of the comparison.
- The `slot-table` workload measures `std::slab` entity churn: 512 inserts, 512
  reads through the returned handles, and 512 removals per round for 20,000
  rounds. The table never grows after the first round because removal pushes
  each slot onto the free list, so the timed region is one 8 KiB slot block
  plus the caller's handle array. `slot-table-pairs` swaps the Rust side for a
  hand-written generational slot table with the same layout and algorithms,
  which separates the data structure from per-call language overhead.
- The `register-pressure` workload checks whether several loop-carried values
  stay in registers without unnecessary stack round trips.
- The `nested-loops` and `nested-loops-low` workloads check induction-variable lowering and latch
  generation across nested counted loops. Their affine XOR reductions use four SSE2 accumulators; each vector pair is initialized once and advanced by constant increments instead of recomputing shifts and affine expressions in every vector trip. This reduces the emitted vector hot-loop body from 43 to 23 instructions per eight source values while retaining a scalar tail and modulo-2^64 arithmetic.
- The channel runtime wraps ring indices with a conditional move instead of a
  per-message division or branch. Its spinlock read-spins before attempting
  `cmpxchg`; MPMC send/receive keep the channel handle in a Linux-syscall-safe
  caller-clobbered register to avoid per-message stack saves. Futex epochs advance under the ring
  lock, and waiter-aware empty/full transitions skip unnecessary wake syscalls
  while waking all blocked peers for multi-producer/multi-consumer correctness.
- `std::channel::spsc_new`, `spsc_send`, and `spsc_recv` provide an explicit
  single-producer/single-consumer ring. Producer and consumer own separate
  cache lines for their monotonic indices and use a mask over power-of-two
  storage, so the hot path avoids the shared ring lock and index-wrap branches.
  Full/empty paths briefly spin with `pause` before futex sleep.
  Do not use these calls with additional senders or receivers.
- `spsc_send_batch` and `spsc_recv_batch` publish ring indices once per copied
  chunk, reducing synchronization overhead for workloads that naturally move
  arrays of values. Their common no-waiter path now uses a shared waiter-flag
  load and skips the locked exchange entirely; the exchange and futex wake are
  retained only when a peer may already be sleeping.
- `std::channel::send_batch` and `recv_batch` amortize the channel lock and
  futex transitions over several `i64` values. `send_batch` blocks until all
  requested values are accepted or the channel closes and returns the accepted
  count; `recv_batch` blocks only while empty, then returns up to the requested
  number of queued values. The batch benchmark transfers 64 values per call.

Run on an otherwise idle machine for more repeatable results. For the
construct workloads, pin to one P-core (`--pin 0`) and use at least 5 warm-ups
and 21 measured runs: the min-based ratio then reproduces within 0.005 across
three independent sessions on the reference host. The reported statistic is the
minimum because SMT-sibling interference inflates the median (MAD up to 28% on
the conditional workloads) without changing the interference-free minimum; a
1-ms-scale interference burst costs 24% MAD on a 16-ms window, which is why the
loop workloads time 100,000 traversals (~76 ms) instead of 20,000. Pinning to an
SMT-free E-core (`--pin 4`) drops MAD to 0.1-3.8%, but it also shifts every
ratio by 8-23% (for example `loops-while` goes from 0.984 on the P-core to
1.16-1.21 on the E-core), so P-core and E-core results must not be mixed. The runner pins
each benchmark process with `taskset`, so a suite cannot land on a performance
core in one run and an efficiency core in the next. Single-threaded workloads are pinned to one logical P-core (CPU `0` on the
reference host) instead of the `0,2` pair, so the process no longer migrates
between two physical cores (that alone removes a source of run-to-run variance)
while keeping P-core speed. The remaining MAD comes from SMT-sibling contention
(`constant-division` still spans 4.5-7.9 ms with up to 16% MAD on CPU `0`), which
cannot be removed in software without giving up the core. Use `--pin 4` for a
fully SMT-free (slower but stable) core, or isolate the sibling with root (see
below). Workloads that
spawn threads keep a multi-CPU mask on CPUs `0,2` (the two physical P-cores on
the reference host, whose SMT siblings are `1` and `3`). The
`channel-mpsc-affinity-*` workloads keep the full CPU set because they place
their own threads on specific P/E cores. `threads`, `async-spawn`, and
`waitgroup-fan-in` use `0,1,2,3` (the same two P-cores plus their SMT siblings)
instead, because `thread::spawn` caps concurrent children at the size of the
affinity mask and those workloads run four spawns at a time: a two-CPU mask
makes their third and fourth spawns return null, which turns `threads` into a
timing-dependent checksum and leaves `waitgroup-fan-in` waiting forever.
`sync-mutex-contention` and `sync-rwlock-readers` need the same four-CPU mask
for the same reason (four and three concurrent children respectively), while
`sync-condvar-handoff` runs one worker on `0,2` and `process-spawn-wait` stays
on a single P-core. The
two-producer MPSC workloads (`channel-mpsc-throughput`,
`channel-mpsc-generic-control`) use `0,2,3`, so their producer/consumer triple
runs on three logical CPUs instead of time-sharing two; CPUs `2` and `3` are
SMT siblings, so two of the three threads still share one physical core. The
resolved affinity is printed per workload. Override it with `--pin`:

```sh
# Pin every workload, including the affinity ones, to CPUs 2 and 4
python benchmarks/rust_protea/run_benchmarks.py --workload all --pin 2,4

# Disable pinning to compare against older, unpinned numbers
python benchmarks/rust_protea/run_benchmarks.py --workload all --pin none
```

The scalar workloads use the internal thread CPU clock, which excludes time
when a process is descheduled. The concurrency workloads use monotonic wall
clock because scheduler wait and synchronization are part of what they measure.
CPU-frequency changes, thermal limits, virtualization, host load, and compiler
versions can still affect results. MAD and paired ratios help expose noise.
These are targeted microbenchmarks, not a general language ranking, and do not
replace application-level profiling. Protea's std::async is currently an alias
over its native-thread runtime, so async-spawn measures lifecycle overhead
rather than a Rust async executor. The waitgroup comparison is a matching
completion fan-in shape (waitgroup versus Barrier), not a claim that the
primitives are identical.


The `task-pool` workload compares 1,024 no-op tasks dispatched through Protea's reusable bounded worker pool and a Rust worker pool. It reports elapsed monotonic time and verifies the task completion checksum. Run it with `python benchmarks/rust_protea/run_benchmarks.py --workload task-pool` (see the runner's `--help` for available flags).

### SPSC cache-line layout

The Protea SPSC channel keeps producer and consumer cached remote indices on
separate 64-byte cache lines from the peer-published `HEAD` and `TAIL` counters.
This avoids having a local cached-index store invalidate the cache line that the
other endpoint polls. The channel header is 640 bytes. In addition to dedicated lines
for `SPSC_CACHED_HEAD` and `SPSC_CACHED_TAIL`, the MPMC/MPSC producer lock
occupies its own cache line so receiver waiter registration cannot invalidate
the lock line polled by contending producers, and `MPMC_PUB_TAIL` owns a line
of its own so a consumer polling it does not pull in the exact tail line that
the producer rewrites on every send. The producer publishes that cursor once
per stride, where the stride is the largest power of two not above a quarter of
the ring's capacity (clamped to 1..128), so a large ring moves the line less
often than a small one.

### MPSC sequence layout

The generic MPMC ring keeps each per-slot sequence on its own 64-byte cache
line because a consumer recycles the sequence after reading the payload and
multiple consumers must not share a line. The specialized MPSC receiver does
not recycle the sequence: publishing `HEAD` is enough to release the slot. Its
constructor therefore replaces the generic mapping with 16-byte slots (payload
at `+8`, sequence at `+0`), and the MPSC send/receive paths use the shift stored
in the header. This keeps four MPSC slots per cache line and cuts a 64-slot
sequence array from 4 KiB to 1 KiB. The `-O2`/`-O3` inline `channel::send` and
`channel::recv` fast paths apply only to mode-3 MPMC handles; mode-2 calls use
the runtime MPSC path so they cannot apply the 64-byte shift to the compact
layout.
