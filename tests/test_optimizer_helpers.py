import struct
from copy import deepcopy

from protea.optimizer import (
    _address_taken,
    _affine_state_closed_form,
    _expression_stats,
    _loop_body_exits,
    annotate_loop_exits,
    fold_adjacent_literal_appends,
    fold_expr,
)


def to_bits(value):
    return struct.unpack("<Q", struct.pack("<d", value))[0]


def _int(value, typ="i64"):
    return {"kind": "int", "value": value, "_type": typ}


def test_fold_wraps_narrow_unsigned_arithmetic():
    node = {"kind": "binary", "op": "-", "left": _int(10, "u8"), "right": _int(20, "u8"), "_type": "u8"}
    assert fold_expr(node) == {"kind": "int", "value": 246, "_type": "u8"}
    node = {"kind": "binary", "op": "+", "left": _int(250, "u8"), "right": _int(10, "u8"), "_type": "u8"}
    assert fold_expr(node)["value"] == 4
    node = {"kind": "binary", "op": "-", "left": _int(-1, "i8"), "right": _int(127, "i8"), "_type": "i8"}
    assert fold_expr(node)["value"] == 128 - 256


def test_fold_masks_shift_counts_at_the_operand_width():
    node = {"kind": "binary", "op": "<<", "left": _int(1, "u8"), "right": _int(8, "u8"), "_type": "u8"}
    assert fold_expr(node)["value"] == 1
    node = {"kind": "binary", "op": "<<", "left": _int(1, "u8"), "right": _int(9, "u8"), "_type": "u8"}
    assert fold_expr(node)["value"] == 2


def test_fold_compares_unsigned_literals_by_unsigned_order():
    chain = {"kind": "compare_chain", "operands": [_int(18446744073709551615, "u64"), _int(0, "u64")], "ops": [">"]}
    assert fold_expr(chain) == {"kind": "bool", "value": True, "_type": "bool"}
    chain = {"kind": "compare_chain", "operands": [_int(200, "u8"), _int(250, "u8")], "ops": [">"]}
    assert fold_expr(chain) == {"kind": "bool", "value": False, "_type": "bool"}


def test_fold_keeps_narrow_minimum_division_at_runtime():
    node = {"kind": "binary", "op": "/", "left": _int(-128, "i8"), "right": _int(-1, "i8"), "_type": "i8"}
    assert fold_expr(node) == node
    node = {"kind": "binary", "op": "%", "left": _int(-128, "i8"), "right": _int(-1, "i8"), "_type": "i8"}
    assert fold_expr(node) == node


def _bool(value=True):
    return {"kind": "bool", "value": value}


def test_loop_body_exits_distinguishes_the_target_loop():
    inner = {
        "kind": "while",
        "cond": _bool(),
        "body": [{"kind": "skip"}],
    }
    assert _loop_body_exits(inner["body"], None) is True
    # An unlabeled jump in the nested body belongs to the inner loop, not the
    # outer one, so the outer loop still has a single exit.
    assert _loop_body_exits([inner], None) is False
    assert _loop_body_exits([inner], "outer") is False

    labeled = deepcopy(inner)
    labeled["body"] = [{"kind": "break", "label": "outer"}]
    assert _loop_body_exits([labeled], "outer") is True
    assert _loop_body_exits([labeled], "other") is False
    assert _loop_body_exits([labeled], None) is False


def test_loop_body_exits_sees_through_ifs_and_blocks():
    body = [
        {
            "kind": "if",
            "cond": _bool(),
            "yes": [{"kind": "block", "body": [{"kind": "break", "label": None}]}],
            "no": [],
        }
    ]
    assert _loop_body_exits(body, None) is True
    assert _loop_body_exits([{"kind": "expr", "value": {"kind": "int", "value": 1}}], None) is False


def test_annotate_loop_exits_marks_escaping_loops_only():
    outer = {
        "kind": "for_in",
        "name": "item",
        "iterable": {"kind": "var", "name": "items"},
        "body": [
            {
                "kind": "while",
                "cond": _bool(),
                "body": [{"kind": "skip", "label": "outer"}],
            }
        ],
        "label": "outer",
    }
    plain = {"kind": "while", "cond": _bool(), "body": [{"kind": "break"}]}
    stale = {"kind": "while", "cond": _bool(), "body": [], "_contains_break_or_continue": True}

    marked = annotate_loop_exits([outer, plain, stale])

    assert marked == 2
    assert outer["_contains_break_or_continue"] is True
    assert "_contains_break_or_continue" not in outer["body"][0]
    assert plain["_contains_break_or_continue"] is True
    assert "_contains_break_or_continue" not in stale


