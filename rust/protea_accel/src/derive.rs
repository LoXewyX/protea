//! Derive template rendering and field classification.
//!
//! `protea/attributes.py` is the reference: a mustache-style template with
//! `{{name}}` substitutions and `{{#section}}..{{/section}}` blocks, plus the
//! manifest-driven field kinds that build the template context. The Rust
//! versions keep the same context values and error messages.

use pyo3::exceptions::{PyIndexError, PyKeyError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::HashSet;

const DEFAULT_FIELD_ERRORS: [(&str, &str); 3] = [
    (
        "reference",
        "type {owner}: field {field!r} has type {type!r}, which @derive({derive}) cannot read back",
    ),
    (
        "aggregate",
        "type {owner}: field {field!r} has type {type}, which @derive({derive}) does not support",
    ),
    (
        "unsupported",
        "type {owner}: field {field!r} has type {type!r}, which @derive({derive}) does not support",
    ),
];

pub(crate) fn protea_error(py: Python<'_>, message: impl Into<String>) -> PyErr {
    let error_type = match py
        .import("protea.errors")
        .and_then(|module| module.getattr("ProteaError"))
    {
        Ok(class) => class,
        Err(error) => return error,
    };
    match error_type.call1((message.into(),)) {
        Ok(instance) => PyErr::from_value(instance),
        Err(error) => error,
    }
}

fn py_repr(py: Python<'_>, text: &str) -> PyResult<String> {
    Ok(PyString::new(py, text).repr()?.to_string_lossy().into_owned())
}

fn format_value(
    py: Python<'_>,
    template: &str,
    values: &Bound<'_, PyDict>,
) -> PyResult<String> {
    let py_template = PyString::new(py, template);
    let formatted = py_template.call_method("format", (), Some(values));
    match formatted {
        Ok(value) => value.extract::<String>(),
        Err(error) => {
            if error.is_instance_of::<PyKeyError>(py) || error.is_instance_of::<PyIndexError>(py) {
                let message = format!(
                    "invalid derive template expression {}: {}",
                    py_repr(py, template)?,
                    error.value(py).str()?.to_string_lossy()
                );
                Err(protea_error(py, message))
            } else {
                Err(error)
            }
        }
    }
}

fn resolve_template_path(
    py: Python<'_>,
    manifest: &Bound<'_, PyAny>,
    relative: &str,
    label: &str,
) -> PyResult<String> {
    let parent = manifest.getattr("parent")?;
    let joined = parent.call_method1("joinpath", (relative,))?;
    let resolved = joined.call_method0("resolve")?;
    let is_file: bool = resolved.call_method0("is_file")?.extract()?;
    let path_text = resolved.str()?.to_string_lossy().into_owned();
    if !is_file {
        let message = format!(
            "template {} for {} not found: {}",
            py_repr(py, relative)?,
            py_repr(py, label)?,
            path_text
        );
        return Err(protea_error(py, message));
    }
    Ok(path_text)
}

#[derive(Debug)]
enum Tag {
    Text(String),
    Var(String),
    Open(String),
    Close,
}

fn split_tags(template: &str) -> Vec<Tag> {
    let mut parts: Vec<Tag> = Vec::new();
    let mut position: usize = 0;
    let bytes = template.as_bytes();
    while position < template.len() {
        let Some(relative) = template[position..].find("{{") else {
            break;
        };
        let start = position + relative;
        let after_open = start + 2;
        let Some(close_relative) = template[after_open..].find("}}") else {
            break;
        };
        let end = after_open + close_relative;
        if start > position {
            parts.push(Tag::Text(template[position..start].to_string()));
        }
        let tag = template[after_open..end].trim();
        if let Some(name) = tag.strip_prefix('#') {
            parts.push(Tag::Open(name.trim().to_string()));
        } else if tag.starts_with('/') {
            parts.push(Tag::Close);
        } else {
            parts.push(Tag::Var(tag.to_string()));
        }
        position = end + 2;
    }
    if position < template.len() {
        parts.push(Tag::Text(template[position..].to_string()));
    }
    let _ = bytes;
    parts
}

#[derive(Debug)]
enum Node {
    Text(String),
    Var(String),
    Section(String, Vec<Node>),
}

fn parse_nodes(tags: &[Tag], position: &mut usize, inside_section: bool) -> Vec<Node> {
    let mut nodes: Vec<Node> = Vec::new();
    while *position < tags.len() {
        match &tags[*position] {
            Tag::Text(text) => {
                nodes.push(Node::Text(text.clone()));
                *position += 1;
            }
            Tag::Var(name) => {
                nodes.push(Node::Var(name.clone()));
                *position += 1;
            }
            Tag::Open(name) => {
                *position += 1;
                let children = parse_nodes(tags, position, true);
                nodes.push(Node::Section(name.clone(), children));
            }
            Tag::Close => {
                *position += 1;
                if inside_section {
                    return nodes;
                }
            }
        }
    }
    nodes
}

fn render_nodes(
    py: Python<'_>,
    nodes: &[Node],
    context: &Bound<'_, PyDict>,
    out: &mut String,
) -> PyResult<()> {
    for node in nodes {
        match node {
            Node::Text(text) => out.push_str(text),
            Node::Var(name) => {
                if let Some(value) = context.get_item(name)? {
                    if !value.is_none() {
                        out.push_str(&value.str()?.to_string_lossy());
                    }
                }
            }
            Node::Section(name, children) => {
                let Some(value) = context.get_item(name)? else {
                    continue;
                };
                if let Ok(list) = value.cast::<PyList>() {
                    for item in list.iter() {
                        let child_object = context.call_method0("copy")?;
                        let child = child_object
                            .cast_into::<PyDict>()
                            .map_err(|error| PyErr::from(error))?;
                        if let Ok(item_dict) = item.cast::<PyDict>() {
                            for (key, child_value) in item_dict.iter() {
                                child.set_item(key, child_value)?;
                            }
                        }
                        render_nodes(py, children, &child, out)?;
                    }
                } else if value.is_truthy()? {
                    render_nodes(py, children, context, out)?;
                }
            }
        }
    }
    Ok(())
}

pub(crate) fn render_template_text(
    py: Python<'_>,
    template: &str,
    context: &Bound<'_, PyDict>,
) -> PyResult<String> {
    let tags = split_tags(template);
    let mut position = 0;
    let nodes = parse_nodes(&tags, &mut position, false);
    let mut out = String::new();
    render_nodes(py, &nodes, context, &mut out)?;
    Ok(out)
}

/// Render a mustache-style template file with a Python context dict.
#[pyfunction]
pub fn render_template(
    py: Python<'_>,
    path: &str,
    context: &Bound<'_, PyDict>,
) -> PyResult<String> {
    let template = std::fs::read_to_string(path)
        .map_err(|error| PyErr::new::<pyo3::exceptions::PyOSError, _>(error.to_string()))?;
    render_template_text(py, &template, context)
}

fn field_error(
    py: Python<'_>,
    spec: &Bound<'_, PyDict>,
    kind: &str,
    owner: &str,
    field_name: &str,
    field_type: &Bound<'_, PyAny>,
) -> PyErr {
    let messages = spec
        .get_item("field_errors")
        .ok()
        .flatten()
        .filter(|value| !value.is_none());
    let template = messages
        .and_then(|messages| messages.cast::<PyDict>().ok().and_then(|dict| dict.get_item(kind).ok().flatten()))
        .filter(|value| value.is_truthy().unwrap_or(false))
        .and_then(|value| value.extract::<String>().ok())
        .or_else(|| {
            DEFAULT_FIELD_ERRORS
                .iter()
                .find(|(name, _)| *name == kind)
                .map(|(_, message)| (*message).to_string())
        })
        .unwrap_or_default();
    let type_text = if kind == "aggregate" {
        match py
            .import("protea.typesys")
            .and_then(|module| module.getattr("type_name"))
            .and_then(|func| func.call1((field_type,)))
            .and_then(|value| value.extract::<String>())
        {
            Ok(text) => text,
            Err(_) => field_type.str().map(|value| value.to_string_lossy().into_owned()).unwrap_or_default(),
        }
    } else {
        field_type
            .str()
            .map(|value| value.to_string_lossy().into_owned())
            .unwrap_or_default()
    };
    let derive_name = spec
        .get_item("name")
        .ok()
        .flatten()
        .map(|value| value.str().map(|text| text.to_string_lossy().into_owned()).unwrap_or_default())
        .unwrap_or_default();
    let values = PyDict::new(py);
    let _ = values.set_item("owner", owner);
    let _ = values.set_item("field", field_name);
    let _ = values.set_item("type", type_text);
    let _ = values.set_item("derive", derive_name);
    match format_value(py, &template, &values) {
        Ok(message) => protea_error(py, message),
        Err(error) => error,
    }
}

fn match_kind<'py>(
    py: Python<'py>,
    kind_spec: &Bound<'py, PyDict>,
    field_type: &str,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    let types = kind_spec.get_item("types")?;
    let mut overrides: Option<Bound<'py, PyDict>> = None;
    match types {
        Some(types) if !types.is_none() && types.cast::<PyDict>().is_ok() => {
            let types_dict = types.cast::<PyDict>()?;
            if types_dict.contains(field_type)? {
                match types_dict.get_item(field_type)? {
                    Some(value) if value.is_truthy()? => {
                        overrides = Some(value.cast::<PyDict>()?.clone());
                    }
                    _ => overrides = Some(PyDict::new(py)),
                }
            }
        }
        Some(types) if !types.is_none() && types.cast::<PyList>().is_ok() => {
            let types_list = types.cast::<PyList>()?;
            let found = types_list.iter().any(|item| {
                item.extract::<String>()
                    .map(|text| text == field_type)
                    .unwrap_or(false)
            });
            if found {
                overrides = Some(PyDict::new(py));
            }
        }
        _ => {
            if kind_spec
                .get_item("fallback")?
                .map(|value| value.is_truthy())
                .transpose()?
                .unwrap_or(false)
            {
                overrides = Some(PyDict::new(py));
            }
        }
    }
    let Some(overrides) = overrides else {
        return Ok(None);
    };
    let merged = PyDict::new(py);
    for (key, value) in kind_spec.iter() {
        let key_text = key.extract::<String>().ok().unwrap_or_default();
        if key_text == "types" {
            continue;
        }
        merged.set_item(key, value)?;
    }
    for (key, value) in overrides.iter() {
        merged.set_item(key, value)?;
    }
    Ok(Some(merged))
}

