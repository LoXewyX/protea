# `std::math` benchmark: Protea vs libm

`benchmark.p` and `benchmark.c` run the same sample through each function
(`(i % 1000)/100 - 4`, scaled per domain), sum the results so nothing is dead
code, and report the checksum plus the nanoseconds spent in the loop. Both
programs warm the code paths first (the first function measured would otherwise
pay for the cold instruction and data caches of every helper it pulls in), and
the runner keeps the best time per function over five runs and refuses to print
a table if the two programs computed different checksums.

- Date: 2026-12-04
- CPU: Intel Core Ultra 5 125U, Linux x86-64
- Build: `proteac.py benchmarks/math/benchmark.p -O3`, `cc -O2 benchmark.c -lm`
- Runs pinned with `taskset -c 0`, 200 000 calls per function.

Run it with:

```sh
python3 benchmarks/math/run_benchmarks.py
```

## Results

The `base` row measures the loop and the sample with no math call, so it is the
floor every entry pays; the table subtracts it (`0.95 ns` for Protea, `0.94 ns`
for C — the sample divides by a constant, and both compilers keep the `divsd`).
`sample` is inlined at `-O3`, so the floor is the loop itself in both
languages.

| Function | Protea | C libm | Protea / C |
| --- | ---: | ---: | ---: |
| `ln` | 7.02 ns | 3.86 ns | 1.82x |
| `exp` | 6.34 ns | 2.93 ns | 2.16x |
| `sqrt` | 1.45 ns | 1.42 ns | 1.02x |
| `sin` | 6.88 ns | 6.09 ns | 1.13x |
| `cos` | 6.89 ns | 6.01 ns | 1.15x |
| `tan` | 5.82 ns | 6.00 ns | 0.97x |
| `atan` | 5.32 ns | 4.46 ns | 1.19x |
| `asin` | 7.82 ns | 4.22 ns | 1.85x |
| `acos` | 7.36 ns | 4.51 ns | 1.63x |
| `cbrt` | 10.68 ns | 9.71 ns | 1.10x |
| `floor` | 0.67 ns | 0.95 ns | 0.70x |
| `pow(x, 2.5)` | 18.43 ns | 10.71 ns | 1.72x |
| `sinh` | 8.87 ns | 9.53 ns | 0.93x |
| `cosh` | 8.64 ns | 9.37 ns | 0.92x |
| `tanh` | 8.85 ns | 12.37 ns | 0.72x |

### After the SSE calling convention

One more codegen change sits on top of these rows but is reported separately:
the table was taken on a quiet host, and the A/B that measures the
calling-convention change ran while this machine was under load (load average
2), so only the paired ratios are comparable. `f32`/`f64` arguments now travel
in `xmm0`-`xmm7` instead of crossing into a general-purpose register, call
sites write a pure `f64` tree straight into its argument register, and a
read-only parameter whose reads all precede the first real call is homed in
`xmm8`-`xmm15` without a park. Interleaved A/B of two binaries from the same
compiler (`taskset -c 3`, 24 passes, minimum of 200 000 calls): `ln` -5.4 %,
`exp` between neutral and -2.3 % depending on the session, `tan` -4.1 %,
`atan` -3.5 %, `sinh` -6.5 %, `cosh` -7.8 %, `tanh` -5.0 %. `sin`, `cos`, `asin`, `acos`, `sqrt`, `cbrt`, `pow` and `floor`
stay inside the 1-3 % band the host repeats at, so nothing is claimed for them.
Generated code: `exp` 70 -> 66 instructions with one callee-saved register
fewer, `tan` 72 -> 70, `asin` 73 -> 70, `acos` 78 -> 73, and `sqrt` is
frameless again. The return stays in `rax`: delivering it in `xmm0` pays a
`movq rax, xmm0` wherever the caller does not immediately feed an XMM tree.
`benchmarks/gfx_bench` is byte-identical and its render moves 32 230 -> 32 129
us at the minimum of 11 paired runs.

`tan`, `sinh`, `cosh` and `tanh` are now faster than libm, and `sqrt`, `floor`
and `cbrt` are within 10%. The last step was a codegen fix, not a new
algorithm: the mirror of an XMM home no longer has to be written after every
step that updates the home.

