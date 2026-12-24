//! The native parser cursor.
//!
//! The Python `Parser` keeps `self.i` and `self.toks` as the source of truth.
//! This object holds the same token stream once, so a native method can read
//! any position without the caller copying a token window on each call. As each
//! part of the parser moves to Rust, it consumes positions from here.
//!
//! The state is behind locks: a lambda parses a block body by calling
//! `Parser.parse_block`, which parses expressions that use this same cursor
//! again. A `&mut self` method would refuse that second borrow, so every method
//! takes `&self` and no lock is held across a call into Python.

use crate::expr::parse_expr_at;
use crate::expr::parse_lambda_at;
use crate::expr::Failure;
use crate::lexer::TokenTuple;
use crate::stmt::{
    parse_block_at, parse_cfg_expression_at, parse_enum_decl_at, parse_function_attributes_at,
    parse_function_decl_at, parse_generic_params_at, parse_iface_decl_at,
    parse_item_attributes_at, parse_params_at, parse_return_type_at, parse_trait_block_at,
    parse_type_alias_target_at, parse_type_decl_at,
};
use crate::program_helpers::{
    parse_extern_decl_at, parse_module_consts_at, parse_module_globals_at, parse_use_imports_at,
    rewrite_inline_ast_from_py, rewrite_inline_type_from_py,
};
use crate::typarse::parse_type_into;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyList;
use std::sync::Mutex;

/// Tokens plus the parse options a native grammar needs.
#[pyclass(module = "protea_accel")]
pub struct ParserCursor {
    toks: Vec<TokenTuple>,
    path: Mutex<Option<String>>,
    /// Position in `toks`. Python mirrors it with `Parser.i`.
    index: Mutex<usize>,
    /// True inside a function body: `Self`, `impl`, pointers and references
    /// are only valid there.
    function_depth: Mutex<bool>,
    /// True when `f16` is defined, so the type grammar accepts it.
    f16_allowed: Mutex<bool>,
    /// Turns a neutral type tree into the `typesys` objects Python expects
    /// (`protea.accel._build_type`). Without it a cast falls back to Python.
    type_converter: Mutex<Option<Py<PyAny>>>,
    /// The declared type names, as the Python `Parser.struct_names` set. The
    /// caller keeps its set object, so updates show up here without a copy.
    struct_names: Mutex<Option<Py<PyAny>>>,
}

#[pymethods]
impl ParserCursor {
    #[new]
    #[pyo3(signature = (tokens, path=None))]
    fn new(tokens: Vec<TokenTuple>, path: Option<String>) -> Self {
        Self {
            toks: tokens,
            path: Mutex::new(path),
            index: Mutex::new(0),
            function_depth: Mutex::new(false),
            f16_allowed: Mutex::new(false),
            type_converter: Mutex::new(None),
            struct_names: Mutex::new(None),
        }
    }

    #[getter]
    fn index(&self) -> usize {
        *self.index.lock().expect("cursor index")
    }

    #[setter]
    fn set_index(&self, value: usize) {
        *self.index.lock().expect("cursor index") = value;
    }

    #[getter]
    fn path(&self) -> Option<String> {
        self.path.lock().expect("cursor path").clone()
    }

    #[setter]
    fn set_path(&self, value: Option<String>) {
        *self.path.lock().expect("cursor path") = value;
    }

    #[getter]
    fn function_depth(&self) -> bool {
        *self.function_depth.lock().expect("cursor flag")
    }

    #[setter]
    fn set_function_depth(&self, value: bool) {
        *self.function_depth.lock().expect("cursor flag") = value;
    }

    #[getter]
    fn f16_allowed(&self) -> bool {
        *self.f16_allowed.lock().expect("cursor flag")
    }

    #[setter]
    fn set_f16_allowed(&self, value: bool) {
        *self.f16_allowed.lock().expect("cursor flag") = value;
    }

