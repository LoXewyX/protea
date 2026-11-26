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
