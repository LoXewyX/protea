# std::gfx benchmark: Protea vs Rust

The same graphics workload is implemented twice, once with `std::gfx` and once
with Rust's standard library, and both run on the same machine. The programs
render the Mandelbrot set at 480x300 with 260 iterations, box-filter it 2x2,
then encode a PNG, a PPM, and the ANSI truecolor frame used by
`gfx::present`. Every phase reports the best of three runs, and the runner
repeats the whole program three times, keeping the best value per phase.

Run it with:

```sh
python3 benchmarks/gfx_bench/run_benchmarks.py
```

The runner builds the Protea program with `-O3` and the Rust program with
`rustc -C opt-level=3`. Before printing timings it checks that both programs
computed the same pixel checksum and wrote byte-identical PNG and PPM files, so
the timings always describe identical output.

## What the two programs share

- The same smoothed escape-time Mandelbrot, palette, and 2x2 box filter.
- The same PNG writer: 8-bit RGB, stored deflate blocks, CRC-32 with a
  256-entry table, and Adler-32.
- The same PPM writer and the same ANSI presenter: color changes only, and
  full blocks where the top and bottom pixels match.

The Rust program is therefore not a library call into a different design; it is
the same algorithm, which is what makes the per-phase ratios meaningful.

## Results

Intel Core Ultra 5 125U, Linux x86-64, rustc 1.100.1, Protea `-O3`.

| Phase | Protea | Rust | Rust / Protea |
| --- | ---: | ---: | ---: |
| Render 480x300 Mandelbrot | 34 761 us | 24 995 us | 1.39x |
| 2x2 box downsample | 58 us | 32 us | 1.81x |
| PNG encode (432 398 bytes) | 1 037 us | 1 414 us | 0.73x |
| PPM encode (432 015 bytes) | 231 us | 206 us | 1.12x |
| ANSI present (1 742 371 bytes) | 7 022 us | 7 789 us | 0.90x |

Both write the same 432 398-byte PNG (`md5 997079fdd26d48f035001d79d254c036`)
and the same 432 015-byte PPM (`md5 1f5c13cf126f661e858e1449adc9129e`).

## Reading the numbers

`present` is now faster than Rust (0.95x): the presenter is byte-bound, and the same
color cache and full-block rule keep both implementations at one escape
sequence per color change.

