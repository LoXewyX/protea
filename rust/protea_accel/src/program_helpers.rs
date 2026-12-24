//! Program-level parser helpers: `use` imports, `extern fn`, module
//! constants/globals, inline module merging and derive validation.
//!
//! The Python implementations in `protea/parser.py` are the reference. The
//! native versions keep the same nodes, error messages and side effects so
//! `tests/test_parser_parity.py` can compare both paths.
//!
//! Sub-parses (types, expressions, parameter lists) still go through the
//! Python `Parser` methods for now; those methods already delegate to the
//! native cursor, so only a thin adapter hop remains.

use crate::expr::Failure;
use crate::lexer::TokenTuple;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySet, PyString, PyTuple};
use std::collections::{HashMap, HashSet};

struct Helper<'a, 'py> {
    py: Python<'py>,
    toks: &'a [TokenTuple],
    i: usize,
    parser: Option<&'a Py<PyAny>>,
}

impl<'a, 'py> Helper<'a, 'py> {
    fn new(
        py: Python<'py>,
        toks: &'a [TokenTuple],
        start: usize,
        parser: Option<&'a Py<PyAny>>,
    ) -> Self {
        Self {
            py,
            toks,
            i: start,
            parser,
        }
    }

    fn tok(&self) -> &'a TokenTuple {
        &self.toks[self.i.min(self.toks.len().saturating_sub(1))]
    }

    fn peek(&self) -> &'a TokenTuple {
        &self.toks[(self.i + 1).min(self.toks.len().saturating_sub(1))]
    }

    fn at(&self, value: &str) -> bool {
        self.tok().1 == value
    }

    fn take(&mut self) -> TokenTuple {
        let token = self.tok().clone();
        self.i += 1;
        token
    }

    fn repr(&self, text: &str) -> Result<String, Failure> {
        let quoted = PyString::new(self.py, text).repr()?;
        Ok(quoted.to_string_lossy().into_owned())
    }

    fn expect(&mut self, value: &str) -> Result<TokenTuple, Failure> {
        if !self.at(value) {
            let token = self.tok();
            return Err(Failure::Error(format!(
                "{}:{}: expected {}, found {}",
                token.2,
                token.3,
                self.repr(value)?,
                self.repr(&token.1)?
            )));
        }
        Ok(self.take())
    }

    fn at_stmt_boundary(&self) -> bool {
        if self.at("}") || self.at("<eof>") {
            return true;
        }
        if self.i == 0 {
            return false;
        }
        self.tok().2 > self.toks[self.i - 1].2
    }

    fn optional_semicolon(&mut self) -> Result<(), Failure> {
        if self.at(";") {
            self.take();
            return Ok(());
        }
        if self.at_stmt_boundary() {
            return Ok(());
        }
        let token = self.tok();
        Err(Failure::Error(format!(
            "{}:{}: expected ';', found {}",
            token.2,
            token.3,
            self.repr(&token.1)?
        )))
    }

    fn ident(&mut self) -> Result<String, Failure> {
        let allow_await = if self.tok().1 == "await" {
            match self.parser {
                Some(parser) => crate::native_parser::parser_allow_await_identifier(self.py, parser)?,
                None => false,
            }
        } else {
            false
        };
        let (name, next_index) =
            crate::parser_support::parse_ident_token(self.py, self.toks, self.i, allow_await)?;
        self.i = next_index;
        Ok(name)
    }

    /// Flags and types the native sub-parses need, read from the parser.
    fn subparse_context(
        &self,
    ) -> Result<(bool, bool, Option<String>, Option<Py<PyAny>>, Option<Py<PyAny>>), Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        let function_depth = crate::native_parser::parser_function_depth(self.py, parser)? > 0;
        let f16_allowed = crate::native_parser::parser_f16_allowed(self.py, parser)?;
        let path = crate::native_parser::parser_path(self.py, parser)?;
        let struct_names = Some(crate::native_parser::parser_struct_names(self.py, parser)?);
        let converter = self
            .py
            .import("protea.accel")
            .ok()
            .and_then(|module| module.getattr("_build_type").ok())
            .map(|value| value.unbind());
        Ok((
            function_depth,
            f16_allowed,
            path,
            converter,
            struct_names,
        ))
    }

    fn py_expr(&mut self) -> Result<Py<PyAny>, Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        let (function_depth, f16_allowed, path, converter, struct_names) =
            self.subparse_context()?;
        match crate::expr::parse_expr_at(
            self.py,
            self.toks,
            self.i,
            0,
            function_depth,
            f16_allowed,
            path.as_deref(),
            converter.as_ref(),
            struct_names.as_ref(),
            Some(parser),
        ) {
            Ok(Some((node, next, saw_regex_literal))) => {
                self.i = next;
                if saw_regex_literal {
                    parser
                        .bind(self.py)
                        .setattr("saw_regex_literal", true)?;
                }
                return Ok(node);
            }
            Ok(None) => {}
            Err(Failure::Error(message)) => return Err(Failure::Error(message)),
            Err(Failure::Fallback) => {}
            Err(other) => return Err(other),
        }
        let handle = parser.bind(self.py);
        handle.setattr("i", self.i)?;
        let result = handle.call_method1("parse_expr", (0,));
        let next: usize = handle.getattr("i")?.extract()?;
        self.i = next;
        let node = result?;
        Ok(node.unbind())
    }

    fn py_type_core(&mut self) -> Result<Py<PyAny>, Failure> {
        let _ = self.parser.ok_or(Failure::Fallback)?;
        let (function_depth, f16_allowed, _, converter, _) = self.subparse_context()?;
        let (neutral, next) =
            crate::typarse::parse_type_into(self.toks, self.i, function_depth, f16_allowed)
                .map_err(Failure::Error)?;
        self.i = next;
        let Some(converter) = converter else {
            return Err(Failure::Fallback);
        };
        let built = converter
            .bind(self.py)
            .call1((neutral.to_py(self.py)?,))?;
        Ok(built.unbind())
    }

    fn py_lifetimes(&mut self) -> Result<Py<PyAny>, Failure> {
        let _ = self.parser.ok_or(Failure::Fallback)?;
        let (lifetimes, next) =
            crate::parser_support::parse_lifetime_params_token(self.py, self.toks, self.i)?;
        self.i = next;
        let list = PyList::empty(self.py);
        for lifetime in lifetimes {
            list.append(lifetime)?;
        }
        Ok(list.into_any().unbind())
    }

    fn py_params(&mut self) -> Result<Py<PyAny>, Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        let (function_depth, f16_allowed, path, converter, struct_names) =
            self.subparse_context()?;
        match crate::stmt::parse_params_at(
            self.py,
            self.toks,
            self.i,
            function_depth,
            f16_allowed,
            path.as_deref(),
            converter.as_ref(),
            struct_names.as_ref(),
            Some(parser),
        ) {
            Ok(Some((params, next))) => {
                self.i = next;
                return Ok(params);
            }
            Ok(None) => {}
            Err(Failure::Error(message)) => return Err(Failure::Error(message)),
            Err(Failure::Fallback) => {}
            Err(other) => return Err(other),
        }
        let handle = parser.bind(self.py);
        handle.setattr("i", self.i)?;
        let result = handle.call_method0("parse_params");
        let next: usize = handle.getattr("i")?.extract()?;
        self.i = next;
        let params = result?;
        Ok(params.unbind())
    }

    fn py_return_type(
        &mut self,
        default: &str,
        allow_bare_multi: bool,
    ) -> Result<Py<PyAny>, Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        let (function_depth, f16_allowed, path, converter, struct_names) =
            self.subparse_context()?;
        let default_value = PyString::new(self.py, default).into_any();
        match crate::stmt::parse_return_type_at(
            self.py,
            self.toks,
            self.i,
            default_value.clone(),
            allow_bare_multi,
            function_depth,
            f16_allowed,
            path.as_deref(),
            converter.as_ref(),
            struct_names.as_ref(),
            Some(parser),
        ) {
            Ok(Some((ret, next))) => {
                self.i = next;
                return Ok(ret);
            }
            Ok(None) => {}
            Err(Failure::Error(message)) => return Err(Failure::Error(message)),
            Err(Failure::Fallback) => {}
            Err(other) => return Err(other),
        }
        let handle = parser.bind(self.py);
        handle.setattr("i", self.i)?;
        let result = handle.call_method1("parse_return_type", (default, allow_bare_multi));
        let next: usize = handle.getattr("i")?.extract()?;
        self.i = next;
        let ret = result?;
        Ok(ret.unbind())
    }

    fn literal_eval_string(&self, raw: &str) -> Result<String, Failure> {
        let ast = self.py.import("ast")?;
        let value = ast.call_method1("literal_eval", (raw,))?;
        Ok(value.extract::<String>()?)
    }

    fn protea_error(&self, message: String) -> Failure {
        match self.build_protea_error(message) {
            Ok(error) => error,
            Err(error) => Failure::Py(error),
        }
    }

    fn build_protea_error(&self, message: String) -> PyResult<Failure> {
        let error_type = self.py.import("protea.errors")?.getattr("ProteaError")?;
        let instance = error_type.call1((message,))?;
        Ok(Failure::Py(PyErr::from_value(instance)))
    }

    fn protea_error_result<T>(&self, message: String) -> Result<T, Failure> {
        Err(self.protea_error(message))
    }

    fn type_name(&mut self, typ: &Py<PyAny>) -> Result<String, Failure> {
        let typesys = self.py.import("protea.typesys")?;
        let name = typesys.getattr("type_name")?.call1((typ.bind(self.py),))?;
        Ok(name.extract::<String>()?)
    }
}

