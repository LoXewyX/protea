# Call-site cost by argument count

Every callee is `noinline` and does one add per parameter. Each argument is the
result of another `noinline` call (`mix`), so the caller cannot use the
direct-register fast path for a plain scalar: a nested-call result has to
survive the evaluation of the arguments that follow it, and that is the staging
this benchmark measures. `mix` costs the same in every row; what grows from
arity to arity is the outer call plus the placement of its arguments -- the
direct destination of the last one and one staged word per earlier one.

Every timed loop is its own `noinline` function. Putting the nine loops in one
`main` made the rows depend on each other's code size: the same program with
the arguments staged on the stack measured 5.8 ns for arity 5 and 2.4 ns for
arity 6, while that one loop measured 2.15 ns alone.

20 000 000 calls per row (5 rounds of 4 000 000), `-O2`, pinned to CPU 0,
medians of 9 runs for the current build and 6 for the stack comparator. The checksum (`920003310000000`) is identical on every run
and on both builds.

| Arguments | ns per call |
|---|---|
| 0 (call floor) | 0.307 |
| 1 (last argument direct) | 0.553 |
| 2 (one intermediate) | 0.963 |
| 3 (two intermediates) | 1.315 |
| 4 (three intermediates) | 1.693 |
| 5 (four intermediates) | 2.165 |
| 6 (five intermediates) | 2.359 |
| `&str` first, scalar last | 1.420 |
| scalar first, `&str` last | 1.228 |

The first row is the bare `call`/`ret`, and the one-argument row adds one `mix`
call plus the direct `mov rdi, rax`, so ~0.30 ns is a call. From arity 1 to 6
the cost grows ~0.37 ns per argument, of which ~0.30 ns is the extra `mix` and
~0.05 ns the placement of a finished result.

The two `&str` rows are not comparable with the scalar arities: their callee
reads the length through `byte_len`, which is a call, because `&str` has no
indexing and raw-pointer access needs `@unsafe`. Both rows carry that floor
identically. The difference between them is placement only: the pair is two
words, and `scalar first, &str last` writes both directly from the value
registers.

## The five-argument anomaly was loop alignment

At first the arity-5 row measured 5.8 ns against 2.4 ns for arity 6, and a
standalone build of that same loop measured 2.15 ns -- the number was moving
with the code around it. Disassembling the two versions showed the loop body
was identical up to the staging of the arguments, so the cost was not the
staging: with the loop entry aligned to 16 bytes, this loop's first
instructions straddle a 32-byte fetch window, and that shape reads ~2.5x
slower on this machine (Meteor Lake). Re-assembling the same `.asm` with
`align 32` on the loop label brought it back to 2.1 ns without touching a
single instruction.

The compiler now emits `align 32` for loop entries (`protea/codegen/loops.py`),
the same rationale as the 16-byte function-entry padding that already exists:
a hot loop should not move because an unrelated edit shifted its address. The
cost is at most 16 extra padding bytes per loop (text +1.8% on the gfx
benchmark, +7.8% on this small one) and the gfx render stays inside the noise
(31.9 ms both ways, interleaved). See `docs/codegen-audit.md` (16.2).

## Before: staging everything on the stack

The comparator is the pre-change lowering, rebuilt by temporarily restoring
`push`/`pop` staging for every argument, including the last (the exact shape
this path replaced). Both builds use the 32-byte loop alignment, the same
program and the same checksum; runs are interleaved.

| Arguments | stack staging | destination plan | Delta |
|---|---|---|---|
| 0 | 0.304 | 0.307 | +0.003 |
| 1 | 0.547 | 0.553 | +0.007 |
| 2 | 0.974 | 0.963 | -0.011 |
| 3 | 1.314 | 1.315 | +0.001 |
| 4 | 1.655 | 1.693 | +0.039 |
| 5 | 2.132 | 2.165 | +0.033 |
| 6 | 2.372 | 2.359 | -0.013 |
| `&str` first, scalar last | 1.391 | 1.420 | +0.030 |
| scalar first, `&str` last | 1.321 | 1.228 | -0.093 |

With the layout artifact removed, **the two placements are the same speed**:
the deltas change sign by row and sit inside the run-to-run scatter (about
+/- 0.05 ns, with the two `&str` rows the largest at +0.03 and -0.09 in
opposite directions). That is the honest result. The destination plan is an
instruction-count and emission win -- one `push`/`pop` pair per staged
argument becomes two `mov`s, and the last argument avoids the stack entirely
-- not a measurable speedup: the stack engine already handles a push/pop pair
cheaply. The benchmark stays as the regression guard for the path.

## Reproduce

```
./proteac.py benchmarks/calls/benchmark.p -O2 -o /tmp/calls_bench
taskset -c 0 /tmp/calls_bench
```

The A/B column needs the temporary stack-staging patch described above; the
current tree always plans the destination, so only the right-hand column
reproduces from a clean checkout.
