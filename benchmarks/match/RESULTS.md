# `match` versus an if/else chain, C `switch` and Rust `match`

Integer dispatch at three widths. Every dispatcher is `noinline` (Protea
`noinline`, C `__attribute__((noinline))`, Rust `#[inline(never)]`), and the
loop feeds it a 64-bit LCG so the selector is unpredictable: 20 000 000
iterations, pinned to one core, `-O2`, medians of three interleaved runs. All
three programs print the same checksums (`1149831226`, `3574493271`,
`839959086`), so the workloads match.

* **constant arms** -- each arm returns a distinct literal, so the row isolates
  the dispatch itself;
* **computed arms** -- each arm returns `y * K + i`, where `y` is a second
  argument, so the arm value cannot fold to a constant;
* **wide** -- 32 constant arms.

| Shape | Protea | C | Rust |
|---|---:|---:|---:|
| `match`, 8 constant arms | **2 ns** | 2 ns | 2 ns |
| if chain, same arms | **2 ns** | 2 ns | 2 ns |
| `match`, 8 computed arms | **6 ns** | 17 ns | 2 ns |
| if chain, computed arms | **7 ns** | 17 ns | 2 ns |
| `match`, 32 constant arms | **3 ns** | 3 ns | 2 ns |
| if chain, 32 arms | **3 ns** | 3 ns | 2 ns |

## What Protea does

`match` on an integer with dense literal patterns and literal arm values is
lowered to a branchless table lookup in `.rodata`: the scrutinee is shifted by
the lowest pattern, clamped with `cmp`/`cmova`, and used to index one
`mov rax, qword [table + index*8]`. An extra final slot holds the wildcard
value, so the out-of-range case needs no branch.

The optimizer runs the same lowering on every hand-written spelling of the same
dispatch, so the rows above for the if chain are the table too (17 -> **2 ns**
with eight arms, 33 -> **3 ns** with thirty-two):

```protea
// flat early returns
if x == 0 { ret 11; } if x == 1 { ret 23; } ... ret 97;

// else-if expression
ret if x == 0 { 11 } else if x == 1 { 23 } else { 97 };

// else-if assignments
if x == 0 { y = 11; } else if x == 1 { y = 23; } else { y = 97; }
```

That is exactly what gcc and LLVM do with the C and Rust if chains, which is
why all three languages now agree on the constant rows. The assignment form
refuses to fold when the arm writes the scrutinee itself, because later guards
would then read the value a previous arm stored.

With non-literal arm values the dispatch falls back to the branchless `cmov`
chain: it evaluates all eight arms (6 ns) instead of one, but still beats C's
branch chain (17 ns), which mispredicts on the unpredictable selector. Rust
wins that row (2 ns) with a jump table.

The same choice is made for an if/else chain with computed arms. A flat
`if x == 0 { ret y * K; }` run and an `else if` statement chain have no
branchless lowering of their own, so the optimizer folds them into a `match`
and the backend picks `cmov` or the table by cost: the eight-arm computed
chain goes **17 -> 7 ns**. An `if/else if` *expression* is already lowered
branchlessly by codegen, so it is only folded when the table wins; its cheap
form keeps that chain (10 ns) and its heavy form becomes a table (**33 -> 22 ns**).

## Reading the `if` rows

All three compilers turn an if/else chain over constant arms into the same
table the `switch` gets, so those rows are not measuring a compare chain at
all. Protea used to emit the chain literally (17 ns for eight arms, 33 ns for
thirty-two); the new optimizer pass rewrites it before codegen. The fold is
deliberately narrow: all guards must compare the same integer variable to a
distinct literal, each then-branch must be a lone `ret` (or a lone assignment
to the same local) and a `ret` must end the run. Anything else (a different
scrutinee, a non-integer result, a missing default) keeps the original chain.

The arm body no longer has to be a literal. A statement chain folds whatever
the arms compute, and the backend then chooses the lowering by arm cost, which
is what gcc and LLVM do with a `switch` of computed arms. An `if/else if`
expression is different: codegen already lowers it branchlessly with `cmov`, so
folding it into a `match` would only add the scrutinee temporary to the
register pressure. It is therefore folded only when the jump table is the
better lowering, which keeps the cheap form exactly as it was.

## The three spellings of the same chain

```protea
if x == 0 { ret 11; } if x == 1 { ret 23; } ... ret 97;              // flat
if x == 0 { ret 11; } else if x == 1 { ret 23; } ... else { ret 97; }  // else if
if x == 0 { ret 11; } else { if x == 1 { ret 23; } else { ... } }      // nested
```

All three now lower to the same code. Only the flat run used to fold: the
`else if` folder compared each arm's assignment target and required one, so an
arm that simply returns (which has no target) rejected the whole chain, and a
nested `else { if ... }` is the same tree with no `else if` sugar. Both
spellings therefore stayed compare chains while the flat run became a table.

Each row below is its own binary (identical arms, light and heavy), so code
layout cannot favour one spelling; medians of five interleaved pinned `-O2`
runs:

| Spelling | light arms | heavy arms |
|---|---:|---:|
| flat `if`/`if` | 8 ns (`cmov`) | 19 ns (jump table) |
| `else if` | 8-9 ns (`cmov`) | 19 ns (jump table) |
| nested `else { if }` | 8-9 ns (`cmov`) | 19 ns (jump table) |

