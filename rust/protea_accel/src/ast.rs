use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFloat, PyInt, PyList, PySet, PyString, PyTuple};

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
        if dict_kind(dict).as_deref() == Some("var") {
            if let Some(name) = dict_var_name(dict) {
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
        if dict_kind(dict).as_deref() == Some("var") {
            if let Some(name) = dict_var_name(dict) {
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
        if matches!(dict_kind(dict).as_deref(), Some("postfix") | Some("prefix")) {
            if let Some(target) = dict.get_item("target").ok().flatten() {
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(target_dict) {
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
        if dict_kind(dict).as_deref() == Some("call") {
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
        if dict_kind(dict).as_deref() == Some("call") {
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
        if dict_kind(dict).as_deref() == Some("call") {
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
        if dict_kind(dict).as_deref() == Some("call") {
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
        if dict_kind(dict).as_deref() == Some("call") {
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
        let kind = dict_kind(dict);
        if kind.as_deref() == Some("assign") {
            if let Some(target) = dict.get_item("target").ok().flatten() {
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(target_dict) {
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
                            if dict_kind(target_dict).as_deref() == Some("var") {
                                if let Some(name) = dict_var_name(target_dict) {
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
                    if dict_kind(target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(target_dict) {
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
        if dict_kind(dict).as_deref() == Some("call") {
            if let Some(args_obj) = dict.get_item("args").ok().flatten() {
                if let Ok(args) = args_obj.cast::<PyList>() {
                    for argument in args.iter() {
                        if let Ok(arg_dict) = argument.cast::<PyDict>() {
                            if dict_kind(arg_dict).as_deref() == Some("range") {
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
        if dict_kind(dict).as_deref() == Some("unary")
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
                        if dict_kind(inner_dict).as_deref() == Some("arraylit") {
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
        if dict_kind(dict).as_deref() == Some("unary")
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
                    if dict_kind(target_dict).as_deref() == Some("index") {
                        match target_dict.get_item("base").ok().flatten() {
                            Some(base) => target = base,
                            None => break,
                        }
                    } else {
                        break;
                    }
                }
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(target_dict) {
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
        if dict_kind(dict).as_deref() == Some("unary")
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
                    if dict_kind(target_dict).as_deref() == Some("index") {
                        match target_dict.get_item("base").ok().flatten() {
                            Some(base) => target = base,
                            None => break,
                        }
                    } else {
                        break;
                    }
                }
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    if dict_kind(target_dict).as_deref() == Some("var") {
                        if let Some(name) = dict_var_name(target_dict) {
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

fn clone_ast_value<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    if value.is_none()
        || value.is_instance_of::<PyString>()
        || value.is_instance_of::<PyInt>()
        || value.is_instance_of::<PyFloat>()
        || value.is_instance_of::<PyBytes>()
    {
        return Ok(value.clone());
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        let out = PyDict::new(py);
        for (key, child) in dict.iter() {
            out.set_item(key, clone_ast_value(&child)?)?;
        }
        return Ok(out.into_any());
    }
    if let Ok(list) = value.cast::<PyList>() {
        let out = PyList::empty(py);
        for child in list.iter() {
            out.append(clone_ast_value(&child)?)?;
        }
        return Ok(out.into_any());
    }
    if let Ok(tuple) = value.cast::<PyTuple>() {
        let mut items = Vec::with_capacity(tuple.len());
        for child in tuple.iter() {
            items.push(clone_ast_value(&child)?);
        }
        return Ok(PyTuple::new(py, items)?.into_any());
    }
    let copy_mod = py.import("copy")?;
    let deepcopy = copy_mod.getattr("deepcopy")?;
    deepcopy.call1((value,))
}

#[pyfunction]
pub fn ast_clone(value: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    Ok(clone_ast_value(value)?.unbind())
}

fn collect_marked_type_names(value: &Bound<'_, PyAny>, types: &Bound<'_, PySet>) -> PyResult<()> {
    if value.is_none() {
        return Ok(());
    }
    if value.is_instance_of::<PyDict>()
        || value.is_instance_of::<PyList>()
        || value.is_instance_of::<PyTuple>()
    {
        return Ok(());
    }
    if value.is_instance_of::<PyString>() {
        let mut name = value.extract::<String>()?;
        for prefix in ["&mut ", "&", "*"] {
            if let Some(rest) = name.strip_prefix(prefix) {
                name = rest.to_string();
                break;
            }
        }
        while name.ends_with(']') {
            let Some(start) = name.rfind('[') else {
                break;
            };
            name.truncate(start);
        }
        types.add(name)?;
        return Ok(());
    }
    if let Ok(name) = value.getattr("name") {
        if name.is_instance_of::<PyString>() {
            types.add(name.extract::<String>()?)?;
        }
    }
    for attribute in ["element", "ret"] {
        if let Ok(child) = value.getattr(attribute) {
            if !child.is_none() {
                collect_marked_type_names(&child, types)?;
            }
        }
    }
    for attribute in ["items", "params"] {
        if let Ok(items) = value.getattr(attribute) {
            if !items.is_none() && items.is_truthy()? {
                for item in items.try_iter()? {
                    collect_marked_type_names(&item?, types)?;
                }
            }
        }
    }
    Ok(())
}

fn collect_reference_sets(
    value: &Bound<'_, PyAny>,
    referenced: &Bound<'_, PySet>,
    types: &Bound<'_, PySet>,
) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        let kind = dict
            .get_item("kind")?
            .and_then(|kind| kind.extract::<String>().ok());
        let kind_str = kind.as_deref();
        if matches!(kind_str, Some("call") | Some("fn_ref") | Some("var")) {
            if let Some(name) = dict.get_item("name")? {
                if name.is_instance_of::<PyString>() {
                    referenced.add(name.extract::<String>()?)?;
                }
            }
        }
        for key in ["type", "ret", "target", "_type"] {
            if let Some(child) = dict.get_item(key)? {
                collect_marked_type_names(&child, types)?;
            }
        }
        if kind_str == Some("struct_lit") {
            if let Some(name) = dict.get_item("name")? {
                if name.is_instance_of::<PyString>() {
                    types.add(name.extract::<String>()?)?;
                }
            }
        }
        if kind_str == Some("var") {
            if let Some(name) = dict.get_item("name")? {
                if name.is_instance_of::<PyString>() {
                    let text = name.extract::<String>()?;
                    if let Some((prefix, _)) = text.rsplit_once("::") {
                        types.add(prefix)?;
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_reference_sets(&child, referenced, types)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_reference_sets(&child, referenced, types)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_reference_sets(&child, referenced, types)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn ast_reference_sets(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let referenced = PySet::empty(py)?;
    let types = PySet::empty(py)?;
    collect_reference_sets(value, &referenced, &types)?;
    let result = PyTuple::new(
        py,
        [referenced.into_any(), types.into_any()],
    )?;
    Ok(result.into_any().unbind())
}

fn collect_dynamic_array_names(value: &Bound<'_, PyAny>, names: &mut HashSet<String>) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        let kind = dict.get_item("kind")?.and_then(|k| k.extract::<String>().ok());
        let marker = dict
            .get_item("_vector_dynamic_i64_xor_sum")?
            .map(|v| v.is_truthy())
            .transpose()?
            .unwrap_or(false);
        if kind.as_deref() == Some("for_in") && marker {
            if let Some(iterable) = dict.get_item("iterable")? {
                if let Ok(iterable_dict) = iterable.cast::<PyDict>() {
                    if iterable_dict
                        .get_item("kind")?
                        .and_then(|k| k.extract::<String>().ok())
                        .as_deref()
                        == Some("var")
                    {
                        if let Some(name) = iterable_dict.get_item("name")? {
                            if name.is_instance_of::<PyString>() {
                                names.insert(name.extract::<String>()?);
                            }
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_dynamic_array_names(&child, names)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_dynamic_array_names(&child, names)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_dynamic_array_names(&child, names)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn ast_dynamic_array_names(value: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let mut names = HashSet::new();
    collect_dynamic_array_names(value, &mut names)?;
    Ok(names.into_iter().collect())
}

fn subtree_has_call(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict.get_item("kind")?.and_then(|k| k.extract::<String>().ok()).as_deref() == Some("call") {
            return Ok(true);
        }
        for (key, child) in dict.iter() {
            if let Ok(key_str) = key.extract::<String>() {
                if key_str == "_type" {
                    continue;
                }
            }
            if subtree_has_call(&child)? {
                return Ok(true);
            }
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            if subtree_has_call(&child)? {
                return Ok(true);
            }
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            if subtree_has_call(&child)? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

fn dict_string_field(dict: &Bound<'_, PyDict>, key: &str) -> PyResult<Option<String>> {
    Ok(dict
        .get_item(key)?
        .and_then(|value| value.extract::<String>().ok()))
}

fn collect_compound_loop_targets(
    value: &Bound<'_, PyAny>,
    in_call_loop: bool,
    targets: &mut HashSet<String>,
) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        let kind = dict_string_field(dict, "kind")?;
        if kind.as_deref() == Some("assign") && in_call_loop {
            if let Some(target) = dict.get_item("target")? {
                if let Ok(target_dict) = target.cast::<PyDict>() {
                    let target_kind = dict_string_field(target_dict, "kind")?;
                    let target_name = dict_string_field(target_dict, "name")?;
                    if target_kind.as_deref() == Some("var") {
                        if let Some(target_name) = target_name {
                            if !target_name.is_empty() {
                                if let Some(value_node) = dict.get_item("value")? {
                                    if let Ok(value_dict) = value_node.cast::<PyDict>() {
                                        if dict_string_field(value_dict, "kind")?.as_deref() == Some("binary") {
                                            let mut matches_name = false;
                                            for side in ["left", "right"] {
                                                if let Some(side_node) = value_dict.get_item(side)? {
                                                    if let Ok(side_dict) = side_node.cast::<PyDict>() {
                                                        if dict_string_field(side_dict, "kind")?.as_deref() == Some("var")
                                                            && dict_string_field(side_dict, "name")?.as_deref()
                                                                == Some(target_name.as_str())
                                                        {
                                                            matches_name = true;
                                                            break;
                                                        }
                                                    }
                                                }
                                            }
                                            if matches_name {
                                                targets.insert(target_name);
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        let mut child_in_call_loop = in_call_loop;
        if matches!(kind.as_deref(), Some("while") | Some("for") | Some("for_in")) {
            let body_empty = PyList::empty(value.py());
            let body = dict.get_item("body")?.unwrap_or_else(|| body_empty.into_any());
            child_in_call_loop = subtree_has_call(&body)?;
        }
        for (key, child) in dict.iter() {
            if let Ok(key_str) = key.extract::<String>() {
                if key_str == "_type" {
                    continue;
                }
            }
            collect_compound_loop_targets(&child, child_in_call_loop, targets)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_compound_loop_targets(&child, in_call_loop, targets)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_compound_loop_targets(&child, in_call_loop, targets)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn ast_compound_loop_targets(value: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let mut targets = HashSet::new();
    collect_compound_loop_targets(value, false, &mut targets)?;
    Ok(targets.into_iter().collect())
}

fn walk_loop_constant_counts(
    value: &Bound<'_, PyAny>,
    in_loop: bool,
    loop_weight: i64,
    counts: &mut HashMap<i64, i64>,
) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        let kind = dict_string_field(dict, "kind")?;
        if kind.as_deref() == Some("while") {
            let affine = dict
                .get_item("_affine_batch")?
                .map(|v| v.is_truthy())
                .transpose()?
                .unwrap_or(false);
            let weight = if affine { 100 } else { loop_weight };
            if let Some(cond) = dict.get_item("cond")? {
                walk_loop_constant_counts(&cond, true, weight, counts)?;
            }
            if let Some(body) = dict.get_item("body")? {
                walk_loop_constant_counts(&body, true, weight, counts)?;
            }
            return Ok(());
        }
        if kind.as_deref() == Some("for") {
            for key in ["cond", "body", "post"] {
                if let Some(child) = dict.get_item(key)? {
                    walk_loop_constant_counts(&child, true, loop_weight, counts)?;
                }
            }
            return Ok(());
        }
        if kind.as_deref() == Some("for_in") {
            if let Some(body) = dict.get_item("body")? {
                walk_loop_constant_counts(&body, true, loop_weight, counts)?;
            }
            return Ok(());
        }
        if in_loop && kind.as_deref() == Some("binary") {
            let op = dict_string_field(dict, "op")?;
            if matches!(op.as_deref(), Some("+") | Some("-") | Some("*") | Some("&") | Some("|") | Some("^")) {
                if let Some(rhs) = dict.get_item("right")? {
                    if let Ok(rhs_dict) = rhs.cast::<PyDict>() {
                        if dict_string_field(rhs_dict, "kind")?.as_deref() == Some("int") {
                            let literal = match rhs_dict.get_item("value")? {
                                Some(value) => value.extract::<i128>()?,
                                None => 0,
                            };
                            if !(-(1i128 << 31) <= literal && literal < (1i128 << 31)) {
                                let key = i64::try_from(literal).map_err(|_| {
                                    pyo3::exceptions::PyOverflowError::new_err(
                                        "loop constant does not fit in i64",
                                    )
                                })?;
                                *counts.entry(key).or_insert(0) += loop_weight;
                            }
                        }
                    }
                }
            }
        }
        for (_key, child) in dict.iter() {
            walk_loop_constant_counts(&child, in_loop, loop_weight, counts)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            walk_loop_constant_counts(&child, in_loop, loop_weight, counts)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            walk_loop_constant_counts(&child, in_loop, loop_weight, counts)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn ast_loop_constant_counts(value: &Bound<'_, PyAny>) -> PyResult<HashMap<i64, i64>> {
    let mut counts = HashMap::new();
    walk_loop_constant_counts(value, false, 1, &mut counts)?;
    Ok(counts)
}

fn touch_interval(
    intervals: &mut HashMap<String, (i64, i64)>,
    name: &Bound<'_, PyAny>,
    at: i64,
) -> PyResult<()> {
    if !name.is_instance_of::<PyString>() {
        return Ok(());
    }
    let name = name.extract::<String>()?;
    intervals
        .entry(name)
        .and_modify(|bounds| {
            bounds.0 = bounds.0.min(at);
            bounds.1 = bounds.1.max(at);
        })
        .or_insert((at, at));
    Ok(())
}

fn find_body_declarations(value: &Bound<'_, PyAny>, names: &mut HashSet<String>) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_string_field(dict, "kind")?.as_deref() == Some("var")
            && (dict.contains("type")? || dict.contains("init")?)
        {
            if let Some(name) = dict.get_item("name")? {
                if name.is_instance_of::<PyString>() {
                    names.insert(name.extract::<String>()?);
                }
            }
        }
        for (_key, child) in dict.iter() {
            find_body_declarations(&child, names)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            find_body_declarations(&child, names)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            find_body_declarations(&child, names)?;
        }
    }
    Ok(())
}

fn find_cse_temporaries(value: &Bound<'_, PyAny>, names: &mut HashSet<String>) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_string_field(dict, "kind")?.as_deref() == Some("var")
            && dict
                .get_item("_cse_temp")?
                .map(|v| v.is_truthy())
                .transpose()?
                .unwrap_or(false)
        {
            if let Some(name) = dict.get_item("name")? {
                if name.is_instance_of::<PyString>() {
                    names.insert(name.extract::<String>()?);
                }
            }
        }
        for (_key, child) in dict.iter() {
            find_cse_temporaries(&child, names)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            find_cse_temporaries(&child, names)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            find_cse_temporaries(&child, names)?;
        }
    }
    Ok(())
}

fn walk_live_intervals(
    value: &Bound<'_, PyAny>,
    position: &mut i64,
    intervals: &mut HashMap<String, (i64, i64)>,
) -> PyResult<()> {
    if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            walk_live_intervals(&child, position, intervals)?;
        }
        return Ok(());
    }
    if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            walk_live_intervals(&child, position, intervals)?;
        }
        return Ok(());
    }
    let Ok(dict) = value.cast::<PyDict>() else {
        return Ok(());
    };
    *position += 1;
    let kind = dict_string_field(dict, "kind")?;
    if kind.as_deref() == Some("var") {
        if let Some(name) = dict.get_item("name")? {
            touch_interval(intervals, &name, *position)?;
        }
    }
    if matches!(kind.as_deref(), Some("while") | Some("for") | Some("for_in")) {
        let loop_start = *position;
        let mut loop_names: HashSet<String> = HashSet::new();
        let mut counts: HashMap<String, usize> = HashMap::new();
        collect_var_counts(value, &mut counts);
        loop_names.extend(counts.into_keys());
        if kind.as_deref() == Some("for_in") {
            for key in ["name", "index_name"] {
                if let Some(name) = dict.get_item(key)?.and_then(|v| v.extract::<String>().ok()) {
                    loop_names.insert(name);
                }
            }
        }
        let body = dict.get_item("body")?.unwrap_or_else(|| PyList::empty(value.py()).into_any());
        let mut declarations = HashSet::new();
        find_body_declarations(&body, &mut declarations)?;
        for name in declarations {
            loop_names.remove(&name);
        }
        let mut cse_temporaries = HashSet::new();
        find_cse_temporaries(value, &mut cse_temporaries)?;
        for name in cse_temporaries {
            loop_names.remove(&name);
        }
        for (_key, child) in dict.iter() {
            walk_live_intervals(&child, position, intervals)?;
        }
        let loop_end = *position;
        for name in loop_names {
            let key = PyString::new(value.py(), &name);
            touch_interval(intervals, key.as_any(), loop_start)?;
            touch_interval(intervals, key.as_any(), loop_end)?;
        }
        return Ok(());
    }
    for (_key, child) in dict.iter() {
        walk_live_intervals(&child, position, intervals)?;
    }
    Ok(())
}

#[pyfunction]
pub fn ast_variable_live_intervals(
    py: Python<'_>,
    statements: &Bound<'_, PyAny>,
    params: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let mut intervals: HashMap<String, (i64, i64)> = HashMap::new();
    if !params.is_none() {
        for item in params.try_iter()? {
            let item = item?;
            let name = item.get_item(0)?;
            touch_interval(&mut intervals, &name, 0)?;
        }
    }
    let mut position = 0i64;
    walk_live_intervals(statements, &mut position, &mut intervals)?;
    let result = PyDict::new(py);
    for (name, (start, end)) in intervals {
        result.set_item(name, (start, end))?;
    }
    Ok(result.into_any().unbind())
}

fn walk_type_references(value: &Bound<'_, PyAny>, names: &Bound<'_, PySet>) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        for key in ["type", "ret", "target"] {
            if let Some(child) = dict.get_item(key)? {
                collect_marked_type_names(&child, names)?;
            }
        }
        let kind = dict_string_field(dict, "kind")?;
        if kind.as_deref() == Some("struct_lit") {
            if let Some(name) = dict.get_item("name")? {
                if name.is_instance_of::<PyString>() {
                    names.add(name.extract::<String>()?)?;
                }
            }
        }
        if kind.as_deref() == Some("var") {
            if let Some(name) = dict.get_item("name")? {
                if name.is_instance_of::<PyString>() {
                    let text = name.extract::<String>()?;
                    if let Some((prefix, _)) = text.rsplit_once("::") {
                        names.add(prefix)?;
                    }
                }
            }
        }
        for (key, child) in dict.iter() {
            let key_str = key.extract::<String>().ok();
            if matches!(key_str.as_deref(), Some("type") | Some("ret") | Some("target")) {
                continue;
            }
            if matches!(key_str.as_deref(), Some("params") | Some("fields"))
                && child.is_instance_of::<PyList>()
            {
                for item in child.try_iter()? {
                    let item = item?;
                    let is_sequence = item.is_instance_of::<PyList>() || item.is_instance_of::<PyTuple>();
                    if is_sequence {
                        if let Ok(length) = item.len() {
                            if length == 2 {
                                collect_marked_type_names(&item.get_item(1)?, names)?;
                            }
                        }
                    }
                }
                continue;
            }
            walk_type_references(&child, names)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            walk_type_references(&child, names)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            walk_type_references(&child, names)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn ast_type_references(py: Python<'_>, values: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let names = PySet::empty(py)?;
    for value in values.try_iter()? {
        walk_type_references(&value?, &names)?;
    }
    Ok(names.into_any().unbind())
}

fn collect_match_arms_into(
    value: &Bound<'_, PyAny>,
    arms: &Bound<'_, PyList>,
) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_string_field(dict, "kind")?.as_deref() == Some("match") {
            let node_arms = dict.get_item("arms")?.ok_or_else(|| {
                pyo3::exceptions::PyKeyError::new_err("arms")
            })?;
            for arm in node_arms.try_iter()? {
                let arm = arm?;
                if arm.is_instance_of::<PyDict>() {
                    arms.append(arm)?;
                }
            }
        }
        for (_key, child) in dict.iter() {
            collect_match_arms_into(&child, arms)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_match_arms_into(&child, arms)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn ast_match_arms(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let arms = PyList::empty(py);
    collect_match_arms_into(value, &arms)?;
    Ok(arms.into_any().unbind())
}

fn collect_display_calls_into(
    value: &Bound<'_, PyAny>,
    calls: &Bound<'_, PyList>,
) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if dict_string_field(dict, "kind")?.as_deref() == Some("call")
            && dict_string_field(dict, "_native_lowering")?.as_deref() == Some("display")
        {
            let standalone = dict
                .get_item("_standalone_syscall")?
                .map(|v| v.is_truthy())
                .transpose()?
                .unwrap_or(false);
            if !standalone {
                calls.append(value)?;
            }
        }
        for (_key, child) in dict.iter() {
            collect_display_calls_into(&child, calls)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            collect_display_calls_into(&child, calls)?;
        }
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        for child in tuple.iter() {
            collect_display_calls_into(&child, calls)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn ast_display_calls(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let calls = PyList::empty(py);
    collect_display_calls_into(value, &calls)?;
    Ok(calls.into_any().unbind())
}
