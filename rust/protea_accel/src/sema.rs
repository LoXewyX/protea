//! Native helpers for the semantic analyzer.
//!
//! The Python implementations in `protea/sema.py` remain the reference. These
//! functions cover the pure AST queries and symbol predicates first.

use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList, PyModule, PySet, PyString, PyTuple};
use std::collections::HashSet;

const ARRAY_RUNTIME_BASE_SYMBOLS: &[&str] = &[
    "array_new_sized",
    "array_len",
    "array_capacity",
    "array_push",
    "array_get",
    "array_set",
    "array_pop",
    "array_insert",
    "array_append_bytes",
    "array_remove",
    "array_clear",
    "array_contains",
    "array_clone",
    "array_free",
];

fn field<'py>(item: &Bound<'py, PyAny>, name: &str) -> Option<Bound<'py, PyAny>> {
    item.get_item(name).ok()
}

fn kind_of(item: &Bound<'_, PyAny>) -> Option<String> {
    field(item, "kind")?.extract().ok()
}

fn as_list<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyList>> {
    value
        .cast::<PyList>()
        .cloned()
        .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected a list of statements"))
}

fn statements_have_break_list(statements: &Bound<'_, PyAny>) -> PyResult<bool> {
    let list = as_list(statements)?;
    for item in list.iter() {
        let kind = kind_of(&item);
        match kind.as_deref() {
            Some("break") => return Ok(true),
            Some("while") | Some("for") | Some("for_in") => continue,
            Some("if") => {
                if let Some(yes) = field(&item, "yes") {
                    if statements_have_break_list(&yes)? {
                        return Ok(true);
                    }
                }
                if let Some(no) = field(&item, "no") {
                    if statements_have_break_list(&no)? {
                        return Ok(true);
                    }
                }
            }
            Some("block") => {
                if let Some(body) = field(&item, "body") {
                    if statements_have_break_list(&body)? {
                        return Ok(true);
                    }
                }
            }
            _ => {}
        }
    }
    Ok(false)
}

fn statements_terminate_list(statements: &Bound<'_, PyAny>) -> PyResult<bool> {
    let list = as_list(statements)?;
    if list.is_empty() {
        return Ok(false);
    }
    let last = list.get_item(list.len() - 1)?;
    match kind_of(&last).as_deref() {
        Some("ret") => Ok(true),
        Some("tail") => Ok(field(&last, "value").is_some_and(|value| !value.is_none())
            || field(&last, "values").is_some_and(|values| !values.is_none())),
        Some("block") => {
            let Some(body) = field(&last, "body") else {
                return Ok(false);
            };
            statements_terminate_list(&body)
        }
        Some("if") => {
            let Some(no) = field(&last, "no") else {
                return Ok(false);
            };
            if !no.is_truthy()? {
                return Ok(false);
            }
            let Some(yes) = field(&last, "yes") else {
                return Ok(false);
            };
            Ok(statements_terminate_list(&yes)? && statements_terminate_list(&no)?)
        }
        Some("while") | Some("for") => {
            let Some(condition) = field(&last, "cond") else {
                return Ok(false);
            };
            if kind_of(&condition).as_deref() != Some("bool") {
                return Ok(false);
            }
            if let Some(value) = field(&condition, "value") {
                if value.is_truthy()? {
                    let Some(body) = field(&last, "body") else {
                        return Ok(false);
                    };
                    return Ok(!statements_have_break_list(&body)?);
                }
            }
            Ok(false)
        }
        _ => Ok(false),
    }
}

fn find_returns_list(
    statements: &Bound<'_, PyAny>,
    out: &Bound<'_, PyList>,
) -> PyResult<()> {
    let list = as_list(statements)?;
    for item in list.iter() {
        match kind_of(&item).as_deref() {
            Some("ret") => out.append(&item)?,
            Some("if") => {
                if let Some(yes) = field(&item, "yes") {
                    find_returns_list(&yes, out)?;
                }
                if let Some(no) = field(&item, "no") {
                    find_returns_list(&no, out)?;
                }
            }
            Some("while") | Some("block") | Some("for") | Some("for_in") => {
                if let Some(body) = field(&item, "body") {
                    find_returns_list(&body, out)?;
                }
            }
            _ => {}
        }
    }
    Ok(())
}

fn wrap_i128_to_i64(value: i128) -> i64 {
    (value as u128 & 0xFFFF_FFFF_FFFF_FFFF) as u64 as i64
}

fn field_i128(node: &Bound<'_, PyAny>, name: &str) -> Option<Option<i128>> {
    let value = field(node, name)?;
    Some(value.extract::<i128>().ok())
}