The emitted instruction streams are identical, not merely similar: 76
instructions with 8 `cmove`s for the light arms, and 254 instructions with the
jump table for the heavy ones.

## Reproduce

```
./proteac.py benchmarks/match/benchmark.p -O2 -o /tmp/match_p
cc -O2 -o /tmp/match_c benchmarks/match/benchmark.c
rustc -O --edition 2021 -o /tmp/match_rs benchmarks/match/benchmark.rs
for run in 1 2 3; do
  taskset -c 0 /tmp/match_p
  taskset -c 0 /tmp/match_c
  taskset -c 0 /tmp/match_rs
done
```

## Dispatch with work per arm

The rows above isolate dispatch: every arm returns a literal or a one-multiply
value. Real arms usually do more, and that changes which lowering wins. Same
harness, eight arms, selector 0..15, `u64` arm values:

| 8 arms, work per arm | Protea `match` | Protea if chain | C | Rust |
|---|---:|---:|---:|---:|
| light: `(y + k) * (y + k + 7)` | **10 ns** (`cmov`) | **10 ns** (`cmov`) | 17 ns | 9 ns |
| heavy: two-round splitmix mix | 21 ns (jump table) | 22 ns (jump table) | **19 ns** | 9 ns |

`cmov` evaluates **every** arm before selecting one, so its cost grows with the
arm bodies: it wins while the arms are cheap (10 vs 17 ns for one multiply) and
loses once they are not. The compiler now makes that choice itself, from an
estimated instruction count per arm: the table is picked when the work `cmov`
would waste by evaluating the other arms (`sum - max` over the arm bodies)
exceeds 72 estimated instructions. Light arms waste 32 and keep `cmov`; the
two-round mix wastes 128 and switched to a jump table, which is why that row
went from 32 ns to **21 ns** (**33 -> 22 ns** for the if/else chain). Rust's
9 ns in both rows is its own jump table (and, for this harness, likely LLVM
specializing the constant `y`).

This is the cost the literal table avoids entirely: with literal arms no arm is
evaluated at all, so that path is insensitive to arm cost. It is only the
non-literal (computed) fallback that trades `8 * work` for a mispredicting
indirect jump.

## Jump table versus `cmov` for computed arms

Measured before spending an implementation on it. Three dispatch forms over the
same eight computed arms (`y * K + i`, `y` read through `volatile` so it cannot
fold), same 20 M-selection LCG harness, `-O2`, pinned, three runs:

| Dispatch for computed arms | ns/op |
|---|---:|
| `cmov` chain (what Protea emits) | **6** |
| jump table, branchless default slot | 14 |
| jump table as gcc emits it for `switch` (bounds branch) | 17 |
| compare/`branch` chain | 17 |

On an unpredictable selector the indirect jump misses almost every time, and
that mispredict costs more than evaluating all eight arms behind `cmov`. The
difference is large (2-3x) for cheap arms, so cheap computed arms keep the
`cmov` chain. The worked-arms table above shows the other side of that trade:
once an arm costs more than a few operations, the jump table is the better
choice because `cmov` evaluates all eight. The backend now decides between the
two from an estimated instruction count per arm body: `cmov` pays the sum plus a
compare and a `cmove` per arm, the table pays one arm plus the mispredict, and
the table wins once the wasted work (`sum - max`) passes 72 estimated
instructions (see the calibration table below). Arms that are not pure (a call, a write) are never eligible for
`cmov` and take the table directly. The table stores 32-bit self-relative
offsets in `.text`, so no relocation is needed.

## Calibrating the threshold

The limit is an estimate, so it was measured. Eight arms plus a default whose
bodies are `m` multiply/xor rounds (`m` = 1..10, estimated cost 2..29
instructions, waste `8 * cost` = 16..232), one 20 M-selection binary per row and
per forced lowering (`-O2`, pinned, medians of five runs):

| Estimated waste | `cmov` | jump table |
|---:|---:|---:|
| 16 | **6 ns** | 16 ns |
| 40 | **12 ns** | 18 ns |
| 64 | **18 ns** | 19 ns |
| 88 | 23 ns | **18 ns** |
| 112 | 28 ns | **18 ns** |
| 160 | 39 ns | **19 ns** |
| 232 | 58 ns | **24 ns** |

The two lowerings cross between 64 and 88 wasted instructions; the estimate is
therefore accurate to about one arm round. The limit sits at 72, just above the
tie, so `cmov` keeps the rows it wins and the table needs a clear margin. Above
the crossover the table is flat (18-24 ns) while `cmov` keeps growing with the
arm body, and at 232 it is 2.4x ahead.

## What is left

- Computed arms keep `cmov` until the estimated waste passes the threshold; the
  estimate is a per-node count, not a profile. The sweep above puts the real
  crossover within one arm round of it.
- Sparse literal patterns (few arms, a large span) keep the `cmov` chain; the
  table would be mostly wildcard entries.
- The fold only recognizes a literal comparison per arm. Guards such as
  `if x == 0 && flag { ... }` or `if x != 0` keep the original control flow.
