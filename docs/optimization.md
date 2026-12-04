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
