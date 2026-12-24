//! Compile-time JSON text for map literals, and the trait owner symbol.
//!
//! `_json_object_text` turns a map literal whose values are all constants into
//! one JSON string, so `var doc = {a: 1, b: "x"}` costs no run-time assembly.
//! These functions are pure: they read the tokens the parser already built and
//! return text. The Python versions stay as the reference fallback.

use pyo3::prelude::*;
use pyo3::types::{PyAny, PyDict, PyFloat, PyList, PyTuple};

fn escape_into(out: &mut String, text: &str) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            _ if (ch as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", ch as u32)),
            _ => out.push(ch),
        }
    }
    out.push('"');
}

/// Quote `text` as a compact JSON string.
#[pyfunction]
pub fn json_quote(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    escape_into(&mut out, text);
    out
}

fn field<'a>(node: &'a Bound<'a, PyDict>, key: &str) -> Option<Bound<'a, PyAny>> {
    node.get_item(key).ok().flatten()
}

fn kind_of(node: &Bound<'_, PyAny>) -> Option<String> {
    let dict = node.cast::<PyDict>().ok()?;
    dict.get_item("kind").ok().flatten()?.extract().ok()
}

fn py_str(value: &Bound<'_, PyAny>) -> Option<String> {
    value
        .str()
        .ok()
        .map(|text| text.to_string_lossy().into_owned())
}

/// JSON spelling of a constant expression, or None when it is not one.
#[pyfunction]
pub fn json_constant_text(py: Python<'_>, node: &Bound<'_, PyAny>) -> Option<String> {
    let dict = node.cast::<PyDict>().ok()?;
    let kind = kind_of(node)?;
    match kind.as_str() {
        "string" => {
            let value: String = field(dict, "value")?.extract().ok()?;
            Some(json_quote(&value))
        }
        "int" => {
            let value = field(dict, "value")?;
            py_str(&value)
        }
        "float" => {
            let value: f64 = field(dict, "value")?.extract().ok()?;
            if !value.is_finite() {
                return None;
            }
            let wrapped = PyFloat::new(py, value);
            Some(wrapped.str().ok()?.to_string_lossy().into_owned())
        }
        "bool" => {
            let value: bool = field(dict, "value")?.extract().ok()?;
            Some(if value { "true" } else { "false" }.to_string())
        }
        "null" => Some("null".to_string()),
        "unary" => {
            let op: String = field(dict, "op")?.extract().ok()?;
            if op != "-" && op != "+" {
                return None;
            }
            let operand = field(dict, "value")?;
            let operand_kind = kind_of(&operand)?;
            if operand_kind != "int" && operand_kind != "float" {
                return None;
            }
            let text = json_constant_text(py, &operand)?;
            Some(if op == "+" { text } else { format!("-{text}") })
        }
        _ => None,
    }
}

/// Compact JSON object for a map literal whose values are all constants.
///
/// Returns None as soon as one value needs to be evaluated at run time, in
/// which case the literal falls back to one `map::set` per member.
#[pyfunction]
pub fn json_object_text(py: Python<'_>, fields: &Bound<'_, PyAny>) -> Option<String> {
    let items: Vec<Bound<'_, PyAny>> = if let Ok(list) = fields.cast::<PyList>() {
        list.iter().collect()
    } else if let Ok(tuple) = fields.cast::<PyTuple>() {
        tuple.iter().collect()
    } else {
        return None;
    };
    let mut parts: Vec<String> = Vec::with_capacity(items.len());
    for item in items {
        let Ok(pair) = item.cast::<PyTuple>() else {
            return None;
        };
        if pair.len() != 2 {
            return None;
        }
        let key: String = pair.get_item(0).ok()?.extract().ok()?;
        let value = pair.get_item(1).ok()?;
        let text = json_constant_text(py, &value)?;
        let mut part = String::new();
        escape_into(&mut part, &key);
        part.push(':');
        part.push_str(&text);
        parts.push(part);
    }
    Some(format!("{{{}}}", parts.join(",")))
}

/// Build the function-name prefix used for methods of a target type.
#[pyfunction]
pub fn trait_owner_symbol(name: &str) -> String {
    let mut out = String::with_capacity(name.len());
    for ch in name.replace("[]", "_array").chars() {
        if ch.is_alphanumeric() || ch == '_' {
            out.push(ch);
        } else {
            out.push('_');
        }
    }
    out
}
