//! Parser helpers that work on the statement tree.
//!
//! The first piece is `_normalize_tail_positions` together with its companions
//! `_demote_tails` and `_value_statements`. They run after `parse_block` and
//! decide which trailing expression is a block value and which one is a
//! discarded value. The rules are in `protea/parser.py`; this module is a port
//! of them and `tests/test_parser_parity.py` compares both paths.

use crate::expr::Failure;
use crate::lexer::TokenTuple;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};

/// Parse one identifier at `index`, as `Parser.ident`.
///
/// The `await` keyword rule carries its own error code, so this builds the
/// same `ProteaError` Python does when the parser does not allow `await` as a
/// name.
pub(crate) fn parse_ident_token(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    allow_await_identifier: bool,
) -> Result<(String, usize), Failure> {
    let token = tokens
        .get(index)
        .or_else(|| tokens.last())
        .cloned()
        .unwrap_or_else(|| ("EOF".to_string(), "<eof>".to_string(), 0, 0));
    if token.0 != "ID" {
        let found = PyString::new(py, &token.1).repr().map_err(Failure::Py)?;
        return Err(Failure::Error(format!(
            "{}:{}: expected an identifier, found {}",
            token.2, token.3, found
        )));
    }
    if token.1 == "await" && !allow_await_identifier {
        let errors = py.import("protea.errors").map_err(Failure::Py)?;
        let error_type = errors.getattr("ProteaError").map_err(Failure::Py)?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("code", "E0306").map_err(Failure::Py)?;
        let message = format!("{}:{}: 'await' is a reserved keyword", token.2, token.3);
        let instance = error_type
            .call((message,), Some(&kwargs))
            .map_err(Failure::Py)?;
        return Err(Failure::Py(PyErr::from_value(instance)));
    }
    Ok((token.1, index + 1))
}

/// Parse one optional `< 'a, 'b >` list, as `Parser._parse_lifetime_params`.
pub(crate) fn parse_lifetime_params_token(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
) -> Result<(Vec<String>, usize), Failure> {
    let last = || {
        tokens
            .last()
            .cloned()
            .unwrap_or_else(|| ("EOF".to_string(), "<eof>".to_string(), 0, 0))
    };
    let first = tokens.get(index).cloned().unwrap_or_else(last);
    if first.1 != "<" {
        return Ok((Vec::new(), index));
    }
    let mut i = index + 1;
    let mut lifetimes: Vec<String> = Vec::new();
    loop {
        let token = tokens.get(i).cloned().unwrap_or_else(last);
        if token.1 == ">" {
            i += 1;
            break;
        }
        if token.0 != "LIFETIME" {
            return Err(Failure::Error(format!(
                "{}:{}: expected a lifetime parameter such as 'a",
                token.2, token.3
            )));
        }
        let lifetime: String = token.1.chars().skip(1).collect();
        if lifetimes.contains(&lifetime) {
            let repr = PyString::new(py, &lifetime).repr().map_err(Failure::Py)?;
            return Err(Failure::Error(format!(
                "duplicate lifetime parameter {}",
                repr
            )));
        }
        lifetimes.push(lifetime);
        i += 1;
        let next = tokens.get(i).cloned().unwrap_or_else(last);
        if next.1 == "," {
            i += 1;
        } else if next.1 != ">" {
            return Err(Failure::Error(format!(
                "{}:{}: expected ',' or '>' after lifetime parameter",
                next.2, next.3
            )));
        }
    }
    Ok((lifetimes, i))
}

fn kind_of(statement: &Bound<'_, PyAny>) -> Option<String> {
    let dict = statement.cast::<PyDict>().ok()?;
    dict.get_item("kind").ok().flatten()?.extract().ok()
}

fn body_of<'a>(statement: &'a Bound<'a, PyAny>, key: &str) -> Option<Bound<'a, PyAny>> {
    let dict = statement.cast::<PyDict>().ok()?;
    dict.get_item(key).ok().flatten()
}

fn values_is_none(statement: &Bound<'_, PyDict>) -> bool {
    match statement.get_item("values") {
        Ok(Some(value)) => value.is_none(),
        _ => true,
    }
}

fn demote(statements: &Bound<'_, PyAny>) {
    let Ok(list) = statements.cast::<PyList>() else {
        return;
    };
    for item in list.iter() {
        demote_one(&item);
    }
}

fn demote_one(statement: &Bound<'_, PyAny>) {
    let Some(kind) = kind_of(statement) else {
        return;
    };
    let Ok(dict) = statement.cast::<PyDict>() else {
        return;
    };
    match kind.as_str() {
        "tail" => {
            if values_is_none(dict) {
                let _ = dict.set_item("kind", "expr");
            }
        }
        "if" => {
            if let Some(yes) = body_of(statement, "yes") {
                demote(&yes);
            }
            if let Some(no) = body_of(statement, "no") {
                demote(&no);
            }
        }
        "match" => {
            if let Some(arms) = body_of(statement, "arms") {
                if let Ok(arms) = arms.cast::<PyList>() {
                    for arm in arms.iter() {
                        if let Some(block) = body_of(&arm, "block") {
                            demote(&block);
                        }
                    }
                }
            }
        }
        "block" | "while" | "for" | "loop" => {
            if let Some(body) = body_of(statement, "body") {
                demote(&body);
            }
        }
        _ => {}
    }
}

/// Recurse into the statement lists that hold a statement's own value.
fn normalize_value_children(statement: &Bound<'_, PyAny>) {
    let Some(kind) = kind_of(statement) else {
        return;
    };
    match kind.as_str() {
        "if" => {
            for key in ["yes", "no"] {
                if let Some(body) = body_of(statement, key) {
                    normalize_statements(&body, true);
                }
            }
        }
        "match" => {
            if let Some(arms) = body_of(statement, "arms") {
                if let Ok(arms) = arms.cast::<PyList>() {
                    for arm in arms.iter() {
                        if let Ok(dict) = arm.cast::<PyDict>() {
                            if let Ok(Some(block)) = dict.get_item("block") {
                                normalize_statements(&block, true);
                            }
                        }
                    }
                }
            }
        }
        "block" => {
            if let Some(body) = body_of(statement, "body") {
                normalize_statements(&body, true);
            }
        }
        _ => {}
    }
}

/// `_normalize_tail_positions`, for the native block parser.
pub(crate) fn normalize_statements(statements: &Bound<'_, PyAny>, allow_tail: bool) {
    let Ok(list) = statements.cast::<PyList>() else {
        return;
    };
    let count = list.len();
    for (index, statement) in list.iter().enumerate() {
        let last = index + 1 == count;
        if allow_tail && last {
            normalize_value_children(&statement);
            continue;
        }
        if statement.cast::<PyDict>().is_ok() {
            demote_one(&statement);
        }
    }
}

/// Keep the implicit `ret` only where a block is a value: its final statement.
///
/// Mutates the statement tree in place, like the Python function, and returns
/// the same list so callers can keep using it.
#[pyfunction]
#[pyo3(signature = (statements, allow_tail=false))]
pub fn normalize_tail_positions(
    statements: Bound<'_, PyAny>,
    allow_tail: bool,
) -> PyResult<Bound<'_, PyAny>> {
    normalize_statements(&statements, allow_tail);
    Ok(statements)
}

/// Turn every implicit `ret` inside a statement into a discarded value.
#[pyfunction]
pub fn demote_tail_statements(statements: Bound<'_, PyAny>) -> PyResult<Bound<'_, PyAny>> {
    demote(&statements);
    Ok(statements)
}
