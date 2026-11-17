from protea.optimizer import (
    _address_taken,
    _affine_state_closed_form,
    _expression_stats,
)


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

    with patch.object(
        FunctionCompiler, "_address_taken_names", side_effect=count_address_analysis
    ):
        first = FunctionCompiler._pressure_with_register_locals(
            statements, set(), cache
        )
        second = FunctionCompiler._pressure_with_register_locals(
            statements, {"value"}, cache
        )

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
        FunctionCompiler, "_address_taken_names",
        side_effect=AssertionError("precomputed block analysis should be reused"),
    ):
        pressure = FunctionCompiler._pressure_with_register_locals(
            statements, {"scalar"}, by_block
        )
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
            factor, index_scale, offset = _affine_state_closed_form(
                multiplier, increment, steps
            )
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