fn const_int_value(node: &Bound<'_, PyAny>) -> PyResult<(bool, Option<i64>)> {
    let Some(kind) = kind_of(node) else {
        return Ok((true, None));
    };
    match kind.as_str() {
        "int" => {
            let Some(parsed) = field_i128(node, "value") else {
                return Ok((false, None));
            };
            let Some(value) = parsed else {
                return Ok((false, None));
            };
            Ok((true, Some(wrap_i128_to_i64(value))))
        }
        "unary" => {
            let Some(operand) = field(node, "value") else {
                return Ok((true, None));
            };
            let (supported, value) = const_int_value(&operand)?;
            if !supported {
                return Ok((false, None));
            }
            let Some(value) = value else {
                return Ok((true, None));
            };
            let result = match field(node, "op").and_then(|op| op.extract::<String>().ok()).as_deref() {
                Some("-") => Some(wrap_i128_to_i64(-(value as i128))),
                Some("+") => Some(value),
                Some("~") => Some(wrap_i128_to_i64((!(value as i128)))),
                _ => None,
            };
            Ok((true, result))
        }
        "binary" => {
            let (Some(left_node), Some(right_node)) = (field(node, "left"), field(node, "right")) else {
                return Ok((true, None));
            };
            let (left_ok, left) = const_int_value(&left_node)?;
            if !left_ok {
                return Ok((false, None));
            }
            let (right_ok, right) = const_int_value(&right_node)?;
            if !right_ok {
                return Ok((false, None));
            }
            let (Some(left), Some(right)) = (left, right) else {
                return Ok((true, None));
            };
            let op = field(node, "op").and_then(|op| op.extract::<String>().ok());
            let result = match op.as_deref() {
                Some("+") => Some(left.wrapping_add(right)),
                Some("-") => Some(left.wrapping_sub(right)),
                Some("*") => Some(left.wrapping_mul(right)),
                Some("/") if right != 0 && !(left == i64::MIN && right == -1) => {
                    let quotient = (left.unsigned_abs() / right.unsigned_abs()) as i64;
                    Some(if (left < 0) != (right < 0) {
                        quotient.wrapping_neg()
                    } else {
                        quotient
                    })
                }
                Some("%") if right != 0 && !(left == i64::MIN && right == -1) => {
                    let magnitude = (left.unsigned_abs() / right.unsigned_abs()) as i64;
                    let quotient = if (left < 0) != (right < 0) {
                        magnitude.wrapping_neg()
                    } else {
                        magnitude
                    };
                    Some(left.wrapping_sub(quotient.wrapping_mul(right)))
                }
                Some("&") => Some(left & right),
                Some("|") => Some(left | right),
                Some("^") => Some(left ^ right),
                Some("<<") => Some(left.wrapping_shl((right & 63) as u32)),
                Some(">>") => Some(left >> ((right & 63) as u32)),
                Some(">>>") => Some(((left as u64) >> ((right & 63) as u32)) as i64),
                Some("**") if right >= 0 => {
                    let mut result: u64 = 1;
                    let mut base = left as u64;
                    let mut exponent = right as u64;
                    while exponent > 0 {
                        if exponent & 1 == 1 {
                            result = result.wrapping_mul(base);
                        }
                        base = base.wrapping_mul(base);
                        exponent >>= 1;
                    }
                    Some(result as i64)
                }
                _ => None,
            };
            Ok((true, result))
        }
        _ => Ok((true, None)),
    }
}

fn const_bool_value(node: &Bound<'_, PyAny>) -> PyResult<(bool, Option<bool>)> {
    let Some(kind) = kind_of(node) else {
        return Ok((true, None));
    };
    match kind.as_str() {
        "bool" => {
            let value = field(node, "value").map(|item| item.is_truthy()).transpose()?;
            Ok((true, value))
        }
        "unary" => {
            if field(node, "op").and_then(|op| op.extract::<String>().ok()).as_deref() != Some("!") {
                return Ok((true, None));
            }
            let Some(operand) = field(node, "value") else {
                return Ok((true, None));
            };
            let (supported, value) = const_bool_value(&operand)?;
            if !supported {
                return Ok((false, None));
            }
            Ok((true, value.map(|flag| !flag)))
        }
        "compare_chain" => {
            let Some(operands) = field(node, "operands") else {
                return Ok((true, None));
            };
            let operands = as_list(&operands)?;
            let mut values: Vec<Option<i64>> = Vec::new();
            for operand in operands.iter() {
                let (supported, value) = const_int_value(&operand)?;
                if !supported {
                    return Ok((false, None));
                }
                values.push(value);
            }
            if values.iter().any(|value| value.is_none()) {
                return Ok((true, None));
            }
            let Some(ops) = field(node, "ops") else {
                return Ok((true, None));
            };
            let ops = as_list(&ops)?;
            for (index, op) in ops.iter().enumerate() {
                let op: String = op.extract()?;
                let left = values[index].expect("checked constant");
                let right = values[index + 1].expect("checked constant");
                let holds = match op.as_str() {
                    "<" => left < right,
                    "<=" => left <= right,
                    ">" => left > right,
                    ">=" => left >= right,
                    _ => return Ok((true, None)),
                };
                if !holds {
                    return Ok((true, Some(false)));
                }
            }
            Ok((true, Some(true)))
        }
        "binary" => {
            let op = field(node, "op").and_then(|op| op.extract::<String>().ok());
            let op = op.as_deref();
            if matches!(op, Some("&&") | Some("||") | Some("and") | Some("or")) {
                let (Some(left_node), Some(right_node)) = (field(node, "left"), field(node, "right")) else {
                    return Ok((true, None));
                };
                let (left_ok, left) = const_bool_value(&left_node)?;
                if !left_ok {
                    return Ok((false, None));
                }
                let (right_ok, right) = const_bool_value(&right_node)?;
                if !right_ok {
                    return Ok((false, None));
                }
                if matches!(op, Some("&&") | Some("and")) && left == Some(false) {
                    return Ok((true, Some(false)));
                }
                if matches!(op, Some("||") | Some("or")) && left == Some(true) {
                    return Ok((true, Some(true)));
                }
                if let (Some(left), Some(right)) = (left, right) {
                    return Ok((true, Some(if matches!(op, Some("&&") | Some("and")) {
                        left && right
                    } else {
                        left || right
                    })));
                }
                return Ok((true, None));
            }
            let (Some(left_node), Some(right_node)) = (field(node, "left"), field(node, "right")) else {
                return Ok((true, None));
            };
            let (left_ok, left) = const_int_value(&left_node)?;
            if !left_ok {
                return Ok((false, None));
            }
            let (right_ok, right) = const_int_value(&right_node)?;
            if !right_ok {
                return Ok((false, None));
            }
            if let (Some(left), Some(right)) = (left, right) {
                let result = match op {
                    Some("==") => Some(left == right),
                    Some("!=") => Some(left != right),
                    Some("<") => Some(left < right),
                    Some("<=") => Some(left <= right),
                    Some(">") => Some(left > right),
                    Some(">=") => Some(left >= right),
                    _ => None,
                };
                return Ok((true, result));
            }
            Ok((true, None))
        }
        _ => Ok((true, None)),
    }
}

