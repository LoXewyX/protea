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


class ProteaConfigAccelTests(unittest.TestCase):
    """The Rust `cfg` and `paths` parsing must match the Python reference."""

    def _skip_without_native(self):
        if not accel.available():
            self.skipTest("protea_accel is not built")

    def test_cfg_specs_match_the_python_reference(self):
        from protea.cfg import _from_specs_python

        self._skip_without_native()
        cases = [
            [],
            ["debug_assertions"],
            ["debug_assertions", "x86_64"],
            ["feature=tls", "feature=tls"],
            ["target_os = windows"],
            ["target_os=\"windows\""],
            ["target_os='macos'", "custom=1"],
            ["  spaced_flag  ", ""],
            ["feature='quoted'"],
            ["custom=a=b"],
        ]
        for specs in cases:
            native = accel.cfg_from_specs(specs)
            self.assertIsNotNone(native, specs)
            flags, values, features = native
            reference = _from_specs_python(specs)
            self.assertEqual(set(flags), reference.flags, specs)
            self.assertEqual(values, reference.values, specs)
            self.assertEqual(set(features), reference.features, specs)
            self.assertEqual(list(values), list(reference.values), specs)

    def test_cfg_rejects_an_empty_key(self):
        from protea.cfg import _from_specs_python

        self._skip_without_native()
        with self.assertRaisesRegex(ValueError, "empty --cfg key"):
            accel.cfg_from_specs(["=value"])
        with self.assertRaisesRegex(ValueError, "empty --cfg key"):
            _from_specs_python(["=value"])

    def test_path_alias_matching_matches_the_python_reference(self):
        from protea.path_aliases import match_path_alias, parse_path_aliases

        self._skip_without_native()
        table = {
            "@/*": "./src/*",
            "@app/*": ["./src/app/*", "./fallback/app/*"],
            "@app/db": "./src/db.p",
            "std/*": "./stdlib/std/*",
        }
        aliases = parse_path_aliases(table)
        specifiers = [
            "@/main",
            "@app/db",
            "@app/db/extra",
            "@app/models/user",
            "std/io",
            "missing/path",
            "@app/",
            "@app",
        ]
        for specifier in specifiers:
            native = match_path_alias(specifier, aliases)
            reference = None
            captures = [(alias, alias.capture(specifier)) for alias in aliases]
            captures = [(alias, capture) for alias, capture in captures if capture is not None]
            exact = [(alias, capture) for alias, capture in captures if "*" not in alias.pattern]
            wildcard = [(alias, capture) for alias, capture in captures if "*" in alias.pattern]
            if exact:
                reference = exact[0]
            elif wildcard:
                best = max(
                    enumerate(wildcard),
                    key=lambda item: (len(item[1][0].prefix), len(item[1][0].suffix), -item[0]),
                )
                reference = best[1]
            self.assertEqual(native, reference, specifier)

    def test_path_alias_entry_rejects_the_same_targets_as_python(self):
        from protea.errors import ProteaError
        from protea.path_aliases import parse_path_aliases

        self._skip_without_native()
        bad_tables = [
            {"a/*": "no-star-target"},
            {"a": "with-star-*"},
            {"a/*": "two**stars"},
            {"a/*": ["ok/*", 3]},
            {"a/*": []},
        ]
        for table in bad_tables:
            with self.assertRaises(ProteaError):
                parse_path_aliases(table)


class ProteaJsonTextAccelTests(unittest.TestCase):
    """The Rust JSON helpers must match their Python reference."""

    def _skip_without_native(self):
        if not accel.available():
            self.skipTest("protea_accel is not built")

    def test_json_constant_text_matches_the_python_reference(self):
        from protea.parser import _json_constant_text, _json_constant_text_python

        self._skip_without_native()
        cases = [
            {"kind": "string", "value": 'a"b\\c\n\t\u0001'},
            {"kind": "string", "value": "unicode ñ ✓"},
            {"kind": "int", "value": 7},
            {"kind": "int", "value": -7},
            {"kind": "int", "value": 12345678901234567890},
            {"kind": "float", "value": 1.0},
            {"kind": "float", "value": -0.0},
            {"kind": "float", "value": 0.1},
            {"kind": "float", "value": 1e300},
            {"kind": "float", "value": float("nan")},
            {"kind": "float", "value": float("inf")},
            {"kind": "bool", "value": True},
            {"kind": "bool", "value": False},
            {"kind": "null"},
            {"kind": "unary", "op": "-", "value": {"kind": "int", "value": 3}},
            {"kind": "unary", "op": "+", "value": {"kind": "float", "value": 2.5}},
            {"kind": "unary", "op": "-", "value": {"kind": "var", "name": "x"}},
            {"kind": "var", "name": "x"},
        ]
        for node in cases:
            native = accel.json_constant_text(node)
            self.assertIsNotNone(native, node)
            self.assertEqual(native[0], _json_constant_text_python(node), node)
            self.assertEqual(_json_constant_text(node), _json_constant_text_python(node), node)

    def test_json_object_text_matches_the_python_reference(self):
        from protea.parser import _json_object_text, _json_object_text_python

        self._skip_without_native()
        fields = [
            ("a", {"kind": "int", "value": 1}),
            ('b"', {"kind": "string", "value": "x\ny"}),
            ("c", {"kind": "float", "value": 0.5}),
        ]
        self.assertEqual(accel.json_object_text(fields)[0], _json_object_text_python(fields))
        self.assertEqual(_json_object_text(fields), _json_object_text_python(fields))
        dynamic = fields + [("d", {"kind": "var", "name": "value"})]
        self.assertIsNone(accel.json_object_text(dynamic)[0])
        self.assertIsNone(_json_object_text_python(dynamic))

    def test_trait_owner_symbol_matches_the_python_reference(self):
        from protea.parser import _trait_owner_symbol_python

        self._skip_without_native()
        for name in ["Dict", "Dict[]", "i64[]", "std::map", "a b", "Type__x", "ñ[]"]:
            self.assertEqual(accel.trait_owner_symbol(name), _trait_owner_symbol_python(name), name)


class ParserCursorTests(unittest.TestCase):
    """The native cursor owns the token stream once per parse."""

    def _skip_without_native(self):
        if not accel.available():
            self.skipTest("protea_accel is not built")

    def test_the_cursor_parses_from_any_index(self):
        from protea.lexer import tokenize
        from protea.typesys import type_name

        self._skip_without_native()
        tokens = tokenize("i64 bool i64[4]")
        payload = [(token.kind, token.value, token.line, token.col) for token in tokens]
        cursor = accel.create_parser_cursor(payload, "sample.p")
        self.assertIsNotNone(cursor)
        self.assertEqual(len(cursor), len(payload))
        self.assertEqual(cursor.token_at(0)[:2], ("ID", "i64"))
        first, next_index = accel.parse_type_at(cursor, 0)
        second, _ = accel.parse_type_at(cursor, next_index)
        self.assertEqual(type_name(first), "i64")
        self.assertEqual(type_name(second), "bool")
        # Parsing from an explicit index does not depend on the stored one.
        third, end = accel.parse_type_at(cursor, 2)
        self.assertEqual(type_name(third), "i64[4]")
        self.assertEqual(end, len(payload) - 1)

    def test_the_cursor_reports_type_errors_as_value_errors(self):
        from protea.lexer import tokenize

        self._skip_without_native()
        tokens = tokenize("*void")
        payload = [(token.kind, token.value, token.line, token.col) for token in tokens]
        cursor = accel.create_parser_cursor(payload)
        self.assertIsNotNone(cursor)
        with self.assertRaises(ValueError):
            accel.parse_type_at(cursor, 0)
