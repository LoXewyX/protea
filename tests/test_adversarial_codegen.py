"""Adversarial code-generation regressions found by differential fuzzing.

Each case pins a low-level bug that produced wrong results while still
compiling cleanly: a return-value copy removed as dead, an IMUL source register
assumed dead, and parameters destroyed by the RDX/CL clobbers of the magic
division and variable-shift lowerings. The random test compares expressions
against a Python i64 reference at -O0 and -O3.
"""

from __future__ import annotations

import random
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MASK = (1 << 64) - 1


def s64(value: int) -> int:
    value &= MASK
    return value - (1 << 64) if value >= (1 << 63) else value


def div64(left: int, right: int) -> int:
    quotient = abs(left) // abs(right)
    return s64(quotient if (left >= 0) == (right >= 0) else -quotient)


def rem64(left: int, right: int) -> int:
    return s64(left - div64(left, right) * right)


def compile_and_run(source_text: str, level: str) -> str:
    with tempfile.TemporaryDirectory(prefix="protea-adversarial-") as temp:
        source = Path(temp) / "case.p"
        executable = Path(temp) / "case"
        source.write_text(source_text, encoding="utf-8")
        compiled = subprocess.run(
            [str(ROOT / "proteac.py"), str(source), level, "--cpu", "baseline", "-o", str(executable)],
            cwd=ROOT,
            check=False,
            text=True,
            capture_output=True,
        )
        if compiled.returncode:
            raise AssertionError(compiled.stderr or compiled.stdout)
        result = subprocess.run([str(executable)], check=True, text=True, capture_output=True)
        return result.stdout


