//! Native parser state for the program loop.
//!
//! The Python `Parser` object still owns the reference grammar and its
//! fallback methods, but the production program loop no longer creates one.
//! This object keeps the shared parser state in Rust and exposes the same
//! attributes and methods the native statement/expression parsers use
//! (`i`, `loop_id`, `lambda_id`, `generated_functions`, `cfg`, `parse_block`,
//! ...). Each method calls the Python `accel.*_at` entry point first, so the
//! parity toggles keep working, and falls back to a fresh Python `Parser`
//! only when that entry point returns None.

use crate::lexer::TokenTuple;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySet};

struct NativeState {
    i: usize,
    loop_id: i64,
    lambda_id: i64,
    function_depth: i64,
    f16_allowed: bool,
    saw_regex_literal: bool,
    comma_separated: Option<bool>,
}

#[pyclass(module = "protea_accel")]
pub struct NativeParser {
    tokens: Vec<TokenTuple>,
    cursor: Py<PyAny>,
    cfg: Py<PyAny>,
    path: Option<String>,
    allow_await_identifier: bool,
    struct_names: std::sync::Mutex<Py<PyAny>>,
    generated_functions: Py<PyList>,
    state: std::sync::Mutex<NativeState>,
}

struct Snapshot {
    i: usize,
    function_depth: bool,
    f16_allowed: bool,
    struct_names: Py<PyAny>,
    cursor: Py<PyAny>,
    cfg: Py<PyAny>,
    allow_await_identifier: bool,
    path: Option<String>,
}

impl NativeParser {
    fn snapshot(&self, py: Python<'_>) -> Snapshot {
        let state = self.state.lock().expect("parser state");
        Snapshot {
            i: state.i,
            function_depth: state.function_depth > 0,
            f16_allowed: state.f16_allowed,
            struct_names: self
                .struct_names
                .lock()
                .expect("parser struct names")
                .clone_ref(py),
            cursor: self.cursor.clone_ref(py),
            cfg: self.cfg.clone_ref(py),
            allow_await_identifier: self.allow_await_identifier,
            path: self.path.clone(),
        }
    }
}

pub(crate) fn protea_error(py: Python<'_>, message: &str) -> PyErr {
    if let Ok(errors) = py.import("protea.errors") {
        if let Ok(class) = errors.getattr("ProteaError") {
            if let Ok(instance) = class.call1((message,)) {
                return PyErr::from_value(instance);
            }
        }
    }
    PyValueError::new_err(message.to_string())
}

fn protect(py: Python<'_>, error: PyErr) -> PyErr {
    if error.is_instance_of::<PyValueError>(py) {
        let message = error
            .value(py)
            .str()
            .map(|text| text.to_string_lossy().into_owned())
            .unwrap_or_default();
        if let Ok(errors) = py.import("protea.errors") {
            if let Ok(class) = errors.getattr("ProteaError") {
                if let Ok(instance) = class.call1((message,)) {
                    return PyErr::from_value(instance);
                }
            }
        }
    }
    error
}

fn parser_any(self_: &Py<NativeParser>, py: Python<'_>) -> Py<PyAny> {
    self_
        .clone_ref(py)
        .into_bound(py)
        .into_any()
        .unbind()
}

// ---------------------------------------------------------------------------
// State access for the native parsers.
//
// They work on either `NativeParser` (the production object) or the Python
// `Parser` used as the reference. The native branch reads and writes the Rust
// fields directly; the Python branch uses the same attributes as before.
// ---------------------------------------------------------------------------

pub(crate) fn parser_allow_await_identifier(
    py: Python<'_>,
    parser: &Py<PyAny>,
) -> PyResult<bool> {
    if let Some(native) = parser.bind(py).cast::<NativeParser>().ok() {
        return Ok(native.borrow().allow_await_identifier);
    }
    parser
        .getattr(py, "allow_await_identifier")?
        .extract(py)
}

pub(crate) fn parser_i(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<usize> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native.borrow().state.lock().expect("parser state").i);
    }
    parser.getattr(py, "i")?.extract(py)
}

