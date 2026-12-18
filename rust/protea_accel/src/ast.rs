use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};

static LOWERED_CALLS: OnceLock<HashSet<String>> = OnceLock::new();

#[pyfunction]
pub fn set_intrinsic_names(names: Vec<String>) {
    let _ = LOWERED_CALLS.set(names.into_iter().collect());
}

fn dict_kind(dict: &Bound<'_, PyDict>) -> Option<String> {
    dict.get_item("kind")
        .ok()
        .flatten()
        .and_then(|value| value.extract::<String>().ok())
}

fn dict_var_name(dict: &Bound<'_, PyDict>) -> Option<String> {
    dict.get_item("name")
        .ok()
        .flatten()
        .and_then(|value| value.extract::<String>().ok())
}

fn collect_var_counts(value: &Bound<'_, PyAny>, counts: &mut HashMap<String, usize>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_kind(&dict).as_deref() == Some("var") {
            if let Some(name) = dict_var_name(&dict) {
                *counts.entry(name).or_insert(0) += 1;
            }
        }
        for (_key, child) in dict.iter() {
            collect_var_counts(&child, counts);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_var_counts(&child, counts);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_var_counts(&child, counts);
        }
    }
}

#[pyfunction]
pub fn ast_var_counts(value: &Bound<'_, PyAny>) -> HashMap<String, usize> {
    let mut counts = HashMap::new();
    collect_var_counts(value, &mut counts);
    counts
}

fn collect_names(value: &Bound<'_, PyAny>, names: &mut HashSet<String>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_kind(&dict).as_deref() == Some("var") {
            if let Some(name) = dict_var_name(&dict) {
                names.insert(name);
            }
        }
        for (_key, child) in dict.iter() {
            collect_names(&child, names);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_names(&child, names);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_names(&child, names);
        }
    }
}

#[pyfunction]
pub fn ast_names(value: &Bound<'_, PyAny>) -> Vec<String> {
    let mut names = HashSet::new();
    collect_names(value, &mut names);
    names.into_iter().collect()
}

fn collect_updated_names(value: &Bound<'_, PyAny>, names: &mut HashSet<String>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        if matches!(
            dict_kind(&dict).as_deref(),
            Some("postfix") | Some("prefix")
        ) {
            if let Some(target) = dict.get_item("target").ok().flatten() {
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(&target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(&target_dict) {
                            names.insert(name);
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_updated_names(&child, names);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_updated_names(&child, names);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_updated_names(&child, names);
        }
    }
}

#[pyfunction]
pub fn ast_updated_var_names(value: &Bound<'_, PyAny>) -> Vec<String> {
    let mut names = HashSet::new();
    collect_updated_names(value, &mut names);
    names.into_iter().collect()
}

fn count_calls(value: &Bound<'_, PyAny>) -> usize {
    if let Ok(dict) = value.cast::<PyDict>() {
        let mut own = 0usize;
        if dict_kind(&dict).as_deref() == Some("call") {
            let lowered = match dict.get_item("name").ok().flatten() {
                Some(name) => match name.extract::<String>() {
                    Ok(text) => LOWERED_CALLS
                        .get()
                        .map(|set| set.contains(&text))
                        .unwrap_or(false),
                    Err(_) => false,
                },
                _ => false,
            };
            if !lowered {
                own = 1;
            }
        }
        for (_key, child) in dict.iter() {
            own += count_calls(&child);
        }
        own
    } else if let Ok(list) = value.cast::<PyList>() {
        list.iter().map(|child| count_calls(&child)).sum()
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        tuple.iter().map(|child| count_calls(&child)).sum()
    } else {
        0
    }
}

#[pyfunction]
pub fn ast_call_count(value: &Bound<'_, PyAny>) -> usize {
    count_calls(value)
}

fn contains_call(value: &Bound<'_, PyAny>) -> bool {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_kind(&dict).as_deref() == Some("call") {
            return true;
        }
        for (_key, child) in dict.iter() {
            if contains_call(&child) {
                return true;
            }
        }
        false
    } else if let Ok(list) = value.cast::<PyList>() {
        list.iter().any(|child| contains_call(&child))
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        tuple.iter().any(|child| contains_call(&child))
    } else {
        false
    }
}

#[pyfunction]
pub fn ast_contains_call(value: &Bound<'_, PyAny>) -> bool {
    contains_call(value)
}