fn failure_message(failure: Failure) -> PyErr {
    match failure {
        Failure::Error(message) => PyValueError::new_err(message),
        Failure::Py(error) => error,
        Failure::Fallback => PyValueError::new_err("native parser helper is not available"),
    }
}

fn string_list<'py>(py: Python<'py>, items: &[String]) -> PyResult<Bound<'py, PyList>> {
    let list = PyList::empty(py);
    for item in items {
        list.append(item)?;
    }
    Ok(list)
}

fn import_path(helper: &mut Helper<'_, '_>) -> Result<(String, String), Failure> {
    let token = helper.tok().clone();
    if token.0 == "STRING" {
        let raw = helper.take().1;
        let path = helper.literal_eval_string(&raw)?;
        let pathlib = helper.py.import("pathlib")?;
        let suffix: String = pathlib
            .getattr("Path")?
            .call1((path.clone(),))?
            .getattr("suffix")?
            .extract()?;
        if suffix == ".p" || suffix.is_empty() {
            return Ok(("protea".to_string(), path));
        }
        if matches!(suffix.as_str(), ".asm" | ".s" | ".S") {
            return Ok(("asm".to_string(), path));
        }
        return Err(Failure::Error(format!(
            "{}:{}: quoted imports must end in .p, .asm, .s, or .S",
            token.2, token.3
        )));
    }
    if token.0 != "ID" {
        return Err(Failure::Error(format!(
            "{}:{}: expected a module path or quoted .p/.asm/.s/.S file",
            token.2, token.3
        )));
    }
    let mut parts = vec![helper.ident()?];
    while helper.at("::") && helper.peek().1 != "{" {
        helper.take();
        parts.push(helper.ident()?);
    }
    Ok(("module".to_string(), parts.join("::")))
}

fn import_selection<'py>(
    helper: &mut Helper<'_, 'py>,
) -> Result<Bound<'py, PyList>, Failure> {
    helper.expect("{")?;
    let selected = PyList::empty(helper.py);
    while !helper.at("}") {
        let mut segments = vec![helper.ident()?];
        let mut alias: Option<String> = None;
        while helper.at("::") && helper.peek().1 != "{" && helper.peek().0 == "ID" {
            helper.take();
            segments.push(helper.ident()?);
        }
        let mut node: Bound<'py, PyDict>;
        if helper.at("::") && helper.peek().1 == "{" {
            helper.take();
            if alias.is_some() {
                return helper.protea_error_result(
                    "a nested import group cannot be aliased; alias the selected symbols instead"
                        .to_string(),
                );
            }
            let children = import_selection(helper)?;
            node = PyDict::new(helper.py);
            let last = segments.last().cloned().unwrap_or_default();
            node.set_item("name", last.clone())?;
            node.set_item("alias", last)?;
            node.set_item("children", children)?;
            for segment in segments[..segments.len().saturating_sub(1)].iter().rev() {
                let parent = PyDict::new(helper.py);
                parent.set_item("name", segment.clone())?;
                parent.set_item("alias", segment.clone())?;
                parent.set_item("children", PyList::new(helper.py, [node])?)?;
                node = parent;
            }
        } else {
            if helper.at("as") {
                helper.take();
                alias = Some(helper.ident()?);
            }
            let leaf_name = segments.last().cloned().unwrap_or_default();
            node = PyDict::new(helper.py);
            node.set_item("name", leaf_name.clone())?;
            node.set_item("alias", alias.unwrap_or(leaf_name))?;
            for segment in segments[..segments.len().saturating_sub(1)].iter().rev() {
                let parent = PyDict::new(helper.py);
                parent.set_item("name", segment.clone())?;
                parent.set_item("alias", segment.clone())?;
                parent.set_item("children", PyList::new(helper.py, [node])?)?;
                node = parent;
            }
        }
        selected.append(node)?;
        if !helper.at(",") {
            break;
        }
        helper.take();
        if helper.at("}") {
            break;
        }
    }
    helper.expect("}")?;
    if selected.is_empty() {
        return helper.protea_error_result("an import group cannot be empty".to_string());
    }
    Ok(selected)
}