pub(crate) fn set_parser_i(py: Python<'_>, parser: &Py<PyAny>, value: usize) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native.borrow().state.lock().expect("parser state").i = value;
        return Ok(());
    }
    parser.bind(py).setattr("i", value)
}

pub(crate) fn parser_loop_id(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<i64> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native.borrow().state.lock().expect("parser state").loop_id);
    }
    parser.getattr(py, "loop_id")?.extract(py)
}

pub(crate) fn set_parser_loop_id(
    py: Python<'_>,
    parser: &Py<PyAny>,
    value: i64,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native.borrow().state.lock().expect("parser state").loop_id = value;
        return Ok(());
    }
    parser.bind(py).setattr("loop_id", value)
}

pub(crate) fn parser_lambda_id(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<i64> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native.borrow().state.lock().expect("parser state").lambda_id);
    }
    parser.getattr(py, "lambda_id")?.extract(py)
}

pub(crate) fn set_parser_lambda_id(
    py: Python<'_>,
    parser: &Py<PyAny>,
    value: i64,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native.borrow().state.lock().expect("parser state").lambda_id = value;
        return Ok(());
    }
    parser.bind(py).setattr("lambda_id", value)
}

pub(crate) fn parser_function_depth(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<i64> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native
            .borrow()
            .state
            .lock()
            .expect("parser state")
            .function_depth);
    }
    parser.getattr(py, "_function_depth")?.extract(py)
}

pub(crate) fn set_parser_function_depth(
    py: Python<'_>,
    parser: &Py<PyAny>,
    value: i64,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native.borrow().state.lock().expect("parser state").function_depth = value;
        return Ok(());
    }
    parser.bind(py).setattr("_function_depth", value)
}

pub(crate) fn parser_f16_allowed(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<bool> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native.borrow().state.lock().expect("parser state").f16_allowed);
    }
    parser.getattr(py, "_f16_allowed")?.extract(py)
}

pub(crate) fn set_parser_f16_allowed(
    py: Python<'_>,
    parser: &Py<PyAny>,
    value: bool,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native.borrow().state.lock().expect("parser state").f16_allowed = value;
        return Ok(());
    }
    parser.bind(py).setattr("_f16_allowed", value)
}

pub(crate) fn parser_saw_regex_literal(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<bool> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native
            .borrow()
            .state
            .lock()
            .expect("parser state")
            .saw_regex_literal);
    }
    parser.getattr(py, "saw_regex_literal")?.extract(py)
}

pub(crate) fn set_parser_saw_regex_literal(
    py: Python<'_>,
    parser: &Py<PyAny>,
    value: bool,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native
            .borrow()
            .state
            .lock()
            .expect("parser state")
            .saw_regex_literal = value;
        return Ok(());
    }
    parser.bind(py).setattr("saw_regex_literal", value)
}

pub(crate) fn parser_comma_separated(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<Option<bool>> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native
            .borrow()
            .state
            .lock()
            .expect("parser state")
            .comma_separated);
    }
    Ok(parser
        .getattr(py, "_comma_separated_block")
        .ok()
        .and_then(|value| value.extract::<bool>(py).ok()))
}

pub(crate) fn set_parser_comma_separated(
    py: Python<'_>,
    parser: &Py<PyAny>,
    value: Option<bool>,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native.borrow().state.lock().expect("parser state").comma_separated = value;
        return Ok(());
    }
    match value {
        Some(value) => parser.bind(py).setattr("_comma_separated_block", value),
        None => match parser.bind(py).delattr("_comma_separated_block") {
            Ok(()) => Ok(()),
            Err(error) if error.is_instance_of::<pyo3::exceptions::PyAttributeError>(py) => Ok(()),
            Err(error) => Err(error),
        },
    }
}

pub(crate) fn parser_cfg(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<Py<PyAny>> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native.borrow().cfg.clone_ref(py));
    }
    Ok(parser.getattr(py, "cfg")?)
}

