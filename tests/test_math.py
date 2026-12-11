"""Accuracy and edge cases for the `std::math` helpers.

The transcendental functions are compared against Python's `math`, which wraps
the platform libm: the tests pin a ulp budget per function instead of a set of
literals, so an implementation may change as long as it stays as accurate as the
one it replaced. Before this file existed the module had no coverage at all, and
`exp` did not even compile.
"""
from __future__ import annotations

import math
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RUN_HEADER = """use std::io;
use std::math;

fn bits(value: f64) -> u64 {
    to_bits_f64(value)
}
"""


def to_f64(bits: int) -> float:
    return struct.unpack("<d", struct.pack("<Q", bits))[0]


def ulps(got: float, reference: float) -> float:
    if got == reference:
        return 0.0
    if math.isnan(got) or math.isinf(got) or math.isnan(reference) or math.isinf(reference):
        return 0.0 if (got == reference or (math.isnan(got) and math.isnan(reference))) else math.inf
    return abs(got - reference) / math.ulp(reference) if reference != 0.0 else abs(got)


class MathModuleTests(unittest.TestCase):
    def compile_and_run(
        self, body: str, *, optimize: str = "-O3", cpu: str | None = None
    ) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="protea-math-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(RUN_HEADER + body, encoding="utf-8")
            command = [str(ROOT / "proteac.py"), str(source), optimize, "-o", str(executable)]
            if cpu is not None:
                command += ["--cpu", cpu]
            built = subprocess.run(
                command,
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            run = subprocess.run(
                [str(executable)], capture_output=True, text=True, check=True, timeout=120
            )
            return run.stdout.splitlines()

    def test_generic_min_max_clamp_square_cube(self):
        rows = self.compile_and_run(
            """
fn main() {
    io::println(math::min(3, 5));
    io::println(math::max<i32>(3, 5));
    io::println(math::min3(4, 2, 9));
    io::println(math::max3<i16>(4, 2, 9));
    io::println(math::clamp(9, 0, 4));
    io::println(math::clamp<f64>(9.5, 0.0, 4.0));
    io::println(math::square(4));
    io::println(math::cube(3));
    io::println(math::max(1.5, 2.5));
    io::println(bits(math::max(1.5, 2.5)) == to_bits_f64(2.5));
}
"""
        )
        self.assertEqual(
            rows, ["3", "5", "2", "9", "4", "4", "16", "27", "2.5", "true"]
        )

    def test_transcendentals_stay_within_a_few_ulps_of_libm(self):
        rows = self.compile_and_run(
            """
fn main() {
    var exp_index: i64 = 0;
    while exp_index < 121 {
        let exp_argument: f64 = (exp_index as f64) * 0.5 - 30.0;
        io::print("exp ");
        io::println(bits(math::exp(exp_argument)));
        exp_index += 1;
    }
    var trig_index: i64 = 0;
    while trig_index < 121 {
        let trig_argument: f64 = (trig_index as f64) * 0.1 - 6.0;
        io::print("trig ");
        io::print(bits(math::sin(trig_argument)));
        io::print(" ");
        io::print(bits(math::cos(trig_argument)));
        io::print(" ");
        io::println(bits(math::tan(trig_argument)));
        trig_index += 1;
    }
    var atan_index: i64 = 0;
    while atan_index < 121 {
        let atan_argument: f64 = (atan_index as f64) * 0.1 - 6.0;
        io::print("atan ");
        io::println(bits(math::atan(atan_argument)));
        atan_index += 1;
    }
    var cbrt_index: i64 = 1;
    while cbrt_index <= 120 {
        let cbrt_argument: f64 = (cbrt_index as f64) * 0.25;
        io::print("cbrt ");
        io::println(bits(math::cbrt(cbrt_argument)));
        cbrt_index += 1;
    }
    var ln_index: i64 = 1;
    while ln_index <= 120 {
        let ln_argument: f64 = (ln_index as f64) * 0.25;
        io::print("ln ");
        io::println(bits(math::ln(ln_argument)));
        ln_index += 1;
    }
}
"""
        )
        budget = {"exp": 2, "sin": 2, "cos": 2, "tan": 3, "atan": 3, "cbrt": 3, "ln": 4}
        counters = dict.fromkeys(("exp", "trig", "atan", "cbrt", "ln"), 0)
        for row in rows:
            name, *values = row.split()
            index = counters[name]
            counters[name] += 1
            if name == "exp":
                arguments = [index * 0.5 - 30.0]
                expected = [math.exp(arguments[0])]
                labels = ["exp"]
            elif name == "trig":
                argument = index * 0.1 - 6.0
                arguments = [argument] * 3
                expected = [math.sin(argument), math.cos(argument), math.tan(argument)]
                labels = ["sin", "cos", "tan"]
            elif name == "atan":
                argument = index * 0.1 - 6.0
                arguments = [argument]
                expected = [math.atan(argument)]
                labels = ["atan"]
            elif name == "cbrt":
                argument = (index + 1) * 0.25
                arguments = [argument]
                expected = [math.cbrt(argument)]
                labels = ["cbrt"]
            else:
                argument = (index + 1) * 0.25
                arguments = [argument]
                expected = [math.log(argument)]
                labels = ["ln"]
            for label, value, reference, argument in zip(labels, values, expected, arguments, strict=False):
                error = ulps(to_f64(int(value)), reference)
                self.assertLessEqual(
                    error, budget[label], f"{label}({argument!r}) is {error:.0f} ulp from libm"
                )
        self.assertEqual(counters, {"exp": 121, "trig": 121, "atan": 121, "cbrt": 120, "ln": 120})

    def test_hyperbolic_and_inverse_trig_functions_agree_with_libm(self):
        rows = self.compile_and_run(
            """
fn main() {
    var i: i64 = -400;
    while i <= 400 {
        let x: f64 = (i as f64) * 0.01;
        io::print("h ");
        io::print(bits(math::sinh(x)));
        io::print(" ");
        io::print(bits(math::cosh(x)));
        io::print(" ");
        io::println(bits(math::tanh(x)));
        i += 1;
    }
    var j: i64 = -1000;
    while j <= 1000 {
        let y: f64 = (j as f64) * 0.001;
        io::print("i ");
        io::print(bits(math::asin(y)));
        io::print(" ");
        io::println(bits(math::acos(y)));
        j += 1;
    }
    io::println(bits(math::tanh(400.0)));
    io::println(bits(math::sinh(710.0)));
    io::println(bits(math::cosh(710.0)));
    io::println(bits(math::asin(1.0)));
    io::println(bits(math::acos(1.0)));
}
"""
        )
        budget = {"sinh": 3, "cosh": 3, "tanh": 3, "asin": 3, "acos": 3}
        hyperbolic = 0
        inverse = 0
        for row in rows[:-5]:
            name, *values = row.split()
            if name == "h":
                argument = (hyperbolic - 400) * 0.01
                hyperbolic += 1
                arguments = [argument] * 3
                expected = [math.sinh(argument), math.cosh(argument), math.tanh(argument)]
                labels = ["sinh", "cosh", "tanh"]
            else:
                argument = (inverse - 1000) * 0.001
                inverse += 1
                arguments = [argument] * 2
                expected = [math.asin(argument), math.acos(argument)]
                labels = ["asin", "acos"]
            for label, value, reference, item in zip(labels, values, expected, arguments, strict=False):
                error = ulps(to_f64(int(value)), reference)
                self.assertLessEqual(
                    error, budget[label], f"{label}({item!r}) is {error:.0f} ulp from libm"
                )
        self.assertEqual(hyperbolic, 801)
        self.assertEqual(inverse, 2001)
        tail = [to_f64(int(value)) for value in rows[-5:]]
        # The old tanh built exp(2x) in the numerator and denominator, so it
        # overflowed to NaN from 355 on, and it cancelled near zero (210 ulp).
        self.assertEqual(tail[0], 1.0)
        # sinh/cosh are finite up to 710.47 even though exp overflows at 709.78;
        # the old pair of `exp` calls returned infinity for both.
        self.assertLessEqual(ulps(tail[1], math.sinh(710.0)), 2)
        self.assertLessEqual(ulps(tail[2], math.cosh(710.0)), 2)
        self.assertEqual(tail[3], math.pi / 2)
        self.assertEqual(tail[4], 0.0)

    def test_exp_covers_the_full_normal_range(self):
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::exp(0.0)));
    io::println(bits(math::exp(1.0)));
    io::println(bits(math::exp(-700.0)));
    io::println(bits(math::exp(700.0)));
    io::println(bits(math::exp(710.0)));
    io::println(bits(math::exp(-746.0)));
    io::println(bits(math::exp(math::ln(5.0))));
}
"""
        )
        self.assertEqual(to_f64(int(rows[0])), 1.0)
        self.assertLessEqual(ulps(to_f64(int(rows[1])), math.e), 2)
        # The old halving loop was wrong for every |x| > 1: exp(-700) came back
        # as a number of order 1 instead of 1e-304.
        self.assertLessEqual(ulps(to_f64(int(rows[2])), math.exp(-700.0)), 2)
        self.assertLessEqual(ulps(to_f64(int(rows[3])), math.exp(700.0)), 2)
        self.assertEqual(to_f64(int(rows[4])), math.inf)
        self.assertEqual(to_f64(int(rows[5])), 0.0)
        self.assertLessEqual(ulps(to_f64(int(rows[6])), 5.0), 3)

    def test_hypot_survives_extreme_magnitudes(self):
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::hypot(3.0, 4.0)));
    io::println(bits(math::hypot(1.0e300, 1.0e300)));
    io::println(bits(math::hypot(1.0e-300, 1.0e-300)));
    io::println(bits(math::hypot(0.0, 0.0)));
    io::println(bits(math::hypot(-3.0, 4.0)));
}
"""
        )
        # The naive sqrt(x*x + y*y) overflowed every |x| above about 1e154 and
        # underflowed below 1e-154, so hypot(1e300, 1e300) came back as infinity.
        self.assertEqual(to_f64(int(rows[0])), 5.0)
        self.assertLessEqual(ulps(to_f64(int(rows[1])), math.hypot(1e300, 1e300)), 2)
        self.assertLessEqual(ulps(to_f64(int(rows[2])), math.hypot(1e-300, 1e-300)), 2)
        self.assertEqual(to_f64(int(rows[3])), 0.0)
        self.assertEqual(to_f64(int(rows[4])), 5.0)

    def test_integer_powers_are_exact(self):
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::pow_f64(2.0, 10.0)));
    io::println(bits(math::pow_f64(2.0, -3.0)));
    io::println(bits(math::pow_f64(-2.0, 3.0)));
    io::println(bits(math::pow_f64(3.0, 0.0)));
    io::println(bits(math::pow_f64(7.0, 1.0)));
    io::println(bits(math::pow_f64(1.5, 4.0)));
}
"""
        )
        # Exponentiation by squaring is exact for these, and the loop tests the
        # low bit and shifts instead of dividing, which cost a fifth of the run.
        self.assertEqual(to_f64(int(rows[0])), 1024.0)
        self.assertEqual(to_f64(int(rows[1])), 0.125)
        self.assertEqual(to_f64(int(rows[2])), -8.0)
        self.assertEqual(to_f64(int(rows[3])), 1.0)
        self.assertEqual(to_f64(int(rows[4])), 7.0)
        self.assertEqual(to_f64(int(rows[5])), 5.0625)

    def test_reduction_holds_at_large_arguments_and_at_the_overflow_edge(self):
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::exp(709.4)));
    io::println(bits(math::exp(709.7)));
    io::println(bits(math::exp(-745.0)));
    var big: i64 = 0;
    while big < 40 {
        let big_argument: f64 = (big as f64) * 12345.678 - 240000.0;
        io::print("big ");
        io::print(bits(math::sin(big_argument)));
        io::print(" ");
        io::println(bits(math::cos(big_argument)));
        big += 1;
    }
    var quarter: i64 = -20;
    while quarter <= 20 {
        let quarter_argument: f64 = (quarter as f64) * 1.5707963267948966;
        io::print("quarter ");
        io::print(bits(math::sin(quarter_argument)));
        io::print(" ");
        io::println(bits(math::cos(quarter_argument)));
        quarter += 1;
    }
}
"""
        )
        # The scale by 2^k used to multiply 2^512 by 2^512 before touching the
        # mantissa, so every result above 709.78/2 came back as infinity and
        # exp(-745) as zero.
        self.assertLessEqual(ulps(to_f64(int(rows[0])), math.exp(709.4)), 2)
        self.assertLessEqual(ulps(to_f64(int(rows[1])), math.exp(709.7)), 2)
        self.assertEqual(to_f64(int(rows[2])), math.exp(-745.0))
        counters = {"big": 0, "quarter": 0}
        for row in rows[3:]:
            name, sine_bits, cosine_bits = row.split()
            index = counters[name]
            counters[name] += 1
            argument = (
                index * 12345.678 - 240000.0
                if name == "big"
                else (index - 20) * 1.5707963267948966
            )
            sine = ulps(to_f64(int(sine_bits)), math.sin(argument))
            cosine = ulps(to_f64(int(cosine_bits)), math.cos(argument))
            # The pi/2 split was truncated at the wrong bit, which cost up to 28
            # ulp at |x| = 3e5 and left the crossings by zero 1e-19 off.
            self.assertLessEqual(sine, 3, f"sin({argument!r}) is {sine:.0f} ulp from libm")
            self.assertLessEqual(cosine, 3, f"cos({argument!r}) is {cosine:.0f} ulp from libm")
        self.assertEqual(counters, {"big": 40, "quarter": 41})

    def test_fast_logarithms_trade_digits_for_speed(self):
        rows = self.compile_and_run(
            """
fn main() {
    var index: i64 = 1;
    while index <= 200 {
        let argument: f64 = (index as f64) * 0.37;
        io::print(bits(math::log2_fast(argument)));
        io::print(" ");
        io::println(bits(math::ln_fast(argument)));
        index += 1;
    }
}
"""
        )
        worst_log2 = 0.0
        worst_ln = 0.0
        for index, row in enumerate(rows, start=1):
            argument = index * 0.37
            log2_bits, ln_bits = (int(value) for value in row.split())
            got_log2 = to_f64(log2_bits)
            got_ln = to_f64(ln_bits)
            worst_log2 = max(worst_log2, abs(got_log2 - math.log2(argument)) / abs(math.log2(argument)))
            worst_ln = max(worst_ln, abs(got_ln - math.log(argument)) / abs(math.log(argument)))
        # The trade is spelling: these are the functions to use when a shading
        # term wants speed, so the budget is 1e-9 absolute (the relative error
        # blows up near the zero of the logarithm) rather than an ulp.
        self.assertLess(worst_log2, 1e-9)
        self.assertLess(worst_ln, 1e-9)
        near_one = rows[1]
        argument = 0.74
        got = to_f64(int(near_one.split()[0]))
        self.assertLess(abs(got - math.log2(argument)), 2e-9)

    def test_min_and_max_keep_their_nan_and_zero_semantics(self):
        # Both helpers are `if left > right { left } else { right }`, which is a
        # value-level select the backend now lowers to `maxsd`/`minsd`. Those
        # instructions return their second source on NaN and on ties, which is
        # what the `else` arm returns, so the two forms have to agree byte for
        # byte -- including the two cases that are easy to get wrong: a negative
        # zero (equal but a different bit pattern) and a NaN operand.
        source = """
fn main() {
    io::println(bits(math::max_f64(1.0, 2.0)));
    io::println(bits(math::max_f64(-0.0, 0.0)));
    io::println(bits(math::max_f64(0.0, -0.0)));
    io::println(bits(math::max_f64(from_bits_f64(0x7FF8000000000001), 1.0)));
    io::println(bits(math::max_f64(1.0, from_bits_f64(0x7FF8000000000001))));
    io::println(bits(math::min_f64(-0.0, 0.0)));
    io::println(bits(math::min_f64(0.0, -0.0)));
    io::println(bits(math::min_f64(from_bits_f64(0x7FF8000000000001), 1.0)));
    io::println(bits(math::min_f64(1.0, from_bits_f64(0x7FF8000000000001))));
    io::println(bits(math::min_f64(3.0, 2.0)));
}
"""

        def bits(value: float) -> int:
            return struct.unpack("<Q", struct.pack("<d", value))[0]

        nan_payload = 0x7FF8000000000001
        expected = [
            bits(2.0),
            bits(0.0),
            bits(-0.0),
            bits(1.0),
            nan_payload,
            bits(0.0),
            bits(-0.0),
            bits(1.0),
            nan_payload,
            bits(2.0),
        ]
        # The `-O3` run goes through the inlined `maxsd`/`minsd`; the `-O0` run
        # keeps the calls and their branches. Both must answer the same.
        for optimize in ("-O0", "-O3"):
            rows = self.compile_and_run(source, optimize=optimize)
            self.assertEqual([int(row) for row in rows], expected, optimize)

    def test_sqrt_clamps_negatives_without_changing_the_other_cases(self):
        # `sqrt` used to read its parameter twice (`if value <= 0.0 { ret 0.0; }`
        # then `sqrt_f64(value)`), which kept it out of the inliner. It is now
        # `sqrt_f64(max_f64(0.0, value))`: the same answer for negatives, zero,
        # positive values, infinities and NaN, but with the parameter read once.
        # The one deliberate difference is `-0.0`, where the early return
        # answered `+0.0` and IEEE 754 says the root of `-0.0` is `-0.0`.
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::sqrt(-0.0)));
    io::println(bits(math::sqrt(0.0)));
    io::println(bits(math::sqrt(-3.0)));
    io::println(bits(math::sqrt(16.0)));
    io::println(bits(math::sqrt(2.0)));
    io::println(bits(math::sqrt(from_bits_f64(0x7FF8000000000001))));
    io::println(bits(math::sqrt(from_bits_f64(0xFFF0000000000000))));
    io::println(bits(math::sqrt(1.0e-320)));
    io::println(bits(math::fsqrt(81.0)));
}
"""
        )

        def bits(value: float) -> int:
            return struct.unpack("<Q", struct.pack("<d", value))[0]

        expected = [
            bits(-0.0),
            bits(0.0),
            bits(0.0),
            bits(4.0),
            bits(math.sqrt(2.0)),
            0x7FF8000000000001,
            bits(0.0),
            bits(math.sqrt(1.0e-320)),
            bits(9.0),
        ]
        self.assertEqual([int(row) for row in rows], expected)

    def test_abs_clears_the_sign_bit_like_fabs(self):
        # `abs_f64` used to be `if value < 0.0 { -value } else { value }`, which
        # is right for ordinary numbers and wrong for the two cases a comparison
        # cannot see: a negative zero is not less than zero, so it came back
        # negative, and a negative NaN kept its sign. Clearing the sign bit is
        # what `fabs` does, and the backend recognizes the pattern.
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::abs_f64(-0.0)));
    io::println(bits(math::abs_f64(0.0)));
    io::println(bits(math::abs_f64(-3.5)));
    io::println(bits(math::abs_f64(2.25)));
    io::println(bits(math::abs_f64(from_bits_f64(0xFFF0000000000000))));
    io::println(bits(math::abs_f64(from_bits_f64(0x7FF8000000000001))));
    io::println(bits(math::fabs(-1.0e300)));
}
"""
        )
        self.assertEqual(int(rows[0]), 0)
        self.assertEqual(int(rows[1]), 0)
        self.assertEqual(int(rows[2]), struct.unpack("<Q", struct.pack("<d", 3.5))[0])
        self.assertEqual(int(rows[3]), struct.unpack("<Q", struct.pack("<d", 2.25))[0])
        self.assertEqual(int(rows[4]), 0x7FF0000000000000)
        self.assertEqual(int(rows[5]), 0x7FF8000000000001)
        self.assertEqual(int(rows[6]), struct.unpack("<Q", struct.pack("<d", 1.0e300))[0])

    def test_floor_family_returns_large_magnitudes_unchanged(self):
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::floor(1.0e300)));
    io::println(bits(math::ceil(-1.0e300)));
    io::println(bits(math::trunc(1.0e300)));
    io::println(bits(math::round(-1.0e300)));
    io::println(bits(math::floor(4503599627370496.0)));
    io::println(bits(math::floor(-2.5)));
    io::println(bits(math::ceil(-2.5)));
    io::println(bits(math::round(-2.5)));
}
"""
        )
        self.assertEqual(to_f64(int(rows[0])), 1.0e300)
        self.assertEqual(to_f64(int(rows[1])), -1.0e300)
        self.assertEqual(to_f64(int(rows[2])), 1.0e300)
        self.assertEqual(to_f64(int(rows[3])), -1.0e300)
        self.assertEqual(to_f64(int(rows[4])), 4503599627370496.0)
        self.assertEqual(to_f64(int(rows[5])), -3.0)
        self.assertEqual(to_f64(int(rows[6])), -2.0)
        # `round` is floor(x + 0.5), so a negative half goes toward zero.
        self.assertEqual(to_f64(int(rows[7])), -2.0)

    def test_the_floor_family_rounds_the_fractional_borders(self):
        # The three paths (`roundsd` with `--cpu auto`, the SSE2 fallback with
        # `--cpu baseline`, and an inlined copy) must agree on every side of a
        # fractional part, which is where a truncation-plus-correction gets the
        # direction of the correction wrong.
        body = """
