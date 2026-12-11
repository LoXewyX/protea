# Optimization

Protea accepts optimization levels 0-3 through `-O` / `--opt-level`.
See `docs/api-reference.md` for the complete flag list.

## Loop-invariant code motion

At `-O3`, LICM hoists a maximal invariant scalar subtree out of `while`,
`for`, and `for in` loops when none of its inputs are written or
address-taken in the loop. It is deliberately conservative:

- A call makes the loop's memory state unknown, so reads of mutable globals
  are not hoisted across it.
- When the loop contains a call, one-operation invariants such as `base + 1`
  or `depth - 1` stay in the loop. Hoisting one would pin a callee-saved
  register for the whole loop, and that register is usually better spent on a
  value carried across the call. The `recursive-loop` benchmark measures this
  trade-off; removing the guard regressed the benchmark despite freeing a
  register.
- Read-only calls on an unchanged receiver, such as `len()` and `capacity()`,
  are still hoisted.
- Division and remainder are not hoisted because they may trap, and
  address-taken values are not hoisted because a call can observe their
  storage.

## Counted-loop unrolling

At `-O3`, `while i < bound` loops with a canonical `i += 1`, scalar
assignments, and no calls are unrolled by two or four. The unroller currently
accepts only assignment-only bodies; a loop that contains a call or an `if`
needs call-site and control-flow cloning and is left rolled. This is why
`recursive-loop`, whose body calls a recursive function, still runs slower
than the Rust version even though LLVM can prove that function read-only and
unroll it.

## Loop unswitching

At `-O3`, a `while` loop whose body contains an `if` guard that cannot change
is duplicated: the guard is tested once and each copy runs a loop without the
branch. The pass runs after the other loop transformations, so it does not
disturb unrolling or vectorization. It is deliberately narrow:

- the guard must read only one-word scalar parameters, which are immutable;
- no local may be declared in the loop body, because the duplicated copies
  would redeclare it and Protea does not support shadowing;
- address-taken values and array, struct, and range types are excluded.