fn collect_call_expressions(value: &Bound<'_, PyAny>, out: &Bound<'_, PyList>) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if kind_of(value).as_deref() == Some("call") {
            out.append(value)?;
        }
        for (_key, child) in dict.iter() {
            collect_call_expressions(&child, out)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_call_expressions(&child, out)?;
        }
    }
    Ok(())
}

fn collect_move_out_nodes(value: &Bound<'_, PyAny>, out: &Bound<'_, PyList>) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if kind_of(value).as_deref() == Some("var")
            && field(value, "_move_out")
                .map(|item| item.is_truthy())
                .transpose()?
                .unwrap_or(false)
        {
            out.append(value)?;
        }
        for (_key, child) in dict.iter() {
            collect_move_out_nodes(&child, out)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_move_out_nodes(&child, out)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_move_out_nodes(&child, out)?;
        }
    }
    Ok(())
}

fn typesys_class<'py>(py: Python<'py>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    py.import("protea.typesys")?.getattr(name)
}

fn has_unsupported_range_return(
    py: Python<'_>,
    typ: &Bound<'_, PyAny>,
    range_cls: &Bound<'_, PyAny>,
    multi_cls: &Bound<'_, PyAny>,
    func_cls: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    if typ.is_instance(range_cls)? {
        return Ok(true);
    }
    if typ.is_instance(multi_cls)? {
        for item in typ.getattr("items")?.try_iter()? {
            let item = item?;
            if has_unsupported_range_return(py, &item, range_cls, multi_cls, func_cls)? {
                return Ok(true);
            }
        }
        return Ok(false);
    }
    if typ.is_instance(func_cls)? {
        let ret = typ.getattr("ret")?;
        return has_unsupported_range_return(py, &ret, range_cls, multi_cls, func_cls);
    }
    Ok(false)
}

struct RoughTypeContext<'py> {
    py: Python<'py>,
    typesys: Bound<'py, PyModule>,
    slice_cls: Bound<'py, PyAny>,
    function_cls: Bound<'py, PyAny>,
    rounding: Bound<'py, PyAny>,
    float_intrinsics: Bound<'py, PyAny>,
    fma_intrinsics: Bound<'py, PyAny>,
    intrinsics: Bound<'py, PyAny>,
    simd_intrinsics: Bound<'py, PyAny>,
    avx2_compare_intrinsics: Bound<'py, PyAny>,
}

impl<'py> RoughTypeContext<'py> {
    fn new(py: Python<'py>) -> PyResult<Self> {
        let typesys = py.import("protea.typesys")?;
        let slice_cls = typesys.getattr("SliceType")?;
        let function_cls = typesys.getattr("FunctionType")?;
        let intrinsics_mod = py.import("protea.intrinsics")?;
        Ok(Self {
            py,
            typesys,
            slice_cls,
            function_cls,
            rounding: intrinsics_mod.getattr("ROUNDING_INTRINSICS")?,
            float_intrinsics: intrinsics_mod.getattr("FLOAT_INTRINSICS")?,
            fma_intrinsics: intrinsics_mod.getattr("FMA_INTRINSICS")?,
            intrinsics: intrinsics_mod.getattr("INTRINSICS")?,
            simd_intrinsics: intrinsics_mod.getattr("SIMD_INTRINSICS")?,
            avx2_compare_intrinsics: intrinsics_mod.getattr("AVX2_COMPARE_INTRINSICS")?,
        })
    }

    fn text(&self, value: &str) -> Bound<'py, PyAny> {
        PyString::new(self.py, value).into_any()
    }

    fn type_name(&self, typ: &Bound<'py, PyAny>) -> PyResult<String> {
        let value = self.typesys.getattr("type_name")?.call1((typ,))?;
        Ok(value.str()?.to_string_lossy().into_owned())
    }
}

fn dict_lookup<'py>(mapping: &Bound<'py, PyAny>, key: &str) -> PyResult<Option<Bound<'py, PyAny>>> {
    if let Ok(dict) = mapping.cast::<PyDict>() {
        dict.get_item(key)
    } else {
        let value = mapping.call_method1("get", (key,))?;
        if value.is_none() {
            Ok(None)
        } else {
            Ok(Some(value))
        }
    }
}

