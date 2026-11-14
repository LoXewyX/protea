from protea.ir import lower_to_ir


def _checked_program():
    body = [
        {
            "kind": "ret",
            "value": {"kind": "int", "value": 7, "_type": "i64"},
        }
    ]
    return {
        "imports": ["native.s"],
        "externs": [],
        "funcs": [
            {
                "name": "main",
                "params": [],
                "ret": "void",
                "body": body,
            }
        ],
        "_struct_types": {"Unused": object()},
    }


def test_lower_to_ir_keeps_defensive_copy_by_default():
    checked = _checked_program()

    ir = lower_to_ir(checked)

    assert ir.functions[0].body is not checked["funcs"][0]["body"]
    ir.functions[0].body[0]["value"]["value"] = 9
    assert checked["funcs"][0]["body"][0]["value"]["value"] == 7


def test_lower_to_ir_can_take_ownership_of_function_bodies():
    checked = _checked_program()
    original_body = checked["funcs"][0]["body"]

    ir = lower_to_ir(checked, take_ownership=True)

    assert ir.functions[0].body is original_body
    # Top-level containers remain independent even though large AST bodies
    # are transferred to avoid a full recursive copy.
    assert ir.imports is not checked["imports"]
    ir.functions[0].body[0]["value"]["value"] = 11
    assert checked["funcs"][0]["body"][0]["value"]["value"] == 11