fn show(value: f64) {
    io::println(bits(math::floor(value)));
    io::println(bits(math::ceil(value)));
    io::println(bits(math::trunc(value)));
    io::println(bits(math::round(value)));
}

fn main() {
    show(-2.5);
    show(-2.25);
    show(-1.5);
    show(-0.5);
    show(-0.25);
    show(0.25);
    show(0.5);
    show(1.5);
    show(2.25);
    show(2.5);
}
"""
        samples = [-2.5, -2.25, -1.5, -0.5, -0.25, 0.25, 0.5, 1.5, 2.25, 2.5]

        def bit_pattern(value: float) -> int:
            return struct.unpack("<Q", struct.pack("<d", float(value)))[0]

        for cpu in (None, "auto", "baseline"):
            with self.subTest(cpu=cpu):
                rows = self.compile_and_run(body, cpu=cpu)
                self.assertEqual(len(rows), 40, rows)
                for index, value in enumerate(samples):
                    got = [to_f64(int(rows[4 * index + offset])) for offset in range(4)]
                    expected = [
                        float(math.floor(value)),
                        float(math.ceil(value)),
                        float(math.trunc(value)),
                        # `round` is floor(x + 0.5) here, so halves go toward
                        # positive infinity.
                        float(math.floor(value + 0.5)),
                    ]
                    # A rounded zero keeps the sign of the rounded input: ceil
                    # and trunc of a value in (-1, 0) are `-0.0`, and both the
                    # `roundsd` path and the SSE2 fallback must agree on it.
                    # `round` sees `value + 0.5`, whose zero is positive.
                    signs = [value, value, value, value + 0.5]
                    expected = [
                        math.copysign(0.0, sign) if item == 0.0 else item
                        for item, sign in zip(expected, signs, strict=True)
                    ]
                    self.assertEqual(got, expected, (cpu, value))
                    self.assertEqual(
                        [bit_pattern(item) for item in got],
                        [bit_pattern(item) for item in expected],
                        (cpu, value),
                    )

    def test_rounding_survives_non_finite_and_integral_inputs(self):
        rows = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::floor(1.0e300)));
    io::println(bits(math::ceil(-1.0e300)));
    io::println(bits(math::trunc(4503599627370496.0)));
    io::println(bits(math::floor(from_bits_f64(0x7FF0000000000000))));
    io::println(bits(math::ceil(from_bits_f64(0xFFF0000000000000))));
    io::println(bits(math::floor(from_bits_f64(0x7FF8000000000001))));
    io::println(bits(math::round(3.0)));
}
"""
        )
        self.assertEqual(int(rows[0]), struct.unpack("<Q", struct.pack("<d", 1.0e300))[0])
        self.assertEqual(int(rows[1]), struct.unpack("<Q", struct.pack("<d", -1.0e300))[0])
        self.assertEqual(int(rows[2]), struct.unpack("<Q", struct.pack("<d", 4503599627370496.0))[0])
        self.assertEqual(int(rows[3]), 0x7FF0000000000000)
        self.assertEqual(int(rows[4]), 0xFFF0000000000000)
        # A NaN keeps its payload: rounding must not turn it into a number.
        self.assertEqual(int(rows[5]), 0x7FF8000000000001)
        self.assertEqual(to_f64(int(rows[6])), 3.0)

    def test_limits_and_specials_have_the_ieee_bit_patterns(self):
        # Limits hang off the type they describe (`f64::MAX`), not off
        # `std::math`: they say nothing about arithmetic. `nan()`, `inf()` and
        # `neg_inf()` are functions because a module constant must be a literal
        # and no literal spells a NaN or an infinity; everything that is a
        # literal is a constant. Both forms must land on the exact bit pattern
        # of the format they name.
        rows = self.compile_and_run(
            """
use std::f32;
use std::f64;
use std::i64;
use std::i8;
use std::u64;
use std::u8;

fn main() {
    io::println(to_bits_f64(f64::nan()));
    io::println(to_bits_f64(f64::inf()));
    io::println(to_bits_f64(f64::neg_inf()));
    io::println(to_bits_f64(f64::MIN_POS));
    io::println(to_bits_f64(f64::MAX));
    io::println(to_bits_f64(f64::MIN));
    io::println(to_bits_f64(f64::MIN_NEG));
    io::println(to_bits_f64(f64::EPSILON));
    io::println(to_bits_f32(f32::nan()));
    io::println(to_bits_f32(f32::inf()));
    io::println(to_bits_f32(f32::neg_inf()));
    io::println(to_bits_f64(f32::MAX as f64));
    io::println(scalar(f64::MAX > 1.0e308));
    io::println(scalar(i64::MAX == 9223372036854775807));
    io::println(scalar(i64::MIN == -9223372036854775807 - 1));
    io::println(scalar(u64::MAX > 9223372036854775807));
    io::println(scalar(u8::MAX == 255));
    io::println(scalar(i8::MIN == -128));
    io::println(bits(math::E));
}

fn scalar(flag: bool) -> i64 {
    if flag { ret 1; }
    ret 0;
}
"""
        )
        expected = [
            0x7FF8000000000000,
            0x7FF0000000000000,
            0xFFF0000000000000,
            0x0010000000000000,
            0x7FEFFFFFFFFFFFFF,
            0xFFEFFFFFFFFFFFFF,
            0x8010000000000000,
            struct.unpack("<Q", struct.pack("<d", 2.220446049250313e-16))[0],
            0x7FC00000,
            0x7F800000,
            0xFF800000,
            struct.unpack("<Q", struct.pack("<d", 3.4028234663852886e38))[0],
            1,
            1,
            1,
            1,
            1,
            1,
            struct.unpack("<Q", struct.pack("<d", math.e))[0],
        ]
        self.assertEqual([int(row) for row in rows], expected)

    def test_f16_limits_match_the_half_precision_format(self):
        # The experimental format still has to expose its own limits, and the
        # attribute belongs on each declaration that names `f16`, not on the
        # class block, which the parser rejects.
        rows = self.compile_and_run(
            """
use std::f16;

@experimental_f16
fn main() {
    io::println(to_bits_f32(f16::MAX as f32));
    io::println(to_bits_f32(f16::MIN as f32));
    io::println(to_bits_f32(f16::MIN_POS as f32));
    io::println(to_bits_f32(f16::MIN_NEG as f32));
    io::println(to_bits_f32(f16::nan() as f32));
    io::println(to_bits_f32(f16::inf() as f32));
    io::println(to_bits_f32(f16::neg_inf() as f32));
    io::println(bits(math::E));
}
"""
        )
        expected = [
            65504.0,
            -65504.0,
            6.103515625e-5,
            -6.103515625e-5,
            0x7FC00000,
            0x7F800000,
            0xFF800000,
            struct.unpack("<Q", struct.pack("<d", math.e))[0],
        ]
        got = [int(row) for row in rows]
        assert got[0] == struct.unpack("<I", struct.pack("<f", expected[0]))[0]
        assert got[1] == struct.unpack("<I", struct.pack("<f", expected[1]))[0]
        assert got[2] == struct.unpack("<I", struct.pack("<f", expected[2]))[0]
        assert got[3] == struct.unpack("<I", struct.pack("<f", expected[3]))[0]
        self.assertEqual(
            got[4:7],
            [0x7FC00000, 0x7F800000, 0xFF800000],
        )
        self.assertEqual(got[7], expected[7])

    def test_multiversioned_exp_and_ln_agree_across_cpu_modes(self):
        # `exp` and `ln` call `fma_f64`, so each is emitted twice -- a body that
        # uses the fused instruction and a portable one -- behind a stub that
        # picks once. Two things must hold: the dispatch picks a body that
        # computes the right value (the accumulation keeps a live XMM home
        # across the call, which a dispatch stub must not look "clean" to the
        # parking pass), and both bodies stay within the accuracy budget.
        body = """
fn main() {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < 40 {
        let x: f64 = 0.1 + (i as f64) * 0.05;
        sum += math::exp(x);
        i += 1;
    }
    io::println(to_bits_f64(sum));
    var logs: f64 = 0.0;
    i = 0;
    while i < 40 {
        let y: f64 = 4.0 + (i as f64) * 0.25;
        logs += math::ln(y);
        i += 1;
    }
    io::println(to_bits_f64(logs));
    io::println(bits(math::exp(1.0)));
    io::println(bits(math::ln(10.0)));
}
"""

        def bits(value: float) -> int:
            return struct.unpack("<Q", struct.pack("<d", value))[0]

        def to_f64(value: int) -> float:
            return struct.unpack("<d", struct.pack("<Q", value))[0]

        expected_exp = sum(math.exp(0.1 + i * 0.05) for i in range(40))
        expected_logs = sum(math.log(4.0 + i * 0.25) for i in range(40))
        modes = {}
        for cpu in (None, "auto", "baseline"):
            with self.subTest(cpu=cpu):
                rows = self.compile_and_run(body, cpu=cpu)
                modes[str(cpu)] = [int(row) for row in rows]
                self.assertAlmostEqual(to_f64(int(rows[0])), expected_exp, places=11)
                self.assertAlmostEqual(to_f64(int(rows[1])), expected_logs, places=11)
                self.assertAlmostEqual(to_f64(int(rows[2])), math.e, places=15)
                self.assertAlmostEqual(to_f64(int(rows[3])), math.log(10.0), places=15)
        # The two bodies differ only in where they round, so the sums agree far
        # more tightly than the 1-ulp budget of a single call.
        for values in modes.values():
            self.assertLessEqual(abs(values[0] - modes["None"][0]), 8, values)
            self.assertLessEqual(abs(values[1] - modes["None"][1]), 8, values)

    def test_fma_rounds_once_on_both_paths(self):
        # `fma_f64(a, b, c)` is `vfmadd213sd` where FMA3 is available and
        # `mulsd` plus `addsd` otherwise. Values that fit in a double exactly
        # must agree everywhere; the difference between the two paths is the
        # rounding in the middle, which the second half of this test pins.
        body = """
fn main() {
    io::println(bits(math::sqrt(4.0)));
    io::println(bits(fma_f64(2.0, 3.0, 4.0)));
    io::println(bits(fma_f64(0.5, 0.5, 0.5)));
    io::println(bits(fma_f64(-2.0, 3.0, 1.0)));
    io::println(bits(fma_f64(3.0, 2.0, -1.0)));
    io::println(bits(fma_f64(0.0, 5.0, -0.0)));
}
"""

        def bits(value: float) -> int:
            return struct.unpack("<Q", struct.pack("<d", value))[0]

        expected = [bits(2.0), bits(10.0), bits(0.75), bits(-5.0), bits(5.0), bits(0.0)]
        for cpu in (None, "auto", "baseline"):
            with self.subTest(cpu=cpu):
                rows = self.compile_and_run(body, cpu=cpu)
                self.assertEqual([int(row) for row in rows], expected, cpu)

        # The product 1 - 2^-54 rounds to 1.0 on its own, so the two-step form
        # answers 0 while a fused multiply-add keeps the low bit: -2^-54.
        fused = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::sqrt(1.0)));
    let a: f64 = 1.0000000074505806;
    let b: f64 = 0.9999999925494194;
    io::println(bits(fma_f64(a, b, -1.0)));
}
""",
            cpu="auto",
        )
        split = self.compile_and_run(
            """
fn main() {
    io::println(bits(math::sqrt(1.0)));
    let a: f64 = 1.0000000074505806;
    let b: f64 = 0.9999999925494194;
    io::println(bits(fma_f64(a, b, -1.0)));
}
""",
            cpu="baseline",
        )
        self.assertEqual(int(split[1]), bits(0.0))
        if "fma" in Path("/proc/cpuinfo").read_text(encoding="utf-8"):
            exact = struct.unpack("<Q", struct.pack("<d", -(2.0**-54)))[0]
            self.assertEqual(int(fused[1]), exact)
        else:
            self.assertEqual(int(fused[1]), int(split[1]))


if __name__ == "__main__":
    unittest.main()