def test_address_taken_tracks_direct_and_indexed_borrows():
    statements = [
        {
            "kind": "expr",
            "value": {
                "kind": "unary",
                "op": "&",
                "value": {"kind": "var", "name": "scalar"},
            },
        },
        {
            "kind": "expr",
            "value": {
                "kind": "unary",
                "op": "&mut",
                "value": {
                    "kind": "index",
                    "base": {"kind": "var", "name": "items"},
                    "index": {"kind": "var", "name": "position"},
                },
            },
        },
        (
            {
                "kind": "expr",
                "value": {
                    "kind": "unary",
                    "op": "&raw",
                    "value": {"kind": "var", "name": "raw_target"},
                },
            },
        ),
    ]

    assert _address_taken(statements) == {"scalar", "items", "raw_target"}


def test_expression_stats_combine_size_and_variable_counts():
    expression = {
        "kind": "binary",
        "op": "+",
        "left": {"kind": "var", "name": "x", "_type": "i64"},
        "right": {"kind": "var", "name": "x", "_type": "i64"},
        "_type": "i64",
        "_field_values": [{"kind": "var", "name": "metadata_only"}],
    }

    # _field_values references are preserved for dependency checks, but do
    # not inflate the expression-size budget used by function inlining.
    assert _expression_stats(expression) == (3, {"x": 2, "metadata_only": 1})


def test_incremental_pressure_profile_matches_full_estimation():
    from protea.codegen import FunctionCompiler

    statements = [
        {"kind": "var", "name": "a", "init": {"kind": "int", "value": 1}},
        {
            "kind": "assign",
            "target": {"kind": "var", "name": "a"},
            "value": {
                "kind": "binary",
                "op": "+",
                "left": {"kind": "var", "name": "a"},
                "right": {"kind": "int", "value": 2},
            },
        },
        {
            "kind": "if",
            "cond": {
                "kind": "binary",
                "op": "==",
                "left": {"kind": "var", "name": "a"},
                "right": {"kind": "int", "value": 0},
            },
            "yes": [{"kind": "var", "name": "b", "init": {"kind": "int", "value": 3}}],
            "no": [
                {
                    "kind": "assign",
                    "target": {"kind": "var", "name": "b"},
                    "value": {"kind": "int", "value": 4},
                }
            ],
        },
        {
            "kind": "ret",
            "value": {
                "kind": "binary",
                "op": "*",
                "left": {"kind": "var", "name": "a"},
                "right": {"kind": "var", "name": "b"},
            },
        },
    ]
    cache: dict[int, set[str]] = {}
    profile = FunctionCompiler._pressure_profile(statements, cache)
    assert profile.maximum() == FunctionCompiler._pressure_with_register_locals(statements, set(), cache)
    for name in ("a", "b"):
        profile.set_name(name, True)
        assert profile.maximum() == FunctionCompiler._pressure_with_register_locals(statements, {name}, cache)
        profile.set_name(name, False)


def test_register_pressure_reuses_address_taken_analysis_across_trials():
    from unittest.mock import patch

    from protea.codegen import FunctionCompiler

    statements = [
        {
            "kind": "if",
            "cond": {"kind": "bool", "value": True},
            "yes": [
                {
                    "kind": "expr",
                    "value": {
                        "kind": "unary",
                        "op": "&",
                        "value": {"kind": "var", "name": "value", "_type": "i64"},
                    },
                }
            ],
            "no": [],
        }
    ]
    cache: dict[int, set[str]] = {}
    original = FunctionCompiler._address_taken_names
    calls = 0

    def count_address_analysis(value):
        nonlocal calls
        calls += 1
        return original(value)

    with patch.object(FunctionCompiler, "_address_taken_names", side_effect=count_address_analysis):
        first = FunctionCompiler._pressure_with_register_locals(statements, set(), cache)
        second = FunctionCompiler._pressure_with_register_locals(statements, {"value"}, cache)

    assert calls == 3  # The root, `yes`, and `no` blocks are each scanned once.
    assert first == second