fn flatten_import_selection<'py>(
    helper: &mut Helper<'_, 'py>,
    base: &str,
    selected: &Bound<'py, PyList>,
    allow_nested: bool,
) -> Result<Bound<'py, PyList>, Failure> {
    let leaves = PyList::empty(helper.py);
    let mut nested: Vec<Bound<'py, PyAny>> = Vec::new();
    for item in selected.iter() {
        let Some(children) = item.get_item("children").ok() else {
            let leaf = PyDict::new(helper.py);
            leaf.set_item("name", item.get_item("name")?)?;
            leaf.set_item("alias", item.get_item("alias")?)?;
            leaves.append(leaf)?;
            continue;
        };
        if children.is_none() {
            let leaf = PyDict::new(helper.py);
            leaf.set_item("name", item.get_item("name")?)?;
            leaf.set_item("alias", item.get_item("alias")?)?;
            leaves.append(leaf)?;
            continue;
        }
        if !allow_nested {
            return helper.protea_error_result(
                "nested import groups require a module path, not a quoted file".to_string(),
            );
        }
        nested.push(item);
    }
    let imports = PyList::empty(helper.py);
    if !leaves.is_empty() {
        let entry = PyDict::new(helper.py);
        entry.set_item("path", base)?;
        entry.set_item("selected", leaves)?;
        entry.set_item("selected_only", true)?;
        imports.append(entry)?;
    }
    for item in nested {
        let name: String = item.get_item("name")?.extract()?;
        let children = item.get_item("children")?;
        let children = children
            .cast::<PyList>()
            .map_err(|_| Failure::Error("invalid import selection".to_string()))?
            .clone();
        let child_entries =
            flatten_import_selection(helper, &format!("{base}::{name}"), &children, true)?;
        for entry in child_entries.iter() {
            imports.append(entry)?;
        }
    }
    Ok(imports)
}

fn asm_symbol_declarations<'py>(
    helper: &mut Helper<'_, 'py>,
) -> Result<Bound<'py, PyList>, Failure> {
    let declarations = PyList::empty(helper.py);
    if !helper.at("{") {
        return Ok(declarations);
    }
    helper.take();
    while !helper.at("}") {
        let mut abi = "protea".to_string();
        if helper.at("extern") {
            helper.take();
            if helper.tok().0 == "STRING" {
                let raw = helper.take().1;
                abi = helper.literal_eval_string(&raw)?;
                if abi != "C" {
                    let message = format!(
                        "unsupported external ABI {}; only \"C\" is supported",
                        helper.repr(&abi)?
                    );
                    return helper.protea_error_result(message);
                }
            }
        }
        if helper.at("fn") {
            helper.take();
            let name = helper.ident()?;
            let params = helper.py_params()?;
            let ret = helper.py_return_type("void", true)?;
            if helper.at("as") {
                return helper.protea_error_result(
                    "assembly symbol aliases are not supported; declare the exported symbol name"
                        .to_string(),
                );
            }
            helper.expect(";")?;
            let entry = PyDict::new(helper.py);
            entry.set_item("kind", "function")?;
            entry.set_item("name", name.clone())?;
            entry.set_item("link_name", name)?;
            entry.set_item("params", params)?;
            entry.set_item("ret", ret)?;
            entry.set_item("abi", abi)?;
            entry.set_item("external", true)?;
            entry.set_item("unsafe", true)?;
            declarations.append(entry)?;
            continue;
        }
        let mutable = helper.at("var");
        if mutable || helper.at("let") || helper.at("const") {
            helper.take();
            let name = helper.ident()?;
            helper.expect(":")?;
            let typ = helper.py_type_core()?;
            let tname = helper.type_name(&typ)?;
            if !matches!(
                tname.as_str(),
                "bool" | "i8" | "i16" | "i32" | "i64" | "u8" | "u16" | "u32" | "u64"
            ) {
                return helper.protea_error_result(
                    "imported Assembly data currently supports bool and integer scalar types up to 64 bits"
                        .to_string(),
                );
            }
            helper.expect(";")?;
            let entry = PyDict::new(helper.py);
            entry.set_item("kind", "variable")?;
            entry.set_item("name", name.clone())?;
            entry.set_item("link_name", name)?;
            entry.set_item("type", typ)?;
            entry.set_item("mutable", mutable)?;
            declarations.append(entry)?;
            continue;
        }
        let token = helper.tok().clone();
        return Err(Failure::Error(format!(
            "{}:{}: expected `fn`, `extern \"C\" fn`, `var`, `let`, or `const` in Assembly import declarations",
            token.2, token.3
        )));
    }
    helper.expect("}")?;
    Ok(declarations)
}