A homed `f64` local keeps its value in `xmm8`-`xmm15` while a region runs and a
GPR or frame slot mirrors it for the paths that cannot read the register. That
mirror was rewritten after *each* Horner step, so `exp` spent 12 of its 85
instructions writing a GPR that nothing read: `movq rbx, xmm11` and
`movq r12, xmm12`, one per multiply-add, and `ln` spent 12 of 110 the same way.
Each of those is an XMM-to-GPR move, which only port 5 can execute, so twelve
of them cost twelve cycles of a call that measures 12-13. The mirror is only
read by three things -- call parking, the store-back at a region exit and the
self-tail reload -- and all three write it from the home before reading it, so
the per-step store was pure overhead. The sync is now deferred: the home is
marked pending and the mirror is written only when one of those readers comes
along (a park into a *shared* spill slot keeps it pending, a park straight into
the mirror satisfies it, and a region exit drops whatever it could not flush
because the register is about to be recycled). `exp` drops from 85 to 70
instructions, `ln` from 110 to 98, `tan` from 81 to 72 and `atan` from 83 to 76.

Measured A/B, two binaries built by the same compiler with the change on and
off and run interleaved (`taskset -c 3`, best of five): `ln` 9.67 -> 6.97 ns
(1.39x), `exp` 8.36 -> 6.35 (1.32x), `tan` 6.60 -> 5.83 (1.13x), `atan` 5.61 ->
5.35 (1.05x). The rows that call `exp` or `ln` moved with them without any
change of their own: `pow` 22.81 -> 18.37 ns (1.24x), `cosh` 10.54 -> 8.67
(1.22x), `tanh` 10.46 -> 8.82 (1.19x), `sinh` 10.64 -> 9.03 (1.18x); the rest
stayed inside the 2-3% the machine repeats at, which is what the `sin`/`cos`,
`asin`/`acos` and `cbrt` columns show. Checksums are identical by construction
(the runner refuses to print the table otherwise), the graphics benchmark and
`examples/fractal.p` stay byte-identical, the differential fuzzer finds nothing
in 60 cases and the suite is green (1198 passed, 2 skipped, 667 subtests).

`sqrt` is level with libm: it lowers to a single `sqrtsd`, while the C compiler
still has to call `sqrt`. `tanh` is faster because the libm version is
expensive (two `exp` calls) and Protea's is a small rational plus one
reciprocal.

`floor` moved most and now beats libm: 3.10 -> 0.79 ns (3.14x -> 0.80x). Its body
used to be a hand-written exponent test plus an integer conversion, worth a
call with a frame for what is one instruction, and the fixed cost of the call
dominated the cheapest function in the table. `std::math::floor` is now
`floor_f64(value)`, an intrinsic that emits SSE4.1 `roundsd xmm0, xmm0, 1` --
which also leaves infinities and NaN alone -- with a truncation-plus-correction
sequence for `--cpu baseline`. The body is a single expression with no locals,
so the inliner collapses it into the caller and the loop pays neither a call
nor a frame. `ceil`, `trunc` and `round` follow the same shape (`round` is
`floor_f64(value + 0.5)`, unchanged semantics).

The whole table moved in one step when the augmented assignment learned to fold
into the XMM home of its target. Every loop in the benchmark is
`acc = acc + f(x)`, and the target has an XMM home, but the compound path read
the target back out (`movq rax, xmm8`), saved it in a temporary GPR for the
length of the right-hand side, and added there (`movq xmm1, r14 / addsd`).
Since a call parks each live home in a preserved mirror and reloads it
afterwards, the home still holds the accumulator when the right-hand side
finishes, so the update can be `addsd xmm8, xmm0` in place -- no copy, no trip
through the integer domain, and the loop-carried value stays in the register
the next iteration reads. All 16 rows gained: `sqrt` 1.72 -> 1.46 ns
(1.17x -> 1.01x), `ln` 10.80 -> 10.06, `exp` 9.49 -> 8.83, `sin` 7.60 -> 7.07,
`cos` 7.57 -> 7.09, `tan` 7.57 -> 7.02, `atan` 7.17 -> 6.67, `asin` 8.71 ->
8.09, `acos` 9.74 -> 9.07, `cbrt` 13.91 -> 12.88, `floor` 3.44 -> 3.10, `pow`
23.92 -> 23.48, `sinh` 11.84 -> 11.35, `cosh` 11.61 -> 11.09, `tanh` 11.70 ->
11.15. The whole binary, against the same compiler with the change disabled:
414.8M -> 399.1M instructions (-3.8%) and 144.4M -> 137.0M cycles (-5.1%),
with identical checksums. The pass that stops parking a home around a call
that cannot touch it contributed 0.1% of that on its own; the rest is the
folded update, which is why it also moves the rows whose callee still uses the
high half of the register file.