def test_address_taken_by_block_reuses_single_tree_walk():
    from protea.codegen import FunctionCompiler

    borrowed = [
        {
            "kind": "expr",
            "value": {
                "kind": "unary",
                "op": "&mut",
                "value": {
                    "kind": "index",
                    "base": {"kind": "var", "name": "items"},
                    "index": {"kind": "int", "value": 0},
                },
            },
        }
    ]
    direct = [
        {
            "kind": "expr",
            "value": {
                "kind": "unary",
                "op": "&",
                "value": {"kind": "var", "name": "scalar"},
            },
        }
    ]
    statements = [
        {
            "kind": "if",
            "cond": {"kind": "bool", "value": True},
            "yes": direct,
            "no": [
                {
                    "kind": "block",
                    "body": borrowed,
                }
            ],
        }
    ]

    by_block = FunctionCompiler._address_taken_by_block(statements)

    assert by_block[id(statements)] == {"items", "scalar"}
    assert by_block[id(direct)] == {"scalar"}
    assert by_block[id(borrowed)] == {"items"}
    assert by_block[id(statements[0]["no"])] == {"items"}
    assert by_block[id(statements[0]["no"][0]["body"])] == {"items"}

    from unittest.mock import patch

    with patch.object(
        FunctionCompiler,
        "_address_taken_names",
        side_effect=AssertionError("precomputed block analysis should be reused"),
    ):
        pressure = FunctionCompiler._pressure_with_register_locals(statements, {"scalar"}, by_block)
    assert pressure >= 0


def test_dynamic_array_cache_marker_collection_handles_nested_blocks():
    from protea.codegen import FunctionCompiler

    statements = [
        {
            "kind": "while",
            "body": [
                {
                    "kind": "for_in",
                    "iterable": {"kind": "var", "name": "values"},
                    "_vector_dynamic_i64_xor_sum": {"accumulator": "sum"},
                    "body": [],
                }
            ],
        },
        {
            "kind": "for_in",
            "iterable": {"kind": "call", "name": "make_values"},
            "_vector_dynamic_i64_xor_sum": {"accumulator": "other"},
            "body": [],
        },
    ]

    assert FunctionCompiler._marked_dynamic_array_names(statements) == {"values"}


def test_affine_state_closed_form_matches_step_by_step_iteration():
    def step(state: int, index: int, multiplier: int, increment: int) -> int:
        return state * multiplier + index + increment

    for multiplier, increment in ((7, 3), (49, 0), (2, 1), (3, 5)):
        state = 5
        index = 11
        states = [state]
        for _ in range(4):
            state = step(state, index, multiplier, increment)
            index += 1
            states.append(state)
        for steps in range(5):
            factor, index_scale, offset = _affine_state_closed_form(multiplier, increment, steps)
            expected = states[steps]
            assert 5 * factor + 11 * index_scale + offset == expected


def test_affine_state_closed_form_pairs_with_the_existing_pair_lowering():
    # multiplier=7, increment=3 is what the pair loop already emits: the
    # two-step state uses factor 49, index scale 8 and offset 25.
    assert _affine_state_closed_form(7, 3, 1) == (7, 1, 3)
    assert _affine_state_closed_form(7, 3, 2) == (49, 8, 25)
    assert _affine_state_closed_form(7, 3, 3) == (343, 57, 180)
    assert _affine_state_closed_form(7, 3, 4) == (2401, 400, 1266)


def test_affine_state_closed_form_rejects_overflowing_constants():
    assert _affine_state_closed_form((1 << 20) - 1, 0, 2) is None
    assert _affine_state_closed_form(7, 1 << 31, 1) is None
    assert _affine_state_closed_form(1, 0, 0) == (1, 0, 0)


def _enum_variant(name, value):
    return {"kind": "var", "name": name, "_enum_value": value, "_type": "Axis"}


def test_fold_expr_folds_comparisons_between_enum_variants():
    left = _enum_variant("Axis::Horizontal", 0)
    for op, expected in (
        ("==", True),
        ("!=", False),
        ("<", False),
        ("<=", True),
        (">", False),
        (">=", True),
    ):
        node = {
            "kind": "binary",
            "op": op,
            "left": deepcopy(left),
            "right": _enum_variant("Axis::Horizontal", 0),
            "_type": "bool",
        }
        assert fold_expr(node) == {"kind": "bool", "value": expected, "_type": "bool"}
    different = {
        "kind": "binary",
        "op": "==",
        "left": deepcopy(left),
        "right": _enum_variant("Axis::Vertical", 1),
        "_type": "bool",
    }
    assert fold_expr(different) == {"kind": "bool", "value": False, "_type": "bool"}
    # A runtime enum value has no `_enum_value`, so the comparison stays.
    runtime = {
        "kind": "binary",
        "op": "==",
        "left": {"kind": "var", "name": "axis", "_type": "Axis"},
        "right": _enum_variant("Axis::Horizontal", 0),
        "_type": "bool",
    }
    assert fold_expr(runtime)["kind"] == "binary"


def _float(value, suffix="f64"):
    return {"kind": "float", "value": value, "_suffix": suffix, "_type": suffix}


