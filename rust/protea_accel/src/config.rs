//! Configuration parsing that used to live in `protea/cfg.py` and
//! `protea/path_aliases.py`.
//!
//! Both modules are pure functions over strings: they read `--cfg` specs and
//! the `paths` table of a manifest. Moving them here keeps the validation and
//! the matching rules in one place and leaves the Python wrapper to build the
//! small value objects the rest of the compiler expects.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyList, PyString, PyTuple};

fn default_values() -> Vec<(String, String)> {
    [
        ("target_os", "linux"),
        ("target_arch", "x86_64"),
        ("target_family", "unix"),
        ("target_pointer_width", "64"),
        ("target_endian", "little"),
        ("endian", "little"),
    ]
    .iter()
    .map(|(key, value)| ((*key).to_string(), (*value).to_string()))
    .collect()
}

fn push_unique(items: &mut Vec<String>, value: &str) {
    if !items.iter().any(|item| item == value) {
        items.push(value.to_string());
    }
}

/// Parse `--cfg` specifications into the three containers of `CfgContext`.
///
/// A spec without `=` is a flag, `feature=x` is a feature, and any other
/// `key=value` overrides a target value. The built-in Linux x86-64 values are
/// always present first, so an override keeps its original position, exactly
/// like the Python dictionary it replaces.
#[pyfunction]
pub fn cfg_from_specs(
    specs: Vec<String>,
) -> PyResult<(Vec<String>, Vec<(String, String)>, Vec<String>)> {
    let mut flags: Vec<String> = Vec::new();
    for flag in ["linux", "unix", "protea", "x86_64"] {
        push_unique(&mut flags, flag);
    }
    let mut values = default_values();
    let mut features: Vec<String> = Vec::new();
    for raw in specs {
        let spec = raw.trim();
        if spec.is_empty() {
            continue;
        }
        let Some((key, raw_value)) = spec.split_once('=') else {
            push_unique(&mut flags, spec);
            continue;
        };
        let key = key.trim();
        let mut value = raw_value.trim();
        if value.len() >= 2 {
            let first = value.as_bytes()[0];
            if (first == b'"' || first == b'\'') && value.as_bytes()[value.len() - 1] == first {
                value = &value[1..value.len() - 1];
            }
        }
        if key.is_empty() {
            return Err(PyValueError::new_err("empty --cfg key"));
        }
        if key == "feature" {
            push_unique(&mut features, value);
        } else if let Some(slot) = values.iter_mut().find(|(name, _)| name == key) {
            slot.1 = value.to_string();
        } else {
            values.push((key.to_string(), value.to_string()));
        }
    }
    Ok((flags, values, features))
}

fn split_pattern(pattern: &str) -> Option<(String, String)> {
    let (prefix, suffix) = pattern.split_once('*')?;
    Some((prefix.to_string(), suffix.to_string()))
}

fn capture<'a>(pattern: &str, specifier: &'a str) -> Option<&'a str> {
    let Some((prefix, suffix)) = split_pattern(pattern) else {
        return if specifier == pattern { Some("") } else { None };
    };
    if !specifier.starts_with(&prefix) || !specifier.ends_with(&suffix) {
        return None;
    }
    let end = specifier.len() - suffix.len();
    if end < prefix.len() {
        return None;
    }
    Some(&specifier[prefix.len()..end])
}

fn as_targets(value: &Bound<'_, PyAny>, pattern: &str, source: &str) -> PyResult<Vec<String>> {
    let items: Vec<Bound<'_, PyAny>> = if let Ok(text) = value.cast::<PyString>() {
        vec![text.clone().into_any()]
    } else if let Ok(list) = value.cast::<PyList>() {
        if list.is_empty() {
            return Err(PyValueError::new_err(format!(
                "{source}: path alias '{pattern}' must map to a non-empty string or an array of non-empty strings"
            )));
        }
        list.iter().collect()
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        if tuple.is_empty() {
            return Err(PyValueError::new_err(format!(
                "{source}: path alias '{pattern}' must map to a non-empty string or an array of non-empty strings"
            )));
        }
        tuple.iter().collect()
    } else {
        return Err(PyValueError::new_err(format!(
            "{source}: path alias '{pattern}' must map to a non-empty string or an array of non-empty strings"
        )));
    };
    let mut targets: Vec<String> = Vec::new();
    for item in items {
        let Ok(text) = item.cast::<PyString>() else {
            return Err(PyValueError::new_err(format!(
                "{source}: path alias '{pattern}' contains an invalid target; expected non-empty strings"
            )));
        };
        let target = text.to_string_lossy().into_owned();
        if target.is_empty() {
            return Err(PyValueError::new_err(format!(
                "{source}: path alias '{pattern}' contains an invalid target; expected non-empty strings"
            )));
        }
        if target.matches('*').count() > 1 {
            return Err(PyValueError::new_err(format!(
                "{source}: path alias '{pattern}' target '{target}' contains more than one '*'"
            )));
        }
        let pattern_has_star = pattern.contains('*');
        let target_has_star = target.contains('*');
        if pattern_has_star && !target_has_star {
            return Err(PyValueError::new_err(format!(
                "{source}: path alias '{pattern}' target '{target}' must contain one '*'"
            )));
        }
        if !pattern_has_star && target_has_star {
            return Err(PyValueError::new_err(format!(
                "{source}: path alias '{pattern}' cannot target '{target}' because the pattern has no '*'"
            )));
        }
        push_unique(&mut targets, &target);
    }
    Ok(targets)
}

/// Validate one `paths` entry and return `(pattern, targets, prefix, suffix)`.
#[pyfunction]
pub fn path_alias_entry(
    pattern: String,
    targets: &Bound<'_, PyAny>,
    source: String,
) -> PyResult<(String, Vec<String>, String, String)> {
    if pattern.matches('*').count() > 1 {
        return Err(PyValueError::new_err(format!(
            "{source}: path alias '{pattern}' contains more than one '*'"
        )));
    }
    let values = as_targets(targets, &pattern, &source)?;
    let (prefix, suffix) =
        split_pattern(&pattern).unwrap_or_else(|| (String::new(), String::new()));
    Ok((pattern, values, prefix, suffix))
}

/// Return the matching alias index and the wildcard capture, if any.
///
/// Exact keys win. Wildcard keys are selected by the longest prefix before
/// `*`, then the longest suffix, then the earliest declaration, which is the
/// TypeScript `paths` rule.
#[pyfunction]
pub fn match_path_alias(specifier: &str, patterns: Vec<String>) -> Option<(usize, String)> {
    let mut exact: Option<(usize, String)> = None;
    let mut wildcard: Option<(usize, usize, usize, String)> = None;
    for (index, pattern) in patterns.iter().enumerate() {
        let Some(found) = capture(pattern, specifier) else {
            continue;
        };
        let Some((prefix, suffix)) = split_pattern(pattern) else {
            if exact.is_none() {
                exact = Some((index, found.to_string()));
            }
            continue;
        };
        let candidate = (prefix.len(), suffix.len(), usize::MAX - index);
        let better = wildcard
            .as_ref()
            .map(|(best_prefix, best_suffix, best_index, _)| {
                candidate > (*best_prefix, *best_suffix, *best_index)
            })
            .unwrap_or(true);
        if better {
            wildcard = Some((candidate.0, candidate.1, candidate.2, found.to_string()));
        }
    }
    if let Some((index, found)) = exact {
        return Some((index, found));
    }
    wildcard.map(|(_, _, index, found)| (usize::MAX - index, found))
}