`recursive-loop` exercises this: its `if depth > 0 { ... walk(...) ... }` guard
is hoisted, so the recursive call is unconditional in the hot copy (484M ->
459M instructions, 1.314x -> 1.194x of Rust's time).

## Constant-trip loop unrolling

A `while i < N` loop whose bound is a literal is expanded N times, up to 12
iterations and a bounded expansion cost. Every read of the counter becomes that
iteration's constant, so `index ^ (a >> 29)` turns into an immediate operand
and the compare, branch, and counter update disappear. The counter is assigned
`N` after the expansion so any later read still sees the value the loop would
have left behind, and dead-store elimination removes it when nothing reads it.

Two restrictions keep the expansion predictable: the body may not declare
locals (the copies would redeclare them, and Protea has no shadowing), and it
may not contain `ret`, because an early exit would be duplicated once per copy.
Calls inside the body are fine: Protea functions cannot capture locals, so a
call cannot change the counter or the carried state between copies.

This mirrors what LLVM does for the Rust reference of `recursive-loop` and is
what brings it from 459M to 400M instructions and 1.194x to 1.014x of Rust's
time. A literal on the left of a commutative operation is also emitted as an
immediate now (`0 ^ x` no longer materialises zero and round-trips it through
the stack), and the identities `0 ^ x`, `0 | x`, and `0 - x` fold away.

A final peephole also removes a copy back into a register that just received
the value (`mov rbx, rax` followed by `mov rax, rbx`), which is what storing a
scalar assignment to a register-local and reading it again emits.

## SSE2 array maps

At `-O3`, a counted `while i < N` loop is lowered to an SSE2 loop when its body
is exactly `dst[i] = src[i]` or a chain of up to three `dst[i] = src[i] OP K`
steps, followed by `i = i + 1`. `N` and every `K` are integer literals, both
arrays are fixed arrays of the same integer element type (`i64`, `u64`, `i32`,
or `u32`) with at least `N` elements, and only `+`, `-`, `^`, `&`, `|`, and
`<<` (by 0 to 63 for 64-bit elements, 0 to 31 for 32-bit) are accepted. The
destination may alias the source because each element is read before it is
written, and the pair loop starts from the induction value the loop actually
has, so `i = 5; while i < 17 { ... }` is handled correctly.

The loop uses `MOVDQU` loads and stores plus `PADDQ`/`PADD`/`PSUBQ`/`PSUBD`/
`PXOR`/`PAND`/`POR`/`PSLLQ`/`PSLLD`, so it does not require 16-byte stack
alignment. Two 64-bit or four 32-bit lanes are processed per trip, and fewer
than `lanes` remaining elements become scalar tail iterations. On a 65,536-element
`dst[i] = (src[i] ^ 4660) + 7` map this lowered the best of five runs from
30.7 us to 12.9 us (2.4x) on the benchmark host, with identical results.

The pass declines any loop with a non-literal bound, more than two statements,
a different induction step, or arrays too small to amortize the preheader.

## SSE2 iota stores

A counted `while i < N` whose body is exactly `a[i] = i` or `a[i] = i + K`
followed by `i = i + 1` is lowered to an SSE2 store loop.
`N` and `K` are integer literals, `a` is a local `i64` fixed or dynamic array
with at least `N` elements (or the runtime length check for a dynamic one), and
the index is the loop counter. Eight XMM registers hold `i+0 .. i+15`; one trip
writes 16 elements with `MOVDQU` and adds 16 to each lane, and a scalar tail
covers the remainder and leaves the counter at `N`. The vectors are built from
the entry value, so `i = 5; while i < 23 { ... }` is handled, and `K` is folded
into the initial broadcast. `pcmpeqd`/`psrlq` manufacture the `[1, 1]` lane
constant, so the kernel needs no `.rodata` pool.

The pass declines an f64 loop plan (where XMM0-XMM15 belong to the plan), a
non-literal bound, a bound below 16, a different step, a fixed-array parameter,
and any other body shape.

Medians of three interleaved pinned `-O2` runs, ps per element, 1 000/10 000:
`benchmarks/arrays` fixed fill **596/597 -> 151/254** (C 321/431, Rust
646/415), fixed write **595/614 -> 150/251** (C 296/369, Rust 304/393), dynamic
write **405/397 -> 169/253** (C 295/369, Rust 176/248). Checksums are
unchanged. Tests: `test_literal_bound_fill_uses_an_sse2_iota_store`,
`test_literal_bound_fill_with_an_offset_uses_the_iota_kernel`,
`test_dynamic_literal_bound_fill_uses_the_iota_kernel` and the native
`test_vectorized_fill_matches_the_scalar_result`.

## Dense literal `match`

An integer `match` with at least four dense literal arms, literal arm values
and a final wildcard is lowered to one `.rodata` table indexed by
`scrutinee - lowest pattern`. The index is clamped with `cmp`/`cmova` against
the span, and the table carries one extra slot holding the wildcard value, so
both an out-of-range selector and a gap between patterns need no branch: the
whole dispatch is `sub`/`mov`/`cmp`/`cmova`/`lea`/`mov`. The pass declines a
non-integer scrutinee or result, guards, bindings, more than one pattern per
arm, a span wider than `max(64, 4 * arms)`, and a lowest pattern that does not
fit a signed 32-bit immediate.

The same table serves every hand-written spelling of the same dispatch. At
every optimization level the pass folds a run of at least four guards into one
`match` when every guard compares the same integer variable to a distinct
literal:

```protea
if x == 0 { ret 11; } if x == 1 { ret 23; } ... ret 97;              // flat
if x == 0 { ret 11; } else if x == 1 { ret 23; } ... else { ret 97; }  // else if
if x == 0 { ret 11; } else { if x == 1 { ret 23; } else { ... } }      // nested
ret if x == 0 { 11 } else if x == 1 { 23 } else { 97 };            // expression
if x == 0 { y = 11; } else if x == 1 { y = 23; } else { y = 97; }  // assignment
```

All five spellings compile to the same instructions; the flat run, the two
statement chains and the assignment form to the value table, the expression to
the same table through `_fold_if_expr_dispatch`.

A guard may be appended to every arm (`if x == 0 && flag { ret 11; }`). When the
guard expression is the same in every arm and is pure, the chain answers
`guard ? table[value] : default`, so the table still applies and one test of the
guard picks the fallback; an unpure or per-arm-different guard keeps the
branches. The assignment form is rejected when the arm writes the scrutinee
itself: the later guards would read the value the previous arm stored, so the
chain is not a pure function of the original selector. This is the shape gcc and LLVM
recognize in C and Rust; the fold is what makes the if chain in
`benchmarks/match` cost the same 2 ns as `match`.

The arm body does not have to be a literal. A statement chain (the flat run and
the `else if` form) has no branchless lowering of its own -- it would emit a
compare chain -- so it folds whatever the arms compute and lets the backend pick
the lowering by cost; the eight-arm computed chain in `benchmarks/match` goes
**17 -> 7 ns**. The `if/else if` *expression* is different: codegen already
lowers it with `cmov`, so folding it into a `match` would only add the
scrutinee temporary to the register pressure; it is folded only when the jump
table is the better lowering, which leaves its cheap form (10 ns) as it was and
turns its heavy form (**33 -> 22 ns**) into a table. A chain with a uniform
guard keeps the literal requirement, because hoisting the guard duplicates the
default expression and that is only free for a literal.

With non-literal arm values two lowerings compete, and the backend picks one
from the cost of the arms. The branchless `cmov` chain evaluates every arm and
keeps the matching one, so it pays the whole arm set; a jump table evaluates
only the selected arm, but pays one indirect jump that an unpredictable
selector mispredicts almost every time. Over the same eight computed arms the
`cmov` chain costs 6 ns and a jump table 14 ns, so cheap arms keep `cmov`. That
flips once the arms do real work: with a two-round mix per arm `cmov` takes
32 ns against 18 ns for the table, because it computes all eight arms.

The choice is made from an estimated instruction count per arm body (`dd`
literal and variable operands are free, an arithmetic node is one instruction,
a call is twenty). `cmov` pays the sum of the arm bodies plus a compare and a
`cmove` each; the table pays one body plus the mispredict. The table wins when
the work `cmov` wastes, `sum - max`, exceeds `JUMP_TABLE_WASTE_LIMIT` (72
estimated instructions). A sweep over eight arms whose bodies cost 2 to 29
estimated instructions (waste 16 to 232) puts the real crossover between 64 and
88: the two lowerings tie at 64 (18 vs 19 ns), the table is 22 % ahead at 88
(18 vs 23 ns) and 2.4x ahead at 232 (24 vs 58 ns), where `cmov` keeps growing
with the arm body and the table stays flat. The limit sits just above the tie so
`cmov` keeps the rows it wins; one multiply per arm wastes 32 and keeps `cmov`,
a two-round mix wastes 128 and uses the table. Arms with calls or other unpure writes are never eligible for
`cmov`, so they always take the table. The table holds 32-bit offsets from its
own address, so it needs no relocation and lives in `.text` next to the arms;
the peephole keeps a label that only a data directive names.

Measured in `benchmarks/match` (medians of three pinned `-O2` runs, 20 M
selections from an LCG, `noinline` dispatchers, identical checksums):
8 constant arms **5 -> 2 ns** (C `switch` 2, Rust `match` 2), 32 constant arms
**20 -> 3 ns** (C 3, Rust 2), and the same arms written as an if chain
**17 -> 2 ns** and **33 -> 3 ns**. Computed arms stay at 6 ns with `cmov`
(7 ns for the if-chain spelling), against C 17 ns and Rust 2 ns; with real work
per arm the light row keeps `cmov` at 10 ns (C 17, Rust 9) and the heavy row
drops **32 -> 21 ns** on the jump table (C 18, Rust 9), **33 -> 22 ns** for the
if-chain spelling.

## Bounds checks

A Protea subscript may be negative, in which case it wraps from the end, so the
backend must normalize it before the bounds test: `mov rdx, rax`, `sar rdx, 63`,
`and rdx, length`, `add rax, rdx`, then `cmp`/`jae`. That is four instructions
per array access that LLVM never emits for the equivalent Rust, because Rust
subscripts are unsigned.

The optimizer now records when a subscript cannot be negative (the induction
counter of the enclosing loop, or an expression built from such counters and
non-negative constants) and the backend then emits the single unsigned
comparison alone. A subscript that already lives in a register is also used
directly in both the comparison and the scaled `lea`, and the base is kept in a
register temporary instead of being pushed and popped around the subscript
evaluation.

A fixed array subscript inside `for i in 0..N` already dropped its check when
`N` equals the array length. Counted `while` loops now do the same for any
literal bound up to the array length (`while i < 1000` on `i64[10000]`), for an
inclusive `while i <= N` (widened to the exclusive limit `N + 1`), for a
bound declared with `const` (the module expander leaves it as `(N as i64)`, so
the guard unwraps the cast), and for a step other than 1 (`while i < 16 { ...;
i += 7 }`): the literal bound still caps the counter, and a positive constant
step keeps it non-negative once the entry guard has proved its start. The
loop-entry guard proves the counter cannot be negative: `cmp i, 0` /
`jl bounds_fail` is emitted once, before the loop, instead of a check per
access.
The guard is only emitted for a straight-line body that unconditionally
subscripts a long-enough fixed array, the counter is neither subscripted
elsewhere nor rewritten before the access, and the loop ends in a positive
constant step, so a negative starting index still traps exactly where the
first access used to. A conditional access keeps its own check. Measured on
one pinned core with 400 rounds of a 10 000-element `i64` array, the same sum
loop costs 0.88 ns per element with a runtime bound and 0.76 with the literal
bound (medians of nine runs; the two highest runs were 1.06 and 1.02, so the
gap is about 13 %).

A local fixed array lives inline in the frame, so its base is `rbp - offset`
and the scaled index folds into the same instruction: `values[i]` becomes one
`lea rax, [rbp + rax*8 - offset]` instead of a base `lea`, a copy of the index
and a second `lea`. On the literal-bound benchmark this took fill from 0.88 to 0.63 ns per element at 10 000 elements and write from 0.88 to 0.62.

A `while i < N { total += values[i]; i += 1 }` with a local `i64` array and a
literal `N` is lowered as a reduction instead of a loop: eight SSE2
accumulators process 16 elements per trip with unaligned `MOVDQU` loads, a
horizontal `PADDQ` fold produces the vector part, and a scalar tail covers the
remaining 0..15 elements. The counter is set to `N` afterwards, so code after
the loop sees the same post-state, and one `cmp i, 0` / `jl bounds_fail` before
the first load keeps the trap for a negative start. A dynamic `i64[]` takes the
same lowering after one runtime check that the length reaches `N` (and that the
handle is not null), which is exactly where the scalar loop would have trapped.
Fixed arrays selected for this reduction are over-aligned to 16 bytes in the
frame, so a zero-based pass starts on an aligned address; aligned `MOVDQA`
loads measured no faster than `MOVDQU` on the benchmark, so the kernel keeps
`MOVDQU` and also handles odd starting indices. The transform is declined
inside an enclosing f64 loop plan (XMM0-XMM8 belong to it).

A strided form (`i += 7`) has no contiguous run to load, so it is not
vectorized; it is emitted as a pointer walk with the counter and the
accumulator in registers (`add r8, qword [r11]`, `add r11, 56`, `add r10, 7`)
instead of the generic lowering, where the accumulator lives in its frame slot
and every trip is a store-to-load chain. On the array benchmark the sequential
sum fell from 0.90-1.33 ns to 0.15 ns per element at 1 000 and 0.26 at
10 000, and the stride from 0.61/0.19 to 0.09/0.10 ns.

A final peephole folds `mov rax, src` followed by `mov dst, rax` into a single
`mov dst, src`. Every expression is evaluated in RAX, so reloading a
frame-resident pointer into a local register cost two instructions per loop
iteration. The liveness test that guards the fold only treats `mov`, `lea`,
`pop`, and the extending moves as overwrites of RAX; `add rax, rX` and friends
read the old value, and `mul`/`div`/one-operand `imul`, `cdq`, and `ret` consume
RAX implicitly. Treating any `rax` destination as an overwrite miscompiled the
magic-division lowering by deleting the dividend load.

The same reasoning trims the `std::slab` churn loop further, by up to two
instructions per iteration. An address that has to survive a branch is formed
straight in the preserved register that holds it (`lea r15, [r11 + rbx*8]`)
instead of being computed in RAX and copied; a store of a two-result call's
error into a frame slot followed immediately by a comparison of that slot
against zero becomes a register test when the slot appears nowhere else in the
function, which is the shape of every `let v, err = f(); if err == null`; and
`j<cc> L1 / jmp L2 / L1: / L2:`, which is how an empty handler is emitted, is
just `j<!cc> L2`. Together they take `slot-table-pairs` from 1.3256G to 1.2896G
instructions (-2.7%) with the checksum unchanged.

This is what `slot-table-pairs` needed: its `get` and `remove` loops read
`handles[i]` once per entity, and the fixup, the push/pop pair, the null test on
the handle, and the reload of the base pointers added up to roughly twice the
instructions of the hand-written Rust slot table (2.03x -> 1.81x of Rust's time,
1.57G -> 1.40G instructions). The remaining gap is register allocation: the
`table` and `handles` pointers are reloaded from the frame on every iteration
instead of staying in callee-saved registers, which the Rust version does.

## Self-tail calls and guard clauses

A direct tail call to the function itself reuses the current frame and turns
its body into a loop. When every parameter is a one-word scalar held in a
callee-saved register, the argument values are written straight into those
parameter registers and the jump re-enters the body after parameter
initialization. Staging them through the System V argument registers and
reloading them at the loop header costs three extra moves per iteration; the
direct form emits the same three moves as the system compiler's loop (Tak and
Ackermann both shrink their per-iteration instruction count).