def test_fold_expr_folds_f64_arithmetic_between_literals():
    node = {
        "kind": "binary",
        "op": "/",
        "left": _float(3.141592653589793),
        "right": _float(2.0),
        "_type": "f64",
    }
    folded = fold_expr(node)
    assert folded["kind"] == "float"
    assert folded["value"] == 1.5707963267948966
    # Exactly the bit pattern `divsd` would produce, which is what lets the
    # fold replace a runtime divide.
    assert to_bits(folded["value"]) == to_bits(3.141592653589793 / 2.0)


def test_fold_expr_keeps_the_cases_that_change_meaning_at_runtime():
    # Division by zero would raise in Python but yields an infinity at runtime.
    by_zero = {
        "kind": "binary",
        "op": "/",
        "left": _float(1.0),
        "right": _float(0.0),
        "_type": "f64",
    }
    assert fold_expr(by_zero)["kind"] == "binary"
    # `f32` arithmetic rounds through a narrower format, so folding it in
    # binary64 would double-round.
    narrow = {
        "kind": "binary",
        "op": "*",
        "left": _float(16777217.0, "f32"),
        "right": _float(16777217.0, "f32"),
        "_type": "f32",
    }
    assert fold_expr(narrow)["kind"] == "binary"


def test_fold_expr_sees_through_the_cast_a_module_constant_carries():
    # `const PI: f64` reaches the optimizer as `cast(float, f64)`.
    constant = {"kind": "cast", "value": _float(3.141592653589793), "target": "f64"}
    for op, expected in (("/", 1.5707963267948966), ("*", 6.283185307179586)):
        node = {
            "kind": "binary",
            "op": op,
            "left": constant,
            "right": _float(2.0),
            "_type": "f64",
        }
        folded = fold_expr(node)
        assert folded["kind"] == "float"
        assert folded["value"] == expected
    negated = {
        "kind": "binary",
        "op": "/",
        "left": {"kind": "unary", "op": "-", "value": deepcopy(constant)},
        "right": _float(2.0),
        "_type": "f64",
    }
    assert fold_expr(negated)["value"] == -1.5707963267948966


def _append_str_statement(receiver, text):
    return {
        "kind": "expr",
        "value": {
            "kind": "call",
            "name": "__protea_mod_std__string__impl__i8____append_str",
            "args": [deepcopy(receiver), {"kind": "string", "value": text, "_type": "&str"}],
            "_method": True,
            "_method_name": "append_str",
            "_native_lowering": "string_append",
            "_type": "bool",
        },
    }


def _append_i64_statement(receiver, value):
    return {
        "kind": "expr",
        "value": {
            "kind": "call",
            "name": "__protea_mod_std__string__impl__i8____append_i64",
            "args": [deepcopy(receiver), {"kind": "int", "value": value, "_type": "i64"}],
            "_method": True,
            "_method_name": "append_i64",
            "_type": "bool",
        },
    }


def _out_receiver(column=5):
    return {"kind": "unary", "op": "*", "value": {"kind": "var", "name": "out", "_col": column}, "_type": "i8[]"}


def test_fold_adjacent_literal_appends_joins_a_run():
    body = [
        _append_str_statement(_out_receiver(5), "Hello, "),
        _append_str_statement(_out_receiver(9), "world"),
        _append_str_statement(_out_receiver(13), "!"),
    ]
    assert fold_adjacent_literal_appends(body) == 2
    assert len(body) == 1
    assert body[0]["value"]["args"][1]["value"] == "Hello, world!"


def test_fold_adjacent_literal_appends_stops_at_a_runtime_value():
    body = [
        _append_str_statement(_out_receiver(), "a"),
        _append_i64_statement(_out_receiver(), 7),
        _append_str_statement(_out_receiver(), "b"),
        _append_str_statement(_out_receiver(21), "c"),
    ]
    assert fold_adjacent_literal_appends(body) == 1
    assert [statement["value"]["_method_name"] for statement in body] == [
        "append_str",
        "append_i64",
        "append_str",
    ]
    assert body[2]["value"]["args"][1]["value"] == "bc"


def test_fold_adjacent_literal_appends_keeps_different_receivers_apart():
    other = {"kind": "unary", "op": "*", "value": {"kind": "var", "name": "log"}, "_type": "i8[]"}
    body = [
        _append_str_statement(_out_receiver(), "a"),
        _append_str_statement(other, "b"),
    ]
    assert fold_adjacent_literal_appends(body) == 0
    assert len(body) == 2


def test_fold_adjacent_literal_appends_does_not_touch_a_used_result():
    used = _append_str_statement(_out_receiver(), "a")
    used["kind"] = "let"
    used["name"] = "ok"
    body = [used, _append_str_statement(_out_receiver(), "b")]
    assert fold_adjacent_literal_appends(body) == 0
    assert len(body) == 2