fn field_contexts<'py>(
    py: Python<'py>,
    spec: &Bound<'py, PyDict>,
    declaration: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyList>> {
    let fields_list = PyList::empty(py);
    let declaration_fields = declaration
        .get_item("fields")?
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("fields"))?;
    let fields_iter: Vec<(String, Py<PyAny>)> = declaration_fields
        .try_iter()?
        .map(|item| {
            let pair = item?;
            let name = pair.get_item(0)?;
            let typ = pair.get_item(1)?;
            Ok((name.extract::<String>()?, typ.unbind()))
        })
        .collect::<PyResult<Vec<_>>>()?;

    let kinds = match spec.get_item("field_kinds")? {
        Some(kinds) if kinds.is_truthy()? => kinds.cast::<PyList>()?.clone(),
        _ => {
            for (index, (field_name, field_type)) in fields_iter.iter().enumerate() {
                let context = PyDict::new(py);
                context.set_item("name", field_name)?;
                context.set_item("index", index)?;
                context.set_item("type", field_type.bind(py))?;
                fields_list.append(context)?;
            }
            return Ok(fields_list);
        }
    };

    let mut reject: HashSet<String> = HashSet::new();
    if let Some(reject_value) = spec.get_item("reject_types")? {
        if let Ok(items) = reject_value.try_iter() {
            for item in items {
                if let Ok(text) = item?.extract::<String>() {
                    reject.insert(text);
                }
            }
        }
    }

    let mut tags: Vec<String> = Vec::new();
    let mut tag_seen: HashSet<String> = HashSet::new();
    let mut add_tag = |tag: String| {
        if tag_seen.insert(tag.clone()) {
            tags.push(tag);
        }
    };
    for kind in kinds.iter() {
        let kind_dict = kind.cast::<PyDict>()?;
        if let Some(kind_name) = kind_dict.get_item("kind")? {
            add_tag(kind_name.str()?.to_string_lossy().into_owned());
        }
        if let Some(kind_tags) = kind_dict.get_item("tags")? {
            if !kind_tags.is_none() {
                if let Ok(items) = kind_tags.try_iter() {
                    for item in items {
                        add_tag(item?.str()?.to_string_lossy().into_owned());
                    }
                }
            }
        }
    }

    let reference_class = py.import("protea.typesys")?.getattr("ReferenceType")?;
    let owner: String = declaration
        .get_item("name")?
        .map(|value| value.extract::<String>())
        .transpose()?
        .unwrap_or_default();

    for (index, (field_name, field_type)) in fields_iter.iter().enumerate() {
        let typ = field_type.bind(py).clone();
        if typ.is_instance(&reference_class)? {
            return Err(field_error(py, spec, "reference", &owner, field_name, &typ));
        }
        let Ok(field_type_text) = typ.extract::<String>() else {
            return Err(field_error(py, spec, "aggregate", &owner, field_name, &typ));
        };
        if reject.contains(&field_type_text) {
            return Err(field_error(py, spec, "unsupported", &owner, field_name, &typ));
        }
        let mut matched: Option<Bound<'py, PyDict>> = None;
        for kind in kinds.iter() {
            let kind_dict = kind.cast::<PyDict>()?;
            matched = match_kind(py, kind_dict, &field_type_text)?;
            if matched.is_some() {
                break;
            }
        }
        let Some(matched) = matched else {
            return Err(field_error(py, spec, "unsupported", &owner, field_name, &typ));
        };
        let kind_name = matched
            .get_item("kind")?
            .map(|value| value.str().map(|text| text.to_string_lossy().into_owned()))
            .transpose()?
            .unwrap_or_default();
        let mut active: HashSet<String> = HashSet::new();
        active.insert(kind_name.clone());
        if let Some(matched_tags) = matched.get_item("tags")? {
            if !matched_tags.is_none() {
                if let Ok(items) = matched_tags.try_iter() {
                    for item in items {
                        active.insert(item?.str()?.to_string_lossy().into_owned());
                    }
                }
            }
        }
        let context = PyDict::new(py);
        context.set_item("name", field_name)?;
        context.set_item("index", index)?;
        context.set_item("type", &typ)?;
        context.set_item("kind", &kind_name)?;
        context.set_item("comma", index > 0)?;
        for tag in &tags {
            context.set_item(format!("is_{tag}"), active.contains(tag))?;
        }
        if let Some(number_type) = matched.get_item("number_type")? {
            if number_type.is_truthy()? {
                let number_text = number_type.str()?.to_string_lossy().into_owned();
                let values = PyDict::new(py);
                values.set_item("name", field_name)?;
                values.set_item("type", &field_type_text)?;
                values.set_item("number_type", number_type.clone())?;
                context.set_item("number_type", number_type.clone())?;
                if let Some(writer) = matched.get_item("writer")? {
                    if writer.is_truthy()? {
                        let text = writer.str()?.to_string_lossy().into_owned();
                        context.set_item("writer", format_value(py, &text, &values)?)?;
                    }
                }
                if let Some(reader) = matched.get_item("reader")? {
                    if reader.is_truthy()? {
                        let text = reader.str()?.to_string_lossy().into_owned();
                        context.set_item("reader", format_value(py, &text, &values)?)?;
                    }
                }
                let default_write = if field_type_text == number_text {
                    "self.{name}".to_string()
                } else {
                    "self.{name} as {number_type}".to_string()
                };
                let write_template = matched
                    .get_item("write_expr")?
                    .map(|value| value.str().map(|text| text.to_string_lossy().into_owned()))
                    .transpose()?
                    .unwrap_or(default_write);
                context.set_item(
                    "write_expr",
                    format_value(py, &write_template, &values)?,
                )?;
                let read_template = matched
                    .get_item("read_cast")?
                    .map(|value| value.str().map(|text| text.to_string_lossy().into_owned()))
                    .transpose()?
                    .unwrap_or_default();
                context.set_item("read_cast", format_value(py, &read_template, &values)?)?;
            }
        }
        fields_list.append(context)?;
    }
    Ok(fields_list)
}