pub(crate) fn parse_use_imports_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    attributes: &[String],
    parser: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    if parser.is_none() {
        return Ok(None);
    }
    let mut helper = Helper::new(py, tokens, start, parser);
    let keyword_token = helper.take();
    let mut alias: Option<String> = None;
    let mut selected: Option<Bound<'_, PyList>> = None;
    let mut symbols: Bound<'_, PyList> = PyList::empty(py);
    let mut asm_declaration_block = false;
    let mut selected_only = false;
    let mut wildcard = false;
    let mut imports = PyList::empty(py);

    let (kind, path): (String, String);
    if helper.tok().0 == "STRING" {
        let parsed = import_path(&mut helper)?;
        kind = parsed.0;
        path = parsed.1;
        if helper.at("::") && helper.peek().1 == "{" {
            helper.take();
            selected_only = true;
            let found = import_selection(&mut helper)?;
            let has_children = found
                .iter()
                .any(|item| matches!(item.get_item("children"), Ok(children) if !children.is_none()));
            if has_children {
                return helper.protea_error_result(
                    "nested import groups require a module path, not a quoted file".to_string(),
                );
            }
            selected = Some(found);
        } else if helper.at("::") && helper.peek().1 == "*" {
            helper.take();
            helper.take();
            wildcard = true;
        } else if kind == "protea" && helper.at("{") {
            selected_only = true;
            selected = Some(import_selection(&mut helper)?);
        }
        if helper.at("as") {
            helper.take();
            alias = Some(helper.ident()?);
        }
        if kind == "asm" {
            asm_declaration_block = helper.at("{");
            symbols = asm_symbol_declarations(&mut helper)?;
        }
    } else if helper.tok().0 == "ID" {
        let mut parts = vec![helper.ident()?];
        while helper.at("::") && helper.peek().1 != "{" && helper.peek().0 == "ID" {
            helper.take();
            parts.push(helper.ident()?);
        }
        let joined = parts.join("::");
        if helper.at("::") && helper.peek().1 == "{" {
            helper.take();
            selected_only = true;
            selected = Some(import_selection(&mut helper)?);
            kind = "module".to_string();
            path = joined;
        } else if helper.at("::") && helper.peek().1 == "*" {
            helper.take();
            helper.take();
            wildcard = true;
            kind = "module".to_string();
            path = joined;
        } else if helper.at("as") {
            helper.take();
            if helper.tok().0 != "ID" || helper.peek().1 == "::" {
                let token = helper.tok().clone();
                return Err(Failure::Error(format!(
                    "{}:{}: import aliases must follow the module path, e.g. `use std::io as io;`",
                    token.2, token.3
                )));
            }
            kind = "module".to_string();
            path = joined;
            alias = Some(helper.ident()?);
        } else {
            kind = "module".to_string();
            path = joined;
        }
    } else {
        let token = helper.tok().clone();
        return Err(Failure::Error(format!(
            "{}:{}: use expects a module path or quoted .p/.asm/.s/.S file; select functions with `module::{{name}}`",
            token.2, token.3
        )));
    }

    if kind == "asm" && asm_declaration_block {
        if helper.at(";") {
            helper.take();
        }
    } else {
        helper.optional_semicolon()?;
    }

    let attributes_list = string_list(py, attributes)?;
    if kind == "asm" {
        if selected.as_ref().is_some_and(|list| !list.is_empty()) {
            return helper.protea_error_result(
                "selected imports from Assembly files are not supported; declare imported fn signatures in the use statement"
                    .to_string(),
            );
        }
        let entry = PyDict::new(py);
        entry.set_item("kind", "asm")?;
        entry.set_item("path", path)?;
        entry.set_item("alias", alias)?;
        entry.set_item("symbols", symbols)?;
        entry.set_item("selected", PyList::empty(py))?;
        entry.set_item("selected_only", false)?;
        entry.set_item("wildcard", false)?;
        entry.set_item("attributes", attributes_list)?;
        entry.set_item("line", keyword_token.2)?;
        entry.set_item("col", keyword_token.3)?;
        imports.append(entry)?;
    } else if let Some(selected) = selected.as_ref().filter(|list| !list.is_empty()) {
        let allow_nested = kind != "protea";
        for spec in flatten_import_selection(&mut helper, &path, selected, allow_nested)?.iter() {
            let entry = PyDict::new(py);
            entry.set_item("kind", if kind == "protea" { "protea" } else { "module" })?;
            entry.set_item("path", spec.get_item("path")?)?;
            entry.set_item("alias", py.None())?;
            entry.set_item("selected", spec.get_item("selected")?)?;
            entry.set_item("selected_only", true)?;
            entry.set_item("wildcard", false)?;
            entry.set_item("attributes", attributes_list.clone())?;
            entry.set_item("line", keyword_token.2)?;
            entry.set_item("col", keyword_token.3)?;
            imports.append(entry)?;
        }
    } else {
        let entry = PyDict::new(py);
        entry.set_item("kind", if kind == "protea" { "protea" } else { "module" })?;
        entry.set_item("path", path)?;
        entry.set_item("alias", alias)?;
        entry.set_item("selected", PyList::empty(py))?;
        entry.set_item("selected_only", selected_only)?;
        entry.set_item("wildcard", wildcard)?;
        entry.set_item("attributes", attributes_list)?;
        entry.set_item("line", keyword_token.2)?;
        entry.set_item("col", keyword_token.3)?;
        imports.append(entry)?;
    }
    Ok(Some((imports.into_any().unbind(), helper.i)))
}

/// Parse one import path at `start`, as `Parser._parse_import_path`.
pub(crate) fn parse_import_path_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    parser: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let mut helper = Helper::new(py, tokens, start, parser);
    let (kind, path) = import_path(&mut helper)?;
    let pair = PyTuple::new(py, [kind, path])?;
    Ok(Some((pair.into_any().unbind(), helper.i)))
}

/// Parse one import selection tree at `start`, as `Parser._parse_import_selection`.
pub(crate) fn parse_import_selection_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    parser: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let mut helper = Helper::new(py, tokens, start, parser);
    let selected = import_selection(&mut helper)?;
    Ok(Some((selected.into_any().unbind(), helper.i)))
}

/// Flatten one selection tree, as `Parser._flatten_import_selection`.
pub(crate) fn flatten_import_selection_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    base: &str,
    selected: &Bound<'_, PyAny>,
    allow_nested: bool,
    parser: Option<&Py<PyAny>>,
) -> Result<Option<Py<PyAny>>, Failure> {
    let mut helper = Helper::new(py, tokens, start, parser);
    let selected = selected
        .cast::<PyList>()
        .map_err(|_| Failure::Error("invalid import selection".to_string()))?;
    let flat = flatten_import_selection(&mut helper, base, selected, allow_nested)?;
    Ok(Some(flat.into_any().unbind()))
}

/// Parse an Assembly symbol declaration block at `start`.
pub(crate) fn parse_asm_symbol_declarations_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    parser: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let mut helper = Helper::new(py, tokens, start, parser);
    let declarations = asm_symbol_declarations(&mut helper)?;
    Ok(Some((declarations.into_any().unbind(), helper.i)))
}

pub(crate) fn parse_extern_decl_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    parser: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    if parser.is_none() {
        return Ok(None);
    }
    let mut helper = Helper::new(py, tokens, start, parser);
    helper.take();
    let mut abi = "protea".to_string();
    if helper.tok().0 == "STRING" {
        let raw = helper.take().1;
        abi = helper.literal_eval_string(&raw)?;
        if abi != "C" {
            let message = format!(
                "unsupported external ABI {}; only \"C\" is supported",
                helper.repr(&abi)?
            );
            return helper.protea_error_result(message);
        }
    }
    helper.expect("fn")?;
    let name = helper.ident()?;
    let lifetimes = helper.py_lifetimes()?;
    let params = helper.py_params()?;
    let ret = helper.py_return_type("void", true)?;
    helper.expect(";")?;
    let entry = PyDict::new(py);
    entry.set_item("name", name)?;
    entry.set_item("params", params)?;
    entry.set_item("ret", ret)?;
    entry.set_item("lifetimes", lifetimes)?;
    entry.set_item("abi", abi)?;
    entry.set_item("external", true)?;
    entry.set_item("unsafe", true)?;
    Ok(Some((entry.into_any().unbind(), helper.i)))
}