`if cond { ret ...; }` with no `else` is emitted as an inverted branch to a
block placed after the function's epilogue. The common path falls through
instead of jumping over the rare return, which is the shape of every recursion
base case (`tak`, `ackermann`, `nqueens`).

`std::slab` operations inline their success path at the call site and keep the
runtime call for a null table, a stale handle, and free-list growth. A hot
entity loop otherwise pays a call, a return, and the ABI argument staging per
element for a leaf the size of the inline body.

## Register allocation

Hot scalar locals are assigned from the callee-saved set (`rbx`, `r12`-`r15`)
so their values survive calls. Expression temporaries use the remaining
callee-saved registers, or the machine stack when none is free. Function-wide
allocation is greedy and interval-based rather than a graph-coloring
allocator; the register-pressure estimate reserves enough temporaries for the
deepest expression in the function.

In functions with calls, `r10` can satisfy one expression temporary when the
opposite side is a narrow integer subtree with no call, division, variable
shift, array access, or 64-bit immediate. The allocator counts that slot, so a
loop-carried local can take the last callee-saved register instead of
spilling. On `recursive-loop` this removed the store/load of the carried `c`
value from the loop and moved the ratio from 1.493x to 1.307x Rust's time
(minimum of 9 runs).

Call-free scalar leaf functions can also use caller-saved registers for locals
and temporaries: `r8`/`r9` when the body has no division, or `rcx` for
non-power-of-two constant division. This avoids unnecessary callee-save
traffic.

## Counting the cost

Use the Rust/Protea benchmark harness in `benchmarks/rust_protea`:

```sh
.venv/bin/python benchmarks/rust_protea/run_benchmarks.py \
    --workload recursive-loop --runs 9 --warmups 3 --stat min
```

A ratio above 1.0 means Protea took longer. Report the minimum and the paired
median; do not claim a speedup from a single run.

## Known gaps

[`codegen-audit.md`](codegen-audit.md) audits the assembly of a real program
(`examples/fractal_window.p`) and lists what the generator still leaves on the
table, with counts taken from the archive: `f64` arguments crossing registers,
blanket XMM home parking around calls, no inlining for helpers that touch
memory, loop counters living in the frame, and the missing FMA contraction.