One experiment in the other direction is worth recording because it looks like a
free win and is not. `_scale_by_power_of_two` is a tail call from `exp`, `ln`,
`pow` and the hyperbolics, and each caller kept a frame only to restore it
before the jump, so inlining it should have paid for itself. It did remove the
frame -- `exp` no longer touches `rsp` -- but the split it uses to keep `2^k` in
range at the extremes became two multiplies on every call, and the row went
8.87 -> 10.22 ns (3.02x -> 3.49x). `pow` 23.36 -> 24.46, `sinh` 11.37 -> 12.04,
`cosh` 11.12 -> 11.67, `tanh` 11.21 -> 11.81; `ln`, which does not use the
scaler, was unchanged. Reverted.

The remaining gap in `exp` is the polynomial itself, thirteen multiply-add
pairs, so the compiler grew a `fma_f64(a, b, c)` intrinsic (`vfmadd213sd` with
a single rounding, `mulsd`+`addsd` when the CPU lacks FMA3). Converting the
Horner chains to it was first measured and reverted at `exp` 8.86 -> 11.50 ns
and `ln` 9.98 -> 12.80: each step paid the FMA3 branch and, worse, the
assignment stopped folding into the XMM home, so the accumulator went through
RAX on every term.

Both causes are now gone. A function that calls `fma_f64` is emitted twice --
a body with `vfmadd213sd` and a portable one -- behind a stub that tests the
probed flag and jumps once, so the dispatch is outside any chain; and
`acc = fma_f64(acc, x, c)` folds into the home of `acc` like `acc = acc * x + c`
always did, which makes a step one instruction. The table gained across the
board: `exp` 8.86 -> 8.36 ns (3.01x -> 2.84x against libm), `ln` 9.98 -> 9.75
(2.58x -> 2.52x), `pow` 23.33 -> 22.04 (2.17x -> 2.05x), `sinh` 11.32 -> 10.61,
`cosh` 11.07 -> 10.45, `tanh` 11.21 -> 10.46 (0.91x -> 0.84x), with identical
checksums. The dispatch also exposed a real bug in the parking pass, which read
`call` edges only and therefore dropped the parking around a stub whose body is
a single `jmp`; tail jumps are edges now.

The same rewrite went into the kernels of `tan` and `atan`, where it also wins:
`tan` 7.05 -> 6.59 ns (1.17x -> 1.09x) and `atan` 6.66 -> 5.62 (1.48x -> 1.24x).
It was tried and reverted for `sin`/`cos` -- `_sin_series` and `_cos_series` are
short calls, so a dispatch stub sat in front of every one and the rows went
7.05 -> 8.30 ns -- and for `sinh`/`cosh`/`tanh`, whose polynomials only run
below 0.5 and whose remaining cost is `exp`, so those rows stayed inside the
noise band either way.