fn is_literal_constant_value(node: &Bound<'_, PyAny>) -> bool {
    let Ok(dict) = node.cast::<PyDict>() else {
        return false;
    };
    let Ok(Some(kind)) = dict.get_item("kind") else {
        return false;
    };
    let Ok(kind) = kind.extract::<String>() else {
        return false;
    };
    match kind.as_str() {
        "int" | "float" | "string" | "char" | "bool" => true,
        "arraylit" => match dict.get_item("items") {
            Ok(Some(items)) => {
                let Ok(list) = items.cast::<PyList>() else {
                    return false;
                };
                list.iter().all(|item| is_literal_constant_value(&item))
            }
            _ => false,
        },
        "unary" => {
            let op = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|value| value.extract::<String>().ok());
            if !matches!(op.as_deref(), Some("&") | Some("&mut")) {
                return false;
            }
            let inner = match dict.get_item("value") {
                Ok(Some(value)) => value,
                _ => return false,
            };
            let Ok(inner_dict) = inner.cast::<PyDict>() else {
                return false;
            };
            let inner_kind = inner_dict
                .get_item("kind")
                .ok()
                .flatten()
                .and_then(|value| value.extract::<String>().ok());
            inner_kind.as_deref() == Some("arraylit") && is_literal_constant_value(&inner)
        }
        _ => false,
    }
}

fn module_const_entry<'py>(
    helper: &mut Helper<'_, 'py>,
    public: bool,
    protected: Option<bool>,
    attributes: &[String],
) -> Result<Bound<'py, PyDict>, Failure> {
    let name = helper.ident()?;
    helper.expect(":")?;
    let const_type = helper.py_type_core()?;
    helper.expect("=")?;
    let value = helper.py_expr()?;
    let value_bound = value.bind(helper.py);
    let literal_value: Bound<'py, PyAny> = match value_bound.cast::<PyDict>() {
        Ok(dict) => {
            let kind = dict
                .get_item("kind")
                .ok()
                .flatten()
                .and_then(|item| item.extract::<String>().ok());
            let op = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|item| item.extract::<String>().ok());
            if kind.as_deref() == Some("unary") && matches!(op.as_deref(), Some("-") | Some("+")) {
                match dict.get_item("value") {
                    Ok(Some(inner)) => inner,
                    _ => PyDict::new(helper.py).into_any(),
                }
            } else {
                value_bound.clone()
            }
        }
        Err(_) => value_bound.clone(),
    };
    if !is_literal_constant_value(&literal_value) {
        return helper.protea_error_result(
            "module constants currently require a literal initializer".to_string(),
        );
    }
    let entry = PyDict::new(helper.py);
    entry.set_item("name", name)?;
    entry.set_item("type", const_type)?;
    entry.set_item("value", value)?;
    entry.set_item("public", public)?;
    entry.set_item("attributes", string_list(helper.py, attributes)?)?;
    if let Some(protected) = protected {
        entry.set_item("protected", protected)?;
    }
    Ok(entry)
}

fn module_global_entry<'py>(
    helper: &mut Helper<'_, 'py>,
    mutable: bool,
    public: bool,
    protected: Option<bool>,
    attributes: &[String],
) -> Result<Bound<'py, PyDict>, Failure> {
    let name = helper.ident()?;
    let typ: Py<PyAny>;
    if helper.at(":") {
        helper.take();
        typ = helper.py_type_core()?;
    } else if helper.at("=") {
        typ = PyString::new(helper.py, "infer").into_any().unbind();
    } else {
        let token = helper.tok().clone();
        return Err(Failure::Error(format!(
            "{}:{}: expected ':' with a type or '=' with an inferred type",
            token.2, token.3
        )));
    }
    if typ.bind(helper.py).eq("void").unwrap_or(false) {
        return helper.protea_error_result("variables cannot have type void".to_string());
    }
    let mut init: Option<Py<PyAny>> = None;
    if helper.at("=") {
        helper.take();
        init = Some(helper.py_expr()?);
    }
    if typ.bind(helper.py).eq("infer").unwrap_or(false) && init.is_none() {
        return helper.protea_error_result(
            "inferred declarations require an initializer".to_string(),
        );
    }
    let entry = PyDict::new(helper.py);
    entry.set_item("kind", "global")?;
    entry.set_item("name", name)?;
    entry.set_item("type", typ)?;
    entry.set_item("value", init.map(|value| value.into_bound(helper.py)).unwrap_or_else(|| helper.py.None().into_bound(helper.py)))?;
    entry.set_item("mutable", mutable)?;
    entry.set_item("public", public)?;
    entry.set_item("attributes", string_list(helper.py, attributes)?)?;
    if let Some(protected) = protected {
        entry.set_item("protected", protected)?;
    }
    Ok(entry)
}

fn grouped_module_consts<'py>(
    helper: &mut Helper<'_, 'py>,
    public: bool,
    protected: Option<bool>,
    attributes: &[String],
) -> Result<Bound<'py, PyList>, Failure> {
    helper.expect("{")?;
    let entries = PyList::empty(helper.py);
    while !helper.at("}") {
        if helper.at("<eof>") {
            let token = helper.tok().clone();
            return Err(Failure::Error(format!(
                "{}:{}: unterminated constant group",
                token.2, token.3
            )));
        }
        let entry = module_const_entry(helper, public, protected, attributes)?;
        entries.append(entry)?;
        if helper.at(",") || helper.at(";") {
            helper.take();
        } else if !helper.at("}") {
            let token = helper.tok().clone();
            return Err(Failure::Error(format!(
                "{}:{}: expected ',' or '}}' after constant",
                token.2, token.3
            )));
        }
    }
    helper.expect("}")?;
    helper.optional_semicolon()?;
    Ok(entries)
}

fn grouped_module_globals<'py>(
    helper: &mut Helper<'_, 'py>,
    mutable: bool,
    public: bool,
    protected: Option<bool>,
    attributes: &[String],
) -> Result<Bound<'py, PyList>, Failure> {
    helper.expect("{")?;
    let entries = PyList::empty(helper.py);
    while !helper.at("}") {
        if helper.at("<eof>") {
            let token = helper.tok().clone();
            return Err(Failure::Error(format!(
                "{}:{}: unterminated declaration group",
                token.2, token.3
            )));
        }
        let entry = module_global_entry(helper, mutable, public, protected, attributes)?;
        entries.append(entry)?;
        if helper.at(",") || helper.at(";") {
            helper.take();
        } else if !helper.at("}") {
            let token = helper.tok().clone();
            return Err(Failure::Error(format!(
                "{}:{}: expected ',' or '}}' after declaration",
                token.2, token.3
            )));
        }
    }
    helper.expect("}")?;
    helper.optional_semicolon()?;
    Ok(entries)
}

pub(crate) fn parse_module_consts_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    public: bool,
    protected: Option<bool>,
    attributes: &[String],
    parser: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    if parser.is_none() {
        return Ok(None);
    }
    let mut helper = Helper::new(py, tokens, start, parser);
    if helper.at("{") {
        let entries = grouped_module_consts(&mut helper, public, protected, attributes)?;
        return Ok(Some((entries.into_any().unbind(), helper.i)));
    }
    let entry = module_const_entry(&mut helper, public, protected, attributes)?;
    helper.optional_semicolon()?;
    let entries = PyList::new(py, [entry])?;
    Ok(Some((entries.into_any().unbind(), helper.i)))
}

