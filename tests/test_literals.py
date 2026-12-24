import glob
import unittest

from protea import accel, lexer, literals
from protea.errors import ProteaError

SAMPLES = [
    "var a = 0x_FF_u8;",
    "var b = 0b1010_i16;",
    "var c = 0o777_u64;",
    "var d = 1_000_000i64;",
    "var e = 2_5u32;",
    "var f = 1e-10_f32;",
    "var g = 1.5_f64;",
    "var h = 1_f32;",
    "var i = 0;",
    "var j = 123;",
    "var k = 1_0.5_5;",
    'var s = "plain";',
    'var s2 = "esc \\" \\\\ \\n \\t";',
    'var s3 = "\\x41\\u0042\\U00000043";',
    'var s4 = "\\101\\102";',
    'var r = r"raw \\n";',
    'var r2 = r#"with "quotes" inside"#;',
    'var r3 = r##"a "# b"##;',
    'var s5 = "\\d\\z\\8";',
    'var s6 = "\\N{LATIN SMALL LETTER A}";',
    'var s7 = "\\N{NO SUCH NAME}";',
    'var bad2 = "bad \\xZZ";',
    'var b1 = b"bytes\\x00\\xff";',
    'var b2 = b"tab\\there";',
    'var b3 = b"é";',
    'var big = 999999999999999999999999999999999999999999999;',
    'var bad_number = 010;',
    "var c1 = 'a';",
    "var c2 = '\\n';",
    "var c3 = '\\u0041';",
    "var c4 = '\\x7f';",
]


def _python_integer(text: str) -> int:
    digits, suffix = literals.split_numeric_literal(text)
    if suffix in literals.FLOAT_LITERAL_SUFFIXES:
        raise literals.LiteralError("expected an integer literal, got a floating-point suffix")
    return int(digits.replace("_", ""), 0)


def _outcome(function, *args):
    try:
        return ("ok", function(*args))
    except Exception as error:  # parity also compares how decoding fails
        return ("err", type(error).__name__, str(error))


def _corpus_tokens():
    for path in sorted(glob.glob("**/*.p", recursive=True)):
        try:
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
        except FileNotFoundError:
            # Another pytest-xdist worker can remove a generated fixture
            # between the glob and the read; it is not part of the corpus.
            continue
        try:
            tokens = lexer._tokenize_python(source)
        except ProteaError:
            continue  # template fragments are not Protea source
        for token in tokens:
            if token.kind in ("NUMBER", "FLOAT", "STRING", "CHAR", "BYTES"):
                yield f"{path}:{token.line}:{token.col}", token


class LiteralParityTests(unittest.TestCase):
    def test_native_accelerator_is_exercised(self):
        from protea import literals as literal_module

        self.assertIsNotNone(literal_module.accel)
        if not accel.available():
            self.skipTest("protea_accel is not built; run `make accel`")

    def test_numeric_literal_parity(self):
        checked = 0
        for label, token in _corpus_tokens():
            if token.kind not in ("NUMBER", "FLOAT"):
                continue
            expected = _outcome(literals._python_parse_number_node, token.kind, token.value)
            self.assertEqual(_outcome(literals.parse_number_node, token.kind, token.value), expected, label)
            checked += 1
        self.assertGreater(checked, 100)

    def test_integer_token_parity(self):
        for label, token in _corpus_tokens():
            if token.kind != "NUMBER":
                continue
            expected = _outcome(_python_integer, token.value)
            self.assertEqual(_outcome(literals.parse_integer_token, token.value), expected, label)

    def test_string_bytes_char_parity(self):
        checked = 0
        table = {
            "STRING": (literals.string_literal_value, literals._python_string_literal_value),
            "BYTES": (literals.bytes_literal_value, literals._python_bytes_literal_value),
            "CHAR": (literals.char_literal_value, literals._python_char_literal_value),
        }
        for label, token in _corpus_tokens():
            functions = table.get(token.kind)
            if functions is None:
                continue
            native, reference = functions
            self.assertEqual(_outcome(native, token.value), _outcome(reference, token.value), label)
            checked += 1
        self.assertGreater(checked, 20)

    def test_literal_edge_case_samples(self):
        for source in SAMPLES:
            for token in lexer._tokenize_python(source):
                if token.kind in ("NUMBER", "FLOAT"):
                    self.assertEqual(
                        _outcome(literals.parse_number_node, token.kind, token.value),
                        _outcome(literals._python_parse_number_node, token.kind, token.value),
                        token.value,
                    )
                if token.kind == "STRING":
                    self.assertEqual(
                        _outcome(literals.string_literal_value, token.value),
                        _outcome(literals._python_string_literal_value, token.value),
                        token.value,
                    )
                if token.kind == "BYTES":
                    self.assertEqual(
                        _outcome(literals.bytes_literal_value, token.value),
                        _outcome(literals._python_bytes_literal_value, token.value),
                        token.value,
                    )
                if token.kind == "CHAR":
                    self.assertEqual(
                        _outcome(literals.char_literal_value, token.value),
                        _outcome(literals._python_char_literal_value, token.value),
                        token.value,
                    )