fn blocked_loops(value: &Bound<'_, PyAny>, blockers: &HashSet<String>) -> bool {
    if let Ok(dict) = value.cast::<PyDict>() {
        for blocker in blockers {
            if let Some(flag) = dict.get_item(blocker).ok().flatten() {
                if flag.is_truthy().unwrap_or(false) {
                    return true;
                }
            }
        }
        for (_key, child) in dict.iter() {
            if blocked_loops(&child, blockers) {
                return true;
            }
        }
        false
    } else if let Ok(list) = value.cast::<PyList>() {
        list.iter().any(|child| blocked_loops(&child, blockers))
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        tuple.iter().any(|child| blocked_loops(&child, blockers))
    } else {
        false
    }
}

#[pyfunction]
pub fn xmm_f64_loops_allowed(value: &Bound<'_, PyAny>, blockers: Vec<String>) -> bool {
    let blocker_set: HashSet<String> = blockers.into_iter().collect();
    !blocked_loops(value, &blocker_set)
}

static BUILTIN_CALLS: OnceLock<HashSet<String>> = OnceLock::new();

#[pyfunction]
pub fn set_builtin_names(names: Vec<String>) {
    let _ = BUILTIN_CALLS.set(names.into_iter().collect());
}

fn nonintrinsic_call_count(value: &Bound<'_, PyAny>) -> usize {
    if let Ok(dict) = value.cast::<PyDict>() {
        let mut count = 0usize;
        if dict_kind(&dict).as_deref() == Some("call") {
            let standalone = dict
                .get_item("_standalone_syscall")
                .ok()
                .flatten()
                .map(|v| v.is_truthy().unwrap_or(false))
                .unwrap_or(false);
            if !standalone {
                let builtin = dict
                    .get_item("name")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract::<String>().ok())
                    .map(|name| {
                        BUILTIN_CALLS
                            .get()
                            .map(|set| set.contains(&name))
                            .unwrap_or(false)
                    })
                    .unwrap_or(false);
                if !builtin {
                    count += 1;
                }
            }
        }
        for (_key, child) in dict.iter() {
            count += nonintrinsic_call_count(&child);
        }
        count
    } else if let Ok(list) = value.cast::<PyList>() {
        list.iter()
            .map(|child| nonintrinsic_call_count(&child))
            .sum()
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        tuple
            .iter()
            .map(|child| nonintrinsic_call_count(&child))
            .sum()
    } else {
        0
    }
}

#[pyfunction]
pub fn ast_nonintrinsic_call_count(value: &Bound<'_, PyAny>) -> usize {
    nonintrinsic_call_count(value)
}