class AdversarialCodegenTests(unittest.TestCase):
    def test_a_loop_counter_in_a_preserved_register_survives_its_calls(self):
        # The counter is published through its register instead of the frame
        # slot, so a call in the body must not leave it stale: it is read
        # before the call and again by the latch and by the code after it.
        source = """
            use std::io;
            noinline fn bump(value: f64) -> f64 { value * 1.0000001 + 0.5 }
            fn main() {
                var i: i64 = 0;
                var acc: f64 = 0.0;
                while i < 100 {
                    acc = acc + bump(1.0);
                    i += 1;
                }
                io::println(i);
                io::println(to_bits_f64(acc));
                while i > 95 {
                    io::println(i);
                    i -= 1;
                }
            }
        """
        step = 1.0 * 1.0000001 + 0.5
        total = 0.0
        for _ in range(100):
            total = total + step
        want = "100\n" + f"{struct.unpack('<q', struct.pack('<d', total))[0]}\n"
        want += "".join(f"{value}\n" for value in range(100, 95, -1))
        self.assertEqual(compile_and_run(source, "-O3"), want)

    def check(self, source: str, expected: list[int]) -> None:
        want = "".join(f"{value}\n" for value in expected)
        for level in ("-O0", "-O3"):
            self.assertEqual(compile_and_run(source, level), want, level)

    def test_loop_result_is_not_removed_as_a_dead_store(self):
        # `mov rax, <accumulator>` before RET is the function result; treating
        # RET as reading no registers deleted it and returned stale RAX.
        self.check(
            """
            use std::io;
            fn work(span: i64) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < span { total = total + i * 3 + 5; i = i + 1; }
                total
            }
            fn main() { io::println(work(5)); io::println(work(1000)); }
        """,
            [55, 1503500],
        )

    def test_two_operand_imul_keeps_its_source_register_live(self):
        # IMUL was classified as an implicit-RAX consumer whose only uses are
        # caller-saved, so the load of its constant source looked dead.
        def workload(span: int) -> int:
            state, total = 1311768467463790320, 0
            for _ in range(span):
                state = s64(state ^ (state >> 12))
                state = s64(state ^ (state << 25))
                state = s64(state ^ (state >> 27))
                total = s64(total + state * 2685821657736338717)
            return total

        self.check(
            """
            use std::io;
            fn workload(span: i64) -> i64 {
                var state: i64 = 1311768467463790320;
                var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    state ^= (state >> 12);
                    state ^= (state << 25);
                    state ^= (state >> 27);
                    total += state * 2685821657736338717;
                    i += 1;
                }
                total
            }
            fn main() { io::println(workload(3)); io::println(workload(5)); }
        """,
            [workload(3), workload(5)],
        )

    def test_third_parameter_survives_magic_division_clobber(self):
        # One-operand IMUL/CQO write RDX:RAX, so a third parameter parked in
        # RDX must be spilled instead of kept frameless.
        self.check(
            """
            use std::io;
            noinline fn calc(a: i64, b: i64, c: i64) -> i64 {
                ((a / 7) ^ (((7 + c) / 7) & (a >> 48)))
            }
            fn main() {
                io::println(calc(-8, -9, 5));
                io::println(calc(100, 10, 20));
                io::println(calc(9223372036854775807, 2, -3));
            }
        """,
            [-2, 14, 1317624576693539401 ^ 0],
        )

    def test_fourth_parameter_survives_variable_shift_clobber(self):
        # A variable shift stages its count in CL, the fourth argument register.
        self.check(
            """
            use std::io;
            noinline fn shl4(a: i64, b: i64, c: i64, d: i64) -> i64 { (a << b) + c + d }
            noinline fn shr4(a: i64, b: i64, c: i64, d: i64) -> i64 { (a >> b) - c + d }
            fn main() {
                io::println(shl4(1, 3, 10, 5));
                io::println(shl4(-16, 2, 1, 2));
                io::println(shr4(1024, 3, 7, 9));
                io::println(shr4(-1024, 4, 1, 2));
            }
        """,
            [23, -61, 130, -63],
        )

    def test_rep_movsb_count_is_not_removed_as_a_dead_store(self):
        # `mov rcx, N` before `rep movsb` names no operand registers, so the
        # liveness pass treated the count as dead and removed it. The copy then
        # advanced the length without writing the bytes, leaving stale data.
        self.check(
            """
            use std::io;
            use std::path;
            use std::map;
            use std::string;
            fn main() -> error? {
                io::println(path::normalize("/a/./b/../c//").as_str());
                io::println(path::normalize("/a/b").as_str());
                var m: Map = map::new();
                map::set(&mut m, "a", 1);
                map::clear(&mut m);
                io::println(m.as_str());
                var s: String = string::new(0);
                s.append_str("xx");
                s.append_str("yy");
                io::println(s.as_str());
                ret null;
            }
        """,
            ["/a/c", "/a/b", "{}", "xxyy"],
        )

    def test_tail_loop_after_an_unrolled_group_does_not_assume_a_zero_counter(self):
        # The periodic unroller rewrites a loop into a grouped loop plus a copy
        # of the original as its tail. The by-two unroller then saw that tail,
        # trusted the declaration's initializer (zero), and tested i + 1 < n
        # even though the grouped loop had already advanced i.
        def workload(n: int) -> int:
            return n // 2

        self.check(
            """
            use std::io;
            noinline fn h(n: i64) -> i64 {
                var s: i64 = 0;
                var i: i64 = 0;
                while i < n { s = s + (i % 2); i = i + 1; }
                s
            }
            fn main() {
                io::println(h(0));
                io::println(h(1));
                io::println(h(2));
                io::println(h(5));
                io::println(h(64));
            }
        """,
            [workload(0), workload(1), workload(2), workload(5), workload(64)],
        )

    def test_countdown_register_survives_division_scratch_registers(self):
        # A four-way-unrolled loop with an unused counter held its countdown in
        # R11, which the division lowering then used as its divisor scratch.
        # The latch decremented the clobbered value and the loop never ended.
        def workload(n: int) -> int:
            return -(n * n)

        self.check(
            """
            use std::io;
            noinline fn h(n: i64) -> i64 {
                var s: i64 = 0;
                var i: i64 = 0;
                while i < n { s = s + (n / -1); i = i + 1; }
                s
            }
            fn main() {
                io::println(h(0));
                io::println(h(1));
                io::println(h(5));
                io::println(h(7));
            }
        """,
            [workload(0), workload(1), workload(5), workload(7)],
        )

    def test_peephole_does_not_fold_a_live_read_modify_write_register(self):
        # fold_dead_copy_xor treated `sub rbx, 2` as a pure write of rbx and
        # rewrote `mov rax, rbx; xor rax, rsi; add r12, rax` into
        # `xor rbx, rsi; add r12, rbx`, destroying the loop counter.
        def workload(n: int, a: int) -> int:
            total = 0
            value = n
            while value != 0:
                total = s64(total + (value ^ a))
                value -= 2
            return total

        self.check(
            """
            use std::io;
            noinline fn g1(n: i64, a: i64) -> i64 {
                var s: i64 = 0;
                var i: i64 = n;
                while i != 0 { s = s + ((i ^ a) / 1); i = i - 2; }
                s
            }
            fn main() {
                io::println(g1(2, 7));
                io::println(g1(10, 7));
                io::println(g1(100, 3));
            }
        """,
            [workload(2, 7), workload(10, 7), workload(100, 3)],
        )

    def test_break_and_skip_in_constant_trip_loops_survive_unrolling(self):
        # The unrolling guards were gated on `_contains_break_or_continue`,
        # which no pass ever set. A constant-trip loop whose body leaves via
        # `break` or `skip` was unrolled into a loop without the enclosing
        # header and failed to compile with "break or continue outside loop".
        self.check(
            """
            use std::io;
            noinline fn stop_early() -> i64 {
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 10 {
                    if i == 4 { break; }
                    sum += i;
                    i += 1;
                }
                sum
            }
            noinline fn skipped() -> i64 {
                var sum: i64 = 0;
                for value in 0..8 {
                    if value == 2 || value == 5 { skip; }
                    sum += value;
                }
                sum
            }
            fn main() {
                io::println(stop_early());
                io::println(skipped());
            }
        """,
            [6, 21],
        )

    def test_user_functions_can_use_assembler_and_runtime_names(self):
        # A user function named after a NASM macro/directive (`at`, `byte`,
        # `abs`), the entry point, or a runtime symbol collided at assembly or
        # link time. Only colliding names are mangled; calls and references
        # must use the same mangled symbol.
        self.check(
            """
            use std::io;
            noinline fn at(value: i64) -> i64 { value + 1 }
            noinline fn byte(value: i64) -> i64 { value * 2 }
            noinline fn abs(value: i64) -> i64 { value + 3 }
            noinline fn _start(value: i64) -> i64 { value - 4 }
            noinline fn io_write_str(value: i64) -> i64 { value + 5 }
            fn main() {
                io::println(at(10));
                io::println(byte(10));
                io::println(abs(10));
                io::println(_start(10));
                io::println(io_write_str(10));
            }
        """,
            [11, 20, 13, 6, 15],
        )

    def test_tail_recursive_parameters_reassigned_by_the_loop_lowering(self):
        # Reusing the frame for a direct self tail call turns the body into a
        # loop that assigns the parameters. Those parameters have no frame
        # slot when the function is frameless, so the assignment crashed with
        # KeyError: 'offset'. Params written by the body now keep a home.
        self.check(
            """
            use std::io;
            noinline fn mul_sum(n: i64, acc: i64) -> i64 {
                if n <= 0 { ret acc; }
                ret mul_sum(n - 1, acc + n * 3);
            }
            fn main() {
                io::println(mul_sum(0, -5));
                io::println(mul_sum(5, 0));
                io::println(mul_sum(100, 0));
            }
        """,
            [-5, 45, 15150],
        )

    def test_float_argument_expression_uses_float_arithmetic(self):
        # The direct-to-ABI-register argument path emitted integer ADD/SUB on
        # the raw bit patterns of two f64 locals, silently corrupting every
        # float expression passed to a call (found by examples/fractal.p).
        self.assertEqual(
            compile_and_run(
                """
            use std::io;
            fn scale(value: f64) -> f64 { value * 10.0 }
            fn main() {
                let a: f64 = 1.5;
                let b: f64 = 2.25;
                let square_a: f64 = a * a;
                let square_b: f64 = b * b;
                io::println(scale(square_a + square_b));
                io::println(scale(square_b - square_a + 1.0));
            }
        """,
                "-O2",
            ),
            "73.125\n38.125\n",
        )

    def test_random_expression_programs_match_i64_reference(self):
        rng = random.Random(424242)

        def build(depth: int):
            if depth <= 0 or rng.random() < 0.3:
                if rng.random() < 0.6:
                    name = rng.choice("abc")
                    return name, lambda a, b, c, n=name: {"a": a, "b": b, "c": c}[n]
                value = rng.choice([0, 1, -1, 3, 7, 63, 255, -256, 1 << 31, 1 << 62])
                return str(value), lambda a, b, c, v=value: v
            op = rng.choice(["+", "-", "*", "&", "|", "^", "/", "%", "<<", ">>"])
            if op in ("<<", ">>"):
                left, le = build(depth - 1)
                shift = rng.randint(0, 62)
                if op == "<<":
                    return f"({left} << {shift})", lambda a, b, c, f=le, s=shift: s64(f(a, b, c) << s)
                return f"({left} >> {shift})", lambda a, b, c, f=le, s=shift: f(a, b, c) >> s
            if op in ("/", "%"):
                left, le = build(depth - 1)
                divisor = rng.choice([2, 3, 7, 10, -2, -3, -7])
                if op == "/":
                    return f"({left} / {divisor})", lambda a, b, c, f=le, d=divisor: div64(f(a, b, c), d)
                return f"({left} % {divisor})", lambda a, b, c, f=le, d=divisor: rem64(f(a, b, c), d)
            left, le = build(depth - 1)
            right, re = build(depth - 1)
            operations = {
                "+": lambda x, y: s64(x + y),
                "-": lambda x, y: s64(x - y),
                "*": lambda x, y: s64(x * y),
                "&": lambda x, y: s64(x & y),
                "|": lambda x, y: s64(x | y),
                "^": lambda x, y: s64(x ^ y),
            }
            combine = operations[op]
            return (
                f"({left} {op} {right})",
                lambda a, b, c, f=le, g=re, h=combine: h(f(a, b, c), g(a, b, c)),
            )

        inputs = [
            (0, 0, 0),
            (1, 2, 3),
            (-8, -9, 5),
            (1234567, -7654321, 999),
            (1 << 40, -(1 << 40), 3),
            ((1 << 63) - 1, 2, -3),
        ]
        for case in range(20):
            expression, evaluate = build(3)
            source = [
                "use std::io;",
                f"noinline fn calc(a: i64, b: i64, c: i64) -> i64 {{ {expression} }}",
                "fn main() {",
            ]
            expected = []
            for a, b, c in inputs:
                source.append(f"    io::println(calc({a}, {b}, {c}));")
                expected.append(s64(evaluate(a, b, c)))
            source.append("}")
            with self.subTest(case=case, expression=expression):
                self.check("\n".join(source), expected)

    def test_comparison_chain_with_a_call_operand_compiles_and_runs(self):
        # A chain keeps its left operand live across the next operand's
        # evaluation. When that operand contains a call, no caller-saved
        # register can hold it and the value goes to the stack; this used to be
        # an internal compiler error, and the first fix broke the stack balance
        # on the early-exit path.
        source = """
use std::io;

fn scaled(x: f64) -> f64 { ret x * from_bits_f64(0x6570000000000000); }
fn seven(x: i64) -> i64 { ret x * 7; }
fn minus_three(x: i64) -> i64 { ret x - 3; }

fn main() {
    io::println((scaled(2.0) > 1.0e300) as i64);
    io::println((scaled(2.0) > 1.0) as i64);
    var i: i64 = 0;
    while i < 4 {
        io::println((seven(i) < minus_three(i)) as i64);
        io::println((seven(i) < minus_three(i) < 10) as i64);
        io::println((seven(i) < 30 < minus_three(i)) as i64);
        i = i + 1;
    }
}
"""
        expected = [0, 1]
        for i in range(4):
            seven = i * 7
            minus = i - 3
            expected.append(int(seven < minus))
            expected.append(int(seven < minus and minus < 10))
            expected.append(int(seven < 30 and minus > 30))
        self.check(source, expected)

    def test_a_literal_match_without_a_spare_register_still_selects_each_arm(self):
        # A branchless literal match keeps the running choice in a temporary
        # register. When the expression has exhausted them, the scrutinee is
        # what goes to the stack and its register becomes the choice, so the
        # selection reads the scrutinee back from memory. The wide pattern
        # keeps the older round trip through the stack instead, because that
        # path borrows `r10` for an immediate that does not fit 32 bits, and a
        # `u64` scrutinee has to compare the same way.
        source = """
use std::io;

fn main() {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < 4000 {
        let kind: i64 = i % 5;
        total += match kind { 0 => 11, 1 => 22, 2 => 33, 3 => 44, _ => 55 };
        i += 1;
    }
    io::println(total);
    var wide: i64 = 0;
    i = 0;
    while i < 6 {
        let key: i64 = i - 3;
        wide += match key { -2 => 7, -1 => 3, 0 => 1000000000000, 1 => 5, _ => 9 };
        i += 1;
    }
    io::println(wide);
    var unsigned: u64 = 0;
    i = 0;
    while i < 6 {
        unsigned += pick_unsigned((i * 3) as u64);
        i += 1;
    }
    io::println(unsigned as i64);
}

fn pick_unsigned(tag: u64) -> u64 {
    ret match tag { 0 => 11 as u64, 3 => 22 as u64, 6 => 33 as u64, 9 => 44 as u64, _ => 55 as u64 };
}
"""
        arms = [11, 22, 33, 44, 55]
        total = sum(arms[i % 5] for i in range(4000))
        wide_arms = {-2: 7, -1: 3, 0: 1000000000000, 1: 5}
        wide = sum(wide_arms.get(i - 3, 9) for i in range(6))
        unsigned_arms = {0: 11, 3: 22, 6: 33, 9: 44}
        unsigned = sum(unsigned_arms.get((i * 3) % (1 << 64), 55) for i in range(6))
        self.check(source, [total, wide, unsigned])

    def test_float_negation_flips_the_sign_bit_of_every_width(self):
        # Negation is lowering to one `btc` (a GPR value) or one `xorpd` (a
        # value in XMM), so the bit each width has to flip is worth pinning:
        # `f16` keeps its bits in the low 16 bits of RAX, `f32` in the low 32,
        # and `f64` spans the register.
        source = """
use std::io;

fn flip_f64(value: f64) -> f64 { ret -value; }

fn main() {
    io::println(to_bits_f64(flip_f64(-0.0)));
    io::println(to_bits_f64(flip_f64(0.0)));
    io::println(to_bits_f64(flip_f64(2.5)));
    io::println(to_bits_f64(flip_f64(-2.5)));
    let third: f32 = 3.5 as f32;
    io::println(to_bits_f32(-third) as i64);
    io::println(to_bits_f32(third) as i64);
    let scaled: f64 = 2.0;
    io::println(to_bits_f64(-scaled * 3.0 + 1.0));
}
"""
        neg_zero = 1 << 63
        two_and_a_half = 0x4004000000000000
        three_and_a_half_f32 = 0x40600000
        self.check(
            source,
            [
                0,
                neg_zero,
                neg_zero | two_and_a_half,
                two_and_a_half,
                neg_zero >> 32 | three_and_a_half_f32,
                three_and_a_half_f32,
                struct.unpack("<Q", struct.pack("<d", -5.0))[0],
            ],
        )

    def test_literal_operands_fold_into_every_integer_width(self):
        # A non-`i64` operand is a literal far more often than not, and the
        # generic two-operand path used to stage it in a register. Wide
        # constants (a mantissa mask) cannot be an x86 immediate either, so
        # both forms have to keep working: the fold is an optimization, not a
        # change of semantics.
        source = """
use std::io;

fn narrow_shifted(value: u8) -> u8 { ret (value << 9) ^ 255; }
fn narrow_signed(value: i8) -> i8 { ret (value >> 3) + 2; }
fn wide_u16(value: u16) -> u16 { ret (value * 3) | 4660; }
fn word_i32(value: i32) -> i32 { ret (value - 7) * 5; }
fn word_u32(value: u32) -> u32 { ret (value & 4294967040) >> 8; }
fn wide_u64(value: u64) -> u64 { ret (value & 4503599627370495) | 4607182418800017408; }
fn big_i64(value: i64) -> i64 { ret (value + 4294967296) * 2; }

fn main() {
    io::println(narrow_shifted(3) as i64);
    io::println(narrow_shifted(200) as i64);
    io::println(narrow_signed(-100) as i64);
    io::println(narrow_signed(100) as i64);
    io::println(wide_u16(40000) as i64);
    io::println(word_i32(-2000000000) as i64);
    io::println(word_u32(4000000000) as i64);
    io::println(wide_u64(18446744073709551615) as i64);
    io::println(big_i64(-2147483648));
}
"""

        def wrap(value, bits, signed):
            value &= (1 << bits) - 1
            if signed and value >= 1 << (bits - 1):
                value -= 1 << bits
            return value

        def signed(value, bits):
            return wrap(value, bits, True)

        expected = [
            wrap((3 << 1) ^ 255, 8, False),
            wrap((200 << 1) ^ 255, 8, False),
            wrap((signed(-100, 8) >> 3) + 2, 8, True),
            wrap((100 >> 3) + 2, 8, True),
            wrap(wrap(40000 * 3, 16, False) | 4660, 16, False),
            signed(wrap(-2000000000 - 7, 32, True) * 5, 32),
            wrap(4000000000 & 4294967040, 32, False) >> 8,
            s64(wrap(((1 << 64) - 1) & 4503599627370495, 64, False) | 4607182418800017408),
            (-2147483648 + 4294967296) * 2,
        ]
        self.check(source, expected)

    def test_let_bound_helper_inlining_matches_the_reference(self):
        # These helpers are a chain of immutable locals plus a return, so the
        # inliner collapses each one into its call site. The loop keeps them
        # from being called once with a constant argument, which would fold.
        source = """
use std::io;

fn scale(value: i64, factor: i64) -> i64 {
    let half: i64 = value / 2;
    ret half * factor + 1;
}

fn mix(a: i64, b: i64) -> f64 {
    let total: f64 = (a as f64) + 0.5;
    let weighted: f64 = total * 3.0;
    ret weighted - (b as f64) / 4.0;
}

fn main() {
    var i: i64 = -5;
    while i < 6 {
        io::println(scale(i, 7));
        io::println(mix(i, i * 3) as i64);
        i += 1;
    }
}
"""
        expected = []
        for i in range(-5, 6):
            expected.append(s64(div64(i, 2) * 7 + 1))
            expected.append(s64(int((i + 0.5) * 3.0 - (i * 3) / 4.0)))
        self.check(source, expected)

    def test_integer_cast_inside_an_f64_tree_matches_the_reference(self):
        # A cast is a leaf of the f64 tree now: the integer stays in its GPR
        # and the conversion writes straight into the XMM register the tree is
        # building in. The source types differ in width and sign, so a missing
        # normalization shows up as a wrong value at -O3 and not at -O0.
        source = """
use std::io;

noinline fn mixed(a: i64, b: i32, c: u32, d: u8, e: i8, f: f32) -> i64 {
    var total: f64 = 0.0;
    total += (a as f64) * 0.5 + 1.25;
    total += (b as f64) / 4.0 - (c as f64) / 8.0;
    total += (d as f64) * 2.0 + (e as f64) * 3.0;
    total += (f as f64) * 5.0;
    total += ((a + 7) / 3) as f64;
    ret total as i64;
}

fn main() {
    io::println(mixed(-21, -7, 4000000000, 250, -120, 2.5));
    io::println(mixed(0, 2147483647, 0, 0, 127, -0.5));
    io::println(mixed(1 << 40, -2147483648, 1, 255, -128, 0.0));
}
"""

        def reference(a, b, c, d, e, f):
            total = 0.0
            total = total + (a * 0.5 + 1.25)
            total = total + (b / 4.0 - c / 8.0)
            total = total + (d * 2.0 + e * 3.0)
            total = total + f * 5.0
            total = total + div64(a + 7, 3)
            return s64(int(total))

        expected = [
            reference(-21, -7, 4000000000, 250, -120, 2.5),
            reference(0, 2147483647, 0, 0, 127, -0.5),
            reference(1 << 40, -2147483648, 1, 255, -128, 0.0),
        ]
        self.check(source, expected)


if __name__ == "__main__":
    unittest.main()