pub(crate) fn parse_module_globals_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    mutable: bool,
    public: bool,
    protected: Option<bool>,
    attributes: &[String],
    parser: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    if parser.is_none() {
        return Ok(None);
    }
    let mut helper = Helper::new(py, tokens, start, parser);
    if helper.at("{") {
        let entries = grouped_module_globals(&mut helper, mutable, public, protected, attributes)?;
        return Ok(Some((entries.into_any().unbind(), helper.i)));
    }
    let entry = module_global_entry(&mut helper, mutable, public, protected, attributes)?;
    helper.optional_semicolon()?;
    let entries = PyList::new(py, [entry])?;
    Ok(Some((entries.into_any().unbind(), helper.i)))
}

// ---------------------------------------------------------------------------
// Inline modules.
// ---------------------------------------------------------------------------

static INLINE_MARKER: &str = "__protea_inline_";

fn inline_internal_name(prefix: &str, name: &str) -> String {
    if let Some(rest) = name.strip_prefix(INLINE_MARKER) {
        format!("{prefix}__{rest}")
    } else {
        format!("{prefix}__{name}")
    }
}

fn inline_relative_name(name: &str) -> String {
    match name.strip_prefix(INLINE_MARKER) {
        Some(rest) => rest.replace("__", "::"),
        None => name.to_string(),
    }
}

struct TypeClasses<'py> {
    array: Bound<'py, PyAny>,
    dynamic: Bound<'py, PyAny>,
    slice: Bound<'py, PyAny>,
    range: Bound<'py, PyAny>,
    multi_return: Bound<'py, PyAny>,
    function: Bound<'py, PyAny>,
    type_name: Bound<'py, PyAny>,
}

impl<'py> TypeClasses<'py> {
    fn load(py: Python<'py>) -> PyResult<Self> {
        let typesys = py.import("protea.typesys")?;
        Ok(Self {
            array: typesys.getattr("ArrayType")?.clone(),
            dynamic: typesys.getattr("DynamicArrayType")?.clone(),
            slice: typesys.getattr("SliceType")?.clone(),
            range: typesys.getattr("RangeType")?.clone(),
            multi_return: typesys.getattr("MultiReturnType")?.clone(),
            function: typesys.getattr("FunctionType")?.clone(),
            type_name: typesys.getattr("type_name")?.clone(),
        })
    }

    fn name_of(&self, value: &Bound<'_, PyAny>) -> PyResult<String> {
        let name = self.type_name.call1((value,))?;
        name.extract::<String>()
    }
}

fn rewrite_inline_type<'py>(
    py: Python<'py>,
    typ: &Bound<'py, PyAny>,
    names: &HashMap<String, String>,
    classes: &TypeClasses<'py>,
) -> PyResult<Bound<'py, PyAny>> {
    if let Ok(text) = typ.extract::<String>() {
        if let Some(replacement) = names.get(&text) {
            return Ok(PyString::new(py, replacement).into_any());
        }
        for prefix in ["&mut ", "&", "*"] {
            if let Some(inner) = text.strip_prefix(prefix) {
                let inner_value = PyString::new(py, inner).into_any();
                let rewritten = rewrite_inline_type(py, &inner_value, names, classes)?;
                let suffix = classes.name_of(&rewritten)?;
                return Ok(PyString::new(py, &format!("{prefix}{suffix}")).into_any());
            }
        }
        if let Some(inner) = text.strip_suffix("[]") {
            let inner_value = PyString::new(py, inner).into_any();
            let rewritten = rewrite_inline_type(py, &inner_value, names, classes)?;
            let suffix = classes.name_of(&rewritten)?;
            return Ok(PyString::new(py, &format!("{suffix}[]")).into_any());
        }
        return Ok(typ.clone());
    }
    if typ.is_instance(&classes.array)? {
        let element = rewrite_inline_type(py, &typ.getattr("element")?, names, classes)?;
        return classes.array.call1((element, typ.getattr("count")?));
    }
    if typ.is_instance(&classes.dynamic)? {
        let element = rewrite_inline_type(py, &typ.getattr("element")?, names, classes)?;
        return classes.dynamic.call1((element, typ.getattr("growth")?));
    }
    if typ.is_instance(&classes.slice)? {
        let element = rewrite_inline_type(py, &typ.getattr("element")?, names, classes)?;
        return classes.slice.call1((
            element,
            typ.getattr("mutable")?,
            typ.getattr("step")?,
        ));
    }
    if typ.is_instance(&classes.range)? {
        let element = rewrite_inline_type(py, &typ.getattr("element")?, names, classes)?;
        return classes.range.call1((element,));
    }
    if typ.is_instance(&classes.multi_return)? {
        let items = typ.getattr("items")?;
        let mut rewritten = Vec::new();
        for item in items.try_iter()? {
            rewritten.push(rewrite_inline_type(py, &item?, names, classes)?);
        }
        let tuple = PyTuple::new(py, rewritten)?;
        return classes.multi_return.call1((tuple,));
    }
    if typ.is_instance(&classes.function)? {
        let params = typ.getattr("params")?;
        let mut rewritten = Vec::new();
        for item in params.try_iter()? {
            rewritten.push(rewrite_inline_type(py, &item?, names, classes)?);
        }
        let tuple = PyTuple::new(py, rewritten)?;
        let ret = rewrite_inline_type(py, &typ.getattr("ret")?, names, classes)?;
        return classes.function.call1((tuple, ret));
    }
    Ok(typ.clone())
}

fn rewrite_inline_ast(
    value: &Bound<'_, PyAny>,
    names: &HashMap<String, String>,
    types: &HashMap<String, String>,
) -> PyResult<()> {
    if let Ok(dict) = value.cast::<PyDict>() {
        let kind = dict
            .get_item("kind")?
            .and_then(|item| item.extract::<String>().ok());
        let name = dict
            .get_item("name")?
            .and_then(|item| item.extract::<String>().ok());
        if let (Some(kind), Some(name)) = (kind.as_deref(), name.as_deref()) {
            if (kind == "call" || kind == "fn_ref") && names.contains_key(name) {
                dict.set_item("name", &names[name])?;
            } else if kind == "struct_lit" && types.contains_key(name) {
                dict.set_item("name", &types[name])?;
            }
        }
        let pairs: Vec<(Bound<'_, PyAny>, Bound<'_, PyAny>)> = dict
            .iter()
            .map(|(key, child)| (key, child))
            .collect();
        for (key, child) in pairs {
            let key_text = key.extract::<String>().ok().unwrap_or_default();
            if key_text == "_type" {
                continue;
            }
            if key_text == "type" || key_text == "target" {
                if let Ok(child_text) = child.extract::<String>() {
                    if let Some(replacement) = types.get(&child_text) {
                        dict.set_item(&key, replacement)?;
                    }
                    continue;
                }
            }
            rewrite_inline_ast(&child, names, types)?;
        }
    } else if let Ok(list) = value.cast::<PyList>() {
        for child in list.iter() {
            rewrite_inline_ast(&child, names, types)?;
        }
    }
    Ok(())
}