fn function_signature<'py>(
    name: &Bound<'py, PyAny>,
    funcs: &Bound<'py, PyAny>,
    externs: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let name_str = name.extract::<String>()?;
    if let Some(sig) = dict_lookup(funcs, &name_str)? {
        if sig.is_truthy()? {
            return Ok(Some(sig));
        }
    }
    dict_lookup(externs, &name_str)
}

fn signature_thread_entry(sig: &Bound<'_, PyAny>) -> PyResult<bool> {
    let Some(attributes) = (if let Ok(dict) = sig.cast::<PyDict>() {
        dict.get_item("attributes")?
    } else {
        Some(sig.get_item("attributes")?)
    }) else {
        return Ok(false);
    };
    if !attributes.is_truthy()? {
        return Ok(false);
    }
    attributes
        .call_method1("__contains__", ("thread_entry",))?
        .is_truthy()
}

fn rough_expr_type_impl<'py>(
    node: &Bound<'py, PyAny>,
    funcs: &Bound<'py, PyAny>,
    externs: &Bound<'py, PyAny>,
    ctx: &RoughTypeContext<'py>,
) -> PyResult<Bound<'py, PyAny>> {
    let node_dict = node
        .cast::<PyDict>()
        .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected a dict node"))?;
    let kind_obj = node_dict
        .get_item("kind")?
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("kind"))?;
    let kind: String = kind_obj.extract()?;
    match kind.as_str() {
        "fn_ref" => {
            let name = node_dict
                .get_item("name")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("name"))?;
            let Some(sig) = function_signature(&name, funcs, externs)? else {
                return Ok(ctx.text("i64"));
            };
            let sig = sig.cast::<PyDict>().map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected a signature dict"))?;
            let params = sig
                .get_item("params")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("params"))?;
            let mut param_types: Vec<Bound<'py, PyAny>> = Vec::new();
            for param in params.try_iter()? {
                let param = param?;
                param_types.push(param.get_item(1)?);
            }
            let param_tuple = PyTuple::new(ctx.py, param_types)?;
            let ret = sig
                .get_item("ret")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("ret"))?;
            let thread_entry = signature_thread_entry(&sig.clone().into_any())?;
            let function_type = ctx.function_cls.call1((param_tuple, ret, thread_entry))?;
            Ok(function_type)
        }
        "int" => Ok(ctx.text("i64")),
        "float" => Ok(ctx.text("f64")),
        "bool" => Ok(ctx.text("bool")),
        "null" => Ok(ctx.text("null")),
        "char" => Ok(ctx.text("char")),
        "string" => Ok(ctx.text("&str")),
        "bytes" => ctx.slice_cls.call1(("u8", false)),
        "call" => {
            let name = node_dict
                .get_item("name")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("name"))?;
            let name_str = name.extract::<String>()?;
            let native_lowering = node_dict.get_item("_native_lowering")?.and_then(|value| {
                if value.is_none() {
                    None
                } else {
                    value.extract::<String>().ok()
                }
            });
            if name_str == "assert" || native_lowering.as_deref() == Some("display") {
                return Ok(ctx.text("void"));
            }
            match name_str.as_str() {
                "type" => return Ok(ctx.text("&str")),
                "len" | "size_of" | "align_of" | "offset_of" => return Ok(ctx.text("i64")),
                "error" => return Ok(ctx.text("error")),
                "unreachable" => return Ok(ctx.text("void")),
                _ => {}
            }
            if ctx
                .rounding
                .call_method1("__contains__", (&name_str,))?
                .is_truthy()?
            {
                return Ok(ctx.text("f64"));
            }
            if let Some(spec) = dict_lookup(&ctx.float_intrinsics, &name_str)? {
                return Ok(spec.get_item(1)?);
            }
            if let Some(spec) = dict_lookup(&ctx.fma_intrinsics, &name_str)? {
                return Ok(spec.get_item(1)?);
            }
            if let Some(spec) = dict_lookup(&ctx.intrinsics, &name_str)? {
                return Ok(spec.get_item(1)?);
            }
            if let Some(spec) = dict_lookup(&ctx.simd_intrinsics, &name_str)? {
                return spec
                    .get_item("ret")
                    .map_err(|_| pyo3::exceptions::PyKeyError::new_err("ret"));
            }
            if let Some(spec) = dict_lookup(&ctx.avx2_compare_intrinsics, &name_str)? {
                return spec
                    .get_item("ret")
                    .map_err(|_| pyo3::exceptions::PyKeyError::new_err("ret"));
            }
            if let Some(sig) = function_signature(&name, funcs, externs)? {
                let sig = sig.cast::<PyDict>().map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected a signature dict"))?;
                return sig
                    .get_item("ret")?
                    .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("ret"));
            }
            Ok(ctx.text("i64"))
        }
        "unary" => {
            let op: String = node_dict
                .get_item("op")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("op"))?
                .extract()?;
            let inner_node = node_dict
                .get_item("value")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("value"))?;
            let inner = rough_expr_type_impl(&inner_node, funcs, externs, ctx)?;
            match op.as_str() {
                "&" => Ok(ctx.text(&format!("&{}", ctx.type_name(&inner)?))),
                "&mut" => Ok(ctx.text(&format!("&mut {}", ctx.type_name(&inner)?))),
                "&raw" => Ok(ctx.text(&format!("*{}", ctx.type_name(&inner)?))),
                "*" => {
                    let is_address = ctx
                        .typesys
                        .getattr("is_address_type")?
                        .call1((&inner,))?
                        .is_truthy()?;
                    if is_address {
                        ctx.typesys.getattr("pointee_type")?.call1((&inner,))
                    } else {
                        Ok(ctx.text("i64"))
                    }
                }
                "!" => Ok(ctx.text("bool")),
                _ => Ok(ctx.text("i64")),
            }
        }
        "compare_chain" => Ok(ctx.text("bool")),
        "binary" => {
            let op: String = node_dict
                .get_item("op")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("op"))?
                .extract()?;
            if matches!(
                op.as_str(),
                "==" | "!=" | "<" | "<=" | ">" | ">=" | "&&" | "||" | "and" | "or" | "in"
            ) {
                Ok(ctx.text("bool"))
            } else {
                Ok(ctx.text("i64"))
            }
        }
        "postfix" | "var" | "index" => Ok(ctx.text("i64")),
        "if_expr" => {
            let yes = node_dict
                .get_item("yes")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("yes"))?;
            let yes_list = yes
                .cast::<PyList>()
                .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected yes list"))?;
            if yes_list.is_empty() {
                return Ok(ctx.text("i64"));
            }
            let last = yes_list.get_item(yes_list.len() - 1)?;
            let last_dict = last.cast::<PyDict>().map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected statement dict"))?;
            let value = last_dict
                .get_item("value")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("value"))?;
            rough_expr_type_impl(&value, funcs, externs, ctx)
        }
        "match" => {
            let arms = node_dict
                .get_item("arms")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("arms"))?;
            let arms_list = arms
                .cast::<PyList>()
                .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected arms list"))?;
            let first = arms_list.get_item(0)?;
            let first_dict = first
                .cast::<PyDict>()
                .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected arm dict"))?;
            if let Some(block) = first_dict.get_item("block")? {
                if !block.is_none() {
                    let block_list = block
                        .cast::<PyList>()
                        .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected block list"))?;
                    for stmt in block_list.iter().rev() {
                        let stmt_dict = stmt
                            .cast::<PyDict>()
                            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected statement dict"))?;
                        let is_tail = stmt_dict
                            .get_item("kind")?
                            .and_then(|value| value.extract::<String>().ok())
                            .as_deref()
                            == Some("tail");
                        let has_values = stmt_dict.get_item("values")?.is_some_and(|value| !value.is_none());
                        if is_tail && !has_values {
                            let value = stmt_dict
                                .get_item("value")?
                                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("value"))?;
                            return rough_expr_type_impl(&value, funcs, externs, ctx);
                        }
                    }
                    return Ok(ctx.text("void"));
                }
            }
            let value = first_dict
                .get_item("value")?
                .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("value"))?;
            rough_expr_type_impl(&value, funcs, externs, ctx)
        }
        _ => Ok(ctx.text("i64")),
    }
}