pub(crate) fn parser_struct_names(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<Py<PyAny>> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native
            .borrow()
            .struct_names
            .lock()
            .expect("parser struct names")
            .clone_ref(py));
    }
    Ok(parser.getattr(py, "struct_names")?)
}

pub(crate) fn parser_path(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<Option<String>> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native.borrow().path.clone());
    }
    parser.getattr(py, "path")?.extract(py)
}

pub(crate) fn parser_generated_functions(
    py: Python<'_>,
    parser: &Py<PyAny>,
) -> PyResult<Py<PyAny>> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        let functions = native.borrow().generated_functions.clone_ref(py);
        return Ok(functions.bind(py).clone().into_any().unbind());
    }
    parser.getattr(py, "generated_functions")
}

pub(crate) fn set_parser_struct_names(
    py: Python<'_>,
    parser: &Py<PyAny>,
    names: &std::collections::HashSet<String>,
) -> PyResult<()> {
    let set = PySet::empty(py)?;
    for name in names {
        set.add(name)?;
    }
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        *native
            .borrow()
            .struct_names
            .lock()
            .expect("parser struct names") = set.into_any().unbind();
        return Ok(());
    }
    let target = parser.getattr(py, "struct_names")?;
    if let Ok(target_set) = target.bind(py).cast::<PySet>() {
        target_set.clear();
        for name in names {
            target_set.add(name)?;
        }
    } else {
        parser.bind(py).setattr("struct_names", set)?;
    }
    Ok(())
}

pub(crate) fn parser_generated_len(py: Python<'_>, parser: &Py<PyAny>) -> PyResult<usize> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        return Ok(native.borrow().generated_functions.bind(py).len());
    }
    Ok(parser.getattr(py, "generated_functions")?.bind(py).len()?)
}

pub(crate) fn parser_generated_append(
    py: Python<'_>,
    parser: &Py<PyAny>,
    item: &Bound<'_, PyAny>,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        native.borrow().generated_functions.bind(py).append(item)?;
        return Ok(());
    }
    let functions = parser.getattr(py, "generated_functions")?;
    functions.bind(py).call_method1("append", (item,))?;
    Ok(())
}

pub(crate) fn parser_truncate_generated(
    py: Python<'_>,
    parser: &Py<PyAny>,
    length: usize,
) -> PyResult<()> {
    if let Ok(native) = parser.bind(py).cast::<NativeParser>() {
        let native_ref = native.borrow();
        let list = native_ref.generated_functions.bind(py);
        while list.len() > length {
            let _ = list.call_method0("pop")?;
        }
        return Ok(());
    }
    let functions = parser.getattr(py, "generated_functions")?;
    let functions = functions.bind(py);
    while functions.len()? > length {
        functions.call_method0("pop")?;
    }
    Ok(())
}

pub(crate) fn parser_lambda_state(
    py: Python<'_>,
    parser: &Py<PyAny>,
) -> PyResult<(i64, usize)> {
    Ok((
        parser_lambda_id(py, parser)?,
        parser_generated_len(py, parser)?,
    ))
}

pub(crate) fn parser_restore_lambda_state(
    py: Python<'_>,
    parser: &Py<PyAny>,
    lambda_id: i64,
    generated: usize,
) -> PyResult<()> {
    set_parser_lambda_id(py, parser, lambda_id)?;
    parser_truncate_generated(py, parser, generated)
}

fn flags_kwargs<'py>(
    py: Python<'py>,
    snapshot: &Snapshot,
) -> PyResult<Bound<'py, PyDict>> {
    let kwargs = PyDict::new(py);
    kwargs.set_item("function_depth", snapshot.function_depth)?;
    kwargs.set_item("f16_allowed", snapshot.f16_allowed)?;
    Ok(kwargs)
}

