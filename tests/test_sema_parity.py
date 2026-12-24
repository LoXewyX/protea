"""Parity oracle for the first native semantic-analyzer helpers."""

from __future__ import annotations

import unittest

from protea import accel, sema
from protea.lexer import tokenize
from protea.parser import Parser
from tools.ast_schema import corpus

HELPERS = (
    "sema_parse_braced_format",
    "sema_is_array_new_name",
    "sema_is_map_get_name",
    "sema_is_lvalue",
    "sema_is_map_initializer",
    "sema_is_text_type",
    "sema_rough_expr_type",
    "sema_infer_generic_arguments",
    "sema_check_suffixed_literal",
    "sema_has_unsupported_range_return",
    "sema_unsupported_range_return_position",
    "sema_explicit_lifetimes",
    "sema_wrap_const_i64",
    "sema_const_int",
    "sema_const_bool",
    "sema_call_expressions",
    "sema_move_out_nodes",
    "sema_statements_terminate",
    "sema_statements_have_break",
    "sema_find_returns",
    "sema_is_array_runtime_symbol",
    "sema_is_array_mutating_symbol",
)


class SemaHelperParityTests(unittest.TestCase):
    def _disable(self, disabled: bool):
        originals = {name: getattr(accel, name) for name in HELPERS}
        if disabled:
            for name in HELPERS:
                setattr(accel, name, lambda *args, **kwargs: None)
        return originals

    def _restore(self, originals):
        for name, original in originals.items():
            setattr(accel, name, original)

    def test_statement_helpers_match_python(self):
        ret_a = {"kind": "ret", "marker": "a"}
        ret_b = {"kind": "ret", "marker": "b"}
        ret_c = {"kind": "ret", "marker": "c"}
        statements = [
            [],
            [ret_a],
            [{"kind": "tail", "value": {"kind": "int", "value": 1}}],
            [{"kind": "tail", "value": None}],
            [{"kind": "tail", "values": [ret_b]}],
            [{"kind": "block", "body": [ret_a]}],
            [{"kind": "if", "cond": {}, "yes": [ret_a], "no": [ret_b]}],
            [{"kind": "if", "cond": {}, "yes": [ret_a], "no": []}],
            [{"kind": "while", "cond": {"kind": "bool", "value": True}, "body": [{"kind": "break"}]}],
            [{"kind": "while", "cond": {"kind": "bool", "value": True}, "body": [{"kind": "block", "body": [ret_a]}]}],
            [{"kind": "for", "cond": {"kind": "bool", "value": True}, "body": []}],
            [{"kind": "for", "cond": {"kind": "bool", "value": True}, "body": [ret_a, {"kind": "break"}]}],
            [{"kind": "for_in", "body": [ret_a]}],
            [{"kind": "if", "cond": {}, "yes": [{"kind": "if", "cond": {}, "yes": [{"kind": "break"}], "no": []}], "no": [ret_c]}],
            [{"kind": "while", "cond": {"kind": "bool", "value": True}, "body": [{"kind": "for_in", "body": [{"kind": "break"}]}]}],
        ]
        originals = self._disable(True)
        try:
            for st in statements:
                self.assertEqual(
                    sema._statements_terminate(st),
                    sema._statements_terminate_python(st),
                    st,
                )
                self.assertEqual(
                    sema._statements_have_break(st),
                    sema._statements_have_break_python(st),
                    st,
                )
                self.assertEqual(
                    [item.get("marker") for item in sema._find_returns(st)],
                    [item.get("marker") for item in sema._find_returns_python(st)],
                    st,
                )
        finally:
            self._restore(originals)

    def test_statement_helpers_match_on_the_corpus(self):
        def walk(value, found):
            if isinstance(value, dict):
                for child in value.values():
                    walk(child, found)
            elif isinstance(value, list):
                if value and all(isinstance(item, dict) and "kind" in item for item in value):
                    found.append(value)
                for child in value:
                    walk(child, found)

        for path in corpus():
            tree = Parser(tokenize(path.read_text(encoding="utf-8")), path=path).parse()
            lists: list[list[dict]] = []
            walk(tree, lists)
            originals = self._disable(True)
            try:
                for statements in lists:
                    self.assertEqual(
                        sema._statements_terminate(statements),
                        sema._statements_terminate_python(statements),
                        str(path),
                    )
                    self.assertEqual(
                        sema._statements_have_break(statements),
                        sema._statements_have_break_python(statements),
                        str(path),
                    )
                    self.assertEqual(
                        len(sema._find_returns(statements)),
                        len(sema._find_returns_python(statements)),
                        str(path),
                    )
            finally:
                self._restore(originals)

    def test_braced_format_parsing_matches_python(self):
        dummy = sema.FunctionSemantics.__new__(sema.FunctionSemantics)
        dummy.name = "f"

        def outcome(method, template, label):
            try:
                return ("ok", method(template, label))
            except Exception as error:
                return (type(error).__name__, str(error))

        cases = [
            ("plain", "display::printf"),
            ("a={} b={}", "display::printf"),
            ("{{literal}} {}", "display::printf"),
            ("{1} then {0}", "string::fmt"),
            ("{0} and {0}", "string::fmt"),
            ("{{}}", "string::fmt"),
            ("unclosed {", "string::fmt"),
            ("bad {name}", "string::fmt"),
            ("stray }", "string::fmt"),
            ("{12a}", "string::fmt"),
            ("a{}b{{c}}d{}", "display::printf"),
        ]
        originals = self._disable(True)
        try:
            python_results = [
                outcome(dummy._parse_braced_format_python, template, label)
                for template, label in cases
            ]
        finally:
            self._restore(originals)
        for (template, label), python_result in zip(cases, python_results):
            self.assertEqual(
                outcome(dummy._parse_braced_format, template, label),
                python_result,
                (template, label),
            )

    def test_small_predicates_match_python(self):
        from protea.typesys import DynamicArrayType

        names = [
            "array::new",
            "std::array::new",
            "mod::array::new",
            "x__array__new",
            "x__new",
            "map::get",
            "std::map::get",
            "mod::map::get",
            "x__map__get",
            "hashmap__get",
            "array__new",
        ]
        nodes = [
            {"kind": "var"},
            {"kind": "index"},
            {"kind": "member"},
            {"kind": "unary", "op": "*"},
            {"kind": "unary", "op": "-"},
            {"kind": "call", "name": "map::new"},
            {"kind": "call", "name": "std::map::new_static"},
            {"kind": "call", "name": "mod__map__from_literal"},
            {"kind": "call", "name": "map::keys_json"},
            {"kind": "call", "name": "map::get"},
            {"kind": "call", "name": "not_map::new"},
            {"kind": "call", "name": None},
            {"kind": "int", "value": 1},
        ]
        types = [
            "&str",
            "i8[]",
            DynamicArrayType("i8"),
            DynamicArrayType("u8"),
            DynamicArrayType("bool"),
            "String",
            "i64",
        ]
        originals = self._disable(True)
        try:
            python_names = [
                (
                    sema.FunctionSemantics._is_array_new_name_python(name),
                    sema.FunctionSemantics._is_map_get_name_python(name),
                )
                for name in names
            ]
            python_nodes = [
                (
                    sema.FunctionSemantics.is_lvalue_python(node),
                    sema.FunctionSemantics._is_map_initializer_python(node),
                )
                for node in nodes
            ]
            python_types = [sema.FunctionSemantics._is_text_type_python(typ) for typ in types]
        finally:
            self._restore(originals)
        for name, python_result in zip(names, python_names):
            self.assertEqual(
                (
                    sema.FunctionSemantics._is_array_new_name(name),
                    sema.FunctionSemantics._is_map_get_name(name),
                ),
                python_result,
                name,
            )
        for node, python_result in zip(nodes, python_nodes):
            self.assertEqual(
                (
                    sema.FunctionSemantics.is_lvalue(node),
                    sema.FunctionSemantics._is_map_initializer(node),
                ),
                python_result,
                node,
            )
        for typ, python_result in zip(types, python_types):
            self.assertEqual(
                sema.FunctionSemantics._is_text_type(typ),
                python_result,
                typ,
            )

    def test_rough_expr_type_matches_python(self):
        funcs = {
            "f": {
                "params": [("x", "i32")],
                "ret": "bool",
                "attributes": ["thread_entry"],
            },
        }
        externs = {
            "ext": {"params": [("x", "i64"), ("y", "f32")], "ret": "f64", "attributes": []},
        }
        nodes = [
            {"kind": "fn_ref", "name": "f"},
            {"kind": "fn_ref", "name": "ext"},
            {"kind": "fn_ref", "name": "missing"},
            {"kind": "int", "value": 1},
            {"kind": "float", "value": 1.0},
            {"kind": "bool", "value": True},
            {"kind": "null"},
            {"kind": "char", "value": "a"},
            {"kind": "string", "value": "x"},
            {"kind": "bytes", "value": b"x"},
            {"kind": "call", "name": "assert"},
            {"kind": "call", "name": "print", "_native_lowering": "display"},
            {"kind": "call", "name": "type"},
            {"kind": "call", "name": "len"},
            {"kind": "call", "name": "error"},
            {"kind": "call", "name": "size_of"},
            {"kind": "call", "name": "unreachable"},
            {"kind": "call", "name": "floor_f64"},
            {"kind": "call", "name": "sqrt_f64"},
            {"kind": "call", "name": "fma_f64"},
            {"kind": "call", "name": "popcount"},
            {"kind": "call", "name": "avx_and_i64x4"},
            {"kind": "call", "name": "avx2_cmpeq_mask_i64x4"},
            {"kind": "call", "name": "f"},
            {"kind": "call", "name": "ext"},
            {"kind": "call", "name": "missing"},
            {"kind": "unary", "op": "&", "value": {"kind": "int", "value": 1}},
            {"kind": "unary", "op": "&mut", "value": {"kind": "bool", "value": True}},
            {"kind": "unary", "op": "&raw", "value": {"kind": "int", "value": 1}},
            {"kind": "unary", "op": "*", "value": {"kind": "unary", "op": "&", "value": {"kind": "int", "value": 1}}},
            {"kind": "unary", "op": "*", "value": {"kind": "int", "value": 1}},
            {"kind": "unary", "op": "!", "value": {"kind": "bool", "value": True}},
            {"kind": "unary", "op": "-", "value": {"kind": "int", "value": 1}},
            {"kind": "compare_chain"},
            {"kind": "binary", "op": "==", "left": {}, "right": {}},
            {"kind": "binary", "op": "+", "left": {}, "right": {}},
            {"kind": "postfix"},
            {"kind": "if_expr", "yes": []},
            {"kind": "if_expr", "yes": [{"kind": "tail", "value": {"kind": "float", "value": 1.0}}]},
            {"kind": "match", "arms": [{"block": [{"kind": "tail", "value": {"kind": "bool", "value": True}}]}]},
            {"kind": "match", "arms": [{"block": [{"kind": "tail", "value": {"kind": "int", "value": 1}, "values": [1]}]}]},
            {"kind": "match", "arms": [{"value": {"kind": "char", "value": "x"}}]},
            {"kind": "var", "name": "x"},
            {"kind": "index"},
            {"kind": "unknown"},
        ]
        originals = self._disable(True)
        try:
            python_results = [sema._rough_expr_type_python(node, funcs, externs) for node in nodes]
        finally:
            self._restore(originals)
        for node, python_result in zip(nodes, python_results):
            self.assertEqual(
                sema._rough_expr_type(node, funcs, externs),
                python_result,
                node,
            )

    def test_generic_argument_inference_matches_python(self):
        from protea.typesys import (
            ArrayType,
            DynamicArrayType,
            MultiReturnType,
            RangeType,
            ReferenceType,
            SliceType,
        )

        cases = [
            (["T"], ["i64"], ["T"]),
            (["&mut T"], ["&mut i64"], ["T"]),
            (["&T"], [ReferenceType("&i64", "'a")], ["T"]),
            (["&mut T"], ["&mut " + "i64"], ["T"]),
            (["*T"], ["*u8"], ["T"]),
            (["T[]"], [DynamicArrayType("i32")], ["T"]),
            (["T[]"], ["u8[]"], ["T"]),
            ([DynamicArrayType("T")], [DynamicArrayType("u8")], ["T"]),
            ([ArrayType("T", 4)], [ArrayType("i32", 4)], ["T"]),
            ([SliceType("T")], [SliceType("i16")], ["T"]),
            ([RangeType("T")], [RangeType("u32")], ["T"]),
            ([MultiReturnType(("T", "U"))], [MultiReturnType(("i64", "bool"))], ["T", "U"]),
            (["T", "T"], ["i64", "bool"], ["T"]),
            (["T", "U"], ["i64"], ["T", "U"]),
            (["T"], ["i64", "i32"], ["T"]),
            ([DynamicArrayType("T")], [ArrayType("u8", 2)], ["T"]),
        ]
        originals = self._disable(True)
        try:
            for params, args, type_params in cases:
                self.assertEqual(
                    sema._infer_generic_arguments(params, args, type_params),
                    sema._infer_generic_arguments_python(params, args, type_params),
                )
        finally:
            self._restore(originals)

    def test_suffixed_literal_check_matches_python(self):
        def outcome(check, node, suffix):
            try:
                check(node, suffix, "f")
                return ("ok", None)
            except Exception as error:
                return (type(error).__name__, str(error))

        cases = [
            ({"kind": "int", "value": 127}, "i8"),
            ({"kind": "int", "value": -128}, "i8"),
            ({"kind": "int", "value": 128}, "i8"),
            ({"kind": "int", "value": -129}, "i8"),
            ({"kind": "int", "value": 255}, "u8"),
            ({"kind": "int", "value": 256}, "u8"),
            ({"kind": "int", "value": -1}, "u8"),
            ({"kind": "int", "value": (1 << 64) - 1}, "u64"),
            ({"kind": "int", "value": 1 << 64}, "u64"),
            ({"kind": "int", "value": -(1 << 63)}, "i64"),
            ({"kind": "int", "value": 1 << 63}, "i64"),
            ({"kind": "float", "value": 65504.0}, "f16"),
            ({"kind": "float", "value": 65505.0}, "f16"),
            ({"kind": "float", "value": 3.5e38}, "f32"),
            ({"kind": "float", "value": 1.0}, "f64"),
            ({"kind": "float", "value": float("inf")}, "f64"),
            ({"kind": "float", "value": float("nan")}, "f64"),
        ]
        originals = self._disable(True)
        try:
            python_results = [
                outcome(sema._check_suffixed_literal_python, node, suffix)
                for node, suffix in cases
            ]
        finally:
            self._restore(originals)
        for (node, suffix), python_result in zip(cases, python_results):
            self.assertEqual(
                outcome(sema._check_suffixed_literal, node, suffix),
                python_result,
                (node, suffix),
            )

    def test_type_helpers_match_python(self):
        from protea.typesys import (
            ArrayType,
            DynamicArrayType,
            FunctionType,
            MultiReturnType,
            RangeType,
            ReferenceType,
            SliceType,
        )

        types = [
            "i64",
            RangeType("i64"),
            MultiReturnType(("i64", RangeType("i32"))),
            FunctionType(("i64",), RangeType("i64")),
            FunctionType(("i64", RangeType("i32")), "void"),
            FunctionType((ReferenceType("&i64", "'a"),), "void"),
            ArrayType(RangeType("i64"), 4),
            ArrayType(ReferenceType("&i64", "'b"), 4),
            DynamicArrayType(RangeType("i64")),
            SliceType(RangeType("i64")),
            RangeType(ReferenceType("&i64", "'c")),
            MultiReturnType((ReferenceType("&i64", "'d"), "i64")),
        ]
        originals = self._disable(True)
        try:
            for typ in types:
                self.assertEqual(
                    sema._has_unsupported_range_return(typ),
                    sema._has_unsupported_range_return_python(typ),
                    typ,
                )
                self.assertEqual(
                    sema._unsupported_range_return_position(typ),
                    sema._unsupported_range_return_position_python(typ),
                    typ,
                )
                self.assertEqual(
                    sema._explicit_lifetimes(typ),
                    sema._explicit_lifetimes_python(typ),
                    typ,
                )
        finally:
            self._restore(originals)

    def test_constant_helpers_match_python(self):
        int_node = lambda value: {"kind": "int", "value": value}
        unary = lambda op, value: {"kind": "unary", "op": op, "value": value}
        binary = lambda op, left, right: {"kind": "binary", "op": op, "left": left, "right": right}
        nodes = [
            int_node(0),
            int_node(1),
            int_node(-1),
            int_node(1 << 63),
            int_node((1 << 64) - 1),
            int_node(123456789012345678901234567890),
            unary("-", int_node(5)),
            unary("+", int_node(5)),
            unary("~", int_node(5)),
            unary("!", {"kind": "bool", "value": True}),
            binary("+", int_node(1), int_node(2)),
            binary("-", int_node(1), int_node(2)),
            binary("*", int_node(1 << 40), int_node(1 << 40)),
            binary("/", int_node(-7), int_node(2)),
            binary("%", int_node(-7), int_node(2)),
            binary("/", int_node(-(1 << 63)), int_node(-1)),
            binary("%", int_node(-(1 << 63)), int_node(-1)),
            binary("&", int_node(6), int_node(3)),
            binary("|", int_node(6), int_node(3)),
            binary("^", int_node(6), int_node(3)),
            binary("<<", int_node(1), int_node(70)),
            binary(">>", int_node(-8), int_node(1)),
            binary(">>>", int_node(-1), int_node(1)),
            binary("**", int_node(3), int_node(5)),
            binary("==", int_node(1), int_node(1)),
            binary("<", int_node(1), int_node(2)),
            {"kind": "bool", "value": True},
            {"kind": "bool", "value": False},
            unary("!", {"kind": "bool", "value": False}),
            {"kind": "binary", "op": "&&", "left": {"kind": "bool", "value": False}, "right": binary("==", int_node(1), int_node(2))},
            {"kind": "binary", "op": "||", "left": {"kind": "bool", "value": True}, "right": binary("==", int_node(1), int_node(2))},
            {"kind": "compare_chain", "operands": [int_node(1), int_node(2), int_node(3)], "ops": ["<", "<="]},
            {"kind": "compare_chain", "operands": [int_node(1), int_node(2)], "ops": [">"]},
            {"kind": "unknown"},
        ]
        originals = self._disable(True)
        try:
            for value in (0, 1, -1, 1 << 63, (1 << 64) - 1, 12345678901234567890123, -(1 << 70)):
                self.assertEqual(
                    sema._wrap_const_i64(value),
                    sema._wrap_const_i64_python(value),
                    value,
                )
            for node in nodes:
                self.assertEqual(
                    sema._const_int(node),
                    sema._const_int_python(node),
                    node,
                )
                self.assertEqual(
                    sema._const_bool(node),
                    sema._const_bool_python(node),
                    node,
                )
        finally:
            self._restore(originals)

    def test_tree_generators_match_python(self):
        tree = {
            "kind": "block",
            "body": [
                {"kind": "call", "name": "f", "args": [{"kind": "call", "name": "g"}]},
                {"kind": "var", "name": "x", "_move_out": True},
                {"kind": "var", "name": "y"},
                {"kind": "tuple", "items": ({"kind": "call", "name": "h"}, {"kind": "var", "name": "z", "_move_out": 1})},
            ],
        }
        originals = self._disable(True)
        try:
            self.assertEqual(
                [item.get("name") for item in sema._call_expressions(tree)],
                [item.get("name") for item in sema._call_expressions_python(tree)],
            )
            self.assertEqual(
                [item.get("name") for item in sema._move_out_nodes(tree)],
                [item.get("name") for item in sema._move_out_nodes_python(tree)],
            )
        finally:
            self._restore(originals)

    def test_array_symbol_helpers_match_python(self):
        names = [
            "array_new_sized",
            "array_len",
            "array_push",
            "array_push_i64",
            "array_pop_u8",
            "array_remove_i32",
            "array_get_",
            "array_contains_bool",
            "array_append_bytes_extra",
            "array_append_",
            "array_new_",
            "array_free",
            "array_clear",
            "array_insert",
            "not_array",
            "",
            "array_set_x",
        ]
        originals = self._disable(True)
        try:
            for name in names:
                self.assertEqual(
                    sema._is_array_runtime_symbol(name),
                    sema._is_array_runtime_symbol_python(name),
                    name,
                )
                self.assertEqual(
                    sema._is_array_mutating_symbol(name),
                    sema._is_array_mutating_symbol_python(name),
                    name,
                )
        finally:
            self._restore(originals)