#[pyfunction]
pub fn sema_rough_expr_type(
    py: Python<'_>,
    node: &Bound<'_, PyAny>,
    funcs: &Bound<'_, PyAny>,
    externs: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let ctx = RoughTypeContext::new(py)?;
    let result = rough_expr_type_impl(node, funcs, externs, &ctx)?;
    Ok(result.unbind())
}

#[pyfunction]
pub fn sema_parse_braced_format(
    py: Python<'_>,
    template: &Bound<'_, PyAny>,
    label: &Bound<'_, PyAny>,
    function_name: &str,
) -> PyResult<Py<PyAny>> {
    let template_str: String = template.extract()?;
    let label_str: String = label.extract()?;
    let chars: Vec<char> = template_str.chars().collect();
    let mut parts: Vec<String> = Vec::new();
    let mut arg_indices: Vec<i64> = Vec::new();
    let mut current = String::new();
    let mut index = 0usize;
    let mut implicit_index: i64 = 0;
    let mut saw_explicit_index = false;
    let error = || {
        crate::native_parser::protea_error(
            py,
            &format!(
                "function {function_name}: {label_str} supports only {{}} placeholders and positional {{N}} references, plus escaped {{{{ or }}}}"
            ),
        )
    };
    while index < chars.len() {
        let ch = chars[index];
        if ch == '{' && index + 1 < chars.len() && chars[index + 1] == '{' {
            current.push('{');
            index += 2;
        } else if ch == '}' && index + 1 < chars.len() && chars[index + 1] == '}' {
            current.push('}');
            index += 2;
        } else if ch == '{' {
            let Some(end_offset) = chars[index + 1..].iter().position(|&c| c == '}') else {
                return Err(error());
            };
            let end = index + 1 + end_offset;
            let placeholder: String = chars[index + 1..end].iter().collect();
            let arg_index = if placeholder.is_empty() {
                let value = implicit_index;
                implicit_index += 1;
                value
            } else if placeholder.chars().all(|c| c.is_ascii_digit()) {
                saw_explicit_index = true;
                placeholder.parse::<i64>().map_err(|_| error())?
            } else {
                return Err(error());
            };
            parts.push(std::mem::take(&mut current));
            arg_indices.push(arg_index);
            index = end + 1;
        } else if ch == '}' {
            return Err(error());
        } else {
            current.push(ch);
            index += 1;
        }
    }
    parts.push(current);
    let parts_list = PyList::new(py, parts)?;
    let indices_list = PyList::new(py, arg_indices)?;
    let saw_py = PyBool::new(py, saw_explicit_index).to_owned().into_any();
    let result = PyTuple::new(
        py,
        [parts_list.into_any(), indices_list.into_any(), saw_py],
    )?;
    Ok(result.into_any().unbind())
}

