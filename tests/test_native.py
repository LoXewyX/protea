"""End-to-end native tests; run automatically when NASM and ld are installed."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeProteaTests(unittest.TestCase):
    CASES = {
        "fibonacci": "8\n",
        "hello": "Point { x: 3, y: 4 }\nPoint { x: 4, y: 5 }\n",
        "text": "Hello, Protea! λ\nλ ✓ 😀\nPEB\n123456789\n",
        "bytes_pointers": "90\nλ\n",
        "borrowing": "42\n\n42\n42\n\n",
        "modern": "8\n",
        "pointers_arrays": "3\n28\n5\n",
        "register_pressure": "21\n42\n",
        "register_loops": "5\n",
        "for_match_guards": "54\n2\n",
        "match_guard_spill": "22\n",
        "cpu_dispatch": "1\n64\n63\n3\n64\n-1\n-1\n",
        "simd_avx": "11\n22\n33\n44\n\n3\n6\n8\n8\n",
        "null_safety": "0\n99\n",
        "error_handling": "write succeeded: 10λ\n",
        "drop_ownership": "21",
        "unsafe": "sum 2..5: 54\nout of range rejected: true\nout of range result: 0\nuninit bytes 5: 335\n",
    }

    def test_implicit_pair_return_keeps_both_values(self):
        source_text = """
            use std::io;

            fn pair() -> i64, i64 {
                3 + 4, 0
            }

            fn pick(flag: bool) -> i64, i64 {
                if flag {
                    10, 20
                } else {
                    30, 40
                }
            }

            fn main() {
                let (a, b) = pair();
                let (c, d) = pick(false);
                io::println(a, ":", b, ":", c, ":", d);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-implicit-pair-") as temp:
            tempdir = Path(temp)
            source = tempdir / "implicit_pair.p"
            executable = tempdir / "implicit_pair"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, "7:0:30:40\n")

    def test_pointer_subscript_with_division_keeps_its_base(self):
        source_text = """
            use std::io;

            @unsafe
            fn word_at(buffer: *u8, offset: i64, position: i64, bias: i64) -> i64 {
                let base: *u8 = (buffer as i64 + offset) as *u8;
                var i: i64 = 0;
                var total: i64 = bias;
                while i < position {
                    total = total + (((base as *u32)[i / 4] as i64) & 4294967295);
                    i = i + 4;
                }
                ret total;
            }

            fn main() {
                var bytes: u8[16] = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16];
                let start: *u8 = (&raw bytes[0]) as *u8;
                io::println(word_at(start, 4, 8, 0));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-division-index-") as temp:
            tempdir = Path(temp)
            source = tempdir / "division_index.p"
            executable = tempdir / "division_index"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, "336728078\n")

    def test_value_table_match_covers_default_and_negative_patterns(self):
        source_text = """
            use std::io;

            noinline fn classify(x: i64) -> i64 {
                ret match x {
                    -3 => 100,
                    -2 => 200,
                    -1 => 300,
                    0 => 400,
                    1 => 500,
                    2 => 600,
                    _ => 999,
                };
            }

            fn main() {
                var x: i64 = -5;
                var sum: i64 = 0;
                while x <= 5 {
                    sum = sum * 31 + classify(x);
                    x += 1;
                }
                io::println("sum ", sum, " neg ", classify(-2), " hit ", classify(2), " miss ", classify(9));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-value-table-") as temp:
            tempdir = Path(temp)
            source = tempdir / "value_table.p"
            executable = tempdir / "value_table"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            expected_sum = 0
            for x in range(-5, 6):
                expected = {-3: 100, -2: 200, -1: 300, 0: 400, 1: 500, 2: 600}.get(x, 999)
                expected_sum = expected_sum * 31 + expected
            self.assertEqual(
                result.stdout,
                f"sum {expected_sum} neg 200 hit 600 miss 999\n",
            )

    def test_jump_table_match_covers_every_arm(self):
        source_text = """
            use std::io;

            noinline fn mix(x: i64, y: i64) -> i64 {
                ret match x {
                    0 => ((y + 1) * 3) ^ ((y + 1) * 5) ^ ((y + 1) * 7) ^ ((y + 1) * 11) ^ ((y + 1) * 13) ^ ((y + 1) * 17),
                    1 => ((y + 2) * 3) ^ ((y + 2) * 5) ^ ((y + 2) * 7) ^ ((y + 2) * 11) ^ ((y + 2) * 13) ^ ((y + 2) * 17),
                    2 => ((y + 3) * 3) ^ ((y + 3) * 5) ^ ((y + 3) * 7) ^ ((y + 3) * 11) ^ ((y + 3) * 13) ^ ((y + 3) * 17),
                    3 => ((y + 4) * 3) ^ ((y + 4) * 5) ^ ((y + 4) * 7) ^ ((y + 4) * 11) ^ ((y + 4) * 13) ^ ((y + 4) * 17),
                    4 => ((y + 5) * 3) ^ ((y + 5) * 5) ^ ((y + 5) * 7) ^ ((y + 5) * 11) ^ ((y + 5) * 13) ^ ((y + 5) * 17),
                    _ => y * 1000 - 1,
                };
            }

            fn main() {
                var x: i64 = -5;
                var sum: i64 = 0;
                while x <= 12 {
                    sum = sum * 31 + mix(x, 3);
                    x += 1;
                }
                io::println("sum ", sum, " neg ", mix(-2, 3), " low ", mix(0, 3), " miss ", mix(9, 3));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-jump-table-") as temp:
            tempdir = Path(temp)
            source = tempdir / "jump_table.p"
            executable = tempdir / "jump_table"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )

            def mix(x, y):
                if 0 <= x <= 4:
                    value = y + x + 1
                    total = 0
                    for factor in (3, 5, 7, 11, 13, 17):
                        total ^= value * factor
                    return total
                return y * 1000 - 1

            expected_sum = 0
            for x in range(-5, 13):
                expected_sum = (expected_sum * 31 + mix(x, 3)) & ((1 << 64) - 1)
            if expected_sum >= 1 << 63:
                expected_sum -= 1 << 64
            self.assertEqual(
                result.stdout,
                f"sum {expected_sum} neg {mix(-2, 3)} low {mix(0, 3)} miss {mix(9, 3)}\n",
            )

    def test_computed_if_chain_covers_every_arm(self):
        source_text = """
            use std::io;

            noinline fn chain_heavy(x: i64, y: i64) -> i64 {
                ret if x == 0 { ((y + 1) * 3) ^ ((y + 1) * 5) ^ ((y + 1) * 7) ^ ((y + 1) * 11) ^ ((y + 1) * 13) ^ ((y + 1) * 17) ^ ((y + 1) * 19) }
                else if x == 1 { ((y + 2) * 3) ^ ((y + 2) * 5) ^ ((y + 2) * 7) ^ ((y + 2) * 11) ^ ((y + 2) * 13) ^ ((y + 2) * 17) ^ ((y + 2) * 19) }
                else if x == 2 { ((y + 3) * 3) ^ ((y + 3) * 5) ^ ((y + 3) * 7) ^ ((y + 3) * 11) ^ ((y + 3) * 13) ^ ((y + 3) * 17) ^ ((y + 3) * 19) }
                else if x == 3 { ((y + 4) * 3) ^ ((y + 4) * 5) ^ ((y + 4) * 7) ^ ((y + 4) * 11) ^ ((y + 4) * 13) ^ ((y + 4) * 17) ^ ((y + 4) * 19) }
                else if x == 4 { ((y + 5) * 3) ^ ((y + 5) * 5) ^ ((y + 5) * 7) ^ ((y + 5) * 11) ^ ((y + 5) * 13) ^ ((y + 5) * 17) ^ ((y + 5) * 19) }
                else { y * 1000 - 1 };
            }

            noinline fn chain_light(x: i64, y: i64) -> i64 {
                if x == 0 { ret y * 3 + 1; }
                if x == 1 { ret y * 5 + 2; }
                if x == 2 { ret y * 7 + 3; }
                if x == 3 { ret y * 11 + 4; }
                ret y * 13 + 5;
            }

            fn main() {
                var x: i64 = -5;
                var sum: i64 = 0;
                while x <= 12 {
                    sum = sum * 31 + chain_heavy(x, 3) + chain_light(x, 3);
                    x += 1;
                }
                io::println("sum ", sum, " miss ", chain_heavy(9, 3), " flat " , chain_light(9, 3));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-if-chain-") as temp:
            tempdir = Path(temp)
            source = tempdir / "if_chain.p"
            executable = tempdir / "if_chain"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )

            def heavy(x, y):
                if 0 <= x <= 4:
                    value = y + x + 1
                    total = 0
                    for factor in (3, 5, 7, 11, 13, 17, 19):
                        total ^= value * factor
                    return total
                return y * 1000 - 1

            def light(x, y):
                if 0 <= x <= 3:
                    return y * (3, 5, 7, 11)[x] + x + 1
                return y * 13 + 5

            expected_sum = 0
            for x in range(-5, 13):
                expected_sum = (expected_sum * 31 + heavy(x, 3) + light(x, 3)) & ((1 << 64) - 1)
            if expected_sum >= 1 << 63:
                expected_sum -= 1 << 64
            self.assertEqual(
                result.stdout,
                f"sum {expected_sum} miss {heavy(9, 3)} flat {light(9, 3)}\n",
            )

    def test_nested_if_chain_covers_every_arm(self):
        source_text = """
            use std::io;

            noinline fn nested_const(x: i64) -> i64 {
                if x == 0 { ret 11; } else { if x == 1 { ret 23; } else { if x == 2 { ret 35; } else { if x == 3 { ret 47; } else { ret 97; } } } }
            }

            noinline fn nested_work(x: i64, y: i64) -> i64 {
                if x == 0 { ret ((y + 1) * 3) ^ ((y + 1) * 5) ^ ((y + 1) * 7) ^ ((y + 1) * 11) ^ ((y + 1) * 13) ^ ((y + 1) * 17) ^ ((y + 1) * 19); }
                else { if x == 1 { ret ((y + 2) * 3) ^ ((y + 2) * 5) ^ ((y + 2) * 7) ^ ((y + 2) * 11) ^ ((y + 2) * 13) ^ ((y + 2) * 17) ^ ((y + 2) * 19); }
                else { if x == 2 { ret ((y + 3) * 3) ^ ((y + 3) * 5) ^ ((y + 3) * 7) ^ ((y + 3) * 11) ^ ((y + 3) * 13) ^ ((y + 3) * 17) ^ ((y + 3) * 19); }
                else { if x == 3 { ret ((y + 4) * 3) ^ ((y + 4) * 5) ^ ((y + 4) * 7) ^ ((y + 4) * 11) ^ ((y + 4) * 13) ^ ((y + 4) * 17) ^ ((y + 4) * 19); }
                else { if x == 4 { ret ((y + 5) * 3) ^ ((y + 5) * 5) ^ ((y + 5) * 7) ^ ((y + 5) * 11) ^ ((y + 5) * 13) ^ ((y + 5) * 17) ^ ((y + 5) * 19); }
                else { ret y * 1000 - 1; } } } } }
            }

            fn main() {
                var x: i64 = -3;
                var sum: i64 = 0;
                while x <= 6 {
                    sum = sum * 31 + nested_const(x) + nested_work(x, 3);
                    x += 1;
                }
                io::println("sum ", sum, " miss ", nested_work(9, 3), " const ", nested_const(3));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-nested-if-") as temp:
            tempdir = Path(temp)
            source = tempdir / "nested_if.p"
            executable = tempdir / "nested_if"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )

            def const(x):
                return (11, 23, 35, 47)[x] if 0 <= x <= 3 else 97

            def work(x, y):
                if 0 <= x <= 4:
                    value = y + x + 1
                    total = 0
                    for factor in (3, 5, 7, 11, 13, 17, 19):
                        total ^= value * factor
                    return total & ((1 << 63) - 1) if total < 1 << 63 else total - (1 << 64)
                return y * 1000 - 1

            expected_sum = 0
            for x in range(-3, 7):
                expected_sum = (expected_sum * 31 + const(x) + work(x, 3)) & ((1 << 64) - 1)
            if expected_sum >= 1 << 63:
                expected_sum -= 1 << 64
            self.assertEqual(
                result.stdout,
                f"sum {expected_sum} miss {work(9, 3)} const {const(3)}\n",
            )

    def test_early_return_compare_chain_keeps_every_result(self):
        source_text = """
            use std::io;

            noinline fn classify(x: i64) -> i64 {
                if x == -2 { ret 100; }
                if x == 0 { ret 200; }
                if x == 5 { ret 300; }
                if x == 9 { ret 400; }
                ret 999;
            }

            fn main() {
                var x: i64 = -5;
                var sum: i64 = 0;
                while x <= 12 {
                    sum = sum * 31 + classify(x);
                    x += 1;
                }
                io::println("sum ", sum, " gap ", classify(3), " edge ", classify(9));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-dispatch-chain-") as temp:
            tempdir = Path(temp)
            source = tempdir / "dispatch_chain.p"
            executable = tempdir / "dispatch_chain"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            expected = {-2: 100, 0: 200, 5: 300, 9: 400}
            expected_sum = 0
            for x in range(-5, 13):
                expected_sum = (expected_sum * 31 + expected.get(x, 999)) & ((1 << 64) - 1)
            if expected_sum >= 1 << 63:
                expected_sum -= 1 << 64
            self.assertEqual(
                result.stdout,
                f"sum {expected_sum} gap 999 edge 400\n",
            )

    def test_if_expr_and_assignment_dispatches_keep_every_result(self):
        source_text = """
            use std::io;

            noinline fn expr(x: i64) -> i64 {
                ret if x == -2 { 100 } else if x == 0 { 200 } else if x == 5 { 300 } else if x == 9 { 400 } else { 999 };
            }

            noinline fn assign(x: i64) -> i64 {
                var y: i64 = -1;
                if x == 0 { y = 11; } else if x == 1 { y = 23; } else if x == 2 { y = 37; } else if x == 3 { y = 41; } else { y = 97; }
                ret y;
            }

            fn main() {
                var sum: i64 = 0;
                var idx: i64 = 0;
                var x: i64 = -5;
                while x <= 12 {
                    sum = sum * 31 + expr(x);
                    idx = idx * 37 + assign(x);
                    x += 1;
                }
                io::println("sum ", sum, " idx ", idx, " gap ", expr(3), " hit ", assign(2));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-if-expr-dispatch-") as temp:
            tempdir = Path(temp)
            source = tempdir / "if_expr_dispatch.p"
            executable = tempdir / "if_expr_dispatch"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            expr_arms = {-2: 100, 0: 200, 5: 300, 9: 400}
            assign_arms = {0: 11, 1: 23, 2: 37, 3: 41}
            mask = (1 << 64) - 1

            def wrap(value):
                value &= mask
                return value - (1 << 64) if value >= 1 << 63 else value

            expected_sum = 0
            expected_idx = 0
            for x in range(-5, 13):
                expected_sum = wrap(expected_sum * 31 + expr_arms.get(x, 999))
                expected_idx = wrap(expected_idx * 37 + assign_arms.get(x, 97))
            self.assertEqual(
                result.stdout,
                f"sum {expected_sum} idx {expected_idx} gap 999 hit 37\n",
            )

    def test_uniform_guard_dispatches_fall_back_when_the_guard_is_false(self):
        source_text = """
            use std::io;

            noinline fn flat(x: i64, flag: bool) -> i64 {
                if x == 0 && flag { ret 11; }
                if x == 1 && flag { ret 23; }
                if x == 2 && flag { ret 37; }
                if x == 3 && flag { ret 41; }
                ret 97;
            }

            noinline fn expr(x: i64, flag: bool) -> i64 {
                ret if x == 0 && flag { 11 } else if x == 1 && flag { 23 } else if x == 2 && flag { 37 } else if x == 3 && flag { 41 } else { 97 };
            }

            noinline fn assign(x: i64, flag: bool) -> i64 {
                var y: i64 = -1;
                if x == 0 && flag { y = 11; } else if x == 1 && flag { y = 23; } else if x == 2 && flag { y = 37; } else if x == 3 && flag { y = 41; } else { y = 97; }
                ret y;
            }

            noinline fn mixed(x: i64, a: bool, b: bool) -> i64 {
                if x == 0 && a { ret 11; }
                if x == 1 && b { ret 23; }
                if x == 2 && a { ret 37; }
                if x == 3 && b { ret 41; }
                ret 97;
            }

            fn main() {
                var s: i64 = 0;
                var i: i64 = -1;
                while i <= 5 {
                    s = s * 31 + flat(i, true) + expr(i, true) + assign(i, true);
                    s = s * 17 + flat(i, false) + expr(i, false) + assign(i, false);
                    s = s * 13 + mixed(i, true, true) + mixed(i, false, true) + mixed(i, true, false);
                    i += 1;
                }
                io::println("s ", s, " m ", mixed(1, false, true), " ", mixed(1, true, false));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-guard-dispatch-") as temp:
            tempdir = Path(temp)
            source = tempdir / "guard_dispatch.p"
            executable = tempdir / "guard_dispatch"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )

            def armed(x, enabled):
                return {0: 11, 1: 23, 2: 37, 3: 41}.get(x, 97) if enabled else 97

            def mixed(x, a, b):
                return {0: 11 if a else 97, 1: 23 if b else 97, 2: 37 if a else 97, 3: 41 if b else 97}.get(x, 97)

            mask = (1 << 64) - 1

            def wrap(value):
                value &= mask
                return value - (1 << 64) if value >= 1 << 63 else value

            expected = 0
            for i in range(-1, 6):
                expected = wrap(expected * 31 + armed(i, True) * 3)
                expected = wrap(expected * 17 + armed(i, False) * 3)
                expected = wrap(expected * 13 + mixed(i, True, True) + mixed(i, False, True) + mixed(i, True, False))
            self.assertEqual(
                result.stdout,
                f"s {expected} m {mixed(1, False, True)} {mixed(1, True, False)}\n",
            )

    def test_vectorized_fill_matches_the_scalar_result(self):
        source_text = """
            use std::array;
            use std::io;

            fn main() {
                var fixed: i64[23] = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
                var i: i64 = 5;
                while i < 23 {
                    fixed[i] = i + 3;
                    i += 1;
                }
                var fixed_total: i64 = 0;
                var j: i64 = 0;
                while j < 23 {
                    fixed_total += fixed[j];
                    j += 1;
                }

                var dynamic: i64[] = array::new<i64>(32);
                var n: i64 = 0;
                while n < 32 {
                    @unused let ok: bool = dynamic.push(0);
                    n += 1;
                }
                var k: i64 = 0;
                while k < 32 {
                    dynamic[k] = k + 1;
                    k += 1;
                }
                var dynamic_total: i64 = 0;
                var m: i64 = 0;
                while m < 32 {
                    dynamic_total += dynamic[m];
                    m += 1;
                }
                io::println(fixed_total, ":", fixed[0], ":", fixed[5], ":", fixed[22], ":", dynamic_total, ":", dynamic[31], ":", i, ":", k);
                dynamic.free();
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-iota-store-") as temp:
            tempdir = Path(temp)
            source = tempdir / "iota_store.p"
            executable = tempdir / "iota_store"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, "297:0:8:25:528:32:23:32\n")

    def test_multi_return_beyond_two_values_and_bool_absence(self):
        source_text = """
            use std::io;

            noinline fn triple(n: i64) -> (i64, i64, i64) {
                ret n, n + 1, n + 2;
            }

            noinline fn quad(n: i64) -> (i64, i64, i64, i64) {
                ret n, n + 1, n + 2, n + 3;
            }

            noinline fn positive(n: i64) -> (i64, bool) {
                ret n, n > 0;
            }

            noinline fn doubled(n: i64) -> (i64, bool) {
                let value = positive(n)?;
                ret value * 2, true;
            }

            fn main() {
                let (a, b, c) = triple(10);
                io::println(a, ":", b, ":", c);
                let (d, e, f, g) = quad(1);
                io::println(d, ":", e, ":", f, ":", g);
                let x, ok = doubled(4);
                io::println(x, ":", ok);
                let y, present = doubled(-1);
                io::println(y, ":", present);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-multi-defer-") as temp:
            tempdir = Path(temp)
            source = tempdir / "multi.p"
            executable = tempdir / "multi"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, "10:11:12\n1:2:3:4\n8:true\n0:false\n")

    def test_defer_runs_lifo_on_every_return_and_preserves_results(self):
        source_text = """
            use std::io;

            noinline fn work(n: i64) -> i64 {
                defer { io::println("outer"); }
                defer io::println("inner");
                if n < 0 {
                    ret -1;
                }
                ret n + 1;
            }

            noinline fn pair() -> (i64, i64) {
                defer io::println("pair close");
                ret 4, 9;
            }

            fn main() {
                io::println(work(5));
                io::println(work(-1));
                let (a, b) = pair();
                io::println(a, ":", b);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-defer-") as temp:
            tempdir = Path(temp)
            source = tempdir / "defer.p"
            executable = tempdir / "defer"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                result.stdout,
                "inner\nouter\n6\ninner\nouter\n-1\npair close\n4:9\n",
            )

    def test_unchecked_indexing_skips_the_length_check(self):
        # The safe read traps with status 101 for the same out-of-range index
        # that the unchecked read happily performs.
        checked_source = """
            use std::array;
            use std::io;

            fn main() {
                var values: i64[] = array::new<i64>(5);
                var index: i64 = 0;
                while index < 5 {
                    values.push(index * 10);
                    index += 1;
                }
                let out: i64 = 7;
                io::println(values[out]);
                values.free();
            }
        """
        unchecked_source = """
            use std::arena;
            use std::io;
            use std::raw as raw;

            fn main() {
                // One 64-byte allocation holds eight i64 slots; only five are
                // in use, so index 7 is past the logical length.
                let handle: *u8 = arena::new(64);
                let slots: *i64 = arena::alloc(handle, 64, 8) as *i64;
                var index: i64 = 0;
                while index < 5 {
                    raw::store_unchecked<i64>(slots, index, index * 10);
                    index += 1;
                }
                raw::store_unchecked<i64>(slots, 7, 77);
                io::println("logical length: ", 5);
                io::println("unchecked index 7: ", raw::load_unchecked<i64>(slots, 7));
                arena::free(handle);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-unchecked-oob-") as temp:
            tempdir = Path(temp)
            checked_source_path = tempdir / "checked.p"
            checked_executable = tempdir / "checked"
            checked_source_path.write_text(checked_source, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(checked_source_path), "-o", str(checked_executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            checked = subprocess.run([str(checked_executable)], check=False, capture_output=True, text=True)
            self.assertEqual(checked.returncode, 101)

            unchecked_source_path = tempdir / "unchecked.p"
            unchecked_executable = tempdir / "unchecked"
            unchecked_source_path.write_text(unchecked_source, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(unchecked_source_path), "-o", str(unchecked_executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            unchecked = subprocess.run([str(unchecked_executable)], check=False, capture_output=True, text=True)
            self.assertEqual(unchecked.returncode, 0)
            self.assertEqual(
                unchecked.stdout,
                "logical length: 5\nunchecked index 7: 77\n",
            )

    def test_http_request_path_costs_eight_mappings_and_no_growth(self):
        source_text = """
            use std::array;
            use std::http;
            use std::io;
            use std::string;
            fn main() {
                let allocations_before: i64 = array::allocation_count();
                let growths_before: i64 = array::growth_count();
                var method: String = string::new(3);
                method.append_str("GET");
                var path: String = string::new(1);
                path.append_str("/");
                var query: String = string::new(0);
                var body: String = string::new(0);
                var response: String = http::res("Hello, World!");
                let allocations: i64 = array::allocation_count() - allocations_before;
                let growths: i64 = array::growth_count() - growths_before;
                io::println(allocations, ":", growths, ":", query.as_str().byte_len(),
                            ":", body.as_str().byte_len(), ":", response.as_str().is_empty());
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-http-request-cost-") as temp:
            tempdir = Path(temp)
            source = tempdir / "request_cost.p"
            executable = tempdir / "request_cost"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            # serve_loop's request path: one mapping for "GET" header + data, the
            # same for "/", one header-only mapping for the empty query and body,
            # and two for the response. Pre-sizing means no growth at all.
            self.assertEqual(result.stdout, "8:0:0:0:false\n")

    def test_array_counters_show_that_presized_strings_never_grow(self):
        source_text = """
            use std::array;
            use std::io;
            use std::string;
            fn main() {
                let g0: i64 = array::growth_count();
                var grown: String = string::new(0);
                grown.append_str("abcdefghij");
                let grown_growths: i64 = array::growth_count() - g0;

                let a0: i64 = array::allocation_count();
                let g1: i64 = array::growth_count();
                var exact: String = string::new(16);
                exact.append_str("abcdefghij");
                let exact_growths: i64 = array::growth_count() - g1;
                let exact_allocs: i64 = array::allocation_count() - a0;

                io::println(grown_growths > 0, ":", exact_growths, ":", exact_allocs);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-array-counters-") as temp:
            tempdir = Path(temp)
            source = tempdir / "array_counters.p"
            executable = tempdir / "array_counters"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, "true:0:2\n")

    def test_io_read_exact_and_copy_share_the_stdin_prefetch_buffer(self):
        source_text = """
            use std::io;
            @unsafe
            fn read_five(buffer: *u8) -> (i64, error?) {
                io::read_exact(buffer, 5)
            }
            fn main() -> error? {
                var buffer: u8[8];
                var read: i64;
                var err: error?;
                read, err = read_five(&raw buffer[0]);
                if err != null { ret err; }
                io::println("read=", read);
                var copied: i64;
                copied, err = io::copy();
                if err != null { ret err; }
                io::println("copied=", copied);
                ret null;
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-io-read-exact-") as temp:
            tempdir = Path(temp)
            source = tempdir / "io_read_exact.p"
            executable = tempdir / "io_read_exact"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run(
                [str(executable)],
                input="abcdefgh",
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, "read=5\nfghcopied=3\n")

    def test_test_runner_synthesizes_main_and_runs_marked_functions(self):
        source_text = """
            use std::io;
            @test
            fn first() { io::println("first"); }
            @test
            fn second() { io::println("second"); }
        """
        with tempfile.TemporaryDirectory(prefix="protea-test-runner-native-") as temp:
            tempdir = Path(temp)
            source = tempdir / "tests.p"
            executable = tempdir / "tests"
            source.write_text(source_text, encoding="utf-8")
            result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "--test", "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if result.returncode:
                raise AssertionError(result.stderr)
            # `--test` synthesizes a TAP-style plan, keeps the tests' own
            # output, and reports each result after its function runs.
            self.assertIn(
                "1..2\nfirst\nok 1 - first\nsecond\nok 2 - second\n",
                result.stdout,
            )

    def test_runs_arrays_strings_and_arena_from_static_storage(self):
        source_text = """
            use std::array;
            use std::string;
            use std::arena;
            use std::io;
            type ArenaOwner { handle: *u8 }
            class ArenaOwner: Drop {
                fn drop(self: &mut Self) { arena::free(self.handle); }
            }
            @unsafe
            fn main() {
                var values: i64[] = array::new<i64>(1);
                values.push(10);
                values.push(20);
                var text: i8[] = string::new(4);
                text.append_str("static");
                var owner: ArenaOwner = ArenaOwner { handle: arena::new(64) };
                var cell: *u8 = arena::alloc(owner.handle, 8, 8);
                *cell = 65;
                io::println(values.len(), ":", text.len(), ":", *cell);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-native-") as temp:
            tempdir = Path(temp)
            source = tempdir / "static_alloc.p"
            executable = tempdir / "static_alloc"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "2:6:65\n")

            # The allocation runtime must not carry even an unused syscall path.
            for runtime in ("array", "arena"):
                preprocessed = subprocess.run(
                    ["nasm", "-E", str(ROOT / "stdlib" / "std" / runtime / f"{runtime}.asm")],
                    check=True,
                    text=True,
                    capture_output=True,
                )
                self.assertNotIn("syscall", preprocessed.stdout)

    def test_runs_threads_and_waitgroup_from_static_pools(self):
        source_text = """
            use std::io;
            use std::sync;
            use std::thread;

            @thread_entry
            fn complete(group: *u8) -> void {
                sync::waitgroup_done(group);
            }

            fn main() {
                var group: *u8 = sync::waitgroup_new();
                if group == null { io::println("no-group"); ret; }
                sync::waitgroup_add(group, 40);
                var started: i64 = 0;
                var round: i64 = 0;
                while round < 40 {
                    var handle: *u8 = thread::spawn_ptr(complete, group);
                    if handle != null {
                        started += 1;
                        thread::join(handle);
                    }
                    round += 1;
                }
                io::println(started);
                io::println(sync::waitgroup_wait(group));
                sync::waitgroup_free(group);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-threads-") as temp:
            tempdir = Path(temp)
            source = tempdir / "threads.p"
            executable = tempdir / "threads"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
            # 40 sequential spawn/join cycles only fit the 32-stack static pool
            # if join returns each stack for reuse.
            self.assertEqual(result.stdout, "40\ntrue\n")

    def test_second_and_stale_join_return_false(self):
        source_text = """
            use std::async;
            use std::io;
            use std::thread;

            @thread_entry
            fn noop(value: i64) { }

            fn main() {
                var first: *u8 = thread::spawn(noop, 1);
                if first != null {
                    io::println(thread::join(first));
                    io::println(thread::join(first));
                }
                var second: *u8 = thread::spawn(noop, 2);
                if second != null {
                    io::println(thread::join(first));
                    io::println(async::await(second));
                    io::println(async::await(second));
                }
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-double-join-") as temp:
            tempdir = Path(temp)
            source = tempdir / "double_join.p"
            executable = tempdir / "double_join"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.stdout, "true\nfalse\nfalse\ntrue\nfalse\n")

    def test_thread_guard_joins_on_explicit_join_and_scope_exit(self):
        source_text = """
            use std::io;
            use std::thread;
            use std::thread::threads;

            @thread_entry
            fn worker(value: i64) {
                thread::sleep_ms(30);
                io::println(value);
            }

            fn main() {
                {
                    var first: Thread = Thread { handle: thread::spawn(worker, 1) };
                    if first.handle == null { io::println("spawn failed"); ret; }
                    io::println(first.join());
                }
                {
                    var second: Thread = Thread { handle: thread::spawn(worker, 2) };
                    if second.handle == null { io::println("spawn failed"); ret; }
                }
                io::println("main");
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-thread-guard-") as temp:
            tempdir = Path(temp)
            source = tempdir / "thread_guard.p"
            executable = tempdir / "thread_guard"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
            # The first join is explicit; the second scope relies on Drop to wait
            # before `main` prints its line.
            self.assertEqual(result.stdout, "1\ntrue\n2\nmain\n")

    def test_thread_spawn_bytes_copies_arbitrary_values(self):
        source_text = """
            use std::io;
            use std::thread;

            type Job {
                base: i64,
                step: i64,
            }

            @unsafe
            @thread_entry
            fn run_job(payload: *u8) {
                let job: *Job = payload as *Job;
                io::println((*job).base + (*job).step);
            }

            fn main() {
                var job: Job = Job { base: 40, step: 2 };
                let handle: *u8 = thread::spawn_bytes(run_job, (&raw job) as *u8, size_of(job));
                job.base = 0;
                job.step = 0;
                thread::join(handle);
            }
        """
        for extra in ([],):
            with tempfile.TemporaryDirectory(prefix="protea-spawn-bytes-") as temp:
                tempdir = Path(temp)
                source = tempdir / "spawn_bytes.p"
                executable = tempdir / "spawn_bytes"
                source.write_text(source_text, encoding="utf-8")
                compile_result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", *extra, "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    text=True,
                    capture_output=True,
                )
                if compile_result.returncode:
                    raise AssertionError(compile_result.stderr)
                result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
                # The payload was copied before the caller zeroed its own struct.
                self.assertEqual(result.stdout, "42\n")

    def test_runs_channels_from_a_static_region(self):
        source_text = """
            use std::channel;
            use std::io;

            fn main() {
                var queue: *u8 = channel::new(4);
                io::println(queue != null);
                io::println(channel::send(queue, 10));
                io::println(channel::send(queue, 20));
                var value: i64;
                var ok: bool;
                value, ok = channel::recv(queue);
                io::println(value, ":", ok);
                channel::close(queue);
                value, ok = channel::recv(queue);
                io::println(value, ":", ok);
                value, ok = channel::recv(queue);
                io::println(value, ":", ok);
                channel::free(queue);

                var spsc: *u8 = channel::spsc_new(2);
                io::println(spsc != null);
                io::println(channel::spsc_try_send(spsc, 7));
                value, ok = channel::spsc_try_recv(spsc);
                io::println(value, ":", ok);
                channel::free(spsc);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-channels-") as temp:
            tempdir = Path(temp)
            source = tempdir / "channels.p"
            executable = tempdir / "channels"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.stdout, ("true\ntrue\ntrue\n10:true\n20:true\n0:false\ntrue\ntrue\n7:true\n"))

            # The channel runtime must not carry a mapping syscall.
            preprocessed = subprocess.run(
                ["nasm", "-E", str(ROOT / "stdlib" / "std" / "channel" / "channel.asm")],
                check=True,
                text=True,
                capture_output=True,
            )
            self.assertNotIn("SYS_MMAP", preprocessed.stdout)
            self.assertNotIn("SYS_MUNMAP", preprocessed.stdout)

    def test_owned_channel_guard_frees_once_and_survives_explicit_free(self):
        source_text = """
            use std::channel::owned;
            use std::io;

            fn main() {
                {
                    var queue: Channel = owned::open(2);
                    io::println(queue.is_open());
                    io::println(queue.send(11));
                    var value: i64;
                    var ok: bool;
                    value, ok = queue.recv();
                    io::println(value, ":", ok);
                    queue.close();
                    value, ok = queue.recv();
                    io::println(value, ":", ok);
                    queue.free();
                    io::println(queue.is_open());
                }
                {
                    var spin: Channel = owned::open_spsc(1);
                    io::println(spin.try_send(7));
                    var spin_value: i64;
                    var spin_ok: bool;
                    spin_value, spin_ok = spin.try_recv();
                    io::println(spin_value, ":", spin_ok);
                }
                {
                    var mpsc: Channel = owned::open_mpsc(1);
                    io::println(mpsc.send(9));
                    var mpsc_value: i64;
                    var mpsc_ok: bool;
                    mpsc_value, mpsc_ok = mpsc.recv();
                    io::println(mpsc_value, ":", mpsc_ok);
                }
                io::println("done");
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-channel-guard-") as temp:
            tempdir = Path(temp)
            source = tempdir / "channel_guard.p"
            executable = tempdir / "channel_guard"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.stdout, ("true\ntrue\n11:true\n0:false\nfalse\ntrue\n7:true\ntrue\n9:true\ndone\n"))

    def test_owned_task_pool_guard_frees_on_scope_exit(self):
        source_text = """
            use std::io;
            use std::thread::task::owned;

            fn work(value: i64) {
            }

            fn main() {
                var pool: TaskPool = owned::open(2, 8);
                io::println(pool.is_open());
                io::println(pool.submit(work, 5));
                io::println(pool.wait());
                io::println(pool.free());
                io::println(pool.is_open());
                {
                    var scoped: TaskPool = owned::open(1, 4);
                    io::println(scoped.submit(work, 7));
                }
                io::println("done");
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-task-guard-") as temp:
            tempdir = Path(temp)
            source = tempdir / "task_guard.p"
            executable = tempdir / "task_guard"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.stdout, ("true\ntrue\ntrue\ntrue\nfalse\ntrue\ndone\n"))

    def test_async_join_all_and_select_helpers(self):
        source_text = """
            use std::array;
            use std::async;
            use std::async::select;
            use std::channel;
            use std::io;

            @thread_entry
            fn noop(value: i64) {}

            fn main() {
                var tasks: i64[] = array::new<i64>(2);
                tasks.push(async::spawn(noop, 1) as i64);
                tasks.push(async::spawn(noop, 2) as i64);
                io::println(async::join_all(&tasks));
                tasks.free();

                var first: *u8 = channel::new(2);
                var second: *u8 = channel::new(2);
                channel::send(second, 42);
                var index: i64;
                var value: i64;
                index, value = select::wait(first, second);
                io::println(index, ":", value);
                channel::close(first);
                channel::close(second);
                index, value = select::wait(first, second);
                io::println(index, ":", value);
                channel::free(first);
                channel::free(second);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-async-helpers-") as temp:
            tempdir = Path(temp)
            source = tempdir / "async_helpers.p"
            executable = tempdir / "async_helpers"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.stdout, "2\n1:42\n-1:0\n")

    def test_channels_return_null_when_the_static_region_is_exhausted(self):
        source_text = """
            use std::channel;
            use std::io;

            fn main() {
                var created: i64 = 0;
                while true {
                    var queue: *u8 = channel::spsc_new(1);
                    if queue == null { break; }
                    created += 1;
                    if created > 100000 { io::println("runaway"); break; }
                }
                io::println(created >= 1000);
                io::println(channel::spsc_new(1) == null);
                io::println(channel::new(1) == null);
                io::println(channel::mpsc_new(1) == null);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-channel-exhaustion-") as temp:
            tempdir = Path(temp)
            source = tempdir / "exhaustion.p"
            executable = tempdir / "exhaustion"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=60)
            # The 8 MiB region holds far more than 1000 minimal SPSC rings, and
            # all constructors share it, so once it is full every one fails.
            self.assertEqual(result.stdout, "true\ntrue\ntrue\ntrue\n")

    def test_array_pool_is_thread_safe(self):
        source_text = """
            use std::array;
            use std::io;
            use std::thread::runtime;
            use std::string;
            use std::sync;
            use std::thread;

            fn note(state: *u8, ok: bool) -> void {
                if not ok {
                    sync::mutex_i64_lock(state);
                    var failures: i64 = sync::mutex_i64_get(state);
                    sync::mutex_i64_set(state, failures + 1);
                    sync::mutex_i64_unlock(state);
                }
            }

            @thread_entry
            fn worker(state: *u8) -> void {
                var round: i64 = 0;
                while round < 250 {
                    var values: i64[] = array::new<i64>(1);
                    values.push(round + 1);
                    note(state, values.len() == 1);
                    note(state, values[0] == round + 1);
                    var text: i8[] = string::new(8);
                    text.append_str("abc");
                    note(state, text.len() == 3);
                    values.free();
                    text.free();
                    round += 1;
                }
            }

            fn main() {
                runtime::maxprocs(8);
                var state: *u8 = sync::mutex_i64_new(0);
                var first: *u8 = thread::spawn_ptr(worker, state);
                var second: *u8 = thread::spawn_ptr(worker, state);
                var third: *u8 = thread::spawn_ptr(worker, state);
                var fourth: *u8 = thread::spawn_ptr(worker, state);
                thread::join(first);
                thread::join(second);
                thread::join(third);
                thread::join(fourth);
                io::println(sync::mutex_i64_get(state));
                sync::mutex_i64_free(state);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-array-pool-") as temp:
            tempdir = Path(temp)
            source = tempdir / "array_pool.p"
            executable = tempdir / "array_pool"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=60)
            # Four threads allocate arrays and strings concurrently; a shared
            # bump pointer without the lock overlaps blocks and corrupts values.
            self.assertEqual(result.stdout, "0\n")

    def test_arena_pool_is_thread_safe(self):
        source_text = """
            use std::arena;
            use std::io;
            use std::thread::runtime;
            use std::sync;
            use std::thread;

            fn note(state: *u8, ok: bool) -> void {
                if not ok {
                    sync::mutex_i64_lock(state);
                    var failures: i64 = sync::mutex_i64_get(state);
                    sync::mutex_i64_set(state, failures + 1);
                    sync::mutex_i64_unlock(state);
                }
            }

            @unsafe
            @thread_entry
            fn worker(state: *u8) -> void {
                let tag: u8 = (thread::current_id() & 255) as u8;
                var round: i64 = 0;
                while round < 100 {
                    var scratch: *u8 = arena::new(4096);
                    if scratch == null {
                        note(state, false);
                        ret;
                    }
                    var cell: *u8 = arena::alloc(scratch, 8, 8);
                    if cell == null {
                        note(state, false);
                        ret;
                    }
                    *cell = tag;
                    note(state, arena::used(scratch) == 8);
                    note(state, *cell == tag);
                    arena::free(scratch);
                    round += 1;
                }
            }

            fn main() {
                runtime::maxprocs(8);
                var state: *u8 = sync::mutex_i64_new(0);
                var first: *u8 = thread::spawn_ptr(worker, state);
                var second: *u8 = thread::spawn_ptr(worker, state);
                var third: *u8 = thread::spawn_ptr(worker, state);
                var fourth: *u8 = thread::spawn_ptr(worker, state);
                thread::join(first);
                thread::join(second);
                thread::join(third);
                thread::join(fourth);
                io::println(sync::mutex_i64_get(state));
                sync::mutex_i64_free(state);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-arena-pool-") as temp:
            tempdir = Path(temp)
            source = tempdir / "arena_pool.p"
            executable = tempdir / "arena_pool"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=60)
            # Two threads reserving the same arena would share its bump offset
            # and either observe used != 8 or read a peer's overwritten tag.
            self.assertEqual(result.stdout, "0\n")

    def test_pool_shards_serve_threads_without_the_lock(self):
        source_text = """
            use std::array;
            use std::io;
            use std::thread::runtime;
            use std::sync;
            use std::thread;

            fn note(state: *u8, ok: bool) -> void {
                if not ok {
                    sync::mutex_i64_lock(state);
                    var failures: i64 = sync::mutex_i64_get(state);
                    sync::mutex_i64_set(state, failures + 1);
                    sync::mutex_i64_unlock(state);
                }
            }

            @unsafe
            fn allocate(rounds: i64, state: *u8) -> void {
                var round: i64 = 0;
                while round < rounds {
                    var values: i64[] = array::new<i64>(2);
                    var pushed: bool = values.push(round);
                    if not pushed {
                        note(state, false);
                        ret;
                    }
                    note(state, values.len() == 1);
                    var got: i64;
                    var err: error?;
                    got, err = values.get(0);
                    if err != null {
                        note(state, false);
                    } else {
                        if got != round {
                            note(state, false);
                        }
                    }
                    round += 1;
                }
            }

            @unsafe
            @thread_entry
            fn long_worker(state: *u8) -> void {
                // About 20.6 MB: past the 16 MiB shard, so the tail comes from
                // the shared locked region.
                allocate(430000, state);
            }

            @unsafe
            @thread_entry
            fn short_worker(state: *u8) -> void {
                allocate(250000, state);
            }

            fn main() {
                runtime::maxprocs(8);
                var state: *u8 = sync::mutex_i64_new(0);
                var first: *u8 = thread::spawn_ptr(long_worker, state);
                var second: *u8 = thread::spawn_ptr(short_worker, state);
                thread::join(first);
                thread::join(second);
                io::println(sync::mutex_i64_get(state));
                var extra: i64[] = array::new<i64>(4);
                var extra_pushed: bool = extra.push(7);
                if extra_pushed {
                    io::println(extra.len());
                }
                sync::mutex_i64_free(state);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-pool-shards-") as temp:
            tempdir = Path(temp)
            source = tempdir / "pool_shards.p"
            executable = tempdir / "pool_shards"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=120)
            # The long worker crosses its shard into the shared pool while the
            # short worker stays in its own shard; both must keep intact arrays.
            self.assertEqual(result.stdout, "0\n1\n")

    def test_drop_struct_move_and_replacement_run_exactly_one_drop_per_live_value(self):
        source_text = """
            use std::io;
            type Guard { value: i64 }
            class Guard: Drop {
                fn drop(self: &mut Self) { io::print(self.value); }
            }
            fn main() {
                var source: Guard = Guard { value: 1 };
                var destination: Guard = Guard { value: 2 };
                destination = source;
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-drop-move-") as temp:
            tempdir = Path(temp)
            source = tempdir / "drop_move.p"
            executable = tempdir / "drop_move"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            # Assignment drops the previous destination (2); function exit
            # drops its moved-in replacement (1). The source was moved and
            # therefore must not run its destructor a second time.
            self.assertEqual(result.stdout, "21")

    def test_dynamic_array_struct_field_move_and_cleanup_execute(self):
        source_text = """
            use std::array;
            use std::io;
            type Bag { values: i64[] }
            fn main() {
                var source: Bag = Bag { values: array::new<i64>(1) };
                var moved: Bag = source;
                moved.values.push(3);
                io::println(moved.values.len());
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-array-field-") as temp:
            tempdir = Path(temp)
            source = tempdir / "array_field.p"
            executable = tempdir / "array_field"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "1\n")

    def test_arena_allocator_supports_alignment_marks_and_drop_cleanup(self):
        source_text = """
            use std::arena;
            use std::io;
            type ArenaOwner { handle: *u8 }
            class ArenaOwner: Drop {
                fn drop(self: &mut Self) { arena::free(self.handle); }
            }
            @unsafe
            fn main() {
                var owner: ArenaOwner = ArenaOwner { handle: arena::new(4096) };
                var first: *u8 = arena::alloc(owner.handle, 8, 8);
                var mark: i64 = arena::mark(owner.handle);
                var second: *u8 = arena::alloc(owner.handle, 4, 4);
                *first = 65;
                *second = 66;
                io::println(arena::remaining(owner.handle));
                io::print(*first);
                io::print(*second);
                io::println();
                io::println(arena::contains(owner.handle, first));
                io::println(arena::rewind(owner.handle, mark));
                io::println(arena::used(owner.handle));
                io::println(arena::alloc(owner.handle, 3, 3) == null);
                arena::reset(owner.handle);
                io::println(arena::used(owner.handle));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-arena-allocator-") as temp:
            tempdir = Path(temp)
            source = tempdir / "arena.p"
            executable = tempdir / "arena"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "4084\n6566\ntrue\ntrue\n8\ntrue\n0\n")

    def test_arena_free_reuses_only_the_most_recent_block(self):
        source_text = """
            use std::arena;
            use std::io;
            @unsafe
            fn main() {
                var a: *u8 = arena::new(64);
                var b: *u8 = arena::new(64);
                var cell: *u8 = arena::alloc(a, 8, 8);
                *cell = 65;
                arena::free(b);
                var c: *u8 = arena::new(64);
                io::println(c == b);
                arena::free(a);
                var d: *u8 = arena::new(64);
                io::println(d == a);
                arena::free(d);
                arena::free(c);
                arena::free(a);
                var e: *u8 = arena::new(64);
                io::println(e == a);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-arena-free-") as temp:
            tempdir = Path(temp)
            source = tempdir / "arena_free.p"
            executable = tempdir / "arena_free"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "true\nfalse\ntrue\n")

    def test_raw_pointer_struct_index_uses_constant_offset(self):
        source_text = """
            use std::arena;
            use std::io;

            type Point { x: i64, y: i64, z: i64 }
            type Pair { a: i64, b: i64 }

            @unsafe
            fn main() {
                let block: *u8 = arena::new(256);
                let points: *Point = arena::alloc(block, 48, 8) as *Point;
                points[0] = Point { x: 11, y: 22, z: 33 };
                let p: Point = points[0];
                io::println(p.x, " ", p.y, " ", p.z);
                let pairs: *Pair = arena::alloc(block, 32, 8) as *Pair;
                pairs[1] = Pair { a: 7, b: 9 };
                let q: Pair = pairs[1];
                io::println(q.a, " ", q.b);
                arena::free(block);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-pointer-struct-") as temp:
            tempdir = Path(temp)
            source = tempdir / "pointer_struct.p"
            executable = tempdir / "pointer_struct"
            source.write_text(source_text, encoding="utf-8")
            compile_result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compile_result.returncode:
                raise AssertionError(compile_result.stderr)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "11 22 33\n7 9\n")

    def test_spsc_spin_send_and_recv_preserve_order_and_drain_after_close(self):
        source_text = """
            use std::channel;
            use std::io;
            fn main() {
                var queue: *u8 = channel::spsc_new(4);
                io::println(channel::spsc_spin_send(queue, 10));
                io::println(channel::spsc_spin_send(queue, 20));
                io::println(channel::spsc_spin_send(queue, 30));
                var value: i64;
                var ok: bool;
                value, ok = channel::spsc_spin_recv(queue);
                io::println(value, ":", ok);
                value, ok = channel::spsc_spin_recv(queue);
                io::println(value, ":", ok);
                channel::close(queue);
                value, ok = channel::spsc_spin_recv(queue);
                io::println(value, ":", ok);
                value, ok = channel::spsc_spin_recv(queue);
                io::println(value, ":", ok);
                io::println(channel::spsc_spin_send(queue, 40));
                channel::free(queue);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-spsc-spin-") as temp:
            tempdir = Path(temp)
            source = tempdir / "spsc_spin.p"
            executable = tempdir / "spsc_spin"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, ("true\ntrue\ntrue\n10:true\n20:true\n30:true\n0:false\nfalse\n"))

    def test_spsc_try_send_and_recv_are_nonblocking_and_preserve_order(self):
        source_text = """
            use std::channel;
            use std::io;
            fn main() {
                var queue: *u8 = channel::spsc_new(2);
                var value: i64;
                var ok: bool;
                io::println(channel::spsc_try_send(queue, 10));
                io::println(channel::spsc_try_send(queue, 20));
                io::println(channel::spsc_try_send(queue, 30));
                value, ok = channel::spsc_try_recv(queue);
                io::println(value, ":", ok);
                value, ok = channel::spsc_try_recv(queue);
                io::println(value, ":", ok);
                value, ok = channel::spsc_try_recv(queue);
                io::println(value, ":", ok);
                io::println(channel::spsc_try_send(queue, 30));
                value, ok = channel::spsc_try_recv(queue);
                io::println(value, ":", ok);
                channel::close(queue);
                io::println(channel::spsc_try_send(queue, 40));
                value, ok = channel::spsc_try_recv(queue);
                io::println(value, ":", ok);
                channel::free(queue);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-spsc-try-") as temp:
            tempdir = Path(temp)
            source = tempdir / "spsc_try.p"
            executable = tempdir / "spsc_try"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(
                result.stdout, ("true\ntrue\nfalse\n10:true\n20:true\n0:false\ntrue\n30:true\nfalse\n0:false\n")
            )

    def test_first_class_range_values_execute(self):
        with tempfile.TemporaryDirectory(prefix="protea-range-values-") as temp:
            executable = Path(temp) / "range_values"
            source = ROOT / "examples" / "range_values.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(
                result.stdout,
                (
                    "type: Range<i64>\n"
                    "stored range: 2..=4\n"
                    "stored sum: 9\n"
                    "literal sum: 15\n"
                    "adjusted range: 10..=12\n"
                    "adjusted sum: 33\n"
                    "iteration:\n2\n3\n4\n"
                ),
            )

    def test_range_values_returned_from_functions_iterate(self):
        source_text = """
            use std::io;
            fn span(a: i64, b: i64) -> Range<i64> { a..b }
            fn closed(a: i64) -> Range<i64> { a..=a + 2 }
            fn main() {
                var current: Range<i64> = span(1, 4);
                for item in current { io::println(item); }
                let bound: Range<i64> = closed(10);
                for other in bound { io::println(other); }
                current = span(20, 22);
                for third in current { io::println(third); }
                for fourth in span(30, 32) { io::println(fourth); }
                io::println(closed(40));
            }
        """
        expected = "1\n2\n3\n10\n11\n12\n20\n21\n30\n31\n40..=42\n"
        with tempfile.TemporaryDirectory(prefix="protea-range-return-") as temp:
            tempdir = Path(temp)
            source = tempdir / "range_return.p"
            source.write_text(source_text, encoding="utf-8")
            for optimize in ("-O0", "-O2"):
                with self.subTest(optimize=optimize):
                    executable = tempdir / f"range_return{optimize}"
                    subprocess.run(
                        [str(ROOT / "proteac.py"), str(source), optimize, "-o", str(executable)],
                        cwd=ROOT,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                    result = subprocess.run(
                        [str(executable)],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.stdout, expected)

    def test_named_field_values_print_with_field_labels(self):
        source_text = """
            use std::io;
            type Vec2 { x: i64, y: i64 }
            type Named {
                label: &str,
                id: u32,
                live: bool,
                tag: char,
                at: Vec2,
            }
            type Outer { inner: Named, count: i8 }
            fn make(x: i64, y: i64) -> Vec2 { Vec2 { x: x, y: y } }
            fn main() {
                let at = Vec2 { x: 3, y: -4 };
                let named = Named { label: "pt", id: 7, live: true, tag: 'z', at: at };
                let outer = Outer { inner: named, count: -3_i8 };
                io::println("outer: ", outer);
                io::println(make(10, 20));
                io::println(at);
            }
        """
        expected = (
            "outer: Outer { inner: Named { label: pt, id: 7, live: true, tag: z, "
            "at: Vec2 { x: 3, y: -4 } }, count: -3 }\n"
            "Vec2 { x: 10, y: 20 }\n"
            "Vec2 { x: 3, y: -4 }\n"
        )
        with tempfile.TemporaryDirectory(prefix="protea-struct-print-") as temp:
            tempdir = Path(temp)
            source = tempdir / "struct_print.p"
            source.write_text(source_text, encoding="utf-8")
            for optimize in ("-O0", "-O2"):
                with self.subTest(optimize=optimize):
                    executable = tempdir / f"struct_print{optimize}"
                    subprocess.run(
                        [str(ROOT / "proteac.py"), str(source), optimize, "-o", str(executable)],
                        cwd=ROOT,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                    result = subprocess.run(
                        [str(executable)],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.stdout, expected)

    def test_integer_float_bool_and_char_cast_semantics(self):
        source_text = """
            use std::io;
            fn main() {
                let signed: i8 = 255 as i8;
                let wide: i64 = signed as i64;
                let unsigned: u8 = wide as u8;
                let upper: i8 = 1000.0 as i8;
                let lower: i8 = (-1000.0) as i8;
                let clamped: u8 = (-10.0) as u8;
                let nan: f64 = 0.0 / 0.0;
                let nan_integer: i64 = nan as i64;
                let nan_bool: bool = nan as bool;
                let maximum: u64 = 18446744073709551615;
                let rounded: f64 = maximum as f64;
                let roundtrip: u64 = rounded as u64;
                let roundtrip_signed: i64 = roundtrip as i64;
                let replacement: char = 0xd800 as char;
                io::println("signed=", wide,
                            " unsigned=", unsigned,
                            " upper=", upper as i64,
                            " lower=", lower as i64,
                            " clamped=", clamped,
                            " nan=", nan_integer,
                            " nan_bool=", nan_bool,
                            " u64_roundtrip=", roundtrip_signed,
                            " replacement=", replacement);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-casts-native-") as temp:
            tempdir = Path(temp)
            source = tempdir / "casts.p"
            executable = tempdir / "casts"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(
                result.stdout,
                (
                    "signed=-1 unsigned=255 upper=127 lower=-128 clamped=0 "
                    "nan=0 nan_bool=true u64_roundtrip=-1 replacement=�\n"
                ),
            )

    def test_examples_execute(self):
        with tempfile.TemporaryDirectory(prefix="protea-native-") as temp:
            tempdir = Path(temp)
            for example, expected in self.CASES.items():
                with self.subTest(example=example):
                    executable = tempdir / example
                    source = ROOT / "examples" / f"{example}.p"
                    subprocess.run(
                        [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                        cwd=ROOT,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                    result = subprocess.run(
                        [str(executable)],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.stdout, expected)

    def test_scalar_tail_recursion_reuses_the_same_stack_frame(self):
        source_text = """
            use std::io;
            noinline fn accumulate(n: i64, total: i64) -> i64 {
                if n <= 0 { ret total; }
                ret accumulate(n - 1, total + n);
            }
            fn main() { io::println(accumulate(1000000, 0)); }
        """
        with tempfile.TemporaryDirectory(prefix="protea-tail-recursion-") as temp:
            tempdir = Path(temp)
            source = tempdir / "tail_recursion.p"
            executable = tempdir / "tail_recursion"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "500000500000\n")

    def test_float_tail_recursion_refreshes_xmm_home_on_direct_reentry(self):
        source_text = """
            use std::io;

            noinline fn scale(value: f64) -> f64 { value * 2.0 }

            noinline fn countdown(step: f64, n: f64) -> f64 {
                var total: f64 = scale(step);
                if n <= 0.0 {
                    ret total * 1.0 + total * 2.0 + total * 3.0 + step + n;
                }
                ret countdown(step, n - 1.0);
            }

            fn main() { io::println(countdown(1.0, 100000.0)); }
        """
        with tempfile.TemporaryDirectory(prefix="protea-xmm-home-") as temp:
            tempdir = Path(temp)
            source = tempdir / "xmm_home.p"
            asm_path = tempdir / "xmm_home.asm"
            executable = tempdir / "xmm_home"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [
                    str(ROOT / "proteac.py"),
                    str(source),
                    "-O3",
                    "--emit-asm",
                    str(asm_path),
                    "-o",
                    str(executable),
                ],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            asm = asm_path.read_text(encoding="utf-8")
            body = asm.split("\ncountdown:", 1)[1].split("\nmain:", 1)[0]
            # Every argument is already in a register, so the self-tail call
            # re-enters after the prologue instead of at the loop header.
            self.assertIn(".L_countdown_tail_body:", body)
            self.assertIn("jmp .L_countdown_tail_body", body)
            # `total` is homed in XMM8 with R12 as its GPR mirror. The direct
            # re-entry skips the body's home loads, so the transfer has to
            # refresh the home from that mirror first.
            self.assertIn("movq xmm8, r12\n    jmp .L_countdown_tail_body", body)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "13\n")

    def test_homed_f64_parameter_is_reloaded_at_the_tail_loop_label(self):
        source_text = """
            use std::io;

            noinline fn refine(scale: f64, n: i64) -> f64 {
                if n <= 0 { ret scale; }
                let scaled = scale * 3.0;
                ret refine(scaled, n - 1);
            }

            fn main() { io::println(refine(1.5, 10)); }
        """
        with tempfile.TemporaryDirectory(prefix="protea-homed-param-") as temp:
            tempdir = Path(temp)
            source = tempdir / "homed_param.p"
            asm_path = tempdir / "homed_param.asm"
            executable = tempdir / "homed_param"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [
                    str(ROOT / "proteac.py"),
                    str(source),
                    "-O3",
                    "--emit-asm",
                    str(asm_path),
                    "-o",
                    str(executable),
                ],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            asm = asm_path.read_text(encoding="utf-8")
            body = asm.split("\nrefine:", 1)[1].split("\nalign 16", 1)[0]
            # `scale` is homed in XMM8 and is not forwarded as itself, so a
            # direct self-tail call re-enters at the loop header. The parameter
            # initialization sits below that label, so every re-entry writes the
            # home straight from the incoming XMM register. Nothing has to copy
            # the incoming value into the parameter's GPR mirror first, and the
            # function needs no callee-saved register for it.
            self.assertIn(".L_refine_tail_loop:\n    movq xmm8, xmm0", body)
            self.assertNotIn("push rbx", body)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "88573.5\n")

    def test_function_call_argument_register_fastpath_checksum(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark_calls.p"
        with tempfile.TemporaryDirectory(prefix="protea-call-args-native-") as temp:
            executable = Path(temp) / "benchmark-calls"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            lines = result.stdout.splitlines()
            self.assertEqual(len(lines), 2)
            self.assertRegex(lines[0], r"^\d+$")
            self.assertEqual(lines[1], "5500001730000000")

    def test_time_example_displays_utc_and_monotonic_elapsed_nanoseconds(self):
        with tempfile.TemporaryDirectory(prefix="protea-time-native-") as temp:
            executable = Path(temp) / "time"
            source = ROOT / "examples" / "time.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            lines = result.stdout.splitlines()
            self.assertEqual(len(lines), 2)
            self.assertRegex(lines[0], r"^\d{2}:\d{2}:\d{2} UTC$")
            self.assertRegex(lines[1], r"^\d+$")

    def test_dynamic_array_example_executes_and_prints_types(self):
        with tempfile.TemporaryDirectory(prefix="protea-dynamic-array-") as temp:
            executable = Path(temp) / "dynamic_arrays"
            source = ROOT / "examples" / "dynamic_arrays.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(
                result.stdout,
                (
                    "values:\n5\n15\n25\nlength = 3\ncapacity = 4\n"
                    "element type = i64[]\ntrue\nindex 1 = 15\nremoved = 15\n"
                    "popped = 25\noriginal after clone = 5\nmutable copy = 99\n"
                    "snapshot type = i64[]\nsnapshot length = 1\n0\n"
                ),
            )

    def test_typed_dynamic_arrays_execute_for_all_supported_scalar_widths(self):
        with tempfile.TemporaryDirectory(prefix="protea-typed-arrays-") as temp:
            executable = Path(temp) / "dynamic_array_types"
            source = ROOT / "examples" / "dynamic_array_types.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, "")

    def test_namespaced_arrays_variadic_print_and_type_directed_array_formatting(self):
        with tempfile.TemporaryDirectory(prefix="protea-namespaced-array-") as temp:
            executable = Path(temp) / "namespaced_arrays"
            source = ROOT / "examples" / "namespaced_arrays_and_print.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable), "arg with spaces"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                result.stdout,
                (
                    "values = [10, 15, 20]\n3\ni64[]\n"
                    f"argv = [{executable}, arg with spaces]\n"
                    "original = [10, 15, 20]\nclone = [99, 15, 20]\n"
                ),
            )

    def test_command_line_arguments_are_available_as_immutable_string_slice(self):
        with tempfile.TemporaryDirectory(prefix="protea-argv-") as temp:
            executable = Path(temp) / "command_line_args"
            source = ROOT / "examples" / "command_line_args.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable), "first", "second"],
                check=True,
                capture_output=True,
                text=True,
            )
            lines = result.stdout.splitlines()
            self.assertEqual(
                lines[:5],
                [
                    "argument slice type:",
                    "&str[]",
                    "argument count:",
                    "3",
                    "arguments:",
                ],
            )
            self.assertEqual(lines[5:], [str(executable), "first", "second", "first user argument:", "first"])

    def test_command_line_arguments_can_return_an_error_from_main(self):
        with tempfile.TemporaryDirectory(prefix="protea-argv-error-") as temp:
            executable = Path(temp) / "command_line_args_error"
            source = ROOT / "examples" / "command_line_args_error.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            success = subprocess.run([str(executable)], capture_output=True, text=True)
            self.assertEqual(success.returncode, 0)
            failure = subprocess.run([str(executable), "unexpected"], capture_output=True, text=True)
            self.assertEqual(failure.returncode, 1)
            self.assertEqual(failure.stderr, "Error: unexpected command-line argument\n")

    def test_fallible_main_dynamic_array_error_exits_one_and_uses_stderr(self):
        with tempfile.TemporaryDirectory(prefix="protea-array-error-") as temp:
            executable = Path(temp) / "array_error_exit"
            source = ROOT / "examples" / "array_error_exit.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "Error: array: index out of bounds\n")

    def test_o3_sse2_fixed_array_reduction_matches_scalar_sum_with_tail(self):
        values = ", ".join(str(value) for value in range(1, 66))
        source_text = f"""
            use "stdlib/std/io/io.asm" {{ fn print_i64(value: i64); }}
            @unsafe
            fn main() {{
                var values: i64[65] = [{values}];
                var total: i64 = 0;
                for value in values {{ total = total + value; }}
                io::print_i64(total);
                ret;
            }}
        """
        with tempfile.TemporaryDirectory(prefix="protea-simd-array-sum-") as temp:
            tempdir = Path(temp)
            source = tempdir / "array_sum.p"
            executable = tempdir / "array_sum"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "2145\n")

    def test_o3_sse2_fixed_array_map_matches_scalar_with_tail(self):
        source_text = """
            use std::io;
            use std::string;

            fn main() {
                var src: i64[64];
                var dst: i64[64];
                var i: i64 = 0;
                while i < 64 {
                    src[i] = i * 3 - 5;
                    i += 1;
                }
                i = 0;
                while i < 64 {
                    dst[i] = src[i] + 7;
                    i += 1;
                }
                var first: i64 = 0;
                i = 0;
                while i < 64 {
                    first += dst[i];
                    i += 1;
                }

                var small: i64[16];
                var out: i64[16];
                i = 0;
                while i < 16 {
                    small[i] = i * 2 + 1;
                    i += 1;
                }
                i = 0;
                while i < 13 {
                    out[i] = (small[i] ^ 5) << 2;
                    i += 1;
                }
                var second: i64 = 0;
                i = 0;
                while i < 13 {
                    second += out[i];
                    i += 1;
                }
                io::println(string::fmt("{} {}", first, second));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-simd-array-map-") as temp:
            tempdir = Path(temp)
            source = tempdir / "array_map.p"
            executable = tempdir / "array_map"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            assembly = Path(str(executable) + ".asm").read_text(encoding="utf-8")
            self.assertIn("movdqu xmm10, [r11 + rax*8]", assembly)
            self.assertIn("paddq xmm10, xmm11", assembly)
            self.assertIn("pxor xmm10, xmm11", assembly)
            self.assertIn("psllq xmm10, 2", assembly)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "6176 640\n")

    def test_o3_sse2_array_map_handles_32_bit_and_wide_constants(self):
        source_text = """
            use std::io;
            use std::string;

            fn main() {
                var small: u32[16];
                var out: u32[16];
                var i: i64 = 0;
                while i < 16 {
                    small[i] = (i * 37 - 400) as u32;
                    i += 1;
                }
                i = 0;
                while i < 13 {
                    out[i] = (small[i] ^ 305419896) << 2;
                    i += 1;
                }
                var total32: i64 = 0;
                i = 0;
                while i < 13 {
                    total32 += out[i] as i64;
                    i += 1;
                }

                var wide: u64[16];
                var mapped: u64[16];
                i = 0;
                while i < 16 {
                    wide[i] = (i * 37 - 400) as u64;
                    i += 1;
                }
                i = 0;
                while i < 13 {
                    mapped[i] = (wide[i] ^ 1234567890123) + 7;
                    i += 1;
                }
                var total64: i64 = 0;
                i = 0;
                while i < 13 {
                    total64 += mapped[i] as i64;
                    i += 1;
                }
                io::println(string::fmt("{} {}", total32, total64));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-simd-array-map32-") as temp:
            tempdir = Path(temp)
            source = tempdir / "array_map32.p"
            executable = tempdir / "array_map32"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            assembly = Path(str(executable) + ".asm").read_text(encoding="utf-8")
            self.assertIn("pxor xmm10, xmm11", assembly)
            self.assertIn("pslld xmm10, 2", assembly)
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "36249519608 -11111111011188\n")

    def test_o3_affine_sse2_recurrence_matches_wrapping_scalar_results(self):
        source_text = """
            use std::io;
            noinline fn affine_sum(base: i64, span: i64) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    total += ((base + i * 17) ^ (i << 3));
                    i += 1;
                }
                total
            }
            fn main() {
                io::println(affine_sum(5, 0));
                io::println(affine_sum(-7, 7));
                io::println(affine_sum(123, 9));
                io::println(affine_sum(9223372036854775757, 23));
                io::println(affine_sum(-9223372036854775608, 24));
            }
        """

        mask = (1 << 64) - 1
        sign = 1 << 63
        cases = [
            (5, 0),
            (-7, 7),
            (123, 9),
            ((1 << 63) - 1 - 50, 23),
            (-(1 << 63) + 200, 24),
        ]

        def signed_i64(value: int) -> int:
            value &= mask
            return value - (1 << 64) if value & sign else value

        expected = "".join(
            f"{signed_i64(sum(((base + i * 17) ^ (i << 3)) for i in range(span)))}\n" for base, span in cases
        )
        with tempfile.TemporaryDirectory(prefix="protea-affine-simd-wrap-") as temp:
            tempdir = Path(temp)
            source = tempdir / "affine_simd.p"
            executable = tempdir / "affine_simd"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, expected)

    def test_o3_sse2_array_reduction_uses_unaligned_safe_loads_for_256_elements(self):
        values = ", ".join(str(1 + 3 * index) for index in range(256))
        source_text = f"""
            use "stdlib/std/io/io.asm" {{ fn print_i64(value: i64); }}
            @unsafe
            fn main() {{
                var values: i64[256] = [{values}];
                var total: i64 = 0;
                var round: i64 = 0;
                while round < 20000 {{
                    for value in values {{ total = total + value; }}
                    round += 1;
                }}
                io::print_i64(total);
                ret;
            }}
        """
        expected = str(20000 * sum(1 + 3 * index for index in range(256))) + "\n"
        with tempfile.TemporaryDirectory(prefix="protea-simd-array-256-") as temp:
            tempdir = Path(temp)
            source = tempdir / "array_sum_256.p"
            executable = tempdir / "array_sum_256"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, expected)

    def test_if_let_and_while_let_select_patterns_at_runtime(self):
        source_text = """
            use std::io;
            enum Axis { Horizontal, Vertical }
            fn classify(axis: Axis, n: i64, c: char) -> i64 {
                var total: i64 = 0;
                if let Axis::Horizontal = axis {
                    total += 1;
                } else if let Axis::Vertical = axis {
                    total += 2;
                }
                if let 0 | 1 = n { total += 10; }
                if let 'a'..='z' = c { total += 100; }
                if let 5 = n { total += 1000; } else { total += 7; }
                total
            }
            fn drain(queue: i64) -> i64 {
                var remaining: i64 = queue;
                var seen: i64 = 0;
                while let 1..=3 = remaining {
                    seen += remaining;
                    remaining -= 1;
                }
                seen * 100 + remaining
            }
            fn main() {
                io::println(classify(Axis::Vertical, 1, 'q'));
                io::println(classify(Axis::Horizontal, 9, 'Q'));
                io::println(drain(3));
                io::println(drain(5));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-if-let-") as temp:
            tempdir = Path(temp)
            source = tempdir / "if_let.p"
            executable = tempdir / "if_let"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "119\n8\n600\n5\n")

    def test_named_field_types_pass_and_return_by_value(self):
        source_text = """
            use std::io;
            type Vec2 { x: i64, y: i64 }
            type Wide { a: i64, b: i64, c: i64, tag: i32 }
            type Nest { head: Vec2, tail: Vec2 }
            fn make(x: i64, y: i64) -> Vec2 { Vec2 { x: x, y: y } }
            fn flip(v: Vec2) -> Vec2 { Vec2 { x: v.y, y: v.x } }
            fn sum2(v: Vec2) -> i64 { v.x + v.y }
            fn widesum(w: Wide) -> i64 { w.a + w.b + w.c + w.tag as i64 }
            fn wide(tag: i32) -> Wide {
                Wide { a: tag as i64, b: (tag * 2) as i64, c: (tag * 4) as i64, tag: tag }
            }
            fn ident<T>(value: T) -> T { value }
            fn tail(v: Vec2) -> Vec2 { make(v.x + 1, v.y + 1) }
            class Vec2 {
                fn total(self: Vec2) -> i64 { self.x + self.y }
                fn negated(self: Vec2) -> Vec2 { Vec2 { x: 0 - self.x, y: 0 - self.y } }
            }
            fn main() {
                let v = Vec2 { x: 3, y: 4 };
                io::println(sum2(make(1, 2)));
                io::println(sum2(flip(v)));
                io::println(sum2(v));
                io::println(v.total());
                io::println(sum2(v.negated()));
                io::println(sum2(tail(v)));
                io::println(sum2(ident<Vec2>(v)));
                io::println(widesum(wide(5)));
                var n = Nest { head: make(1, 1), tail: make(2, 2) };
                n.tail = flip(n.head);
                io::println(sum2(n.tail));
                n.head = make(6, 7);
                io::println(sum2(flip(n.head)));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-struct-by-value-") as temp:
            tempdir = Path(temp)
            source = tempdir / "struct_by_value.p"
            executable = tempdir / "struct_by_value"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "3\n7\n7\n7\n-7\n9\n7\n40\n2\n13\n")

    def test_aggregate_and_string_arguments_at_the_six_slot_boundary(self):
        source_text = """
            use std::io;
            use std::string;

            type Pair { left: i64, right: i64 }
            type Scale { factor: i64 }

            fn five(a: i64, b: i64, c: i64, d: i64, e: i64) -> Pair {
                ret Pair { left: a + b + c, right: d + e };
            }

            fn six(p: Pair, a: i64, b: i64, c: i64, d: i64, e: i64) -> i64 {
                p.left * a + p.right * b + c * d - e
            }

            fn last_string(a: i64, b: i64, c: i64, d: i64, s: &str) -> i64 {
                var joined: i8[] = string::concat(s, "!");
                var size: i64 = joined.len();
                joined.free();
                a * 10000 + b * 1000 + c * 100 + d * 10 + size
            }

            class Scale {
                fn pair(self: &Scale, a: i64, b: i64, c: i64, d: i64) -> Pair {
                    ret Pair { left: (a + b) * self.factor, right: (c - d) * self.factor };
                }
            }

            fn identity(p: Pair) -> Pair {
                ret p;
            }

            fn main() {
                var base: Pair = five(1, 2, 3, 4, 5);
                io::println(base.left);
                io::println(base.right);

                io::println(six(base, 2, 3, 4, 5, 8));
                io::println(last_string(1, 2, 3, 4, "hello"));

                var scale: Scale = Scale { factor: 3 };
                var scaled: Pair = scale.pair(1, 2, 5, 4);
                io::println(scaled.left);
                io::println(scaled.right);

                var copy: Pair = identity(base);
                copy.left = 99;
                io::println(base.left);
                io::println(copy.left);

                // More than six display arguments are a call-like path that
                // streams each value instead of consuming ABI slots.
                io::println(1, 2, 3, 4, 5, 6, 7, 8, 9);
                io::println("a", "b", "c", "d", "e", "f", "g");
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-call-slots-") as temp:
            tempdir = Path(temp)
            source = tempdir / "call_slots.p"
            source.write_text(source_text, encoding="utf-8")
            outputs = {}
            for level in ("-O0", "-O2", "-O3"):
                executable = tempdir / f"call_slots{level}"
                subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), level, "-o", str(executable)],
                    cwd=ROOT,
                    check=True,
                    text=True,
                    capture_output=True,
                )
                outputs[level] = subprocess.run(
                    [str(executable)],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                ).stdout
        expected = "6\n9\n51\n12346\n9\n3\n6\n99\n123456789\nabcdefg\n"
        self.assertEqual(outputs["-O0"], expected)
        self.assertEqual(outputs["-O2"], expected)
        self.assertEqual(outputs["-O3"], expected)

    def test_array_range_registers_survive_calls_inside_the_loop(self):
        source_text = """
            use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }
            fn increment(value: i64) -> i64 { value + 1 }
            @unsafe
            fn main() {
                var values: i64[4] = [1, 2, 3, 4];
                var total: i64 = 0;
                for value in values {
                    total += increment(value);
                }
                io::print_i64(total);
                0
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-for-in-call-") as temp:
            tempdir = Path(temp)
            source = tempdir / "for_in_call.p"
            executable = tempdir / "for_in_call"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "14\n")

    def test_i64_to_string_in_loop_keeps_the_loop_bound(self):
        # string_append_i64 used [rbp-1] as its digit buffer while r12 was
        # saved at [rbp-8]. Converting a one-digit value wrote '0' over the
        # saved bound, so the caller's loop ran past its limit.
        source_text = """
            use std::display;
            use std::io;

            fn main() {
                let count: i64 = 3;
                var index: i64 = 0;
                while index < count {
                    let text: String = index.to_string();
                    io::println(text.as_str());
                    index += 1;
                }
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-to-string-loop-") as temp:
            tempdir = Path(temp)
            source = tempdir / "to_string_loop.p"
            executable = tempdir / "to_string_loop"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.stdout, "0\n1\n2\n")

    def test_o3_tail_recursive_triangular_sum_matches_wrapping_i64_edges(self):
        source_text = """
            use std::io;
            noinline fn accumulate(n: i64, total: i64) -> i64 {
                if n <= 0 { ret total; }
                ret accumulate(n - 1, total + n);
            }
            fn main() {
                io::println(accumulate(-7, 11));
                io::println(accumulate(0, 12));
                io::println(accumulate(1, 5));
                io::println(accumulate(2, 10));
                io::println(accumulate(3, 0));
                io::println(accumulate(50000000, 0));
                io::println(accumulate(9223372036854775807, 0));
                io::println(accumulate(9223372036854775807, 42));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-tail-sum-formula-") as temp:
            tempdir = Path(temp)
            source = tempdir / "tail_sum.p"
            executable = tempdir / "tail_sum"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                result.stdout, ("11\n12\n6\n13\n6\n1250000025000000\n-4611686018427387904\n-4611686018427387862\n")
            )

    def test_o3_descending_triangular_sum_matches_loop_semantics(self):
        source_text = """
            use std::io;
            fn sum_desc(n: i64) -> i64 {
                var sum: i64 = 0;
                var i: i64 = n;
                while i != 0 {
                    sum = sum + i;
                    i = i - 1;
                }
                sum
            }
            fn sum_desc_affine(n: i64) -> i64 {
                var sum: i64 = 0;
                var i: i64 = n;
                while i != 0 {
                    sum = sum + i * 3 + 2;
                    i = i - 1;
                }
                sum
            }
            fn sum_desc_then_counter(n: i64) -> i64 {
                var sum: i64 = 0;
                var i: i64 = n;
                while i != 0 {
                    sum = sum + i;
                    i = i - 1;
                }
                sum + i
            }
            fn main() {
                io::println(sum_desc(0));
                io::println(sum_desc(1));
                io::println(sum_desc(10));
                io::println(sum_desc_affine(10));
                io::println(sum_desc(50000000));
                io::println(sum_desc(9223372036854775807));
                io::println(sum_desc_then_counter(7));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-descending-sum-formula-") as temp:
            tempdir = Path(temp)
            source = tempdir / "descending_sum.p"
            executable = tempdir / "descending_sum"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout, ("0\n1\n55\n185\n1250000025000000\n-4611686018427387904\n28\n"))

    def test_o3_closed_form_loop_shapes_match_loop_semantics(self):
        source_text = """
            use std::io;
            noinline fn sum_lt(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i < n { s = s + i; i = i + 1; } s }
            noinline fn sum_le(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i <= n { s = s + i; i = i + 1; } s }
            noinline fn sum_ne(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i != n { s = s + i; i = i + 1; } s }
            noinline fn sum_affine_step(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i < n { s = s + i * 3 + 5; i = i + 2; } s }
            noinline fn sum_step_le(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i <= n { s = s + i; i = i + 2; } s }
            noinline fn sum_down_step(n: i64) -> i64 { var s: i64 = 0; var i: i64 = n; while i != 0 { s = s + i; i = i - 2; } s }
            noinline fn squares(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i < n { s = s + i * i; i = i + 1; } s }
            noinline fn squares_le(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i <= n { s = s + i * i; i = i + 1; } s }
            noinline fn squares_down(n: i64) -> i64 { var s: i64 = 0; var i: i64 = n; while i != 0 { s = s + i * i; i = i - 1; } s }
            noinline fn cubes(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i < n { s = s + i * i * i; i = i + 1; } s }
            noinline fn cubes_down(n: i64) -> i64 { var s: i64 = 0; var i: i64 = n; while i != 0 { s = s + i * i * i; i = i - 1; } s }
            noinline fn staged_product(a: i64, b: i64, c: i64) -> i64 { (a * b + c) * (2 * (b / 3) + 1) }
            noinline fn counter_after(n: i64) -> i64 { var s: i64 = 0; var i: i64 = n; while i != 0 { s = s + i; i = i - 1; } s + i }
            fn main() {
                var k: i64 = 0;
                while k <= 12 {
                    io::println(sum_lt(k));
                    io::println(sum_le(k));
                    io::println(sum_ne(k));
                    io::println(sum_affine_step(k));
                    io::println(sum_step_le(k));
                    io::println(sum_down_step(k + k));
                    io::println(squares(k));
                    io::println(squares_le(k));
                    io::println(squares_down(k));
                    io::println(cubes(k));
                    io::println(cubes_down(k));
                    io::println(staged_product(k, k + 3, k * 2 + 1));
                    io::println(counter_after(k));
                    k = k + 1;
                }
                io::println(sum_lt(100000));
                io::println(sum_le(100000));
                io::println(sum_affine_step(100001));
                io::println(sum_down_step(100000));
                io::println(squares(100000));
                io::println(squares_down(100000));
                io::println(cubes(100000));
                io::println(cubes_down(100000));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-closed-form-shapes-") as temp:
            tempdir = Path(temp)
            source = tempdir / "shapes.p"
            source.write_text(source_text, encoding="utf-8")
            outputs = {}
            for level in ("-O0", "-O3"):
                executable = tempdir / f"shapes{level}"
                subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), level, "-o", str(executable)],
                    cwd=ROOT,
                    check=True,
                    text=True,
                    capture_output=True,
                )
                outputs[level] = subprocess.run(
                    [str(executable)],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=120,
                ).stdout
        self.assertEqual(outputs["-O3"], outputs["-O0"])
        self.assertEqual(outputs["-O3"].splitlines()[0], "0")

    def test_o3_staged_division_keeps_numerator_and_divisor_apart(self):
        source_text = """
            use std::io;
            noinline fn modneg(n: i64) -> i64 {
                var s: i64 = 0;
                var i: i64 = 0;
                while i < n {
                    s = s + ((i % 5) / -1);
                    i = i + 1;
                }
                s
            }
            noinline fn staged_div(a: i64, b: i64) -> i64 { (a * b + (b % 7)) / (a | 1) }
            noinline fn staged_mod(a: i64, b: i64) -> i64 { ((a * b) + (a % 3)) % (b | 1) }
            fn main() {
                var k: i64 = 1;
                while k <= 12 {
                    io::println(modneg(k));
                    io::println(staged_div(k, 11));
                    io::println(staged_mod(k, 5));
                    io::println(staged_div(-k, 7));
                    k = k + 1;
                }
                io::println(modneg(100000));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-staged-division-") as temp:
            tempdir = Path(temp)
            source = tempdir / "division.p"
            source.write_text(source_text, encoding="utf-8")
            outputs = {}
            for level in ("-O0", "-O3"):
                executable = tempdir / f"division{level}"
                subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), level, "-o", str(executable)],
                    cwd=ROOT,
                    check=True,
                    text=True,
                    capture_output=True,
                )
                outputs[level] = subprocess.run(
                    [str(executable)],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                ).stdout
        self.assertEqual(outputs["-O3"], outputs["-O0"])
        self.assertEqual(outputs["-O3"].splitlines()[0], "0")

    def test_signed_constant_division_and_remainder_match_i64_semantics(self):
        divisors = [3, -3, 5, -5, 7, -7, 10, -10, 13, -13]
        numerators = [
            -(1 << 63),
            -(1 << 63) + 1,
            -100,
            -10,
            -1,
            0,
            1,
            10,
            100,
            (1 << 63) - 2,
            (1 << 63) - 1,
        ]
        source_lines = ['use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }']
        for index, divisor in enumerate(divisors):
            source_lines.append(f"fn divide_{index}(value: i64) -> i64 {{ value / ({divisor}) }}")
            source_lines.append(f"fn remainder_{index}(value: i64) -> i64 {{ value % ({divisor}) }}")
        source_lines.append("@unsafe")
        source_lines.append("fn main() {")

        def protea_literal(value: int) -> str:
            if value == -(1 << 63):
                return "(-9223372036854775807 - 1)"
            return str(value)

        expected_lines: list[str] = []
        for index, divisor in enumerate(divisors):
            for numerator in numerators:
                argument = protea_literal(numerator)
                source_lines.append(f"    io::print_i64(divide_{index}({argument}));")
                source_lines.append(f"    io::print_i64(remainder_{index}({argument}));")
                quotient = abs(numerator) // abs(divisor)
                if (numerator < 0) != (divisor < 0):
                    quotient = -quotient
                expected_lines.extend((str(quotient), str(numerator - quotient * divisor)))
        source_lines.extend(("    ret;", "}"))

        with tempfile.TemporaryDirectory(prefix="protea-constant-div-anti-") as temp:
            tempdir = Path(temp)
            source = tempdir / "constant_division.p"
            executable = tempdir / "constant_division"
            source.write_text("\n".join(source_lines), encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "".join(line + "\n" for line in expected_lines))

    def test_o3_affine_recurrence_exponentiation_matches_scalar_results(self):
        iterations = (0, 1, 7, 8, 9, 15, 16, 17, -1, -9, 31, 32, 33)
        source_lines = [
            'use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }',
            "fn workload(iterations: i64) -> i64 {",
            "    var state: i64 = 1;",
            "    var i: i64 = 0;",
            "    while i < iterations {",
            "        state = state * 6364136223846793005 + 1442695040888963407;",
            "        i = i + 1;",
            "    }",
            "    state",
            "}",
            "@unsafe",
            "fn main() {",
        ]
        source_lines.extend(f"    io::print_i64(workload({count}));" for count in iterations)
        source_lines.append("    ret;")
        source_lines.append("}")
        source_text = "\n".join(source_lines)

        def scalar_result(count: int) -> int:
            value = 1
            for _ in range(max(0, count)):
                value = (value * 6364136223846793005 + 1442695040888963407) & ((1 << 64) - 1)
            return value - (1 << 64) if value >= (1 << 63) else value

        with tempfile.TemporaryDirectory(prefix="protea-affine-exponentiation-") as temp:
            tempdir = Path(temp)
            source = tempdir / "affine.p"
            executable = tempdir / "affine"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, "".join(f"{scalar_result(count)}\n" for count in iterations))

    def test_cross_statement_cse_reuses_values_and_invalidates_after_writes(self):
        source_text = """
            use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }
            fn reuse(a: i64, b: i64, c: i64) -> i64 {
                let first: i64 = a * b + c;
                let unrelated: i64 = a + 1;
                let second: i64 = a * b + c;
                first + second + unrelated
            }
            fn invalidate(a: i64, b: i64, c: i64) -> i64 {
                var input: i64 = a;
                let first: i64 = input * b + c;
                input += 1;
                let second: i64 = input * b + c;
                first + second
            }
            @unsafe
            fn main() {
                io::print_i64(reuse(3, 4, 5));
                io::print_i64(invalidate(3, 4, 5));
                ret;
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-cse-native-") as temp:
            tempdir = Path(temp)
            source = tempdir / "cse.p"
            executable = tempdir / "cse"
            source.write_text(source_text, encoding="utf-8")
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], check=True, text=True, capture_output=True)
            self.assertEqual(result.stdout, "38\n38\n")

    def test_error_returning_main_reports_error_on_stderr(self):
        with tempfile.TemporaryDirectory(prefix="protea-errors-native-") as temp:
            executable = Path(temp) / "error_handling"
            source = ROOT / "examples" / "error_handling.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run([str(executable)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, self.CASES["error_handling"])
            self.assertEqual(result.stderr, "division by zero\n")

    def test_error_returning_main_reports_write_error_on_stdout_failure(self):
        full_device = Path("/dev/full")
        if not full_device.exists():
            self.skipTest("requires Linux /dev/full to simulate an ENOSPC write error")
        with tempfile.TemporaryDirectory(prefix="protea-write-error-") as temp:
            executable = Path(temp) / "error_handling"
            source = ROOT / "examples" / "error_handling.p"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            with full_device.open("wb") as sink:
                result = subprocess.run([str(executable)], stdout=sink, stderr=subprocess.PIPE, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "division by zero\nError: write: system call failed\n")

    def test_cpu_dispatch_matches_baseline_at_all_optimization_levels(self):
        cases = (("cpu_dispatch", self.CASES["cpu_dispatch"]), ("simd_avx", self.CASES["simd_avx"]))
        with tempfile.TemporaryDirectory(prefix="protea-cpu-modes-") as temp:
            tempdir = Path(temp)
            for example, expected in cases:
                source = ROOT / "examples" / f"{example}.p"
                for level in range(4):
                    for mode in ("auto", "baseline"):
                        with self.subTest(example=example, level=level, cpu=mode):
                            executable = tempdir / f"{example}-{level}-{mode}"
                            subprocess.run(
                                [
                                    str(ROOT / "proteac.py"),
                                    str(source),
                                    f"-O{level}",
                                    f"--cpu={mode}",
                                    "-o",
                                    str(executable),
                                ],
                                cwd=ROOT,
                                check=True,
                                text=True,
                                capture_output=True,
                            )
                            result = subprocess.run(
                                [str(executable)],
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                            self.assertEqual(result.stdout, expected)

    def test_f64_loop_state_in_xmm_registers_matches_lower_levels(self):
        source_text = """
            use std::io;
            use std::math;

            noinline fn settle(x: f64, y: f64) -> f64 { x * 0.5 + y }

            fn orbit(seed: f64, rounds: i64) -> f64 {
                var a: f64 = seed;
                var b: f64 = 1.0;
                var steps: i64 = 0;
                while steps < rounds {
                    let aa: f64 = a * a;
                    let bb: f64 = b * b;
                    if aa + bb > 100.0 {
                        ret math::sqrt(aa + bb);
                    }
                    let next: f64 = aa - bb + seed;
                    b = 2.0 * a * b + 0.25;
                    a = next;
                    steps += 1;
                }
                ret settle(a, b);
            }

            fn accumulate(step: f64, rounds: i64) -> f64 {
                var total: f64 = 0.0;
                var count: i64 = 0;
                while count < rounds {
                    total += step;
                    total *= 0.5;
                    count += 1;
                }
                ret total;
            }

            fn main() {
                io::println(orbit(0.3, 40));
                io::println(orbit(-1.1, 40));
                io::println(accumulate(0.75, 12));
            }
        """
        outputs = []
        with tempfile.TemporaryDirectory(prefix="protea-f64-home-") as temp:
            tempdir = Path(temp)
            source = tempdir / "f64_home.p"
            source.write_text(source_text, encoding="utf-8")
            for level in ("-O0", "-O3"):
                executable = tempdir / f"f64_home{level}"
                subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), level, "-o", str(executable)],
                    cwd=ROOT,
                    check=True,
                    text=True,
                    capture_output=True,
                )
                result = subprocess.run(
                    [str(executable)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                outputs.append(result.stdout)
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(len(outputs[0].splitlines()), 3)

    def test_runtime_traps_use_documented_exit_statuses(self):
        expected = {
            "null_dereference_trap": 102,
            "division_trap": 103,
            "assert_trap": 104,
            "power_trap": 103,
        }
        with tempfile.TemporaryDirectory(prefix="protea-traps-") as temp:
            tempdir = Path(temp)
            for example, status in expected.items():
                with self.subTest(example=example):
                    executable = tempdir / example
                    source = ROOT / "examples" / f"{example}.p"
                    subprocess.run(
                        [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                        cwd=ROOT,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                    result = subprocess.run([str(executable)], capture_output=True, text=True)
                    self.assertEqual(result.returncode, status)


if __name__ == "__main__":
    unittest.main()