fn staging_pressure(value: &Bound<'_, PyAny>) -> usize {
    if let Ok(dict) = value.cast::<PyDict>() {
        let mut pressure = 0usize;
        if dict_kind(&dict).as_deref() == Some("call") {
            if let Some(args_obj) = dict.get_item("args").ok().flatten() {
                if let Ok(args) = args_obj.cast::<PyList>() {
                    let len = args.len();
                    if len > 1 {
                        for index in 0..(len - 1) {
                            if let Ok(arg) = args.get_item(index) {
                                if contains_call(&arg) {
                                    pressure += 1;
                                }
                            }
                        }
                    }
                } else if let Ok(args) = args_obj.cast::<PyTuple>() {
                    let len = args.len();
                    if len > 1 {
                        for index in 0..(len - 1) {
                            if let Ok(arg) = args.get_item(index) {
                                if contains_call(&arg) {
                                    pressure += 1;
                                }
                            }
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            pressure = pressure.max(staging_pressure(&child));
        }
        pressure
    } else if let Ok(list) = value.cast::<PyList>() {
        list.iter()
            .map(|child| staging_pressure(&child))
            .max()
            .unwrap_or(0)
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        tuple
            .iter()
            .map(|child| staging_pressure(&child))
            .max()
            .unwrap_or(0)
    } else {
        0
    }
}

#[pyfunction]
pub fn ast_nested_call_staging_pressure(value: &Bound<'_, PyAny>) -> usize {
    staging_pressure(value)
}

fn collect_call_end_positions(
    value: &Bound<'_, PyAny>,
    position: &mut usize,
    positions: &mut Vec<usize>,
) {
    if let Ok(dict) = value.cast::<PyDict>() {
        *position += 1;
        for (_key, child) in dict.iter() {
            collect_call_end_positions(&child, position, positions);
        }
        if dict_kind(&dict).as_deref() == Some("call") {
            positions.push(*position);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_call_end_positions(&child, position, positions);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_call_end_positions(&child, position, positions);
        }
    }
}

#[pyfunction]
pub fn ast_call_end_positions(value: &Bound<'_, PyAny>) -> Vec<usize> {
    let mut positions = Vec::new();
    let mut position = 0usize;
    collect_call_end_positions(value, &mut position, &mut positions);
    positions
}

fn collect_written_names(value: &Bound<'_, PyAny>, names: &mut HashSet<String>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        let kind = dict_kind(&dict);
        if kind.as_deref() == Some("assign") {
            if let Some(target) = dict.get_item("target").ok().flatten() {
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(&target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(&target_dict) {
                            names.insert(name);
                        }
                    }
                }
            }
        } else if kind.as_deref() == Some("assign_multi") {
            if let Some(targets_obj) = dict.get_item("targets").ok().flatten() {
                if let Ok(targets) = targets_obj.cast::<PyList>() {
                    for target in targets.iter() {
                        if let Ok(target_dict) = target.cast::<PyDict>() {
                            if dict_kind(&target_dict).as_deref() == Some("var") {
                                if let Some(name) = dict_var_name(&target_dict) {
                                    names.insert(name);
                                }
                            }
                        }
                    }
                }
            }
        } else if kind.as_deref() == Some("postfix") {
            if let Some(target) = dict.get_item("target").ok().flatten() {
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(&target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(&target_dict) {
                            names.insert(name);
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_written_names(&child, names);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_written_names(&child, names);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_written_names(&child, names);
        }
    }
}

#[pyfunction]
pub fn ast_written_names(value: &Bound<'_, PyAny>) -> Vec<String> {
    let mut names = HashSet::new();
    collect_written_names(value, &mut names);
    names.into_iter().collect()
}

fn collect_range_call_args(value: &Bound<'_, PyAny>, result: &mut Vec<Py<PyAny>>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_kind(&dict).as_deref() == Some("call") {
            if let Some(args_obj) = dict.get_item("args").ok().flatten() {
                if let Ok(args) = args_obj.cast::<PyList>() {
                    for argument in args.iter() {
                        if let Ok(arg_dict) = argument.cast::<PyDict>() {
                            if dict_kind(&arg_dict).as_deref() == Some("range") {
                                result.push(arg_dict.as_any().clone().unbind());
                            }
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_range_call_args(&child, result);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_range_call_args(&child, result);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_range_call_args(&child, result);
        }
    }
}

#[pyfunction]
pub fn ast_find_range_call_args(value: &Bound<'_, PyAny>) -> Vec<Py<PyAny>> {
    let mut result = Vec::new();
    collect_range_call_args(value, &mut result);
    result
}

fn collect_slice_literal_nodes(value: &Bound<'_, PyAny>, result: &mut Vec<Py<PyAny>>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_kind(&dict).as_deref() == Some("unary")
            && dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|v| v.extract::<String>().ok())
                .as_deref()
                == Some("&")
        {
            let fixed = dict
                .get_item("_slice_fixed")
                .ok()
                .flatten()
                .map(|v| v.is_truthy().unwrap_or(false))
                .unwrap_or(false);
            if fixed {
                if let Some(inner) = dict.get_item("value").ok().flatten() {
                    if let Ok(inner_dict) = inner.cast::<PyDict>() {
                        if dict_kind(&inner_dict).as_deref() == Some("arraylit") {
                            result.push(dict.as_any().clone().unbind());
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_slice_literal_nodes(&child, result);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_slice_literal_nodes(&child, result);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_slice_literal_nodes(&child, result);
        }
    }
}

#[pyfunction]
pub fn ast_find_slice_literal_nodes(value: &Bound<'_, PyAny>) -> Vec<Py<PyAny>> {
    let mut result = Vec::new();
    collect_slice_literal_nodes(value, &mut result);
    result
}

fn collect_address_taken_blocks(
    value: &Bound<'_, PyAny>,
    active: &mut Vec<usize>,
    result: &mut HashMap<usize, HashSet<String>>,
) {
    if let Ok(list) = value.cast::<PyList>() {
        let block_id = list.as_ptr() as usize;
        result.entry(block_id).or_default();
        active.push(block_id);
        for child in list.iter() {
            collect_address_taken_blocks(&child, active, result);
        }
        active.pop();
        return;
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_kind(&dict).as_deref() == Some("unary")
            && matches!(
                dict.get_item("op")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract::<String>().ok())
                    .as_deref(),
                Some("&") | Some("&mut") | Some("&raw")
            )
        {
            if let Some(mut target) = dict.get_item("value").ok().flatten() {
                loop {
                    let Ok(target_dict) = target.cast::<PyDict>() else {
                        break;
                    };
                    if dict_kind(&target_dict).as_deref() == Some("index") {
                        match target_dict.get_item("base").ok().flatten() {
                            Some(base) => target = base,
                            None => break,
                        }
                    } else {
                        break;
                    }
                }
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(&target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(&target_dict) {
                            let raw_pointer = target_dict
                                .get_item("_type")
                                .ok()
                                .flatten()
                                .and_then(|v| v.extract::<String>().ok())
                                .map(|text| text.starts_with('*'))
                                .unwrap_or(false);
                            if !raw_pointer {
                                for block_id in active.iter() {
                                    if let Some(set) = result.get_mut(block_id) {
                                        set.insert(name.clone());
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_address_taken_blocks(&child, active, result);
        }
        return;
    }
    if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_address_taken_blocks(&child, active, result);
        }
    }
}

#[pyfunction]
pub fn ast_address_taken_by_block(value: &Bound<'_, PyAny>) -> HashMap<usize, Vec<String>> {
    let mut result: HashMap<usize, HashSet<String>> = HashMap::new();
    let mut active: Vec<usize> = Vec::new();
    collect_address_taken_blocks(value, &mut active, &mut result);
    result
        .into_iter()
        .map(|(block, names)| (block, names.into_iter().collect()))
        .collect()
}

fn collect_address_taken_names(value: &Bound<'_, PyAny>, names: &mut HashSet<String>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_kind(&dict).as_deref() == Some("unary")
            && matches!(
                dict.get_item("op")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract::<String>().ok())
                    .as_deref(),
                Some("&") | Some("&mut") | Some("&raw")
            )
        {
            if let Some(mut target) = dict.get_item("value").ok().flatten() {
                loop {
                    let Ok(target_dict) = target.cast::<PyDict>() else {
                        break;
                    };
                    if dict_kind(&target_dict).as_deref() == Some("index") {
                        match target_dict.get_item("base").ok().flatten() {
                            Some(base) => target = base,
                            None => break,
                        }
                    } else {
                        break;
                    }
                }
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(&target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(&target_dict) {
                            let raw_pointer = target_dict
                                .get_item("_type")
                                .ok()
                                .flatten()
                                .and_then(|v| v.extract::<String>().ok())
                                .map(|text| text.starts_with('*'))
                                .unwrap_or(false);
                            if !raw_pointer {
                                names.insert(name);
                            }
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_address_taken_names(&child, names);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_address_taken_names(&child, names);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_address_taken_names(&child, names);
        }
    }
}

#[pyfunction]
pub fn ast_address_taken_names(value: &Bound<'_, PyAny>) -> Vec<String> {
    let mut names = HashSet::new();
    collect_address_taken_names(value, &mut names);
    names.into_iter().collect()
}

fn fill_locations(value: &Bound<'_, PyAny>, line: i64, col: i64, path: Option<&str>) {
    if let Ok(dict) = value.cast::<PyDict>() {
        let has_kind = dict
            .get_item("kind")
            .ok()
            .flatten()
            .map(|v| v.is_truthy().unwrap_or(false))
            .unwrap_or(false);
        let has_line = dict.contains("_line").unwrap_or(false);
        if has_kind && !has_line {
            let _ = dict.set_item("_line", line);
            let _ = dict.set_item("_col", col);
            if let Some(path_value) = path {
                let _ = dict.set_item("_path", path_value);
            }
        }
        for (key, child) in dict.iter() {
            let key_name = key.extract::<String>().ok();
            if matches!(
                key_name.as_deref(),
                Some("_line") | Some("_col") | Some("_path")
            ) {
                continue;
            }
            fill_locations(&child, line, col, path);
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            fill_locations(&child, line, col, path);
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            fill_locations(&child, line, col, path);
        }
    }
}

#[pyfunction]
pub fn ast_fill_locations(value: &Bound<'_, PyAny>, line: i64, col: i64, path: Option<String>) {
    fill_locations(value, line, col, path.as_deref());
}