    #[getter]
    fn type_converter(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py))
    }

    #[setter]
    fn set_type_converter(&self, value: Option<Py<PyAny>>) {
        *self.type_converter.lock().expect("cursor converter") = value;
    }

    #[getter]
    fn struct_names(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py))
    }

    #[setter]
    fn set_struct_names(&self, value: Option<Py<PyAny>>) {
        *self.struct_names.lock().expect("cursor names") = value;
    }

    /// Parse one expression at `index` (default: the cursor position).
    ///
    /// Returns `(node, next_index, saw_regex_literal)`, or None when the
    /// expression uses a construct that still lives in Python; the cursor does
    /// not move in that case.
    #[pyo3(signature = (index=None, min_prec=0, parser=None))]
    fn parse_expr(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        min_prec: i32,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize, bool)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        // Read the flags into locals: guards held across a call into Python
        // would deadlock when a lambda body re-enters this method.
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_expr_at(
            py,
            &self.toks,
            start,
            min_prec,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some(result)) => {
                *self.index.lock().expect("cursor index") = result.1;
                Ok(Some(result))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one lambda at `index`, as `Parser._parse_lambda`.
    ///
    /// Returns `(node, next_index, saw_regex_literal)`, or None when the
    /// lambda still needs the Python `Parser` object, passed as `parser`.
    #[pyo3(signature = (index=None, empty=false, parser=None))]
    fn parse_lambda(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        empty: bool,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize, bool)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_lambda_at(
            py,
            &self.toks,
            start,
            empty,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some(result)) => {
                *self.index.lock().expect("cursor index") = result.1;
                Ok(Some(result))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one block at `index` (default: the cursor position).
    ///
    /// Returns `(statements, next_index)`, or None when the block still needs
    /// the Python `Parser` object, which is passed as `parser`.
    #[pyo3(signature = (index=None, allow_tail=false, parser=None))]
    fn parse_block(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        allow_tail: bool,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_block_at(
            py,
            &self.toks,
            start,
            allow_tail,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some(result)) => {
                *self.index.lock().expect("cursor index") = result.1;
                Ok(Some(result))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one function declaration at `index`, or None when the native
    /// parser gives up and Python must parse it whole.
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (index=None, public=false, protected=false, method_owner=None, trait_name=None, declaration_only=false, noinline=false, inline=false, attributes=None, attribute_data=None, parser=None))]
    fn parse_function_decl(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        public: bool,
        protected: bool,
        method_owner: Option<String>,
        trait_name: Option<String>,
        declaration_only: bool,
        noinline: bool,
        inline: bool,
        attributes: Option<Vec<String>>,
        attribute_data: Option<Py<PyAny>>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        let attributes = attributes.unwrap_or_default();
        match parse_function_decl_at(
            py,
            &self.toks,
            start,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
            public,
            protected,
            method_owner.as_deref(),
            trait_name.as_deref(),
            declaration_only,
            noinline,
            inline,
            &attributes,
            attribute_data.as_ref(),
        ) {
            Ok(Some(result)) => {
                *self.index.lock().expect("cursor index") = result.1;
                Ok(Some(result))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse the attributes of one top-level item at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_item_attributes(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        self.attributes_call(py, index, parser, true)
    }

    /// Parse the attributes of one function item at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_function_attributes(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        self.attributes_call(py, index, parser, false)
    }

    /// Parse one `type` declaration at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_type_decl(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        self.decl_call(py, index, parser, true)
    }

    /// Parse one `enum` declaration at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_enum_decl(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        self.decl_call(py, index, parser, false)
    }

    /// Parse one `iface` declaration at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_iface_decl(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_iface_decl_at(
            py,
            &self.toks,
            start,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one `class`/`impl` trait block at `index`.
    #[pyo3(signature = (index=None, class_visibility="priv", parser=None))]
    fn parse_trait_block(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        class_visibility: &str,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        let class_visibility = class_visibility.to_string();
        match parse_trait_block_at(
            py,
            &self.toks,
            start,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
            &class_visibility,
        ) {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one `use` declaration at `index`.
    #[pyo3(signature = (index=None, attributes=None, parser=None))]
    fn parse_use_imports(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        attributes: Option<Vec<String>>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let attributes = attributes.unwrap_or_default();
        match parse_use_imports_at(py, &self.toks, start, &attributes, parser.as_ref()) {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one `extern fn` declaration at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_extern_decl(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        match parse_extern_decl_at(py, &self.toks, start, parser.as_ref()) {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one module `const` declaration or group at `index`.
    #[pyo3(signature = (index=None, public=false, protected=None, attributes=None, parser=None))]
    fn parse_module_consts(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        public: bool,
        protected: Option<bool>,
        attributes: Option<Vec<String>>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let attributes = attributes.unwrap_or_default();
        match parse_module_consts_at(
            py,
            &self.toks,
            start,
            public,
            protected,
            &attributes,
            parser.as_ref(),
        ) {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one module `var`/`let` declaration or group at `index`.
    #[pyo3(signature = (index=None, mutable=false, public=false, protected=None, attributes=None, parser=None))]
    fn parse_module_globals(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        mutable: bool,
        public: bool,
        protected: Option<bool>,
        attributes: Option<Vec<String>>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let attributes = attributes.unwrap_or_default();
        match parse_module_globals_at(
            py,
            &self.toks,
            start,
            mutable,
            public,
            protected,
            &attributes,
            parser.as_ref(),
        ) {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Rewrite one type in an inline module.
    fn rewrite_inline_type(
        &self,
        py: Python<'_>,
        typ: Py<PyAny>,
        names: Py<PyAny>,
    ) -> PyResult<Option<Py<PyAny>>> {
        rewrite_inline_type_from_py(py, &typ.bind(py).clone(), &names.bind(py).clone()).map(Some)
    }

    /// Rewrite names and types inside one inline module AST.
    fn rewrite_inline_ast(
        &self,
        py: Python<'_>,
        value: Py<PyAny>,
        names: Py<PyAny>,
        types: Py<PyAny>,
    ) -> PyResult<Option<bool>> {
        rewrite_inline_ast_from_py(
            &value.bind(py).clone(),
            &names.bind(py).clone(),
            &types.bind(py).clone(),
        )?;
        Ok(Some(true))
    }

    /// Parse one import path at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_import_path(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        match crate::program_helpers::parse_import_path_at(
            py,
            &self.toks,
            start,
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok(Some((value, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one import selection tree at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_import_selection(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        match crate::program_helpers::parse_import_selection_at(
            py,
            &self.toks,
            start,
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok(Some((value, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Flatten one import selection tree.
    #[pyo3(signature = (base, selected, allow_nested=true, parser=None))]
    fn flatten_import_selection(
        &self,
        py: Python<'_>,
        base: &str,
        selected: Py<PyAny>,
        allow_nested: bool,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<Py<PyAny>>> {
        let start = *self.index.lock().expect("cursor index");
        match crate::program_helpers::flatten_import_selection_at(
            py,
            &self.toks,
            start,
            base,
            &selected.bind(py).clone(),
            allow_nested,
            parser.as_ref(),
        ) {
            Ok(Some(value)) => Ok(Some(value)),
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse an Assembly symbol declaration block at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_asm_symbol_declarations(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        match crate::program_helpers::parse_asm_symbol_declarations_at(
            py,
            &self.toks,
            start,
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok(Some((value, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one optional `<T, U, 'a>` generic list at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_generic_params(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_generic_params_at(
            py,
            &self.toks,
            start,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok(Some((value, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one `type N = ...` right-hand side at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_type_alias_target(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_type_alias_target_at(
            py,
            &self.toks,
            start,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok(Some((value, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one `@cfg(...)` predicate at `index`.
    #[pyo3(signature = (index=None, cfg=None, parser=None))]
    fn parse_cfg_expression(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        cfg: Option<Py<PyAny>>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(bool, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let cfg: Py<PyAny> = match cfg {
            Some(value) => value,
            None => match parser.as_ref() {
                Some(parser) => parser.bind(py).getattr("cfg")?.unbind(),
                None => return Ok(None),
            },
        };
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_cfg_expression_at(
            py,
            &self.toks,
            start,
            cfg.into_bound(py),
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                let flag: bool = value.bind(py).extract()?;
                Ok(Some((flag, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one optional `< 'a, 'b >` list at `index`.
    #[pyo3(signature = (index=None))]
    fn parse_lifetime_params(
        &self,
        py: Python<'_>,
        index: Option<usize>,
    ) -> PyResult<(Py<PyAny>, usize)> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        match crate::parser_support::parse_lifetime_params_token(py, &self.toks, start) {
            Ok((lifetimes, next_index)) => {
                *self.index.lock().expect("cursor index") = next_index;
                let list = PyList::new(py, lifetimes)?;
                Ok((list.into_any().unbind(), next_index))
            }
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Err(PyValueError::new_err("lifetime parser fell back")),
        }
    }

    /// Parse one `(name: Type, ...)` parameter list at `index`.
    #[pyo3(signature = (index=None, parser=None))]
    fn parse_params(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        match parse_params_at(
            py,
            &self.toks,
            start,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok(Some((value, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one optional `-> Type` return type at `index`.
    #[pyo3(signature = (index=None, default=None, allow_bare_multi=false, parser=None))]
    fn parse_return_type(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        default: Option<Py<PyAny>>,
        allow_bare_multi: bool,
        parser: Option<Py<PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        let default_value: Bound<'_, PyAny> = match default {
            Some(value) => value.into_bound(py),
            None => py.None().into_bound(py),
        };
        match parse_return_type_at(
            py,
            &self.toks,
            start,
            default_value,
            allow_bare_multi,
            function_depth,
            f16_allowed,
            path.as_deref(),
            type_converter.as_ref(),
            struct_names.as_ref(),
            parser.as_ref(),
        ) {
            Ok(Some((value, next_index))) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok(Some((value, next_index)))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }

    /// Parse one identifier at `index` (default: current), as `Parser.ident`.
    #[pyo3(signature = (index=None, allow_await_identifier=false))]
    fn ident(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        allow_await_identifier: bool,
    ) -> PyResult<(String, usize)> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        match crate::parser_support::parse_ident_token(
            py,
            &self.toks,
            start,
            allow_await_identifier,
        ) {
            Ok((name, next_index)) => {
                *self.index.lock().expect("cursor index") = next_index;
                Ok((name, next_index))
            }
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Err(PyValueError::new_err("identifier parser fell back")),
        }
    }

    /// Parse the body of one inline module starting at `index` (`{`).
    ///
    /// Returns `(tree, next_index)` for the tokens between the braces, parsed
    /// as a fresh program with the same configuration.
    #[pyo3(signature = (index=None, cfg=None, allow_await_identifier=false))]
    fn parse_inline_module_body(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        cfg: Option<Py<PyAny>>,
        allow_await_identifier: bool,
    ) -> PyResult<(Py<PyAny>, usize)> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let cfg = match cfg {
            Some(cfg) => cfg,
            None => crate::program::default_cfg(py)?,
        };
        let result = crate::program::parse_inline_module_body_tokens(
            py,
            &self.toks,
            start,
            cfg,
            allow_await_identifier,
        )?;
        *self.index.lock().expect("cursor index") = result.1;
        Ok(result)
    }

    fn __len__(&self) -> usize {
        self.toks.len()
    }

    /// Offset of the token at `index`, as `(kind, value, line, col)`.
    fn token_at(&self, index: usize) -> Option<(String, String, u32, u32)> {
        self.toks
            .get(index)
            .map(|token| (token.0.to_string(), token.1.to_string(), token.2, token.3))
    }

    /// Parse one type at `index` (default: the cursor position).
    ///
    /// Returns `(neutral_tree, next_index)`. The result is a neutral tree: the
    /// Python side turns it into `typesys` objects, so Rust never imports them.
    #[pyo3(signature = (index=None))]
    fn parse_type(&self, py: Python<'_>, index: Option<usize>) -> PyResult<(Py<PyAny>, usize)> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        let (tree, next_index) = parse_type_into(&self.toks, start, function_depth, f16_allowed)
            .map_err(PyValueError::new_err)?;
        *self.index.lock().expect("cursor index") = next_index;
        Ok((tree.to_py(py)?, next_index))
    }
}

impl ParserCursor {
    /// Shared prologue for `parse_type_decl` and `parse_enum_decl`.
    fn decl_call(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
        type_decl: bool,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let type_converter = self
            .type_converter
            .lock()
            .expect("cursor converter")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let struct_names = self
            .struct_names
            .lock()
            .expect("cursor names")
            .as_ref()
            .map(|item| item.clone_ref(py));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        let result = if type_decl {
            parse_type_decl_at(
                py,
                &self.toks,
                start,
                function_depth,
                f16_allowed,
                path.as_deref(),
                type_converter.as_ref(),
                struct_names.as_ref(),
                parser.as_ref(),
            )
        } else {
            parse_enum_decl_at(
                py,
                &self.toks,
                start,
                function_depth,
                f16_allowed,
                path.as_deref(),
                type_converter.as_ref(),
                struct_names.as_ref(),
                parser.as_ref(),
            )
        };
        match result {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }
}

impl ParserCursor {
    /// Shared prologue for the two attribute parsers.
    fn attributes_call(
        &self,
        py: Python<'_>,
        index: Option<usize>,
        parser: Option<Py<PyAny>>,
        item: bool,
    ) -> PyResult<Option<(Py<PyAny>, usize)>> {
        let start = index.unwrap_or(*self.index.lock().expect("cursor index"));
        let path = self.path.lock().expect("cursor path").clone();
        let function_depth = *self.function_depth.lock().expect("cursor flag");
        let f16_allowed = *self.f16_allowed.lock().expect("cursor flag");
        let result = if item {
            parse_item_attributes_at(
                py,
                &self.toks,
                start,
                function_depth,
                f16_allowed,
                path.as_deref(),
                parser.as_ref(),
            )
        } else {
            parse_function_attributes_at(
                py,
                &self.toks,
                start,
                function_depth,
                f16_allowed,
                path.as_deref(),
                parser.as_ref(),
            )
        };
        match result {
            Ok(Some(found)) => {
                *self.index.lock().expect("cursor index") = found.1;
                Ok(Some(found))
            }
            Ok(None) => Ok(None),
            Err(Failure::Error(message)) => Err(PyValueError::new_err(message)),
            Err(Failure::Py(error)) => Err(error),
            Err(Failure::Fallback) => Ok(None),
        }
    }
}