fn string_map(value: &Bound<'_, PyAny>) -> PyResult<HashMap<String, String>> {
    let dict = value.cast::<PyDict>()?;
    let mut map = HashMap::new();
    for (key, item) in dict.iter() {
        map.insert(key.extract::<String>()?, item.extract::<String>()?);
    }
    Ok(map)
}

/// Rewrite one type in an inline module, as `Parser._rewrite_inline_type`.
pub(crate) fn rewrite_inline_type_from_py(
    py: Python<'_>,
    typ: &Bound<'_, PyAny>,
    names: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let names = string_map(names)?;
    let classes = TypeClasses::load(py)?;
    Ok(rewrite_inline_type(py, typ, &names, &classes)?.unbind())
}

/// Rewrite names and types inside one inline module AST, as
/// `Parser._rewrite_inline_ast`.
pub(crate) fn rewrite_inline_ast_from_py(
    value: &Bound<'_, PyAny>,
    names: &Bound<'_, PyAny>,
    types: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let names = string_map(names)?;
    let types = string_map(types)?;
    rewrite_inline_ast(value, &names, &types)
}

fn py_error(py: Python<'_>, message: &str) -> PyErr {
    let error_type = match py
        .import("protea.errors")
        .and_then(|module| module.getattr("ProteaError"))
    {
        Ok(class) => class,
        Err(error) => return error,
    };
    match error_type.call1((message,)) {
        Ok(instance) => PyErr::from_value(instance),
        Err(error) => error,
    }
}

fn get_list<'py>(obj: &Bound<'py, PyAny>, key: &str) -> PyResult<Option<Bound<'py, PyList>>> {
    let Ok(dict) = obj.cast::<PyDict>() else {
        return Ok(None);
    };
    match dict.get_item(key)? {
        Some(value) if !value.is_none() => Ok(Some(value.cast::<PyList>()?.clone())),
        _ => Ok(None),
    }
}

fn append_items(target: &Bound<'_, PyAny>, key: &str, items: &Bound<'_, PyList>) -> PyResult<()> {
    let target_dict = target.cast::<PyDict>()?;
    let list = target_dict.get_item(key)?.ok_or_else(|| {
        PyErr::new::<PyValueError, _>(format!("inline module target has no {key} list"))
    })?;
    let list = list.cast::<PyList>()?;
    for item in items.iter() {
        list.append(item)?;
    }
    Ok(())
}

/// Flatten one inline module into namespaced top-level declarations.
#[pyfunction]
pub fn merge_inline_module(
    py: Python<'_>,
    name: &str,
    parsed: &Bound<'_, PyAny>,
    target: &Bound<'_, PyAny>,
    struct_names: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let parsed_dict = parsed.cast::<PyDict>()?;
    for key in ["externs", "traits", "impls"] {
        if let Ok(Some(value)) = parsed_dict.get_item(key) {
            if value.is_truthy()? {
                return Err(py_error(
                    py,
                    "extern functions, traits, and impl blocks are not supported inside inline modules",
                ));
            }
        }
    }
    if let Some(imports) = get_list(parsed, "imports")? {
        for item in imports.iter() {
            let kind = item
                .get_item("kind")
                .ok()
                .and_then(|value| value.extract::<String>().ok());
            if kind.as_deref() != Some("inline") {
                return Err(py_error(
                    py,
                    "imports inside inline modules are not implemented yet",
                ));
            }
        }
    }

    let prefix = format!("{INLINE_MARKER}{name}");
    let mut names: HashMap<String, String> = HashMap::new();
    let mut function_names: LinkedNames = LinkedNames::default();
    let mut types: HashMap<String, String> = HashMap::new();

    if let Some(funcs) = get_list(parsed, "funcs")? {
        for func in funcs.iter() {
            let original: String = func.get_item("name")?.extract()?;
            let internal = inline_internal_name(&prefix, &original);
            names.insert(original.clone(), internal.clone());
            function_names.push(original, internal);
        }
    }
    if let Some(globals) = get_list(parsed, "globals")? {
        for decl in globals.iter() {
            let original: String = decl.get_item("name")?.extract()?;
            names.insert(original.clone(), inline_internal_name(&prefix, &original));
        }
    }
    if let Some(constants) = get_list(parsed, "constants")? {
        for constant in constants.iter() {
            let original: String = constant.get_item("name")?.extract()?;
            names.insert(original.clone(), inline_internal_name(&prefix, &original));
        }
    }
    for key in ["structs", "enums", "type_aliases"] {
        if let Some(items) = get_list(parsed, key)? {
            for item in items.iter() {
                let original: String = item.get_item("name")?.extract()?;
                types.insert(original.clone(), inline_internal_name(&prefix, &original));
            }
        }
    }
    {
        let set = struct_names.cast::<PySet>()?;
        for value in types.values() {
            set.add(value)?;
        }
    }

    let classes = TypeClasses::load(py)?;

    if let Some(funcs) = get_list(parsed, "funcs")? {
        let mut rewritten_funcs = PyList::empty(py);
        for func in funcs.iter() {
            let original: String = func.get_item("name")?.extract()?;
            func.set_item("name", &names[&original])?;
            func.set_item("public", false)?;
            let params = func.get_item("params")?;
            let mut new_params = Vec::new();
            for param in params.try_iter()? {
                let param = param?;
                let pair = param.cast::<PyTuple>()?;
                let param_name = pair.get_item(0)?;
                let param_type = pair.get_item(1)?;
                let rewritten = rewrite_inline_type(py, &param_type, &types, &classes)?;
                new_params.push(PyTuple::new(py, [param_name, rewritten])?);
            }
            func.set_item("params", PyList::new(py, new_params)?)?;
            let ret = func.get_item("ret")?;
            let rewritten_ret = rewrite_inline_type(py, &ret, &types, &classes)?;
            func.set_item("ret", rewritten_ret)?;
            let body = func.get_item("body")?;
            rewrite_inline_ast(&body, &names, &types)?;
            rewritten_funcs.append(func)?;
        }
        append_items(target, "funcs", &rewritten_funcs)?;
    }

    if let Some(structs) = get_list(parsed, "structs")? {
        let mut rewritten = PyList::empty(py);
        for decl in structs.iter() {
            let original: String = decl.get_item("name")?.extract()?;
            decl.set_item("name", &types[&original])?;
            let fields = decl.get_item("fields")?;
            let mut new_fields = Vec::new();
            for field in fields.try_iter()? {
                let field = field?;
                let pair = field.cast::<PyTuple>()?;
                let field_name = pair.get_item(0)?;
                let field_type = pair.get_item(1)?;
                let rewritten_type = rewrite_inline_type(py, &field_type, &types, &classes)?;
                new_fields.push(PyTuple::new(py, [field_name, rewritten_type])?);
            }
            decl.set_item("fields", PyList::new(py, new_fields)?)?;
            rewritten.append(decl)?;
        }
        append_items(target, "structs", &rewritten)?;
    }

    if let Some(enums) = get_list(parsed, "enums")? {
        let mut rewritten = PyList::empty(py);
        for decl in enums.iter() {
            let original: String = decl.get_item("name")?.extract()?;
            decl.set_item("name", &types[&original])?;
            rewritten.append(decl)?;
        }
        append_items(target, "enums", &rewritten)?;
    }

    if let Some(aliases) = get_list(parsed, "type_aliases")? {
        let mut rewritten = PyList::empty(py);
        for alias in aliases.iter() {
            let original: String = alias.get_item("name")?.extract()?;
            alias.set_item("name", &types[&original])?;
            let target_type = alias.get_item("target")?;
            let rewritten_type = rewrite_inline_type(py, &target_type, &types, &classes)?;
            alias.set_item("target", rewritten_type)?;
            rewritten.append(alias)?;
        }
        append_items(target, "type_aliases", &rewritten)?;
    }

    if let Some(globals) = get_list(parsed, "globals")? {
        let mut rewritten = PyList::empty(py);
        for decl in globals.iter() {
            let original: String = decl.get_item("name")?.extract()?;
            decl.set_item("name", &names[&original])?;
            let typ = decl.get_item("type")?;
            let rewritten_type = rewrite_inline_type(py, &typ, &types, &classes)?;
            decl.set_item("type", rewritten_type)?;
            if let Ok(value) = decl.get_item("value") {
                if !value.is_none() {
                    rewrite_inline_ast(&value, &names, &types)?;
                }
            }
            rewritten.append(decl)?;
        }
        append_items(target, "globals", &rewritten)?;
    }

    if let Some(constants) = get_list(parsed, "constants")? {
        let mut rewritten = PyList::empty(py);
        for constant in constants.iter() {
            let original: String = constant.get_item("name")?.extract()?;
            constant.set_item("name", &names[&original])?;
            let typ = constant.get_item("type")?;
            let rewritten_type = rewrite_inline_type(py, &typ, &types, &classes)?;
            constant.set_item("type", rewritten_type)?;
            let value = constant.get_item("value")?;
            rewrite_inline_ast(&value, &names, &types)?;
            rewritten.append(constant)?;
        }
        append_items(target, "constants", &rewritten)?;
    }

    if !function_names.items.is_empty() {
        let exports = PyDict::new(py);
        for (original, internal) in &function_names.items {
            exports.set_item(inline_relative_name(original), internal)?;
        }
        let entry = PyDict::new(py);
        entry.set_item("kind", "inline")?;
        entry.set_item("path", name)?;
        entry.set_item("alias", name)?;
        entry.set_item("selected", PyList::empty(py))?;
        entry.set_item("selected_only", false)?;
        entry.set_item("exports", exports)?;
        let imports = PyList::new(py, [entry])?;
        append_items(target, "imports", &imports)?;
    }

    Ok(true)
}