#[pyfunction]
pub fn sema_is_array_new_name(name: &str) -> bool {
    name == "array::new"
        || name == "std::array::new"
        || name.ends_with("::array::new")
        || (name.ends_with("__new") && name.contains("array"))
}

#[pyfunction]
pub fn sema_is_map_get_name(name: &str) -> bool {
    name == "map::get"
        || name == "std::map::get"
        || name.ends_with("::map::get")
        || (name.ends_with("__get") && name.contains("map") && !name.contains("hashmap"))
}

#[pyfunction]
pub fn sema_is_lvalue(node: &Bound<'_, PyAny>) -> PyResult<bool> {
    let dict = node
        .cast::<PyDict>()
        .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected a dict node"))?;
    let kind_obj = dict
        .get_item("kind")?
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("kind"))?;
    let kind: String = kind_obj.extract()?;
    if matches!(kind.as_str(), "var" | "index" | "member") {
        return Ok(true);
    }
    if kind == "unary" {
        let op = dict
            .get_item("op")?
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("op"))?;
        return Ok(op.extract::<String>()? == "*");
    }
    Ok(false)
}

#[pyfunction]
pub fn sema_is_map_initializer(node: &Bound<'_, PyAny>) -> PyResult<bool> {
    let dict = node
        .cast::<PyDict>()
        .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected a dict node"))?;
    let kind_matches = dict
        .get_item("kind")?
        .and_then(|value| value.extract::<String>().ok())
        .as_deref()
        == Some("call");
    if !kind_matches {
        return Ok(false);
    }
    let name = match dict.get_item("name")? {
        Some(value) => value.str()?.to_string_lossy().into_owned(),
        None => "".to_string(),
    };
    if !name.contains("map") {
        return Ok(false);
    }
    let mut leaf = name.rsplit_once("::").map(|(_, tail)| tail).unwrap_or(&name);
    if leaf.contains("__") {
        leaf = leaf.rsplit_once("__").map(|(_, tail)| tail).unwrap_or(leaf);
    }
    Ok(matches!(leaf, "new" | "new_static" | "from_literal" | "keys_json"))
}

#[pyfunction]
pub fn sema_is_text_type(py: Python<'_>, typ: &Bound<'_, PyAny>) -> PyResult<bool> {
    if typ.extract::<String>().ok().as_deref() == Some("&str") {
        return Ok(true);
    }
    let dynamic_cls = typesys_class(py, "DynamicArrayType")?;
    if typ.is_instance(&dynamic_cls)? {
        let element = typ.getattr("element")?;
        return Ok(element.extract::<String>().ok().as_deref() == Some("i8"));
    }
    Ok(false)
}