`cbrt` was the next one. Its seed polynomial is now cubic (Chebyshev nodes on
the mantissa, 1.3e-2 relative instead of the old quadratic's 4.2e-2), which
buys two Halley steps where four Newton steps used to run for the same 4 ulp
worst case, and the `%`/`/` pair that split the exponent became one division by
three with the remainder recovered by a multiply. `cbrt` 12.85 -> 10.97 ns
(1.33x -> 1.13x). A degree-8 seed with two Newton steps was measured at
17.88 ns and abandoned: eight dependent Horner steps cost more than the
division they remove.

`ln` keeps its kernel. An fdlibm-style rewrite -- two short chains over
`w = s^4` plus the compensated `LN2_HI`/`LN2_LO` tail -- was implemented from
the reference structure and measured at 262 ms against 223 ms over 20M calls
(17% slower), and it also moves the last bit of every result, so the fractal
and the graphics benchmark would stop being byte-identical. The compensation
adds about eight operations and a serial tail to a kernel whose two chains
already run in parallel, and the reduction and coefficient split are the same
idea in both.

`acos` lost a whole call: its middle band answered `PI/2 - asin(value)`, and
`asin` re-ran the NaN check, the absolute value, two range tests and another
call into the core. The core's range already contains `value` there and the
core is odd, so `1.5707963267948966 - _asin_core(value)` is the same value bit
for bit: `acos` 9.07 -> 7.65 ns (2.00x -> 1.66x). `asin` stays at 8.04 ns
(1.88x): its kernel was rewritten three other ways without success -- fused
steps inside `_asin_core` (8.32 ns), a degree-11 Chebyshev interpolant of
`(asin(v) - v)/v^3` that is 1 ulp and drops the `divsd` (9.12 ns, because
eleven dependent steps cost more than five and six in parallel plus one
division), that interpolant fused (8.69), and an `inline fn` core with the
inliner's marked limit raised to 40 nodes (11.39, and still not collapsed).
Inlining the kernel by hand measured 7.68 ns and was rejected as source
duplication across `asin` and `acos`.

`sqrt` moved before that, from 1.36x to 1.17x (1.96 -> 1.72 ns; the same loop
measured 578.9 -> 534.0 us in a paired run, -7.8%, and a second session with a
5% slower baseline reproduced 1.19x). Its body used to read the
parameter twice (`if value <= 0.0 { ret 0.0; } ret sqrt_f64(value);`), which no
inliner can collapse without duplicating the argument, so every call paid the
call itself plus the frame and the two-branch clamp. It is now
`sqrt_f64(max_f64(0.0, value))` -- one read of the parameter, no branch -- and
the backend lowers it to `maxsd` plus `sqrtsd` in five instructions with no
frame: `movsd xmm0,[0] / movq xmm1,rdi / maxsd / sqrtsd / movq rax,xmm0`. The
remaining call glue (argument moves) is now costless enough for it to match
libm; writing the intrinsic inline instead of calling it is worth another 3%.

The refresh before that is `abs_f64`: it was `if value < 0.0 { -value } else { value }`,
which is a real call for every user of it (`atan`, `cbrt`, `asin`, `hypot`,
`sinh`/`cosh`/`tanh`) and was wrong for `-0.0` and for the sign of a NaN. It is
now `from_bits_f64(to_bits_f64(value) & 0x7FFFFFFF...)`, which clears the sign
bit like `fabs`, the inliner collapses it into its callers, and the backend
lowers the pattern to a single `andpd` when the result feeds another `f64`
expression. `atan` 8.34 -> 7.19 ns (-13.8%), `tanh` 12.16 -> 11.73 (-3.5%),
`sinh` 12.14 -> 11.81 (-2.7%), `cbrt` 14.16 -> 13.80 (-2.5%), `cosh` 11.85 ->
11.63 (-1.9%), and `asin`/`acos` about 1%. The rows that do not call it moved
inside the 0.5% band the machine repeats at (`ln`, `exp`, `pow`, `floor`,
`sqrt`, the trigonometric ones). The whole binary, measured against the same
compiler with the change disabled: 443.7M -> 416.8M instructions (-6.1%) and
144.5M -> 141.8M cycles (-1.9% on the minimum of five runs, -3.4% on the
median), with identical checksums.

The numbers were refreshed three times before that: once after the codegen pass that gave
`f64` locals XMM homes, folded leaf operands into the SSE instructions, dropped
frames that nothing addresses and aligned function entries; again after the
inliner learned to collapse a helper built from immutable locals; and once more
after literal operands started folding into every integer width, which is where
`ln`, `exp`, `cbrt`, `floor`, `pow`, `sinh` and `tanh` each gained two to four
percent (`cbrt` 14.69 -> 14.16 ns) — they are the functions that read the
exponent out of `to_bits_f64` and rebuild the mantissa with `u64` shifts.

The second refresh also explains why the ratios moved *up* while every call got
cheaper. In absolute terms the whole program went from 162.2M to 146.2M cycles
(511.1M to 460.5M instructions, -9.9% both): `sample` used to be a real call,
and it is now inlined into all sixteen loops. Before, the `base` row was the one
place where that call was fully exposed (11 cycles of call, argument setup and
the spill around it, nothing to overlap it with), while each function row hid
part of the same call behind the math work it overlapped. Subtracting the larger
`base` from those rows therefore under-reported them by about 0.5 ns. With the
call gone from both sides the subtraction is even, and the ratio now measures
the math work: `sin` 9.72 -> 8.57 ns absolute but 7.03 -> 7.59 ns after the (now
much smaller) loop overhead is removed.

## Where the remaining gap is

- `exp` and `ln` (2.2x and 1.8x) are now dominated by the call itself: a frame,
  three callee-saved registers, the ABI moves (`f64` arguments still travel in
  GPRs), and for `exp` and the hyperbolics a real call to
  `_scale_by_power_of_two`. Both ways of removing that call were measured and
  lose. Inlining the helper with `inline fn` pays its two split factors on
  every call (`exp` 8.87 -> 10.22 ns), and spelling the single-multiply path
  inline by hand -- keeping the call only in the cold arm, or writing the
  split arm out too behind an unsigned range compare -- costs more than the
  call: `exp` goes from 70 to 78 or 103 instructions, `k` needs a frame slot
  and the frame stays, and the interleaved A/B reads 1 461 140 -> 1 481 210 ns
  per 200 000 calls +1.4% (`pow` +0.5%, `sinh` +2.9%). Closing this needs the
  split calling convention from `docs/codegen-audit.md` together with the
  allocator change that would let the mirrors go away.
- `floor` no longer has a gap: it is one `roundsd` inlined into the caller,
  and the remaining 0.67 ns is the loop's own sample, which is why it reads as
  0.70x (below libm, whose call is not eliminated).
- `pow` (1.7x) splits into a general path (log + exp) and an integer-exponent
  path that is already faster than libm (0.75x); the sampled `pow(x, 2.5)`
  takes the general path, and what it inherits now is the cost of the two
  kernels it calls.
- `asin`/`acos` (1.9x/1.6x) and `atan`/`cbrt` (1.2x/1.1x) are algorithmic
  matches whose gap is the per-call overhead plus, for `asin`/`acos`, a longer
  dependency chain than libm's table-driven seed. Their cost is not the
  `PI / 2.0` that used to be divided per call: folding that constant away is
  now done (two `divsd` and 13 instructions fewer in `asin`) and it measures
  neutral, 0.1% for `asin` and 0.4% for `acos`, because the loop overlaps
  calls. What is left is `_asin_core` -- five and six Horner steps in
  parallel, one real division and a call with the GPR ABI -- and the half-angle
  branch that adds a `sqrt` and a second call.
- `sin`/`cos` (1.1x) pay for the quadrant reduction and its branch; they were
  the rows that lost the most when the mirror sync was still per-step, and they
  are the ones that would gain from the calling convention change.

## 2026-12-19: `exp` scales in place

`exp` used to end with a tail call to `_scale_by_power_of_two`, which set up a
frame and three callee-saved pushes to do one or two multiplies. The body is now
inline at the end of `exp`, so the reduced value stays in `xmm` and `k` stays in
a register instead of being stored and reloaded through the stack.

Build with `./proteac.py benchmarks/math/benchmark.p -O3`, five interleaved
runs of 200 000 calls each, pinned to CPU 0, best time per function and the
2.40 ns loop overhead subtracted: `exp` 17.83 ns before, 17.18 ns after (-3.6%,
Protea/C 2.40x to 2.31x); `ln`, which does not use the scaler, stays at 19.08
against 19.11 in the same session. The checksum is unchanged and
`tests/test_math.py` passes (18 tests, including the ulp budget against libm).

The earlier experiment in this file failed for a different reason: `inline fn`
on the helper still built both split factors on every call. Here the fast path
is one multiply behind a branch and the split arm runs only for the extremes.

### `ln` stops at `u^18`

The atanh series for `ln` had two extra steps per call: the even and odd
`u^4` chains ran to `u^24` and `u^26`. The next dropped term, `u^20/21`, is about
`2e-17` relative at `|u| <= 0.1716`, so both chains can stop at `u^16`/`u^18`
(one fewer `fma` each) with no visible accuracy change. Interleaved A/B of the
same 200 000-call benchmark, best of seven runs: `ln` 16.69 -> 14.89 ns (-11%).
`pow` (which calls `ln` and `exp`) 48.49 -> 45.60, `sinh` 23.30 -> 22.34,
`cosh` 22.07 -> 21.24, `tanh` 22.84 -> 22.12.

Accuracy was checked on 789 points from `2^-300` to `2^300` plus 101 points
around 1: the worst error is 3.0 ulp at 0.985 in both the old and the new
build (that point is dominated by the division in `u = (x-1)/(x+1)`, not the
series), and `tests/test_math.py` passes with its 4-ulp budget.