/// Build a fresh Python `Parser` with a copy of the native state.
fn make_python_parser<'py>(
    py: Python<'py>,
    this: &NativeParser,
) -> PyResult<Bound<'py, PyAny>> {
    let parser_mod = py.import("protea.parser")?;
    let token_cls = py.import("protea.lexer")?.getattr("Token")?;
    let token_list = PyList::empty(py);
    for (kind, value, line, col) in &this.tokens {
        token_list.append(token_cls.call1((
            kind.clone(),
            value.clone(),
            *line,
            *col,
        ))?)?;
    }
    let cfg = this.cfg.clone_ref(py);
    let parser = parser_mod
        .getattr("Parser")?
        .call1((token_list, cfg, this.path.clone()))?;
    parser.setattr("allow_await_identifier", this.allow_await_identifier)?;
    {
        let state = this.state.lock().expect("parser state");
        parser.setattr("i", state.i)?;
        parser.setattr("loop_id", state.loop_id)?;
        parser.setattr("lambda_id", state.lambda_id)?;
        parser.setattr("_function_depth", state.function_depth)?;
        parser.setattr("_f16_allowed", state.f16_allowed)?;
        parser.setattr("saw_regex_literal", state.saw_regex_literal)?;
        if let Some(comma) = state.comma_separated {
            parser.setattr("_comma_separated_block", comma)?;
        }
    }
    let names = PySet::empty(py)?;
    {
        let stored = this.struct_names.lock().expect("parser struct names");
        if let Ok(set) = stored.bind(py).cast::<PySet>() {
            for item in set.iter() {
                names.add(item)?;
            }
        }
    }
    parser.setattr("struct_names", names)?;
    let functions = PyList::empty(py);
    for item in this.generated_functions.bind(py).iter() {
        functions.append(item)?;
    }
    parser.setattr("generated_functions", functions)?;
    Ok(parser)
}

/// Copy the state a Python fallback call changed back into this parser.
fn sync_from_python(
    py: Python<'_>,
    this: &NativeParser,
    parser: &Bound<'_, PyAny>,
) -> PyResult<()> {
    {
        let mut state = this.state.lock().expect("parser state");
        state.i = parser.getattr("i")?.extract()?;
        state.loop_id = parser.getattr("loop_id")?.extract()?;
        state.lambda_id = parser.getattr("lambda_id")?.extract()?;
        state.function_depth = parser.getattr("_function_depth")?.extract()?;
        state.f16_allowed = parser.getattr("_f16_allowed")?.extract()?;
        state.saw_regex_literal = parser.getattr("saw_regex_literal")?.extract()?;
        state.comma_separated = parser
            .getattr("_comma_separated_block")
            .ok()
            .and_then(|value| value.extract::<bool>().ok());
    }
    let new_names = parser.getattr("struct_names")?.unbind();
    {
        let mut stored = this.struct_names.lock().expect("parser struct names");
        *stored = new_names;
    }
    let new_functions = parser.getattr("generated_functions")?;
    let target = this.generated_functions.bind(py);
    target.call_method0("clear")?;
    if let Ok(list) = new_functions.cast::<PyList>() {
        for item in list.iter() {
            target.append(item)?;
        }
    }
    Ok(())
}

pub(crate) fn create_native_parser(
    py: Python<'_>,
    tokens: Vec<TokenTuple>,
    cfg: Py<PyAny>,
    path: Option<String>,
    allow_await_identifier: bool,
) -> PyResult<Py<NativeParser>> {
    let accel = py.import("protea.accel")?;
    let payload = tokens.clone();
    let cursor = accel
        .call_method1("create_parser_cursor", (payload, path.clone()))?
        .extract::<Option<Py<PyAny>>>()?
        .ok_or_else(|| PyValueError::new_err("native parser cursor is unavailable"))?;
    let struct_names = PySet::empty(py)?.into_any().unbind();
    let generated_functions = PyList::empty(py);
    Py::new(
        py,
        NativeParser {
            tokens,
            cursor,
            cfg,
            path,
            allow_await_identifier,
            struct_names: std::sync::Mutex::new(struct_names),
            generated_functions: generated_functions.unbind(),
            state: std::sync::Mutex::new(NativeState {
                i: 0,
                loop_id: 0,
                lambda_id: 0,
                function_depth: 0,
                f16_allowed: false,
                saw_regex_literal: false,
                comma_separated: None,
            }),
        },
    )
}