fn collect_explicit_lifetimes(
    py: Python<'_>,
    typ: &Bound<'_, PyAny>,
    result: &Bound<'_, PySet>,
    func_cls: &Bound<'_, PyAny>,
    container_classes: &[Bound<'_, PyAny>],
    multi_cls: &Bound<'_, PyAny>,
) -> PyResult<()> {
    if let Ok(lifetime) = typ.getattr("lifetime") {
        if !lifetime.is_none() {
            result.add(lifetime)?;
        }
    }
    if typ.is_instance(func_cls)? {
        for item in typ.getattr("params")?.try_iter()? {
            let item = item?;
            collect_explicit_lifetimes(py, &item, result, func_cls, container_classes, multi_cls)?;
        }
        let ret = typ.getattr("ret")?;
        collect_explicit_lifetimes(py, &ret, result, func_cls, container_classes, multi_cls)?;
        return Ok(());
    }
    let mut is_container = false;
    for class in container_classes {
        if typ.is_instance(class)? {
            is_container = true;
            break;
        }
    }
    if is_container {
        let element = typ.getattr("element")?;
        collect_explicit_lifetimes(py, &element, result, func_cls, container_classes, multi_cls)?;
        return Ok(());
    }
    if typ.is_instance(multi_cls)? {
        for item in typ.getattr("items")?.try_iter()? {
            let item = item?;
            collect_explicit_lifetimes(py, &item, result, func_cls, container_classes, multi_cls)?;
        }
    }
    Ok(())
}

fn py_string_value(value: &Bound<'_, PyAny>) -> Option<String> {
    if value.is_instance_of::<PyString>() {
        value.extract::<String>().ok()
    } else {
        None
    }
}

fn match_generic_argument<'py>(
    py: Python<'py>,
    declared: &Bound<'py, PyAny>,
    actual: &Bound<'py, PyAny>,
    type_params: &HashSet<String>,
    bindings: &Bound<'py, PyDict>,
    array_cls: &Bound<'py, PyAny>,
    dynamic_cls: &Bound<'py, PyAny>,
    slice_cls: &Bound<'py, PyAny>,
    range_cls: &Bound<'py, PyAny>,
    multi_cls: &Bound<'py, PyAny>,
) -> PyResult<()> {
    if let Some(declared_str) = py_string_value(declared) {
        if type_params.contains(&declared_str) {
            if !bindings.contains(&declared_str)? {
                bindings.set_item(&declared_str, actual)?;
            }
            return Ok(());
        }
        for prefix in ["&mut ", "&", "*"] {
            if let Some(rest) = declared_str.strip_prefix(prefix) {
                if let Some(actual_str) = py_string_value(actual) {
                    if let Some(actual_rest) = actual_str.strip_prefix(prefix) {
                        let declared_rest = PyString::new(py, rest).into_any();
                        let actual_rest_py = PyString::new(py, actual_rest).into_any();
                        match_generic_argument(
                            py,
                            &declared_rest,
                            &actual_rest_py,
                            type_params,
                            bindings,
                            array_cls,
                            dynamic_cls,
                            slice_cls,
                            range_cls,
                            multi_cls,
                        )?;
                    }
                }
                return Ok(());
            }
        }
        if let Some(inner) = declared_str.strip_suffix("[]") {
            if actual.is_instance(dynamic_cls)? {
                let element = actual.getattr("element")?;
                let inner_py = PyString::new(py, inner).into_any();
                match_generic_argument(
                    py,
                    &inner_py,
                    &element,
                    type_params,
                    bindings,
                    array_cls,
                    dynamic_cls,
                    slice_cls,
                    range_cls,
                    multi_cls,
                )?;
            } else if let Some(actual_str) = py_string_value(actual) {
                if let Some(actual_inner) = actual_str.strip_suffix("[]") {
                    let inner_py = PyString::new(py, inner).into_any();
                    let actual_inner_py = PyString::new(py, actual_inner).into_any();
                    match_generic_argument(
                        py,
                        &inner_py,
                        &actual_inner_py,
                        type_params,
                        bindings,
                        array_cls,
                        dynamic_cls,
                        slice_cls,
                        range_cls,
                        multi_cls,
                    )?;
                }
            }
        }
        return Ok(());
    }

    let mut is_container = false;
    for class in [array_cls, dynamic_cls, slice_cls, range_cls] {
        if declared.is_instance(class)? {
            is_container = true;
            break;
        }
    }
    if is_container {
        if actual.is_instance(declared.get_type().as_any())? {
            let declared_element = declared.getattr("element")?;
            let actual_element = actual.getattr("element")?;
            match_generic_argument(
                py,
                &declared_element,
                &actual_element,
                type_params,
                bindings,
                array_cls,
                dynamic_cls,
                slice_cls,
                range_cls,
                multi_cls,
            )?;
        }
        return Ok(());
    }

    if declared.is_instance(multi_cls)? && actual.is_instance(multi_cls)? {
        let declared_items = declared.getattr("items")?;
        let actual_items = actual.getattr("items")?;
        let declared_iter = declared_items.try_iter()?;
        let actual_iter = actual_items.try_iter()?;
        let mut declared_len = 0usize;
        let mut actual_len = 0usize;
        let declared_vec: Vec<Bound<'py, PyAny>> = declared_iter.collect::<PyResult<_>>()?;
        let actual_vec: Vec<Bound<'py, PyAny>> = actual_iter.collect::<PyResult<_>>()?;
        declared_len += declared_vec.len();
        actual_len += actual_vec.len();
        if declared_len == actual_len {
            for (declared_item, actual_item) in declared_vec.iter().zip(actual_vec.iter()) {
                match_generic_argument(
                    py,
                    declared_item,
                    actual_item,
                    type_params,
                    bindings,
                    array_cls,
                    dynamic_cls,
                    slice_cls,
                    range_cls,
                    multi_cls,
                )?;
            }
        }
    }
    Ok(())
}

#[pyfunction]
pub fn sema_infer_generic_arguments(
    py: Python<'_>,
    param_types: &Bound<'_, PyAny>,
    arg_types: &Bound<'_, PyAny>,
    type_params: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let mut param_names: HashSet<String> = HashSet::new();
    for item in type_params.try_iter()? {
        let item = item?;
        param_names.insert(item.extract::<String>()?);
    }
    let bindings = PyDict::new(py);
    let array_cls = typesys_class(py, "ArrayType")?;
    let dynamic_cls = typesys_class(py, "DynamicArrayType")?;
    let slice_cls = typesys_class(py, "SliceType")?;
    let range_cls = typesys_class(py, "RangeType")?;
    let multi_cls = typesys_class(py, "MultiReturnType")?;
    let param_iter = param_types.try_iter()?;
    let arg_iter = arg_types.try_iter()?;
    for (declared, actual) in param_iter.zip(arg_iter) {
        let declared = declared?;
        let actual = actual?;
        match_generic_argument(
            py,
            &declared,
            &actual,
            &param_names,
            &bindings,
            &array_cls,
            &dynamic_cls,
            &slice_cls,
            &range_cls,
            &multi_cls,
        )?;
    }
    Ok(bindings.into_any().unbind())
}

