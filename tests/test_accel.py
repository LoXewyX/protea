import unittest

from protea import accel


class ProteaAccelTests(unittest.TestCase):
    def test_parallel_sum(self):
        self.assertEqual(accel.parallel_sum([1, 2, 3, 4]), 10)
        self.assertEqual(accel.parallel_sum([]), 0)

    def test_parallel_sum_f64(self):
        self.assertAlmostEqual(accel.parallel_sum_f64([1.0, 2.0, 3.0]), 6.0)

    def test_fast_count_lines(self):
        self.assertEqual(accel.fast_count_lines("a\nb\nc"), 3)
        self.assertEqual(accel.fast_count_lines(""), 0)
        self.assertEqual(accel.fast_count_lines("no newline"), 1)

    def test_count_byte(self):
        self.assertEqual(accel.count_byte("a,b,c", ord(",")), 2)

    def test_fnv1a_64_deterministic(self):
        self.assertEqual(accel.fnv1a_64("protea"), accel.fnv1a_64("protea"))
        self.assertNotEqual(accel.fnv1a_64("protea"), accel.fnv1a_64("Protea"))

    def test_parallel_map_add(self):
        self.assertEqual(accel.parallel_map_add([1, 2, 3], 5), [6, 7, 8])

    def test_parse_integer(self):
        self.assertEqual(accel.parse_integer("  42 "), 42)
        self.assertIsNone(accel.parse_integer("nope"))

    def test_split_lines(self):
        self.assertEqual(accel.split_lines("a\nb\nc"), ["a", "b", "c"])
        self.assertEqual(accel.split_lines(""), [])

    def test_split_lines_matches_python_splitlines(self):
        # Python also breaks on lone \r, \v, \f, the file/group/record
        # separators, NEL and the Unicode line/paragraph separators.
        samples = [
            "",
            "a",
            "a\n",
            "a\r\nb",
            "a\rb",
            "a\x0bb\x0cc",
            "a\x1cb\x1dc\x1ed",
            "a\x85b",
            "a\u2028b\u2029c",
            "\n\n",
        ]
        for text in samples:
            self.assertEqual(accel.split_lines(text), text.splitlines(), repr(text))

    def test_is_identifier(self):
        self.assertTrue(accel.is_identifier("foo_bar"))
        self.assertFalse(accel.is_identifier("1foo"))
        self.assertFalse(accel.is_identifier(""))

    def test_find_substring(self):
        self.assertEqual(accel.find_substring("hello world", "world"), 6)
        self.assertIsNone(accel.find_substring("hello", "xyz"))

    def test_scan_nasm_file(self):
        import os

        path = os.path.join("stdlib", "std", "array", "array.asm")
        syms = accel.scan_nasm_file(path, "global")
        self.assertIn("array_len", syms)

    def test_scan_nasm_files_parallel(self):
        import os

        paths = [os.path.join("stdlib", "std", "array", "array.asm"), os.path.join("stdlib", "std", "time", "time.asm")]
        res = accel.scan_nasm_files(paths, "global")
        self.assertEqual(len(res), 2)
        self.assertTrue(any("array_len" in r for r in res))

    def test_constant_int_value(self):
        node = {"kind": "int", "value": 7}
        self.assertEqual(accel.constant_int_value(node) if accel.available() else 7, 7)
        self.assertIsNone(accel.constant_int_value({"kind": "var", "name": "x"}) if accel.available() else None)

    def test_available_flag(self):
        # Pure-Python fallback must always work regardless of native build.
        self.assertIsInstance(accel.available(), bool)
        self.assertEqual(accel.parallel_sum([1, 2]), 3)

    def test_tokenize_matches_python_fallback(self):
        from protea import lexer
        from protea.errors import ProteaError

        def run(fn, source):
            try:
                return fn(source)
            except ProteaError as error:
                return (error.message, error.line, error.col)

        samples = [
            "fn main() {\n    var x: i64 = 42;\n}\n",
            "// note\n@unsafe fn f() {}\n",
            "var a: f64 = 1.5e-10f64;\nvar b = 0x_FF_u8;\nvar c = 0b1010_i16;\nvar d = 0o777_u64;\n",
            "var t = 1_000_000i64 + 2_5u32 + 1_;\n",
            'var s = "esc \\" \\\\ \\n";\nvar b = b"bytes\\x00";\nvar r = r#"raw "q" # text"#;\n',
            "var ch = 'a';\nvar e = '\\n';\nvar u = '\\u0041';\n",
            "fn f<'a>(x: &'a i64) -> &'a i64 { x }\n",
            "a <<= b; c >>>= d; e >>= f; g ..= h; i :: j; k -> l; m => n; o |> p; q <| r;\n",
            "s ++ t; u -- v; w += 1; x ** 4; y >>> 2; z .. 4; == != <= >= && ||\n",
            "var weird = 'ab';\n",
            'var unterminated = "abc\n',
            "let digits = /[0-9]+/;\nlet path = /a\\/b/;\nlet cls = /[/]+/;\n",
            "var half = total / 2; total /= 3; // slash in a comment / ok\n",
            "var bad = /abc\n",
        ]
        for source in samples:
            expected = run(lexer._tokenize_python, source)
            self.assertEqual(run(lexer.tokenize, source), expected, source)


class ProteaAccelPassTests(unittest.TestCase):
    def _stmts(self):
        return [
            {
                "kind": "var",
                "name": "x",
                "init": {"kind": "int", "value": 5, "_type": "i64"},
                "type": "i64",
                "_type": "i64",
            },
            {
                "kind": "var",
                "name": "y",
                "init": {
                    "kind": "binary",
                    "op": "+",
                    "left": {"kind": "var", "name": "x", "_type": "i64"},
                    "right": {"kind": "int", "value": 1, "_type": "i64"},
                    "_type": "i64",
                },
                "type": "i64",
                "_type": "i64",
            },
            {
                "kind": "assign",
                "target": {"kind": "var", "name": "x", "_type": "i64"},
                "op": "+=",
                "value": {"kind": "int", "value": 2, "_type": "i64"},
            },
            {"kind": "expr", "value": {"kind": "var", "name": "y", "_type": "i64"}},
        ]

    def test_eliminate_dead_stores_equivalence(self):
        import copy

        from protea.optimizer import eliminate_dead_stores as py_fn

        a = py_fn(copy.deepcopy(self._stmts()), set())
        if accel.available():
            b = accel.eliminate_dead_stores(copy.deepcopy(self._stmts()), [])
            self.assertEqual(a, b)

    def test_propagate_constants_equivalence(self):
        import copy

        from protea.optimizer import propagate_constants as py_fn

        a = py_fn(copy.deepcopy(self._stmts()))
        if accel.available():
            b = accel.propagate_constants(copy.deepcopy(self._stmts()))
            self.assertEqual(a, b)

    def test_eliminate_dead_loop_accumulators_equivalence(self):
        import copy

        from protea.optimizer import eliminate_dead_loop_accumulators as py_fn

        stmts = [
            {
                "kind": "while",
                "cond": {"kind": "var", "name": "i", "_type": "i64"},
                "body": [
                    {
                        "kind": "assign",
                        "target": {"kind": "var", "name": "acc", "_type": "i64"},
                        "op": "+=",
                        "value": {"kind": "var", "name": "i", "_type": "i64"},
                        "_self_update": True,
                    },
                ],
            }
        ]
        a = py_fn(copy.deepcopy(stmts))
        if accel.available():
            b = accel.eliminate_dead_loop_accumulators(copy.deepcopy(stmts))
            self.assertEqual(a, b)