#[derive(Default)]
struct LinkedNames {
    items: Vec<(String, String)>,
}

impl LinkedNames {
    fn push(&mut self, original: String, internal: String) {
        self.items.push((original, internal));
    }
}

/// Validate and assemble one `@derive(...)` implementation block.
#[pyfunction]
pub fn derive_impl(
    py: Python<'_>,
    parser: &Bound<'_, PyAny>,
    declaration: &Bound<'_, PyAny>,
    derives: Vec<String>,
) -> PyResult<Py<PyAny>> {
    let attributes = py.import("protea.attributes")?;
    let spec = attributes.call_method0("load_spec")?;
    let specs = spec.get_item("derives")?;
    let specs_dict = specs.cast::<PyDict>()?;
    let mut seen: Vec<String> = Vec::new();
    for derive in &derives {
        if seen.contains(derive) {
            let repr = PyString::new(py, derive).repr()?.to_string_lossy().into_owned();
            return Err(py_error(py, &format!("duplicate derive {repr}")));
        }
        if !specs_dict.contains(derive)? {
            let mut names: Vec<String> = specs_dict
                .keys()
                .iter()
                .filter_map(|item| item.extract::<String>().ok())
                .collect();
            names.sort();
            let repr = PyString::new(py, derive).repr()?.to_string_lossy().into_owned();
            return Err(py_error(
                py,
                &format!(
                    "unsupported derive {repr}; derives defined in stdlib/std/**/*.pmod.yaml: {}",
                    names.join(", ")
                ),
            ));
        }
        seen.push(derive.clone());
    }
    for derive in &seen {
        let entry = specs_dict
            .get_item(derive)?
            .ok_or_else(|| py_error(py, &format!("derive {derive:?} is not defined")))?;
        let requires = entry.get_item("requires").ok();
        if let Some(requires) = requires {
            if !requires.is_none() {
                for dependency in requires.try_iter()? {
                    let dependency: String = dependency?.extract()?;
                    if !seen.contains(&dependency) {
                        return Err(py_error(
                            py,
                            &format!(
                                "@derive({derive}) requires @derive({dependency}) as well"
                            ),
                        ));
                    }
                }
            }
        }
    }
    let methods = PyList::empty(py);
    for derive in &seen {
        let entry = specs_dict
            .get_item(derive)?
            .ok_or_else(|| py_error(py, &format!("derive {derive:?} is not defined")))?;
        let generated = crate::derive::derive_methods_for(py, parser, declaration, derive, &entry)?;
        if !generated.is_empty() {
            methods.call_method1("extend", (generated,))?;
        }
    }
    let out = PyDict::new(py);
    out.set_item("trait", py.None())?;
    out.set_item("target", declaration.get_item("name")?)?;
    out.set_item("methods", methods)?;
    out.set_item("derived", seen)?;
    Ok(out.into_any().unbind())
}

// Keep the imported HashSet used in signatures available for future slices.
#[allow(dead_code)]
fn _unused(_: HashSet<String>) {}

#[allow(dead_code)]
fn _unused_list<'py>(py: Python<'py>, items: &[String]) -> PyResult<Bound<'py, PyList>> {
    string_list(py, items)
}

#[allow(dead_code)]
fn _failure_message(failure: Failure) -> PyErr {
    failure_message(failure)
}