#[pyfunction]
pub fn sema_check_suffixed_literal(
    py: Python<'_>,
    node: &Bound<'_, PyAny>,
    suffix: &Bound<'_, PyAny>,
    function_name: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let suffix_str: String = suffix.extract()?;
    let function_name_str: String = function_name.extract()?;
    let Some(value) = field(node, "value") else {
        return Ok(());
    };
    if matches!(suffix_str.as_str(), "f16" | "f32" | "f64") {
        let numeric: f64 = value.extract()?;
        let out_of_range = !numeric.is_finite()
            || (suffix_str == "f16" && numeric.abs() > 65504.0)
            || (suffix_str == "f32" && numeric.abs() > 3.4028234663852886e38);
        if out_of_range {
            let display = value.str()?.to_string_lossy().into_owned();
            return Err(crate::native_parser::protea_error(
                py,
                &format!(
                    "function {function_name_str}: floating-point literal {display} does not fit in {suffix_str}"
                ),
            ));
        }
        return Ok(());
    }
    let bits: i128 = match suffix_str.as_str() {
        "i8" | "u8" => 8,
        "i16" | "u16" => 16,
        "i32" | "u32" => 32,
        "i64" | "u64" => 64,
        _ => return Err(crate::native_parser::protea_error(
            py,
            &format!("type {suffix_str} is not an integer type"),
        )),
    };
    let integer: i128 = value.extract()?;
    let signed = suffix_str.starts_with('i');
    let (low, high) = if signed {
        (-(1i128 << (bits - 1)), (1i128 << (bits - 1)) - 1)
    } else {
        (0, (1i128 << bits) - 1)
    };
    if integer < low || integer > high {
        return Err(crate::native_parser::protea_error(
            py,
            &format!(
                "function {function_name_str}: integer literal {integer} does not fit in {suffix_str}"
            ),
        ));
    }
    Ok(())
}

#[pyfunction]
pub fn sema_has_unsupported_range_return(py: Python<'_>, typ: &Bound<'_, PyAny>) -> PyResult<bool> {
    let range_cls = typesys_class(py, "RangeType")?;
    let multi_cls = typesys_class(py, "MultiReturnType")?;
    let func_cls = typesys_class(py, "FunctionType")?;
    has_unsupported_range_return(py, typ, &range_cls, &multi_cls, &func_cls)
}

#[pyfunction]
pub fn sema_unsupported_range_return_position(py: Python<'_>, typ: &Bound<'_, PyAny>) -> PyResult<bool> {
    let range_cls = typesys_class(py, "RangeType")?;
    if typ.is_instance(&range_cls)? {
        return Ok(false);
    }
    let multi_cls = typesys_class(py, "MultiReturnType")?;
    let func_cls = typesys_class(py, "FunctionType")?;
    has_unsupported_range_return(py, typ, &range_cls, &multi_cls, &func_cls)
}

#[pyfunction]
pub fn sema_explicit_lifetimes(py: Python<'_>, typ: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let result = PySet::empty(py)?;
    let func_cls = typesys_class(py, "FunctionType")?;
    let container_classes = vec![
        typesys_class(py, "ArrayType")?,
        typesys_class(py, "DynamicArrayType")?,
        typesys_class(py, "RangeType")?,
    ];
    let multi_cls = typesys_class(py, "MultiReturnType")?;
    collect_explicit_lifetimes(py, typ, &result, &func_cls, &container_classes, &multi_cls)?;
    Ok(result.into_any().unbind())
}

#[pyfunction]
pub fn sema_wrap_const_i64(value: &Bound<'_, PyAny>) -> PyResult<(bool, Option<i64>)> {
    match value.extract::<i128>() {
        Ok(number) => Ok((true, Some(wrap_i128_to_i64(number)))),
        Err(_) => Ok((false, None)),
    }
}

#[pyfunction]
pub fn sema_const_int(node: &Bound<'_, PyAny>) -> PyResult<(bool, Option<i64>)> {
    const_int_value(node)
}

#[pyfunction]
pub fn sema_const_bool(node: &Bound<'_, PyAny>) -> PyResult<(bool, Option<bool>)> {
    const_bool_value(node)
}

#[pyfunction]
pub fn sema_call_expressions(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let out = PyList::empty(py);
    collect_call_expressions(value, &out)?;
    Ok(out.into_any().unbind())
}

#[pyfunction]
pub fn sema_move_out_nodes(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let out = PyList::empty(py);
    collect_move_out_nodes(value, &out)?;
    Ok(out.into_any().unbind())
}

#[pyfunction]
pub fn sema_statements_terminate(statements: &Bound<'_, PyAny>) -> PyResult<bool> {
    statements_terminate_list(statements)
}

#[pyfunction]
pub fn sema_statements_have_break(statements: &Bound<'_, PyAny>) -> PyResult<bool> {
    statements_have_break_list(statements)
}

#[pyfunction]
pub fn sema_find_returns(py: Python<'_>, statements: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let out = PyList::empty(py);
    find_returns_list(statements, &out)?;
    Ok(out.into_any().unbind())
}

#[pyfunction]
pub fn sema_is_array_runtime_symbol(name: &str) -> bool {
    ARRAY_RUNTIME_BASE_SYMBOLS.contains(&name)
        || name.starts_with(
            "array_new_",
        )
        || name.starts_with("array_push_")
        || name.starts_with("array_get_")
        || name.starts_with("array_pop_")
        || name.starts_with("array_remove_")
        || name.starts_with("array_contains_")
        || name.starts_with("array_append_")
}

#[pyfunction]
pub fn sema_is_array_mutating_symbol(name: &str) -> bool {
    matches!(
        name,
        "array_push"
            | "array_set"
            | "array_pop"
            | "array_insert"
            | "array_append_bytes"
            | "array_remove"
            | "array_clear"
    ) || name.starts_with("array_push_")
        || name.starts_with("array_pop_")
        || name.starts_with("array_remove_")
}