PNG is now faster than Rust (0.75x of Rust's time). `gfx_pack_rgb` packs four
pixels per SSE2 iteration, and the CRC-32 pass over the 432 KB IDAT body uses
slicing-by-8: eight bytes collapse to eight independent table lookups instead
of eight dependent byte steps. The `adler32` pass still reduces the modulus
once per 5552 bytes instead of once per byte. PPM is within 1.12x; both writers
copy each packed row into the final buffer.

The box filter is now 1.8x slower. Its full 2x2 interior is a hand-written SSE2
routine that sums four source pixels per output with 16-byte loads and packs
four outputs per iteration; only the right and bottom edges use the scalar
fallback. Rust still wins because LLVM schedules the same arithmetic slightly
tighter, but the previous 14x gap is gone. `gfx::clear` and the interior of
`gfx::fill_rect` use the same broadcast-and-store SSE2 path, cutting a 480x300
clear from roughly 120 us to 12 us.

The render loop is now 1.48x slower. Protea still represents `f64` values as
their IEEE-754 bits in GPRs, but inside a loop the carried locals live in
XMM8-XMM15: the loop loads them once, every read and pure-tree write stays
between XMM registers, and the GPR or frame-slot mirror is written back once at
exit. Calls store the live homes to their preserved mirror and restore them
afterwards, and a local the register allocator already proved dead across every
call skips that pair. Home copies use `movapd`, not `movsd`: `movsd xmm, xmm`
merges into the destination, so it cannot be renamed, and it cost 2.7x on this
loop on its own. The rest of the gap is the remaining GPR staging in the exit
branch and Rust's tighter scheduling of the escape test.

The recurrence itself is a chain of three dependent operations (square,
subtract, add), so the loop can only run as fast as that chain allows. `2.0 *
x` is emitted as `x + x`: doubling is exact, `ADDSD` has half the latency of
`MULSD` on this core, and the constant no longer has to come from `.rodata`.
That single substitution took the isolated recurrence from 12.5 to 11.5 cycles
per iteration and the render from 40 271 us to 37 846 us. For reference, the
same loop compiled by LLVM runs at 8.8 cycles per iteration on 16 instructions,
while Protea runs 30. The obvious remaining candidate -- letting the tree
lowering write its result straight into a local's home register instead of a
scratch one, so the loop carries values in place -- was implemented and
measured at 11.5 cycles as well: register renaming already makes the `movapd`
copies free, so fewer instructions with the same dependency chain change
nothing. The gap is in the chain itself, not in how many instructions feed it.

The same recurrence compiled without the `math::sqrt`/`math::ln` escape branch
runs at 9.1 cycles per iteration, because a loop with no call keeps every `f64`
local it touches in XMM: an XMM register is only caller-saved, so with nothing to
clobber it the mirror can sit in a scratch GPR, and the loop body then has no
`MOVQ` at all. With the calls, each of them still stores and restores the seven
active homes, but that traffic is not what the render is waiting on either:
deleting it entirely measured 608M cycles against 595M with it, so the loop is
bound by the calls themselves and by the smoothed-colour code behind them.
`math::ln` is no longer a large share of the numbers. The range reduction now
brings `x` into `[1/sqrt(2), sqrt(2)]` instead of `[0.5, 2]` by taking the
exponent out of the bits, which is still exact, but bounds
`|u| = |(x-1)/(x+1)|` by 0.172 instead of 1/3. A term is then
smaller than the previous one by a factor of 0.03, so seven terms reach the
same accuracy where 22 were needed before. The terms go into two independent
accumulators, one for the even powers and one for the odd ones, each stepping
by `u^4`: both dependency chains are half as long and run side by side. The
result stays within 3 ulp of libm (it was 4), and the per-phase numbers above
are byte-identical to Rust's output, so the change is below what the image can
see. It is worth about 900 us of the render: the loop is limited by the latency
of the recurrence, so fewer instructions only pay when they shorten a chain or
remove a divide, which is what this does.

The rest of `std::math` was rebuilt the same way and costs the render nothing
now: `exp` reduces with `k = round(x/ln2)` and scales through the exponent
field (11x faster, 1 ulp from libm), `sin`/`cos`/`tan` reduce to `|r| <= pi/4`
with a quadrant (3.3x, 1-2 ulp), `atan` reduces to `tan(pi/12)` before its
series (5.4x, 2 ulp), and `cbrt` seeds from the exponent and runs five Newton
steps instead of sixty (15x). Only `ln`, `sqrt` and `floor` appear in this
benchmark, and they now run in 68, 17 and 27 cycles per call against 699, 17
and 24 before: the render as a whole moved from 37 805 us to 34 658 us.

`pow_f64` with an integer exponent is the one entry that beats the C library:
39 cycles per call against 52, because the exponentiation-by-squaring loop tests
the low bit and shifts instead of letting `% 2` and `/ 2` compile to `IDIV`.
`hypot` scales both inputs by a power of two first, so `hypot(1e300, 1e300)` is
1.41e300 instead of infinity.

The same call loop in C and in Rust is still faster per call -- 1.6x for
`sin`/`cos`, 2.5x for `tan`/`atan`, 3.0x for `ln` and 3.0x for `exp` -- but the gap is
not the series any more. The C build of the exact algorithm used here costs
22.0M cycles for `exp`+`ln`+`sin`; the compiled Protea version cost 51.2M when
`f64` locals only had an XMM home inside loops, and 35.2M after the same home
plan was extended to the whole function body, which is the single largest
codegen change in this table. What is left is call overhead: every `exp` call
pays a frame with four callee-saved registers and a real call to its scaling
helper.
Closing the rest means teaching the register allocator to keep `f64` locals in
XMM across straight-line code, not another series rewrite.

## Reproducing the window backend

The X11 window path is not benchmarked here because it measures the display
server and the compositor, not the library. `examples/fractal_window.p` shows it
in use, and `tests/test_gfx.py` verifies a full open/`PutImage`/event/close
round trip when `PROTEA_X11_TESTS=1` is set.