/// Render and parse the template for one derive, returning its methods.
pub(crate) fn derive_methods_for<'py>(
    py: Python<'py>,
    parser: &Bound<'py, PyAny>,
    declaration: &Bound<'py, PyAny>,
    derive_name: &str,
    spec: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let spec_dict = spec.cast::<PyDict>()?.clone();
    let declaration_dict = declaration.cast::<PyDict>()?;
    let template = spec_dict.get_item("template")?;
    let template_rel = match template {
        Some(value) if value.is_truthy()? => value.extract::<String>()?,
        _ => return Ok(PyList::empty(py)),
    };
    let manifest = spec_dict
        .get_item("_manifest")?
        .ok_or_else(|| protea_error(py, format!("derive {derive_name:?} has no manifest")))?;
    let path = resolve_template_path(py, &manifest, &template_rel, derive_name)?;
    let source = std::fs::read_to_string(&path)
        .map_err(|error| PyErr::new::<pyo3::exceptions::PyOSError, _>(error.to_string()))?;

    let contexts = field_contexts(py, &spec_dict, declaration_dict)?;
    let declaration_fields = declaration_dict
        .get_item("fields")?
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("fields"))?;
    let mut comparisons: Vec<String> = Vec::new();
    for field in declaration_fields.try_iter()? {
        let field = field?;
        let name: String = field.get_item(0)?.extract()?;
        comparisons.push(format!("self.{name} == other.{name}"));
    }
    let eq_expr = if comparisons.is_empty() {
        "true".to_string()
    } else {
        comparisons.join(" && ")
    };
    let context = PyDict::new(py);
    let declaration_name = declaration_dict
        .get_item("name")?
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("name"))?;
    context.set_item("type", declaration_name)?;
    context.set_item("fields", contexts)?;
    context.set_item("eq_expr", eq_expr)?;
    let rendered = render_template_text(py, &source, &context)?;

    let parser_path: Option<String> = parser
        .getattr("path")
        .ok()
        .and_then(|value| value.extract::<Option<String>>().ok())
        .flatten();
    let generated = crate::program::parse_program(py, &rendered, Some(Vec::new()), parser_path)?;
    let generated = generated.bind(py);
    let methods = PyList::empty(py);
    if let Some(impls) = generated.get_item("impls").ok() {
        if let Ok(impls) = impls.cast::<PyList>() {
            for implementation in impls.iter() {
                if let Ok(methods_value) = implementation.get_item("methods") {
                    if let Ok(method_list) = methods_value.cast::<PyList>() {
                        for method in method_list.iter() {
                            methods.append(method)?;
                        }
                    }
                }
            }
        }
    }
    Ok(methods)
}
