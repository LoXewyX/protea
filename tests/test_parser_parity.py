"""Oracle for the parser migration to Rust.

The Python parser is the reference until the native one replaces it. These
tests pin that reference in two ways:

- the Python parser must keep parsing the whole corpus, so the oracle itself
  stays valid;
- once `protea_accel.parse_program` exists, its tree must equal the Python tree
  after `canonical()` removes source locations.

`canonical()` is the contract: same node kinds, same keys, same values, and
types compared by their `type_name` spelling. Every file is reported on its own
so a port can land slice by slice.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from protea import accel
from protea.cfg import CfgContext
from protea.errors import ProteaError
from protea.lexer import tokenize
from protea.parser import Parser
from protea.typesys import type_name
from tools.ast_schema import corpus

ROOT = Path(__file__).resolve().parents[1]
LOCATION_KEYS = frozenset({"_line", "_col", "_path"})

# Type spellings the parser must accept. They cover every branch of
# `_parse_type_atom` that the corpus uses, plus the error cases it rejects.
ACCEPTED_TYPE_SPELLINGS = [
    "i64",
    "u8",
    "f64",
    "bool",
    "char",
    "error",
    "void",
    "null",
    "Self",
    "&str",
    "&mut [u8]",
    "&[f64]",
    "&'a i64",
    "&mut i64",
    "*u8",
    "*u8[4]",
    "i64[4]",
    "i64[2][3]",
    "u8[1_0]",
    "u8[0xFF]",
    "u8[]",
    "Node[]",
    "&str[]",
    "error?",
    "i64 | bool",
    "i64 | null",
    "fn(i64) -> i64",
    "fn() -> void",
    "fn(*u8, i64) -> bool",
    "(i64, bool)",
    "Range<i64>",
    # Longer than the 32-token window the old native entry point copied.
    "(i64, bool, u8, f32, f64, char, error, i64, bool, u8, f32, f64, i64, bool, u8, f32, f64, char)",
    "i64 | bool | u8 | f32 | f64 | char | error | null",
]

REJECTED_TYPE_SPELLINGS = [
    "*void",
    "&void",
    "void[4]",
    "fn(*u8, i64, i64, i64, i64, i64, i64) -> void",
    "&[void]",
]


def canonical(value: object) -> object:
    """Return a JSON-safe form of an AST node, without source locations."""
    if isinstance(value, dict):
        return {
            str(key): canonical(child)
            for key, child in sorted(value.items(), key=lambda item: str(item[0]))
            if key not in LOCATION_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [canonical(item) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return repr(value)
    return f"<{type(value).__name__} {type_name(value)}>"


def first_difference(left: object, right: object, path: str = "$") -> str | None:
    """Return the first place the two canonical trees differ, for diagnostics."""
    if type(left) is not type(right):
        return f"{path}: {type(left).__name__} != {type(right).__name__}"
    if isinstance(left, dict):
        left_keys = sorted(left)
        right_keys = sorted(right)
        if left_keys != right_keys:
            return f"{path}: keys {left_keys} != {right_keys}"
        for key in left_keys:
            found = first_difference(left[key], right[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(left, list):
        if len(left) != len(right):
            return f"{path}: {len(left)} items != {len(right)} items"
        for index, (left_item, right_item) in enumerate(zip(left, right, strict=True)):
            found = first_difference(left_item, right_item, f"{path}[{index}]")
            if found:
                return found
        return None
    if left != right:
        return f"{path}: {left!r} != {right!r}"
    return None


def parse_type_spelling(spelling: str) -> object:
    parser = Parser(tokenize(spelling))
    result = parser.parse_type()
    if parser.i != len(parser.toks) - 1:
        raise AssertionError(f"{spelling!r} left {parser.tok()!r} unconsumed")
    return result


class ParserParityOracleTests(unittest.TestCase):
    def test_the_oracle_parses_the_whole_corpus(self):
        failures: list[str] = []
        files = corpus()
        for path in files:
            try:
                Parser(tokenize(path.read_text(encoding="utf-8")), path=path).parse()
            except Exception as exc:  # noqa: BLE001 - the corpus must stay parseable
                failures.append(f"{path.relative_to(ROOT)}: {exc}")
        self.assertEqual(failures, [])
        self.assertGreater(len(files), 200)

    def test_canonical_form_is_deterministic(self):
        for path in corpus()[:60]:
            text = path.read_text(encoding="utf-8")
            first = canonical(Parser(tokenize(text), path=path).parse())
            second = canonical(Parser(tokenize(text), path=path).parse())
            self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True), str(path))

    def test_canonical_form_drops_source_locations(self):
        node = {"kind": "int", "value": 1, "_line": 4, "_col": 2, "_path": "x.p"}
        self.assertEqual(canonical(node), {"kind": "int", "value": 1})

    def test_type_spellings_round_trip_through_the_python_parser(self):
        for spelling in ACCEPTED_TYPE_SPELLINGS:
            parsed = parse_type_spelling(spelling)
            self.assertIsNotNone(canonical(parsed), spelling)

    def test_rejected_type_spellings_raise(self):
        for spelling in REJECTED_TYPE_SPELLINGS:
            with self.assertRaises(Exception, msg=spelling):
                parse_type_spelling(spelling)


def corpus_type_spellings() -> list[str]:
    """Every type spelling the parser consumes while parsing the corpus.

    `Parser.parse_type` is wrapped so each call records the tokens it consumed;
    joining those tokens gives the spelling back, which can then be parsed
    standalone by both parsers.
    """
    original = Parser.parse_type
    collected: list[str] = []

    def record(parser: Parser):
        start = parser.i
        result = original(parser)
        collected.append("".join(token.value for token in parser.toks[start : parser.i]))
        return result

    Parser.parse_type = record  # type: ignore[method-assign]
    try:
        for path in corpus():
            Parser(tokenize(path.read_text(encoding="utf-8")), path=path).parse()
    finally:
        Parser.parse_type = original  # type: ignore[method-assign]
    # A signature type parses inside the native declaration parser, so it never
    # reaches `Parser.parse_type`; `type_name` gives back the same spellings.
    for path in corpus():
        tree = Parser(tokenize(path.read_text(encoding="utf-8")), path=path).parse()
        for function in tree["funcs"]:
            for _name, typ in function["params"]:
                collected.append(type_name(typ))
            collected.append(type_name(function["ret"]))
    return sorted({spelling for spelling in collected if spelling != "infer"})


class NativeParserParityTests(unittest.TestCase):
    def test_the_parser_uses_the_native_type_grammar(self):
        if accel.parse_type("i64") is None:
            self.skipTest("the native type parser is not built yet")
        calls: list[int] = []
        original = accel.parse_type_at

        def record(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        accel.parse_type_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("u8[]")).parse_type()
        finally:
            accel.parse_type_at = original  # type: ignore[assignment]
        self.assertGreater(len(calls), 0)

    def test_native_type_errors_keep_the_python_message(self):
        if accel.parse_type("i64") is None:
            self.skipTest("the native type parser is not built yet")
        source = "fn main() { var bad: *void = 0 as *void; }"
        with self.assertRaises(ProteaError) as native_error:
            Parser(tokenize(source)).parse()
        original = accel.parse_type_at
        original_program = accel.parse_program_tokens
        accel.parse_type_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            with self.assertRaises(ProteaError) as python_error:
                Parser(tokenize(source)).parse()
        finally:
            accel.parse_type_at = original  # type: ignore[assignment]
            accel.parse_program_tokens = original_program  # type: ignore[assignment]
        # The message must match. The location may differ by design: the native
        # parser reports the first token of the type, the Python fallback the
        # token where the cursor stopped, which is the next one.
        self.assertEqual(native_error.exception.message, python_error.exception.message)

    def test_native_type_parser_matches_every_type_in_the_corpus(self):
        if accel.parse_type("i64") is None:
            self.skipTest("the native type parser is not built yet")
        spellings = corpus_type_spellings()
        self.assertGreater(len(spellings), 100)
        differences: list[str] = []
        for spelling in spellings:
            try:
                python_type = canonical(parse_type_spelling(spelling))
            except Exception:  # noqa: BLE001 - the Python parser rejected it
                continue
            try:
                native_type = canonical(accel.parse_type(spelling))
            except Exception as exc:  # noqa: BLE001
                differences.append(f"{spelling}: native raised {exc}")
                continue
            found = first_difference(python_type, native_type)
            if found:
                differences.append(f"{spelling}: {found}")
        self.assertEqual(differences, [])

    def test_native_parser_matches_the_python_parser(self):
        if accel.parse_program("", []) is None:
            self.skipTest("the native parser is not built yet")
        differences: list[str] = []
        original = accel.parse_program_tokens
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            python_trees = {
                path: canonical(Parser(tokenize(path.read_text(encoding="utf-8")), path=path).parse())
                for path in corpus()
            }
        finally:
            accel.parse_program_tokens = original  # type: ignore[assignment]
        for path, python_tree in python_trees.items():
            text = path.read_text(encoding="utf-8")
            native_tree = accel.parse_program(text, [], str(path))
            found = first_difference(python_tree, canonical(native_tree))
            if found:
                differences.append(f"{path.relative_to(ROOT)}: {found}")
        self.assertEqual(differences, [])

    def test_the_parser_uses_the_native_program_parser(self):
        if accel.parse_program("", []) is None:
            self.skipTest("the native parser is not built yet")
        calls: list[int] = []
        original = accel.parse_program_tokens

        def record(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        accel.parse_program_tokens = record  # type: ignore[assignment]
        try:
            Parser(tokenize("fn main() { }")).parse()
        finally:
            accel.parse_program_tokens = original  # type: ignore[assignment]
        self.assertGreater(len(calls), 0)

    def test_native_type_parser_matches_the_python_parser(self):
        if accel.parse_type("i64") is None:
            self.skipTest("the native type parser is not built yet")
        for spelling in ACCEPTED_TYPE_SPELLINGS:
            python_type = canonical(parse_type_spelling(spelling))
            native_type = accel.parse_type(spelling)
            self.assertEqual(
                python_type,
                canonical(native_type),
                f"{spelling}: {first_difference(python_type, canonical(native_type))}",
            )
        for spelling in REJECTED_TYPE_SPELLINGS:
            with self.assertRaises(Exception, msg=spelling):
                parse_type_spelling(spelling)
            with self.assertRaises(Exception, msg=f"native {spelling}"):
                native = accel.parse_type(spelling)
                if native is not None:
                    raise ValueError("the native parser accepted a rejected spelling")


TAIL_SNIPPETS = [
    "fn main() { if true { 1 } else { 2 } }",
    "fn main() -> i64 { if true { 1 } else { 2 } }",
    "fn main() { if true { 1 } else { 2 } 3 }",
    "fn main() { match 1 { 1 => { 2 }, _ => { 3 } } }",
    "fn g() -> i64 { match 2 { 2 => 5, _ => 0 } }",
    "fn main() -> i64 { var x: i64 = 0; while x < 3 { x = x + 1; x } 0 }",
    "fn main() -> i64 { for i in 0..3 { i } 0 }",
    "fn main() -> i64 { loop { break; } 0 }",
    "fn f() -> i64 { 1 } fn main() { f(); 2 }",
    "fn main() { if true { if true { 1 } else { 2 } } else { 3 } }",
]


# Sources for the native expression forms that the corpus covers thinly:
# patterns of every kind, the match comma rule, `if` expressions, and the
# member forms that share the `<` token with comparison and with type
# arguments.
EXPRESSION_SNIPPETS = [
    "fn main() { let r = match x { 1 => 10, 2 => 20, _ => 0 }; }",
    "fn main() { let r = match x { 1 | 2 => 1, 3..=9 => 2, c => 3 }; }",
    "fn main() { let r = switch x { E::A => { 1 }, E::B if y > 2 => 2, _ => { 3 } }; }",
    "fn main() { let r = match x { 'a'..='z' => 1, -5..0 => 2, null => 3, true => 4, i64 => 5 }; }",
    "fn main() { let r = match x { 1 => { 1 } 2 => { 2 } _ => { 0 } }; }",
    "fn main() { let r = if x > 0 { 1 } else { 2 }; }",
    "fn main() { let r = if x > 0 { 1 } else if x < 0 { -1 } else { 0 }; }",
    "fn main() { let r = if (x > 0) { 1 } else { 2 }; }",
    "fn main() { let r = if x > 0; { 1 } else { 2 }; }",
    "fn main() { g(a, b, if t < 1.5 { \"S\" } else { \"T\" }, c); }",
    "fn main() { let r = w.editor_save_flash < 1.5; }",
    "fn main() { let r = a.b < c.d; }",
    "fn main() { let r = value.method<i64>(1); }",
    "fn main() { let r = match x { }; }",
    "fn main() { let r = match x { 1 => 2 3 }; }",
    "fn main() { let r = match x { 1.5f32 => 2 }; }",
    "fn main() { let r = match x { 1..\"s\" => 2 }; }",
    "fn main() { std::io::{println(\"a\"); println(\"b\")} }",
    "fn main() { let s = buffer.{ push(1); push(2) }; }",
    "fn main() { let s = buffer.{ push(1), push(2) }; }",
    "fn main() { let u = <Form as UsernameWidget>::get(&form); }",
    "fn main() { let r = /[0-9]+/; }",
    "fn main() { let r = /a\\/b/; }",
]


def parse_with_native_expressions(native: bool, source: str):
    """Parse `source` with the native parser or the Python reference."""
    original = accel.parse_program_tokens
    if not native:
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        return ("ok", canonical(Parser(tokenize(source)).parse()))
    except ProteaError as error:
        return ("error", str(error))
    finally:
        accel.parse_program_tokens = original  # type: ignore[assignment]


# Sources for the native statement forms that the corpus covers thinly:
# every loop shape, labeled loops, `defer`, `unsafe`, grouped and multiple
# assignments, the compound assignment spellings, and the statements that end
# at a comma or at a method block.
STATEMENT_SNIPPETS = [
    "fn main() { if true { 1 } else { 2 } }",
    "fn main() { if x; { a(); } else if y { b(); } else { c(); } }",
    "fn main() { while x < 3 { x += 1; } }",
    "fn main() { while (x < 3) { x = x + 1; } }",
    "fn main() { loop { break; } }",
    "fn main() { 'outer: while true { break 'outer; } }",
    "fn main() { 'outer: for i in 0..4 { skip 'outer; } }",
    "fn main() { for i in 0..4 { if i == 2 { skip; } } }",
    "fn main() { for i, v in items { use_it(i, v); } }",
    "fn main() { for _, v in items { use_it(v); } }",
    "fn main() { for (let i: i64 = 0; i < 4; i += 1) { use_it(i); } }",
    "fn main() { for let i: i64 = 0; i < 4; i += 1 { use_it(i); } }",
    "fn main() { for i = 0; i < 4; i = i + 1 { use_it(i); } }",
    "fn main() { for x < 4 { x += 1; } }",
    "fn main() { for { break; } }",
    "fn main() { ret; }",
    "fn f() -> i64 { ret 1; } fn g() -> (i64, i64) { ret 1, 2; }",
    "fn f() -> i64 { ret } fn g() { { let x = 1; } unsafe { poke(); } }",
    "fn main() { defer cleanup(); defer { cleanup(); } }",
    "fn main() { a = b; a += 1; a <<= 2; obj.field = 3; arr[0] = 4; }",
    "fn main() { a, b = pair(); let x = 1; }",
    "fn main() -> (i64, i64) { 1, 2 }",
    "fn main() { x = 1\n y = 2\n z() }",
    "fn main() { std::io::{println(\"a\"); println(\"b\")} }",
    "fn main() { buffer.{ push(1); push(2); } }",
    "fn main() { match x { 1 => { a(); } _ => { b(); } } }",
    "fn main() { var m: std::map::Map<i64, i64> = { \"a\": 1 }; }",
    "fn main() { continue; }",
    "fn main() { return 1; }",
    "fn main() { a, = b; }",
    "fn main() { ret 1, 2; }",
    "fn main() { if true { 1 } 2 }",
    "fn main() { 'lbl: if true { a(); } }",
    "fn main() { let x = 1; var y: i64; var z: i64 = 2; }",
    "fn main() { var { a = 1, b: i64 = 2, } }",
    "fn main() { let { a = 1, b = 2 } }",
    "fn main() { let Point { x, y: yy } = p; }",
    "fn main() { let Point { x, .. } = p; }",
    "fn main() { let Point { .. } = p; }",
    "fn main() { let [first, .., last] = items; }",
    "fn main() { let [a, b] = pair; }",
    "fn main() { let [a, _, b] = triple; }",
    "fn main() { let a, b = pair; }",
    "fn main() { let a, b, ..rest = triple; }",
    "fn main() { let (a, b) = pair; }",
    "fn main() { let (a, ..) = pair; }",
    "fn main() { let _ = side_effect(); }",
    "fn main() { let _: i64 = 1; }",
    "fn main() { var doc: Doc = { name: \"ada\", age: 36 }; }",
    "fn main() { var m = { key: value, other: 2 }; }",
    "fn main() { var m = {}; }",
    "fn main() { let pair: (i64, i64) = 1, 2; }",
    "fn main() { let t: (i64, i64) = make(); }",
    "fn main() { var a: i64, u32 = x, y; }",
    "fn main() { var bad: void = 0; }",
    "fn main() { let a, b; }",
    "fn main() { var m = { a: 1, a: 2 }; }",
    "fn main() { var m = { 1: 2 }; }",
    "fn main() { var x; }",
    "fn main() { let Point {} = p; }",
    "fn main() { let [.., a] = items; }",
    "fn main() { let [a, .., b, ..] = items; }",
    "fn main() { let a, a = pair; }",
    "fn main() { for let (a, b) = pair; ; { } }",
    "fn main() { @uninit var buffer: i64[4]; }",
    "fn main() { @unused let spare = 1; }",
    "fn main() { @cfg(debug_assertions) var x = 1; }",
    "fn main() { @cfg(all(unix, not(feature = \"extra\"))) var y = 2; }",
    "fn main() { @cfg(any(linux, true)) let z = 3; }",
    "fn main() { @cfg(not(target_os = \"linux\")) let w = 4; }",
    "fn main() { @unused 1; }",
    "fn main() { @bogus let x = 1; }",
    "fn main() { @uninit let _ = 1; }",
    "fn main() { if let E::A = v { a(); } }",
    "fn main() { if let 1..=3 = v { a(); } else if x { b(); } else { c(); } }",
    "fn main() { if let 5 = v { a(); } }",
    "fn main() { if let x = v { a(); } }",
    "fn main() { while let E::A = item { a(); } }",
    "fn main() { while let _ = item { a(); } }",
    "fn main() { 'l: while let E::A = v { skip 'l; } }",
]


def parse_with_native_blocks(native: bool, source: str):
    """Parse `source` with the native block parser on or off."""
    original = accel.parse_block_at
    original_program = accel.parse_program_tokens
    if not native:
        accel.parse_block_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        return ("ok", canonical(Parser(tokenize(source)).parse()))
    except ProteaError as error:
        return ("error", error.message, error.code)
    finally:
        accel.parse_block_at = original  # type: ignore[assignment]
        accel.parse_program_tokens = original_program  # type: ignore[assignment]


class NativeBlockParityTests(unittest.TestCase):
    """The native block and statement parser must match the Python reference."""

    def test_statement_forms_match_the_python_reference(self):
        if accel.parse_block_at is None:
            self.skipTest("the native block parser is not built yet")
        for source in TAIL_SNIPPETS + STATEMENT_SNIPPETS:
            self.assertEqual(
                parse_with_native_blocks(True, source),
                parse_with_native_blocks(False, source),
                source,
            )

    def test_the_parser_uses_the_native_block_parser(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original = accel.parse_block_at

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_block_at = record  # type: ignore[assignment]
        try:
            # A function body parses inside the native declaration parser; a
            # method block still goes through `Parser.parse_block`.
            Parser(tokenize("fn main() { buffer.{ push(1); push(2) } }")).parse()
        finally:
            accel.parse_block_at = original  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)

    def test_blocks_match_on_the_corpus(self):
        if accel.parse_block_at is None:
            self.skipTest("the native block parser is not built yet")
        for path in corpus():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                parse_with_native_blocks(True, text),
                parse_with_native_blocks(False, text),
                str(path),
            )



# Sources for the native declaration forms: signatures with generics,
# lifetimes, multi-return values, the `error` convention, and the declaration
# errors that `parse_params` and `parse_return_type` raise.
DECLARATION_SNIPPETS = [
    "fn f() { }",
    "fn f(a: i64, b: &mut u8[]) -> i64 { ret a; }",
    "pub fn f() -> bool { ret true; }",
    "prot fn f() { }",
    "async fn f() -> i64 { 1 }",
    "fn f<T, U, 'a>(x: T) -> U { ret y; }",
    "fn f<'a>(x: &'a i64) -> &'a i64 { ret x; }",
    "fn f() -> (i64, error) { ret 1, null; }",
    "fn f() -> (error, i64) { ret; }",
    "fn f() -> i64, i64, i64 { ret 1, 2, 3; }",
    "fn f() -> (i64, &str) { ret 1, \"a\"; }",
    "fn f() -> i64[4] { ret x; }",
    "fn f(x: i64[4]) { }",
    "fn f(x: void) { }",
    "fn f(_: i64) { }",
    "fn f(a: i64, b: i64, c: i64, d: i64, e: i64, g: i64) { }",
    "fn f(a: i64, b: i64, c: i64, d: i64, e: i64, g: i64, h: i64) { }",
    "fn f<T, T>(x: T) { }",
    "fn f<'a, 'a>() { }",
    "fn f<1>() { }",
    "thread fn f() { }",
    "async fn f();",
    "iface I { fn f(a: i64) -> bool; }",
    "class Holder { fn get(self) -> i64 { ret 1; } }",
    "fn f() { var x = |a: i64| a + 1; }",
    "fn f() -> std::map::Map<i64, i64> { ret m; }",
    "fn f(x: std::map::Map<i64, i64>) { }",
    "inl fn f() { }" ,
]

def parse_with_native_declarations(native: bool, source: str):
    """Parse `source` with the native declaration parser on or off."""
    original = accel.parse_function_decl_at
    original_program = accel.parse_program_tokens
    if not native:
        accel.parse_function_decl_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        return ("ok", canonical(Parser(tokenize(source)).parse()))
    except ProteaError as error:
        return ("error", error.message, error.code)
    finally:
        accel.parse_function_decl_at = original  # type: ignore[assignment]
        accel.parse_program_tokens = original_program  # type: ignore[assignment]


class NativeDeclarationParityTests(unittest.TestCase):
    """The native function declaration parser must match Python."""

    def test_declaration_forms_match_the_python_reference(self):
        if accel.parse_function_decl_at is None:
            self.skipTest("the native declaration parser is not built yet")
        for source in DECLARATION_SNIPPETS:
            self.assertEqual(
                parse_with_native_declarations(True, source),
                parse_with_native_declarations(False, source),
                source,
            )

    def test_the_parser_uses_the_native_declaration_parser(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original = accel.parse_function_decl_at

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_function_decl_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("fn main() -> i64 { ret 1; }")).parse()
        finally:
            accel.parse_function_decl_at = original  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)

    def test_declarations_match_on_the_corpus(self):
        if accel.parse_function_decl_at is None:
            self.skipTest("the native declaration parser is not built yet")
        for path in corpus():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                parse_with_native_declarations(True, text),
                parse_with_native_declarations(False, text),
                str(path),
            )



# Sources for the native attribute parsers: markers with and without values,
# the repeatable rule, `@cfg` predicates, the parameterised `@route` form with
# its positional and named arguments, and `@derive`/`@repr(C)`.
ATTRIBUTE_SNIPPETS = [
    "@unused fn f() { }",
    "@inline fn f() { }",
    "@inline(always) fn f() { }",
    "@inline(never) fn f() { }",
    "@inline(sometimes) fn f() { }",
    "@unused(unused) fn f() { }",
    "@nonnull fn f() -> i64 { ret 1; }",
    "@unused @unused fn f() { }",
    "@nonnull @nonnull fn f() -> i64 { ret 1; }",
    "@bogus fn f() { }",
    "@cfg(debug) fn f() { }",
    "@cfg(all(unix, feature = \"x\")) fn f() { }",
    "@cfg(any(not(windows), true)) @unused fn f() { }",
    "@route(method: \"POST\", path: \"/x\") fn f() { }",
    "@route(\"POST\", \"/x\") fn f() { }",
    "@route(path: \"/x\") fn f() { }",
    "@route() fn f() { }",
    "@route(bad: \"x\") fn f() { }",
    "@route(method: 1, path: \"/x\") fn f() { }",
    "@route(method: \"GET\", method: \"POST\", path: \"/x\") fn f() { }",
    "@derive(Debug) type P { x: i64 }",
    "@derive() type P { x: i64 }",
    "@repr(C) type P { x: i64 }",
    "@repr(C) @repr(C) type P { x: i64 }",
    "@unused type P { x: i64 }",
    "@nonnull type P { x: i64 }",
    "class H { @nonnull fn g() -> i64 { ret 1; } }",
    "class H { @inline(always) fn g() { } }",
    "class H { @inline(sometimes) fn g() { } }",
    "class H { @cfg(debug) fn g() { } }",
]


def parse_with_native_attributes(native: bool, source: str):
    """Parse `source` with the native attribute parsers on or off."""
    original_item = accel.parse_item_attributes_at
    original_function = accel.parse_function_attributes_at
    original_program = accel.parse_program_tokens
    if not native:
        accel.parse_item_attributes_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_function_attributes_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        return ("ok", canonical(Parser(tokenize(source)).parse()))
    except ProteaError as error:
        return ("error", error.message, error.code)
    finally:
        accel.parse_item_attributes_at = original_item  # type: ignore[assignment]
        accel.parse_function_attributes_at = original_function  # type: ignore[assignment]
        accel.parse_program_tokens = original_program  # type: ignore[assignment]


class NativeAttributeParityTests(unittest.TestCase):
    """The native attribute parsers must match Python."""

    def test_attribute_forms_match_the_python_reference(self):
        if accel.parse_item_attributes_at is None:
            self.skipTest("the native attribute parser is not built yet")
        for source in ATTRIBUTE_SNIPPETS:
            self.assertEqual(
                parse_with_native_attributes(True, source),
                parse_with_native_attributes(False, source),
                source,
            )

    def test_the_parser_uses_the_native_attribute_parser(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original = accel.parse_item_attributes_at

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_item_attributes_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("@unused fn f() { }")).parse()
        finally:
            accel.parse_item_attributes_at = original  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)

    def test_attributes_match_on_the_corpus(self):
        if accel.parse_item_attributes_at is None:
            self.skipTest("the native attribute parser is not built yet")
        for path in corpus():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                parse_with_native_attributes(True, text),
                parse_with_native_attributes(False, text),
                str(path),
            )



# Sources for the native `type` and `enum` declarations: plain and grouped
# fields, visibilities, aliases, and the errors each form raises.
TYPE_SNIPPETS = [
    "type P { x: i64, y: bool }",
    "type P { x: i64; y: bool; }",
    "type P { pub x: i64, y: bool }",
    "type P { pub { x: i64, y: bool } prot { z: u8 } }",
    "type P { prot { z: u8 }, w: f64 }",
    "type Alias = i64;",
    "type Str = &str;",
    "type Pair = (i64, bool);",
    "type Pair = (i64);",
    "type P { }",
    "type P { x: i64, x: bool }",
    "type P { x: void }",
    "type P { x: i64 } type P { y: i64 }",
    "type Nodes = Node[];",
    "enum E { A, B }",
    "enum E { A; B, }",
    "enum E { A, A }",
    "enum E { }",
    "enum E { A(i64) }",
    "enum E { A, B } fn f(e: E) -> E { ret e; }",
]


def parse_with_native_type_decls(native: bool, source: str):
    """Parse `source` with the native type and enum parsers on or off."""
    original_type = accel.parse_type_decl_at
    original_enum = accel.parse_enum_decl_at
    original_program = accel.parse_program_tokens
    if not native:
        accel.parse_type_decl_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_enum_decl_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        return ("ok", canonical(Parser(tokenize(source)).parse()))
    except ProteaError as error:
        return ("error", error.message, error.code)
    finally:
        accel.parse_type_decl_at = original_type  # type: ignore[assignment]
        accel.parse_enum_decl_at = original_enum  # type: ignore[assignment]
        accel.parse_program_tokens = original_program  # type: ignore[assignment]


class NativeTypeDeclarationParityTests(unittest.TestCase):
    """The native `type` and `enum` parsers must match Python."""

    def test_type_forms_match_the_python_reference(self):
        if accel.parse_type_decl_at is None:
            self.skipTest("the native type declaration parser is not built yet")
        for source in TYPE_SNIPPETS:
            self.assertEqual(
                parse_with_native_type_decls(True, source),
                parse_with_native_type_decls(False, source),
                source,
            )

    def test_the_parser_uses_the_native_type_declaration_parser(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original = accel.parse_type_decl_at

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_type_decl_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("type P { x: i64 }")).parse()
        finally:
            accel.parse_type_decl_at = original  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)

    def test_type_declarations_match_on_the_corpus(self):
        if accel.parse_type_decl_at is None:
            self.skipTest("the native type declaration parser is not built yet")
        for path in corpus():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                parse_with_native_type_decls(True, text),
                parse_with_native_type_decls(False, text),
                str(path),
            )



# Sources for the native `iface` and `class`/`impl` blocks.
IFACE_TRAIT_SNIPPETS = [
    "iface Foo { pub fn bar(x: i64) -> i64; prot fn baz(); }",
    "iface Empty { }",
    "class Foo { pub fn get(self: Foo) -> i64 { ret 0; } }",
    "class Foo: Trait { fn m(self: Foo); }",
    "class Foo { pub fn a() { } prot fn b() { } fn c() { } }",
    "impl Foo { fn m(self: Foo) -> Foo { ret self; } }",
    "pub iface Foo { fn x(); }",
    "pub class Foo { fn x() { } }",
    "@unused iface Foo { fn x(); }",
]


def parse_with_native_iface_trait(native: bool, source: str):
    original_iface = accel.parse_iface_decl_at
    original_trait = accel.parse_trait_block_at
    original_program = accel.parse_program_tokens
    if not native:
        accel.parse_iface_decl_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_trait_block_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        return ("ok", canonical(Parser(tokenize(source)).parse()))
    except ProteaError as error:
        return ("error", error.message, error.code)
    finally:
        accel.parse_iface_decl_at = original_iface  # type: ignore[assignment]
        accel.parse_trait_block_at = original_trait  # type: ignore[assignment]
        accel.parse_program_tokens = original_program  # type: ignore[assignment]


class NativeInterfaceTraitParityTests(unittest.TestCase):
    """The native `iface` and `class`/`impl` parsers must match Python."""

    def test_iface_and_trait_forms_match_the_python_reference(self):
        if accel.parse_iface_decl_at is None:
            self.skipTest("the native iface parser is not built yet")
        for source in IFACE_TRAIT_SNIPPETS:
            self.assertEqual(
                parse_with_native_iface_trait(True, source),
                parse_with_native_iface_trait(False, source),
                source,
            )

    def test_the_parser_uses_the_native_iface_parser(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original = accel.parse_iface_decl_at

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_iface_decl_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("iface Foo { fn bar(); }")).parse()
        finally:
            accel.parse_iface_decl_at = original  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)

    def test_the_parser_uses_the_native_trait_parser(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original = accel.parse_trait_block_at

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_trait_block_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("class Foo { fn bar() { } }")).parse()
        finally:
            accel.parse_trait_block_at = original  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)

    def test_iface_and_trait_declarations_match_on_the_corpus(self):
        if accel.parse_iface_decl_at is None:
            self.skipTest("the native iface parser is not built yet")
        for path in corpus():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                parse_with_native_iface_trait(True, text),
                parse_with_native_iface_trait(False, text),
                str(path),
            )



class NativeExpressionParityTests(unittest.TestCase):
    """The native expression parser must build the same tree as Python."""

    def _parse(self, path: Path) -> object:
        tree = Parser(tokenize(path.read_text(encoding="utf-8")), path=path).parse()
        return canonical(tree)

    def test_match_and_if_expressions_match_the_python_parser(self):
        """`match`/`if` expressions, patterns and member `<` forms."""
        if not hasattr(accel, "parse_expr_at"):
            self.skipTest("the native expression parser is not built yet")
        for source in EXPRESSION_SNIPPETS:
            self.assertEqual(
                parse_with_native_expressions(True, source),
                parse_with_native_expressions(False, source),
                source,
            )

    def test_literal_escapes_match_the_python_parser(self):
        if not hasattr(accel, "parse_expr_at"):
            self.skipTest("the native expression parser is not built yet")
        for source in (
            'fn main() { var s = "\\d\\z\\8"; }',
            'fn main() { var s = "a\\tb\\n"; }',
            'fn main() { var b = b"\\d\\z\\x41"; }',
            'fn main() { var r = r#"raw \\q"#; }',
        ):
            self.assertEqual(
                parse_with_native_expressions(True, source),
                parse_with_native_expressions(False, source),
                source,
            )

    def test_the_native_expression_parser_matches_python_on_the_corpus(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        if not hasattr(accel, "parse_expr_at"):
            self.skipTest("the native expression parser is not built yet")
        original = accel.parse_program_tokens
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            python_trees = {
                path: canonical(
                    Parser(tokenize(path.read_text(encoding="utf-8")), path=path).parse()
                )
                for path in corpus()
            }
        finally:
            accel.parse_program_tokens = original  # type: ignore[assignment]
        for path, python_tree in python_trees.items():
            native_tree = self._parse(path)
            self.assertEqual(native_tree, python_tree, str(path))


class NativeLambdaParityTests(unittest.TestCase):
    """The native `_parse_lambda` must match the Python reference."""

    SNIPPETS = [
        "|| 1",
        "|x: i64| x + 1",
        "|a: i64, b: u8| -> i64 { ret a; }",
        "|| { 1 }",
        "|x: i64| -> i64, i64 x",
        "|x: i64[4]| x",
        "|x: void| x",
        "|x| x",
        "|x: i64 y",
        "||",
        "|a: i64, | a",
        "|| /x/",
    ]

    def _parse(self, native: bool, source: str):
        original = accel.parse_lambda_at
        if not native:
            accel.parse_lambda_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            parser = Parser(tokenize(source))
            try:
                node = parser._parse_lambda()
                return (
                    "ok",
                    canonical(node),
                    parser.i,
                    parser.lambda_id,
                    canonical(parser.generated_functions),
                    parser.saw_regex_literal,
                )
            except ProteaError as error:
                return ("error", str(error), error.code)
        finally:
            accel.parse_lambda_at = original  # type: ignore[assignment]

    def test_lambda_forms_match_the_python_reference(self):
        if accel.parse_lambda_at is None:
            self.skipTest("the native lambda parser is not built yet")
        for source in self.SNIPPETS:
            self.assertEqual(
                self._parse(True, source),
                self._parse(False, source),
                source,
            )

    def test_the_parser_uses_the_native_lambda_parser(self):
        if accel.parse_lambda_at is None:
            self.skipTest("the native lambda parser is not built yet")
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original_lambda = accel.parse_lambda_at

        def record(*args, **kwargs):
            result = original_lambda(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_lambda_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("|| 1"))._parse_lambda(empty=True)
        finally:
            accel.parse_lambda_at = original_lambda  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)
        source = "var g = || 1;"
        original_program = accel.parse_program_tokens
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            python_tree = canonical(Parser(tokenize(source)).parse())
        finally:
            accel.parse_program_tokens = original_program  # type: ignore[assignment]
        native_tree = canonical(Parser(tokenize(source)).parse())
        self.assertEqual(native_tree, python_tree)


# Sources for the native program helpers: `use` forms, `extern fn`, module
# constants and globals, inline modules and derives.
PROGRAM_HELPER_SNIPPETS = [
    "use std::io;",
    "use std::io::{read, write as w};",
    "use std::fs::{a::{b, c}, d};",
    "use std::io::*;",
    "use std::io as io;",
    'use "lib/math.p";',
    'use "lib/math.p" as m;',
    'use "lib/math.p" { double, LIMIT };',
    'use "lib/native.asm";',
    'use "lib/native.asm" { fn add(a: i64, b: i64) -> i64; var counter: i64; let limit: u32; const max: i64; }',
    'extern "C" fn puts(s: *u8) -> i64;',
    "extern fn plain(a: u8) -> void;",
    "const A: i64 = 1;",
    "pub const { A: i64 = 1; B: bool = true, }",
    "var g: i64 = 1;",
    "pub let x = 2;",
    "prot var { a: i64 = 1, b = 2 }",
    "mod foo { fn f() -> i64 { ret 1; } }",
    "mod foo { mod bar { fn baz() -> i64 { ret 2; } } }",
    "mod foo { type P { x: i64 } fn make() -> P { ret P { x: 1 }; } }",
    "@derive(PartialEq, Eq) type P { x: i64 }",
    "@derive(Json) type P { x: i64 }",
    "@derive(Json) type P { x: i64 } @derive(Json) type P { x: i64 }",
    "@derive(Nope) type P { x: i64 }",
]

PROGRAM_HELPER_FUNCTIONS = (
    "parse_use_imports_at",
    "parse_extern_decl_at",
    "parse_module_consts_at",
    "parse_module_globals_at",
    "merge_inline_module",
    "derive_impl",
    "parse_inline_module_body_at",
)


def parse_with_native_program_helpers(native: bool, source: str):
    """Parse `source` with the native program helpers on or off."""
    originals = {name: getattr(accel, name) for name in PROGRAM_HELPER_FUNCTIONS}
    original_program = accel.parse_program_tokens
    if not native:
        for name in PROGRAM_HELPER_FUNCTIONS:
            setattr(accel, name, lambda *args, **kwargs: None)
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        return ("ok", canonical(Parser(tokenize(source)).parse()))
    except ProteaError as error:
        return ("error", error.message, error.code)
    finally:
        for name, original in originals.items():
            setattr(accel, name, original)
        accel.parse_program_tokens = original_program  # type: ignore[assignment]


class NativeProgramHelperParityTests(unittest.TestCase):
    """The native program helpers must match the Python reference."""

    def test_program_helper_forms_match_the_python_reference(self):
        if accel.parse_module_globals_at is None:
            self.skipTest("the native program helpers are not built yet")
        for source in PROGRAM_HELPER_SNIPPETS:
            self.assertEqual(
                parse_with_native_program_helpers(True, source),
                parse_with_native_program_helpers(False, source),
                source,
            )

    def test_program_helpers_match_on_the_corpus(self):
        if accel.parse_module_globals_at is None:
            self.skipTest("the native program helpers are not built yet")
        for path in corpus():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                parse_with_native_program_helpers(True, text),
                parse_with_native_program_helpers(False, text),
                str(path),
            )

    def test_the_parser_uses_the_native_program_helpers(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: dict[str, int] = {name: 0 for name in PROGRAM_HELPER_FUNCTIONS}
        originals = {name: getattr(accel, name) for name in PROGRAM_HELPER_FUNCTIONS}
        for name, original in originals.items():
            def record(*args, _original=original, _name=name, **kwargs):
                result = _original(*args, **kwargs)
                if result is not None and result is not False:
                    hits[_name] += 1
                return result

            setattr(accel, name, record)
        source = "\n".join(
            [
                "use std::io;",
                'extern "C" fn ext(a: u8) -> void;',
                "const K: i64 = 1;",
                "var g: i64 = 1;",
                "mod foo { fn f() -> i64 { ret 1; } }",
                "@derive(PartialEq) type D { x: i64 }",
            ]
        )
        try:
            Parser(tokenize(source)).parse()
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)
        for name, count in hits.items():
            self.assertGreater(count, 0, name)


class NativeTemplateParityTests(unittest.TestCase):
    """The native mustache renderer must match the Python reference."""

    CONTEXT = {
        "type": "Person",
        "fields": [
            {
                "name": "age",
                "index": 0,
                "type": "i64",
                "kind": "int",
                "comma": False,
                "is_number": True,
                "number_type": "i64",
                "writer": "push_i64",
                "reader": "i64_at",
                "write_expr": "self.age",
                "read_cast": "",
            },
            {
                "name": "name",
                "index": 1,
                "type": "String",
                "kind": "string",
                "comma": True,
                "is_string": True,
            },
            {
                "name": "child",
                "index": 2,
                "type": "Child",
                "kind": "nested",
                "comma": True,
                "is_nested": True,
            },
        ],
        "eq_expr": "self.age == other.age && self.name == other.name",
    }

    def test_render_template_matches_the_python_reference(self):
        if accel.render_template is None:
            self.skipTest("the native template renderer is not built yet")
        from protea import attributes

        for path in (
            ROOT / "stdlib" / "std" / "json" / "templates" / "json.p",
            ROOT / "stdlib" / "std" / "bincode" / "templates" / "bincode.p",
        ):
            native = accel.render_template(str(path), self.CONTEXT)
            python = attributes._render(attributes._compiled_template(str(path)), self.CONTEXT)
            self.assertEqual(native, python, str(path))


class NativeIdentParityTests(unittest.TestCase):
    """The native identifier parser must match `Parser.ident`."""

    SNIPPETS = [
        ("foo", False),
        ("await", False),
        ("await", True),
        ("1", False),
        ("+", False),
        ("foo bar", False),
    ]

    def _parse(self, native: bool, source: str, allow_await: bool):
        original = accel.ident_at
        if not native:
            accel.ident_at = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            parser = Parser(tokenize(source), allow_await_identifier=allow_await)
            try:
                return ("ok", parser.ident(), parser.i)
            except ProteaError as error:
                return ("error", str(error), error.code)
        finally:
            accel.ident_at = original  # type: ignore[assignment]

    def test_ident_forms_match_the_python_reference(self):
        if accel.ident_at is None:
            self.skipTest("the native identifier parser is not built yet")
        for source, allow_await in self.SNIPPETS:
            self.assertEqual(
                self._parse(True, source, allow_await),
                self._parse(False, source, allow_await),
                f"{source!r} allow={allow_await}",
            )

    def test_the_parser_uses_the_native_ident_parser(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: list[int] = []
        original = accel.ident_at

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.ident_at = record  # type: ignore[assignment]
        try:
            Parser(tokenize("foo")).ident()
        finally:
            accel.ident_at = original  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)


class NativeSignatureParityTests(unittest.TestCase):
    """The native lifetime, parameter and return-type helpers must match Python."""

    HELPERS = ("parse_lifetime_params_at", "parse_params_at", "parse_return_type_at")
    LIFETIME_SNIPPETS = ["<'a, 'b>", "<>", "<T>", "<'a, 'a>", "<'a 'b>", "<'a,>"]
    PARAM_SNIPPETS = [
        "()",
        "(a: i64)",
        "(a: i64, b: u8[])",
        "(a: i64, b: bool, c: char, d: u8, e: u16, f: u32)",
        "(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64, g: i64)",
        "(_: i64)",
        "(x: i64[4])",
        "(x: void)",
        "(x)",
        "(a: i64, )",
    ]
    RETURN_SNIPPETS = [
        ("i64", "infer", False),
        ("-> i64", "infer", False),
        ("-> void", "infer", False),
        ("-> (i64, error)", "infer", False),
        ("-> i64, i64", "infer", False),
        ("-> i64, i64", "infer", True),
        ("-> i64[4]", "infer", False),
        ("-> (error, i64)", "infer", False),
        ("-> &str, i64", "infer", True),
    ]

    def _run(self, native: bool, kind: str, snippet: str, *args):
        originals = {name: getattr(accel, name) for name in self.HELPERS}
        if not native:
            for name in originals:
                setattr(accel, name, lambda *a, **k: None)
        try:
            parser = Parser(tokenize(snippet))
            try:
                if kind == "lifetimes":
                    return ("ok", parser._parse_lifetime_params(), parser.i)
                if kind == "params":
                    return (
                        "ok",
                        [(name, type_name(typ)) for name, typ in parser.parse_params()],
                        parser.i,
                    )
                default, allow_bare_multi = args
                result = parser.parse_return_type(default, allow_bare_multi)
                text = result if isinstance(result, str) else type_name(result)
                return ("ok", text, parser.i)
            except ProteaError as error:
                return ("error", str(error), error.code)
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)

    def test_signature_helpers_match_the_python_reference(self):
        if accel.parse_params_at is None:
            self.skipTest("the native signature helpers are not built yet")
        for source in self.LIFETIME_SNIPPETS:
            self.assertEqual(
                self._run(True, "lifetimes", source),
                self._run(False, "lifetimes", source),
                source,
            )
        for source in self.PARAM_SNIPPETS:
            self.assertEqual(
                self._run(True, "params", source),
                self._run(False, "params", source),
                source,
            )
        for source, default, allow_bare_multi in self.RETURN_SNIPPETS:
            self.assertEqual(
                self._run(True, "return", source, default, allow_bare_multi),
                self._run(False, "return", source, default, allow_bare_multi),
                f"{source} bare={allow_bare_multi}",
            )

    def test_the_parser_uses_the_native_signature_helpers(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        source = "extern fn f<'a>(x: i64) -> i64;"
        hits: list[int] = []
        original_extern = accel.parse_extern_decl_at

        def record(*args, **kwargs):
            result = original_extern(*args, **kwargs)
            if result is not None:
                hits.append(1)
            return result

        accel.parse_extern_decl_at = record  # type: ignore[assignment]
        try:
            native_tree = canonical(Parser(tokenize(source)).parse())
        finally:
            accel.parse_extern_decl_at = original_extern  # type: ignore[assignment]
        self.assertGreater(len(hits), 0)
        original_program = accel.parse_program_tokens
        accel.parse_program_tokens = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            python_tree = canonical(Parser(tokenize(source)).parse())
        finally:
            accel.parse_program_tokens = original_program  # type: ignore[assignment]
        self.assertEqual(native_tree, python_tree)


class NativeGenericAliasCfgParityTests(unittest.TestCase):
    """The native generic, alias-target and cfg helpers must match Python."""

    HELPERS = ("parse_generic_params_at", "parse_type_alias_target_at", "parse_cfg_expression_at")
    GENERIC_SNIPPETS = ["<>", "not <", "<T, U, 'a>", "<T, T>", "<'a, 'a>", "<1>", "<T U>", "<T,>"]
    ALIAS_SNIPPETS = ["i64", "u8[]", "i64[4]", "(i64, u8)", "(i64)", "(i64, error)", "()", "(i64, u8"]
    CFG_CASES = [
        ("true", ()),
        ("false", ()),
        ("linux", ()),
        ("unknown", ()),
        ("all(unix, linux)", ()),
        ("any(false, true)", ()),
        ("not(false)", ()),
        ("all()", ()),
        ("any()", ()),
        ("all(true,)", ()),
        ('feature = "extra"', ()),
        ('feature = "extra"', ('feature = "extra"',)),
        ('target_os = "linux"', ()),
        ('target_os = "win"', ()),
        ("custom", ("custom",)),
        ("1", ()),
        ("all(", ()),
        ("not(true", ()),
        ("feature = 1", ()),
    ]

    def _run(self, native: bool, kind: str, source: str, specs=()):
        originals = {name: getattr(accel, name) for name in self.HELPERS}
        if not native:
            for name in originals:
                setattr(accel, name, lambda *a, **k: None)
        try:
            parser = Parser(tokenize(source), cfg=CfgContext.from_specs(list(specs)))
            try:
                if kind == "generic":
                    return ("ok", parser._parse_generic_params(), parser.i)
                if kind == "alias":
                    result = parser._parse_type_alias_target()
                    text = result if isinstance(result, str) else type_name(result)
                    return ("ok", text, parser.i)
                return ("ok", parser._parse_cfg_expression(), parser.i)
            except ProteaError as error:
                return ("error", str(error), error.code)
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)

    def test_generic_alias_and_cfg_helpers_match_the_python_reference(self):
        if accel.parse_generic_params_at is None:
            self.skipTest("the native helpers are not built yet")
        for source in self.GENERIC_SNIPPETS:
            self.assertEqual(
                self._run(True, "generic", source),
                self._run(False, "generic", source),
                source,
            )
        for source in self.ALIAS_SNIPPETS:
            self.assertEqual(
                self._run(True, "alias", source),
                self._run(False, "alias", source),
                source,
            )
        for source, specs in self.CFG_CASES:
            self.assertEqual(
                self._run(True, "cfg", source, specs),
                self._run(False, "cfg", source, specs),
                f"{source} specs={specs}",
            )

    def test_the_python_fallbacks_use_the_native_helpers(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: dict[str, int] = {name: 0 for name in self.HELPERS}
        originals = {name: getattr(accel, name) for name in self.HELPERS}
        outer = ("parse_type_decl_at", "parse_function_decl_at", "parse_item_attributes_at")
        outer_originals = {name: getattr(accel, name) for name in outer}
        original_program = accel.parse_program_tokens
        for name, original in originals.items():
            def record(*args, _original=original, _name=name, **kwargs):
                result = _original(*args, **kwargs)
                if result is not None:
                    hits[_name] += 1
                return result

            setattr(accel, name, record)
        for name in outer:
            setattr(accel, name, lambda *a, **k: None)
        accel.parse_program_tokens = lambda *a, **k: None
        try:
            Parser(tokenize("type A = i64; @cfg(true) fn f<T>() {}")).parse()
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)
            for name, original in outer_originals.items():
                setattr(accel, name, original)
            accel.parse_program_tokens = original_program
        for name, count in hits.items():
            self.assertGreater(count, 0, name)


class NativeImportHelperParityTests(unittest.TestCase):
    """The native import path, tree, flatten and asm helpers match Python."""

    HELPERS = (
        "parse_import_path_at",
        "parse_import_selection_at",
        "flatten_import_selection_at",
        "parse_asm_symbol_declarations_at",
    )
    PATH_SNIPPETS = ['"math.p"', '"foo.txt"', '"native.asm"', '"native.s"', "std::io", "std::io::{", "1"]
    SELECTION_SNIPPETS = [
        "{a, b}",
        "{a as x, b::{c, d}}",
        "{a::{b as c}, d}",
        "{a,}",
        "{}",
        "{a",
        "{a::{b} as c}",
    ]
    ASM_SNIPPETS = [
        "{ fn putchar(c: i32) -> i32; var counter: i64; const flag: bool; }",
        '{ extern "C" fn abs(x: i64) -> i64; }',
        "{}",
        "not a block",
        '{ extern "bad" fn f(); }',
        "{ var x: f32; }",
        "{ fn f() as x; }",
        "{ type X }",
    ]

    def _disable(self, names, disabled: bool):
        originals = {name: getattr(accel, name) for name in names}
        if disabled:
            for name in names:
                setattr(accel, name, lambda *a, **k: None)
        return originals

    def _run(self, native: bool, kind: str, source: str, *args):
        originals = self._disable(self.HELPERS, not native)
        try:
            parser = Parser(tokenize(source))
            try:
                if kind == "path":
                    return ("ok", parser._parse_import_path(), parser.i)
                if kind == "selection":
                    result = parser._parse_import_selection()
                    return ("ok", canonical(result), parser.i)
                if kind == "flatten":
                    base, allow_nested = args
                    result = parser._flatten_import_selection(
                        base, parser._parse_import_selection(), allow_nested=allow_nested
                    )
                    return ("ok", canonical(result), parser.i)
                result = parser._parse_asm_symbol_declarations()
                return ("ok", canonical(result), parser.i)
            except ProteaError as error:
                return ("error", str(error), error.code)
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)

    def test_import_helpers_match_the_python_reference(self):
        if accel.parse_import_path_at is None:
            self.skipTest("the native import helpers are not built yet")
        for source in self.PATH_SNIPPETS:
            self.assertEqual(
                self._run(True, "path", source),
                self._run(False, "path", source),
                source,
            )
        for source in self.SELECTION_SNIPPETS:
            self.assertEqual(
                self._run(True, "selection", source),
                self._run(False, "selection", source),
                source,
            )
        for source in ["{a, b::{c, d}}", "{a::b, c}"]:
            for allow_nested in (True, False):
                self.assertEqual(
                    self._run(True, "flatten", source, "std::io", allow_nested),
                    self._run(False, "flatten", source, "std::io", allow_nested),
                    f"{source} nested={allow_nested}",
                )
        for source in self.ASM_SNIPPETS:
            self.assertEqual(
                self._run(True, "asm", source),
                self._run(False, "asm", source),
                source,
            )

    def test_the_use_fallback_uses_the_native_import_helpers(self):
        if accel.create_parser_cursor([("ID", "x", 1, 1)]) is None:
            self.skipTest("the native cursor is not built yet")
        hits: dict[str, int] = {name: 0 for name in self.HELPERS}
        originals = {name: getattr(accel, name) for name in self.HELPERS}
        original_use = accel.parse_use_imports_at
        original_program = accel.parse_program_tokens
        for name, original in originals.items():
            def record(*args, _original=original, _name=name, **kwargs):
                result = _original(*args, **kwargs)
                if result is not None:
                    hits[_name] += 1
                return result

            setattr(accel, name, record)
        accel.parse_use_imports_at = lambda *a, **k: None
        accel.parse_program_tokens = lambda *a, **k: None
        try:
            Parser(tokenize('use std::io::{read, write};\nuse "native.asm" { fn f(); };')).parse()
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)
            accel.parse_use_imports_at = original_use
            accel.parse_program_tokens = original_program
        for name, count in hits.items():
            self.assertGreater(count, 0, name)


class NativeInlineRewriteParityTests(unittest.TestCase):
    """The native inline-module type/AST rewriters match Python."""

    def _helpers(self, disabled: bool):
        names = ("rewrite_inline_type_at", "rewrite_inline_ast_at")
        originals = {name: getattr(accel, name) for name in names}
        if disabled:
            for name in names:
                setattr(accel, name, lambda *args, **kwargs: None)
        return originals

    @staticmethod
    def _describe_type(value):
        from protea import typesys

        if isinstance(value, str):
            return str(value)
        if isinstance(value, typesys.ArrayType):
            return ("Array", NativeInlineRewriteParityTests._describe_type(value.element), value.count)
        if isinstance(value, typesys.DynamicArrayType):
            return ("Dynamic", NativeInlineRewriteParityTests._describe_type(value.element), value.growth)
        if isinstance(value, typesys.SliceType):
            return (
                "Slice",
                NativeInlineRewriteParityTests._describe_type(value.element),
                value.mutable,
                value.step,
            )
        if isinstance(value, typesys.RangeType):
            return ("Range", NativeInlineRewriteParityTests._describe_type(value.element))
        if isinstance(value, typesys.MultiReturnType):
            return (
                "Multi",
                tuple(NativeInlineRewriteParityTests._describe_type(item) for item in value.items),
            )
        if isinstance(value, typesys.FunctionType):
            return (
                "Fn",
                tuple(NativeInlineRewriteParityTests._describe_type(item) for item in value.params),
                NativeInlineRewriteParityTests._describe_type(value.ret),
                value.thread_entry,
            )
        return repr(value)

    def test_inline_rewriters_match_the_python_reference(self):
        if accel.rewrite_inline_type_at is None:
            self.skipTest("the native inline rewriters are not built yet")
        from copy import deepcopy
        from protea import typesys

        names = {"P": "p__P", "T": "p__T", "f": "p__f", "g": "p__g"}
        types = {"P": "p__P", "T": "p__T"}
        type_values = [
            "P",
            "*P",
            "&mut P",
            "P[]",
            "i64",
            typesys.ArrayType("P", 4),
            typesys.DynamicArrayType("*P", "fixed"),
            typesys.SliceType("P", True, 2),
            typesys.RangeType("P"),
            typesys.MultiReturnType(("P", "T")),
            typesys.FunctionType(("P", "T"), "T"),
        ]
        parser = Parser(tokenize(""))
        for value in type_values:
            originals = self._helpers(False)
            try:
                native = parser._rewrite_inline_type(value, names)
            finally:
                for name, original in originals.items():
                    setattr(accel, name, original)
            originals = self._helpers(True)
            try:
                python = parser._rewrite_inline_type(value, names)
            finally:
                for name, original in originals.items():
                    setattr(accel, name, original)
            self.assertEqual(
                self._describe_type(native),
                self._describe_type(python),
                self._describe_type(value),
            )

        ast = {
            "kind": "fn",
            "name": "f",
            "type": "P",
            "target": "T",
            "_type": "P",
            "body": [
                {
                    "kind": "call",
                    "name": "f",
                    "args": [
                        {"kind": "fn_ref", "name": "g"},
                        {"kind": "struct_lit", "name": "P", "fields": []},
                    ],
                }
            ],
        }
        originals = self._helpers(False)
        try:
            native = deepcopy(ast)
            parser._rewrite_inline_ast(native, names, types)
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)
        originals = self._helpers(True)
        try:
            python = deepcopy(ast)
            parser._rewrite_inline_ast(python, names, types)
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)
        self.assertEqual(canonical(native), canonical(python))

    def test_the_inline_fallback_uses_the_native_rewriters(self):
        if accel.rewrite_inline_type_at is None:
            self.skipTest("the native inline rewriters are not built yet")
        hits = {"rewrite_inline_type_at": 0, "rewrite_inline_ast_at": 0}
        originals = {name: getattr(accel, name) for name in hits}
        original_merge = accel.merge_inline_module
        for name, original in originals.items():
            def record(*args, _original=original, _name=name, **kwargs):
                result = _original(*args, **kwargs)
                if result is not None:
                    hits[_name] += 1
                return result

            setattr(accel, name, record)
        accel.merge_inline_module = lambda *a, **k: False
        try:
            Parser(
                tokenize("mod foo { type P { x: i64 } fn make() -> P { ret P { x: 1 }; } }")
            ).parse()
        finally:
            for name, original in originals.items():
                setattr(accel, name, original)
            accel.merge_inline_module = original_merge
        self.assertGreater(hits["rewrite_inline_type_at"], 0)
        self.assertGreater(hits["rewrite_inline_ast_at"], 0)