#[pymethods]
impl NativeParser {
    #[getter]
    fn i(&self) -> usize {
        self.state.lock().expect("parser state").i
    }

    #[setter]
    fn set_i(&self, value: usize) {
        self.state.lock().expect("parser state").i = value;
    }

    #[getter]
    fn loop_id(&self) -> i64 {
        self.state.lock().expect("parser state").loop_id
    }

    #[setter]
    fn set_loop_id(&self, value: i64) {
        self.state.lock().expect("parser state").loop_id = value;
    }

    #[getter]
    fn lambda_id(&self) -> i64 {
        self.state.lock().expect("parser state").lambda_id
    }

    #[setter]
    fn set_lambda_id(&self, value: i64) {
        self.state.lock().expect("parser state").lambda_id = value;
    }

    #[getter]
    fn _function_depth(&self) -> i64 {
        self.state.lock().expect("parser state").function_depth
    }

    #[setter]
    fn set__function_depth(&self, value: i64) {
        self.state.lock().expect("parser state").function_depth = value;
    }

    #[getter]
    fn _f16_allowed(&self) -> bool {
        self.state.lock().expect("parser state").f16_allowed
    }

    #[setter]
    fn set__f16_allowed(&self, value: bool) {
        self.state.lock().expect("parser state").f16_allowed = value;
    }

    #[getter]
    fn saw_regex_literal(&self) -> bool {
        self.state.lock().expect("parser state").saw_regex_literal
    }

    #[setter]
    fn set_saw_regex_literal(&self, value: bool) {
        self.state.lock().expect("parser state").saw_regex_literal = value;
    }

    #[getter]
    fn _comma_separated_block(&self) -> Option<bool> {
        self.state.lock().expect("parser state").comma_separated
    }

    #[setter]
    fn set__comma_separated_block(&self, value: Option<bool>) {
        self.state.lock().expect("parser state").comma_separated = value;
    }

    #[getter]
    fn allow_await_identifier(&self) -> bool {
        self.allow_await_identifier
    }

    #[getter]
    fn path(&self) -> Option<String> {
        self.path.clone()
    }

    #[getter]
    fn cfg(&self, py: Python<'_>) -> Py<PyAny> {
        self.cfg.clone_ref(py)
    }

    #[getter]
    fn struct_names(&self, py: Python<'_>) -> Py<PyAny> {
        self.struct_names
            .lock()
            .expect("parser struct names")
            .clone_ref(py)
    }

    #[setter]
    fn set_struct_names(&self, value: Py<PyAny>) {
        *self.struct_names.lock().expect("parser struct names") = value;
    }

    #[getter]
    fn generated_functions(&self, py: Python<'_>) -> Py<PyList> {
        self.generated_functions.clone_ref(py)
    }

    #[pyo3(signature = (allow_tail=false))]
    fn parse_block(
        self_: Py<Self>,
        py: Python<'_>,
        allow_tail: bool,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let kwargs = flags_kwargs(py, &snapshot)?;
        kwargs.set_item("allow_tail", allow_tail)?;
        kwargs.set_item("struct_names", snapshot.struct_names.clone_ref(py))?;
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_block_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (body, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(body)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let body = fallback
                    .call_method1("parse_block", (allow_tail,))
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(body.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    #[pyo3(signature = (min_prec=0))]
    fn parse_expr(
        self_: Py<Self>,
        py: Python<'_>,
        min_prec: i32,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let kwargs = flags_kwargs(py, &snapshot)?;
        kwargs.set_item("struct_names", snapshot.struct_names.clone_ref(py))?;
        kwargs.set_item("parser", parser)?;
        let result = accel.getattr("parse_expr_at")?.call(
            (snapshot.cursor, snapshot.i, min_prec),
            Some(&kwargs),
        );
        match result {
            Ok(value) if !value.is_none() => {
                let (node, next, saw_regex): (Py<PyAny>, usize, bool) = value.extract()?;
                let this = self_.borrow(py);
                let mut state = this.state.lock().expect("parser state");
                state.i = next;
                if saw_regex {
                    state.saw_regex_literal = true;
                }
                Ok(node)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let node = fallback
                    .call_method1("parse_expr", (min_prec,))
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(node.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_type_core(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let accel = py.import("protea.accel")?;
        let kwargs = flags_kwargs(py, &snapshot)?;
        let result = accel
            .getattr("parse_type_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (typ, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(typ)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let typ = fallback
                    .call_method0("_parse_type_core")
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(typ.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_lifetime_params(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let accel = py.import("protea.accel")?;
        let result = accel.getattr("parse_lifetime_params_at")?.call1((
            snapshot.cursor,
            snapshot.i,
        ));
        match result {
            Ok(value) if !value.is_none() => {
                let (lifetimes, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(lifetimes)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let lifetimes = fallback
                    .call_method0("_parse_lifetime_params")
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(lifetimes.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn parse_params(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let kwargs = flags_kwargs(py, &snapshot)?;
        kwargs.set_item("struct_names", snapshot.struct_names.clone_ref(py))?;
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_params_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (params, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(params)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let params = fallback
                    .call_method0("parse_params")
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(params.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    #[pyo3(signature = (default, allow_bare_multi=false))]
    fn parse_return_type(
        self_: Py<Self>,
        py: Python<'_>,
        default: Py<PyAny>,
        allow_bare_multi: bool,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let kwargs = flags_kwargs(py, &snapshot)?;
        kwargs.set_item("allow_bare_multi", allow_bare_multi)?;
        kwargs.set_item("struct_names", snapshot.struct_names.clone_ref(py))?;
        kwargs.set_item("parser", parser)?;
        let result = accel.getattr("parse_return_type_at")?.call(
            (snapshot.cursor, snapshot.i, default.clone_ref(py)),
            Some(&kwargs),
        );
        match result {
            Ok(value) if !value.is_none() => {
                let (ret, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(ret)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let ret = fallback
                    .call_method1(
                        "parse_return_type",
                        (default, allow_bare_multi),
                    )
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(ret.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_item_attributes(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let kwargs = flags_kwargs(py, &snapshot)?;
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_item_attributes_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (parsed, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(parsed)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let parsed = fallback
                    .call_method0("_parse_item_attributes")
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(parsed.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn parse_type_decl(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        declaration_call_for(&self_, py, "parse_type_decl_at", "parse_type_decl")
    }

    fn parse_enum_decl(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        declaration_call_for(&self_, py, "parse_enum_decl_at", "parse_enum_decl")
    }

    fn parse_iface_decl(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        declaration_call_for(&self_, py, "parse_iface_decl_at", "parse_iface_decl")
    }

    #[pyo3(signature = (class_visibility="priv"))]
    fn parse_trait_block(
        self_: Py<Self>,
        py: Python<'_>,
        class_visibility: &str,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let kwargs = flags_kwargs(py, &snapshot)?;
        kwargs.set_item("class_visibility", class_visibility)?;
        kwargs.set_item("struct_names", snapshot.struct_names.clone_ref(py))?;
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_trait_block_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (decl, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(decl)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let kwargs = PyDict::new(py);
                kwargs.set_item("class_visibility", class_visibility)?;
                let decl = fallback
                    .call_method("parse_trait_block", (), Some(&kwargs))
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(decl.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    #[pyo3(signature = (public=false, protected=false, method_owner=None, trait_name=None, declaration_only=false, noinline=false, inline=false, attributes=None, attribute_data=None))]
    fn _parse_function_decl(
        self_: Py<Self>,
        py: Python<'_>,
        public: bool,
        protected: bool,
        method_owner: Option<String>,
        trait_name: Option<String>,
        declaration_only: bool,
        noinline: bool,
        inline: bool,
        attributes: Option<Vec<String>>,
        attribute_data: Option<Py<PyAny>>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let attributes = attributes.unwrap_or_default();
        let attributes_list = PyList::empty(py);
        for item in &attributes {
            attributes_list.append(item)?;
        }
        let kwargs = flags_kwargs(py, &snapshot)?;
        kwargs.set_item("public", public)?;
        kwargs.set_item("protected", protected)?;
        kwargs.set_item("method_owner", method_owner.clone())?;
        kwargs.set_item("trait_name", trait_name.clone())?;
        kwargs.set_item("declaration_only", declaration_only)?;
        kwargs.set_item("noinline", noinline)?;
        kwargs.set_item("inline", inline)?;
        kwargs.set_item("attributes", attributes_list)?;
        kwargs.set_item(
            "attribute_data",
            attribute_data
                .as_ref()
                .map(|value| value.clone_ref(py))
                .unwrap_or_else(|| py.None()),
        )?;
        kwargs.set_item("struct_names", snapshot.struct_names.clone_ref(py))?;
        kwargs.set_item("parser", parser)?;
        let result = accel.getattr("parse_function_decl_at")?.call(
            (snapshot.cursor, snapshot.i),
            Some(&kwargs),
        );
        match result {
            Ok(value) if !value.is_none() => {
                let (decl, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(decl)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let kwargs = PyDict::new(py);
                kwargs.set_item("public", public)?;
                kwargs.set_item("protected", protected)?;
                kwargs.set_item("method_owner", method_owner)?;
                kwargs.set_item("trait_name", trait_name)?;
                kwargs.set_item("declaration_only", declaration_only)?;
                kwargs.set_item("noinline", noinline)?;
                kwargs.set_item("inline", inline)?;
                kwargs.set_item(
                    "attributes",
                    PyList::new(py, &attributes)?,
                )?;
                kwargs.set_item(
                    "attribute_data",
                    attribute_data
                        .as_ref()
                        .map(|value| value.clone_ref(py))
                        .unwrap_or_else(|| py.None()),
                )?;
                let decl = fallback
                    .call_method("_parse_function_decl", (), Some(&kwargs))
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(decl.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_use_imports(
        self_: Py<Self>,
        py: Python<'_>,
        attributes: Vec<String>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let attributes_list = PyList::new(py, &attributes)?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("attributes", attributes_list.clone())?;
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_use_imports_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (imports, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(imports)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let imports = fallback
                    .call_method1("_parse_use_imports", (attributes_list,))
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(imports.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_extern_decl(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_extern_decl_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (decl, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(decl)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let decl = fallback
                    .call_method0("_parse_extern_decl")
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(decl.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_module_consts(
        self_: Py<Self>,
        py: Python<'_>,
        public: bool,
        protected: Option<bool>,
        attributes: Vec<String>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let attributes_list = PyList::new(py, &attributes)?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("public", public)?;
        kwargs.set_item(
            "protected",
            protected
                .map(|value| pyo3::types::PyBool::new(py, value).to_owned().into_any().unbind())
                .unwrap_or_else(|| py.None()),
        )?;
        kwargs.set_item("attributes", attributes_list.clone())?;
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_module_consts_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (entries, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(entries)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let entries = fallback
                    .call_method1(
                        "_parse_module_consts",
                        (public, protected, attributes_list),
                    )
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(entries.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_module_globals(
        self_: Py<Self>,
        py: Python<'_>,
        mutable: bool,
        public: bool,
        protected: Option<bool>,
        attributes: Vec<String>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let attributes_list = PyList::new(py, &attributes)?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("mutable", mutable)?;
        kwargs.set_item("public", public)?;
        kwargs.set_item(
            "protected",
            protected
                .map(|value| pyo3::types::PyBool::new(py, value).to_owned().into_any().unbind())
                .unwrap_or_else(|| py.None()),
        )?;
        kwargs.set_item("attributes", attributes_list.clone())?;
        kwargs.set_item("parser", parser)?;
        let result = accel
            .getattr("parse_module_globals_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (entries, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(entries)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let entries = fallback
                    .call_method1(
                        "_parse_module_globals",
                        (mutable, public, protected, attributes_list),
                    )
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(entries.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _parse_inline_module_body(
        self_: Py<Self>,
        py: Python<'_>,
    ) -> PyResult<Py<PyAny>> {
        let snapshot = self_.borrow(py).snapshot(py);
        let accel = py.import("protea.accel")?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("cfg", snapshot.cfg.clone_ref(py))?;
        kwargs.set_item("allow_await_identifier", snapshot.allow_await_identifier)?;
        let result = accel
            .getattr("parse_inline_module_body_at")?
            .call((snapshot.cursor, snapshot.i), Some(&kwargs));
        match result {
            Ok(value) if !value.is_none() => {
                let (body, next): (Py<PyAny>, usize) = value.extract()?;
                self_.borrow(py).state.lock().expect("parser state").i = next;
                Ok(body)
            }
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                let body = fallback
                    .call_method0("_parse_inline_module_body")
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(body.unbind())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _merge_inline_module(
        self_: Py<Self>,
        py: Python<'_>,
        name: String,
        parsed: Py<PyAny>,
        target: Py<PyAny>,
    ) -> PyResult<()> {
        let snapshot = self_.borrow(py).snapshot(py);
        let accel = py.import("protea.accel")?;
        let merged = accel.getattr("merge_inline_module")?.call1((
            name.clone(),
            parsed.clone_ref(py),
            target.clone_ref(py),
            snapshot.struct_names,
        ));
        match merged {
            Ok(value) if value.is_truthy()? => Ok(()),
            Ok(_) => {
                let fallback = {
                    let this = self_.borrow(py);
                    make_python_parser(py, &this)?
                };
                fallback
                    .call_method1(
                        "_merge_inline_module",
                        (name, parsed, target),
                    )
                    .map_err(|error| protect(py, error))?;
                sync_from_python(py, &self_.borrow(py), &fallback)?;
                Ok(())
            }
            Err(error) => Err(protect(py, error)),
        }
    }

    fn _derive_impl(
        self_: Py<Self>,
        py: Python<'_>,
        declaration: Py<PyAny>,
        derives: Vec<String>,
    ) -> PyResult<Py<PyAny>> {
        let parser = parser_any(&self_, py);
        let accel = py.import("protea.accel")?;
        let result = accel
            .getattr("derive_impl")?
            .call1((parser, declaration.clone_ref(py), derives.clone()))
            .map_err(|error| protect(py, error))?;
        if !result.is_none() {
            return Ok(result.unbind());
        }
        let fallback = {
            let this = self_.borrow(py);
            make_python_parser(py, &this)?
        };
        let impl_decl = fallback
            .call_method1("_derive_impl", (declaration, derives))
            .map_err(|error| protect(py, error))?;
        sync_from_python(py, &self_.borrow(py), &fallback)?;
        Ok(impl_decl.unbind())
    }
}

/// Shared implementation for `parse_type_decl`, `parse_enum_decl` and
/// `parse_iface_decl`.
fn declaration_call_for(
    self_: &Py<NativeParser>,
    py: Python<'_>,
    native_name: &str,
    python_name: &str,
) -> PyResult<Py<PyAny>> {
    let snapshot = self_.borrow(py).snapshot(py);
    let parser = parser_any(self_, py);
    let accel = py.import("protea.accel")?;
    let kwargs = flags_kwargs(py, &snapshot)?;
    kwargs.set_item("struct_names", snapshot.struct_names.clone_ref(py))?;
    kwargs.set_item("parser", parser)?;
    let result = accel
        .getattr(native_name)?
        .call((snapshot.cursor, snapshot.i), Some(&kwargs));
    match result {
        Ok(value) if !value.is_none() => {
            let (decl, next): (Py<PyAny>, usize) = value.extract()?;
            self_.borrow(py).state.lock().expect("parser state").i = next;
            Ok(decl)
        }
        Ok(_) => {
            let fallback = {
                let this = self_.borrow(py);
                make_python_parser(py, &this)?
            };
            let decl = fallback
                .call_method0(python_name)
                .map_err(|error| protect(py, error))?;
            sync_from_python(py, &self_.borrow(py), &fallback)?;
            Ok(decl.unbind())
        }
        Err(error) => Err(protect(py, error)),
    }
}

