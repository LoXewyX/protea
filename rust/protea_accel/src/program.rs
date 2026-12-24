//! Native program parser.
//!
//! `Parser._parse_program` in Python is the reference. This module parses the
//! same grammar and builds the same top-level tree, reusing the native
//! statement-level parsers.

use crate::expr::Failure;
use crate::lexer::TokenTuple;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::HashSet;

fn located(token: &TokenTuple, message: &str) -> Failure {
    Failure::Error(format!("{}:{}: {message}", token.2, token.3))
}

fn read_str(v: &Bound<'_, PyAny>) -> Option<String> {
    v.extract::<String>().ok()
}

pub(crate) fn default_cfg(py: Python<'_>) -> PyResult<Py<PyAny>> {
    let cfg_mod = py.import("protea.cfg")?;
    let cfg_cls = cfg_mod.getattr("CfgContext")?;
    Ok(cfg_cls.call_method0("default")?.unbind())
}

#[pyfunction]
#[pyo3(signature = (source, cfg=None, path=None))]
pub fn parse_program(py: Python<'_>, source: &str, cfg: Option<Vec<String>>, path: Option<String>) -> PyResult<Py<PyAny>> {
    let cfg_specs = cfg.unwrap_or_default();
    let (tokens, lex_error) = crate::lexer::tokenize(source);
    if let Some(err) = lex_error {
        let line = err.2;
        let col = err.3;
        let message = match err.0 {
            0 => format!("{}:{}: unexpected character {}", line, col, err.1),
            1 => format!("{}:{}: unterminated raw string", line, col),
            2 => format!("{}:{}: unterminated regex", line, col),
            _ => format!("{}:{}: lexer error", line, col),
        };
        return Err(crate::native_parser::protea_error(py, &message));
    }
    let cfg_mod = py.import("protea.cfg")?;
    let cfg_cls = cfg_mod.getattr("CfgContext")?;
    let cfg = cfg_cls.call_method1("from_specs", (cfg_specs,))?;
    parse_program_tokens_raw(py, &tokens, cfg.unbind(), path, false)
}

/// Parse one token stream as a program with an optional existing CfgContext.
#[pyfunction]
#[pyo3(signature = (tokens, cfg=None, path=None, allow_await_identifier=false))]
pub fn parse_program_tokens(
    py: Python<'_>,
    tokens: Vec<TokenTuple>,
    cfg: Option<Py<PyAny>>,
    path: Option<String>,
    allow_await_identifier: bool,
) -> PyResult<Py<PyAny>> {
    let cfg = match cfg {
        Some(cfg) => cfg,
        None => default_cfg(py)?,
    };
    parse_program_tokens_raw(py, &tokens, cfg, path, allow_await_identifier)
}

/// Scan and parse the body of one inline module starting at `start` (`{`).
pub(crate) fn parse_inline_module_body_tokens(
    py: Python<'_>,
    tokens: &[TokenTuple],
    start: usize,
    cfg: Py<PyAny>,
    allow_await_identifier: bool,
) -> PyResult<(Py<PyAny>, usize)> {
    let open = tokens
        .get(start)
        .ok_or_else(|| crate::native_parser::protea_error(py, &"unexpected end of token stream in inline module"))?;
    if open.1 != "{" {
        let found = PyString::new(py, &open.1).repr()?;
        return Err(crate::native_parser::protea_error(py, &format!(
            "{}:{}: expected '{{', found {}",
            open.2, open.3, found
        )));
    }
    let mut depth = 1usize;
    let mut j = start + 1;
    let mut close: Option<usize> = None;
    while j < tokens.len() {
        let token = &tokens[j];
        if token.0 == "EOF" {
            return Err(crate::native_parser::protea_error(py, &format!(
                "{}:{}: unterminated inline module",
                token.2, token.3
            )));
        }
        if token.1 == "{" {
            depth += 1;
        } else if token.1 == "}" {
            depth -= 1;
            if depth == 0 {
                close = Some(j);
                break;
            }
        }
        j += 1;
    }
    let Some(close) = close else {
        let eof = tokens.last().expect("token stream has an EOF token");
        return Err(crate::native_parser::protea_error(py, &format!(
            "{}:{}: unterminated inline module",
            eof.2, eof.3
        )));
    };
    let mut body: Vec<TokenTuple> = tokens[start + 1..close].to_vec();
    let close_token = &tokens[close];
    body.push((
        "EOF".to_string(),
        "<eof>".to_string(),
        close_token.2,
        close_token.3,
    ));
    let tree = parse_program_tokens_raw(py, &body, cfg, None, allow_await_identifier)?;
    Ok((tree, close + 1))
}

fn parse_program_tokens_raw(
    py: Python<'_>,
    tokens: &[TokenTuple],
    cfg: Py<PyAny>,
    path: Option<String>,
    allow_await_identifier: bool,
) -> PyResult<Py<PyAny>> {
    let cfg = cfg.bind(py).clone();

    // Rust parser state; Python parser methods remain as the oracle fallback
    // inside `NativeParser` when a native helper returns None.
    let native_parser = crate::native_parser::create_native_parser(
        py,
        tokens.to_vec(),
        cfg.clone().unbind(),
        path.clone(),
        allow_await_identifier,
    )?;
    let py_parser: Py<PyAny> = native_parser.bind(py).clone().into_any().unbind();

    // State mirrored.
    let mut i: usize = 0;
    let mut struct_names: HashSet<String> = HashSet::new();
    let mut lambda_id: i64 = 0;
    let mut saw_regex_literal = false;
    let mut function_depth = false;
    let mut f16_allowed = false;
    let mut loop_id: i64 = 0;

    // collections
    let imports = PyList::empty(py);
    let externs = PyList::empty(py);
    let globals = PyList::empty(py);
    let funcs = PyList::empty(py);
    let structs = PyList::empty(py);
    let enums = PyList::empty(py);
    let traits = PyList::empty(py);
    let impls = PyList::empty(py);
    let constants = PyList::empty(py);
    let type_aliases = PyList::empty(py);

    let attribute_specs = py
        .import("protea.attributes")?
        .call_method0("load_spec")?
        .get_item("attributes")?;

    // helper closures for syncing
    let sync_py = |py: Python<'_>, py_parser: &Py<PyAny>, i: usize, struct_names: &HashSet<String>, lambda_id: i64, saw_regex: bool, fd: bool, f16: bool, loop_id: i64| -> PyResult<()> {
        crate::native_parser::set_parser_i(py, py_parser, i)?;
        crate::native_parser::set_parser_lambda_id(py, py_parser, lambda_id)?;
        crate::native_parser::set_parser_saw_regex_literal(py, py_parser, saw_regex)?;
        crate::native_parser::set_parser_function_depth(py, py_parser, if fd { 1 } else { 0 })?;
        crate::native_parser::set_parser_f16_allowed(py, py_parser, f16)?;
        crate::native_parser::set_parser_loop_id(py, py_parser, loop_id)?;
        crate::native_parser::set_parser_struct_names(py, py_parser, struct_names)?;
        Ok(())
    };

    // Main loop
    while i < tokens.len() && tokens[i].1 != "<eof>" {
        // sync state to py_parser before item attributes (uses cfg via parser.cfg)
        sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;

        // parse item attributes via native? We'll call Python _parse_item_attributes? It's native in Rust stmt but needs Stmt. Easier: delegate to py_parser.
        // Delegate attribute parsing to Python to keep parity.
        crate::native_parser::set_parser_i(py, &py_parser, i)?;
        let parsed_attributes = py_parser.bind(py).call_method0("_parse_item_attributes")?;
        let attributes: Vec<String> = parsed_attributes.get_item(0)?.extract()?;
        let enabled: bool = parsed_attributes.get_item(1)?.extract()?;
        let repr_c: bool = parsed_attributes.get_item(2)?.extract()?;
        let derives: Vec<String> = parsed_attributes.get_item(3)?.extract()?;
        let ad = parsed_attributes.get_item(4)?;
        let attribute_data: Option<Py<PyAny>> = if ad.is_none() {
            None
        } else {
            Some(ad.unbind())
        };
        // read back i
        i = crate::native_parser::parser_i(py, &py_parser)?;
        // update struct_names/generated from py_parser
        sync_struct_names(py, &py_parser, &mut struct_names);
        lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
        saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);

        if let Some(ad) = &attribute_data {
            let ad = ad.bind(py);
            if ad.is_truthy()? {
                let token = &tokens[i.min(tokens.len().saturating_sub(1))];
                let on_function = ["fn", "pub", "prot", "noinline", "inline"]
                    .contains(&token.1.as_str());
                for item in ad.try_iter()? {
                    let attribute_name: String = item?.extract()?;
                    let mut targets: Vec<String> = Vec::new();
                    if let Ok(specs_dict) = attribute_specs.cast::<PyDict>() {
                        if let Some(spec) = specs_dict.get_item(&attribute_name)? {
                            if let Ok(dict) = spec.cast::<PyDict>() {
                                if let Some(found) = dict.get_item("targets")? {
                                    if !found.is_none() {
                                        targets = found.extract()?;
                                    }
                                }
                            }
                        }
                    }
                    let allowed = on_function
                        && (targets.is_empty() || targets.iter().any(|target| target == "fn"));
                    if !allowed {
                        return Err(crate::native_parser::protea_error(py, &format!(
                            "{}:{}: @{attribute_name}(...) is only valid on a function declaration",
                            token.2, token.3
                        )));
                    }
                }
            }
        }

        // snapshot lengths for rollback
        let len_imports = imports.len();
        let len_externs = externs.len();
        let len_globals = globals.len();
        let len_funcs = funcs.len();
        let len_structs = structs.len();
        let len_enums = enums.len();
        let len_traits = traits.len();
        let len_impls = impls.len();
        let len_constants = constants.len();
        let len_type_aliases = type_aliases.len();
        let struct_names_before = struct_names.clone();
        let generated_before_py = crate::native_parser::parser_generated_len(py, &py_parser)?;

        // public/protected
        let mut public_declaration = false;
        let mut protected_declaration = false;
        // check pub/prot followed by type/enum/iface/class
        if (i < tokens.len() && (tokens[i].1 == "pub" || tokens[i].1 == "prot"))
            && (i + 1 < tokens.len() && ["type","enum","iface","class"].contains(&tokens[i+1].1.as_str()))
        {
            protected_declaration = tokens[i].1 == "prot";
            i += 1;
            public_declaration = true;
        }

        // derives/repr_c checks
        if !derives.is_empty() && !(i < tokens.len() && tokens[i].1 == "type") {
            return Err(crate::native_parser::protea_error(py, &format!("{}:{}: @derive(...) is only valid on a named-field type declaration", tokens[i.min(tokens.len()-1)].2, tokens[i.min(tokens.len()-1)].3)));
        }
        if repr_c && !(i < tokens.len() && tokens[i].1 == "type") {
            return Err(crate::native_parser::protea_error(py, &format!("{}:{}: @repr(C) is only valid on a type declaration", tokens[i.min(tokens.len()-1)].2, tokens[i.min(tokens.len()-1)].3)));
        }
        let invalid_attributes: Vec<String> = attributes.iter().filter(|a| *a != "unused").cloned().collect();

        // dispatch
        if i < tokens.len() && tokens[i].1 == "type" {
            if !invalid_attributes.is_empty() {
                return Err(crate::native_parser::protea_error(py, &"only @unused is valid on a type declaration"));
            }
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let decl = py_parser.bind(py).call_method1("parse_type_decl", ())?; // returns dict
            // Actually parse_type_decl is native on Python Parser? Parser.parse_type_decl calls native. Yes.
            let next_i: usize = crate::native_parser::parser_i(py, &py_parser)?;
            i = next_i;
            // Keep the new type name before syncing the state for derives.
            sync_struct_names(py, &py_parser, &mut struct_names);
            // update struct_names
            if let Some(name) = decl.get_item("name")?.extract::<String>().ok() {
                // alias check
            }
            // determine alias
            let is_alias = decl.contains("alias")?;
            if is_alias {
                if repr_c { return Err(crate::native_parser::protea_error(py, &"@repr(C) is only valid on a struct declaration")); }
                if !derives.is_empty() { return Err(crate::native_parser::protea_error(py, &"@derive(...) is only valid on named-field type declarations")); }
                let name = decl.get_item("name")?.extract::<String>()?;
                let target = decl.get_item("alias")?;
                let entry = PyDict::new(py);
                entry.set_item("name", name)?;
                entry.set_item("target", target)?;
                entry.set_item("public", public_declaration)?;
                entry.set_item("protected", protected_declaration)?;
                entry.set_item("attributes", attributes.clone())?;
                type_aliases.append(entry)?;
            } else {
                decl.set_item("public", public_declaration)?;
                decl.set_item("protected", protected_declaration)?;
                decl.set_item("attributes", attributes.clone())?;
                if repr_c { decl.set_item("repr_c", true)?; }
                let decl_for_derive = decl.clone();
                structs.append(decl)?;
                if !derives.is_empty() {
                    sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
                    crate::native_parser::set_parser_i(py, &py_parser, i)?;
                    let impl_decl = py_parser.bind(py).call_method1("_derive_impl", (decl_for_derive, derives.clone()))?;
                    impls.append(impl_decl)?;
                }
            }
            // rollback if disabled
            if !enabled {
                // truncate collections
                truncate_list(&imports, len_imports);
                truncate_list(&externs, len_externs);
                truncate_list(&globals, len_globals);
                truncate_list(&funcs, len_funcs);
                truncate_list(&structs, len_structs);
                truncate_list(&enums, len_enums);
                truncate_list(&traits, len_traits);
                truncate_list(&impls, len_impls);
                truncate_list(&constants, len_constants);
                truncate_list(&type_aliases, len_type_aliases);
                struct_names = struct_names_before;
                // generated functions
                // restore generated_functions length
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            // sync struct_names from py_parser
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // enum
        if i < tokens.len() && tokens[i].1 == "enum" {
            if !invalid_attributes.is_empty() {
                return Err(crate::native_parser::protea_error(py, &"only @unused is valid on an enum declaration"));
            }
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let decl = py_parser.bind(py).call_method1("parse_enum_decl", ())?;
            let next_i: usize = crate::native_parser::parser_i(py, &py_parser)?;
            i = next_i;
            decl.set_item("public", public_declaration)?;
            decl.set_item("protected", protected_declaration)?;
            decl.set_item("attributes", attributes.clone())?;
            enums.append(decl)?;
            // rollback
            if !enabled {
                truncate_list(&enums, len_enums);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // iface
        if i < tokens.len() && tokens[i].1 == "iface" {
            if !invalid_attributes.is_empty() {
                return Err(crate::native_parser::protea_error(py, &"only @unused is valid on an interface declaration"));
            }
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let decl = py_parser.bind(py).call_method1("parse_iface_decl", ())?;
            let next_i: usize = crate::native_parser::parser_i(py, &py_parser)?;
            i = next_i;
            decl.set_item("public", public_declaration)?;
            decl.set_item("protected", protected_declaration)?;
            decl.set_item("attributes", attributes.clone())?;
            traits.append(decl)?;
            if !enabled {
                truncate_list(&traits, len_traits);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // class
        if i < tokens.len() && tokens[i].1 == "class" {
            if !invalid_attributes.is_empty() {
                return Err(crate::native_parser::protea_error(py, &"only @unused is valid on an implementation block"));
            }
            let class_visibility = if protected_declaration { "prot" } else if public_declaration { "pub" } else { "priv" };
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let kwargs = PyDict::new(py);
            kwargs.set_item("class_visibility", class_visibility)?;
            let decl = py_parser.bind(py).call_method("parse_trait_block", (), Some(&kwargs))?;
            let next_i: usize = crate::native_parser::parser_i(py, &py_parser)?;
            i = next_i;
            decl.set_item("public", public_declaration)?;
            decl.set_item("protected", protected_declaration)?;
            decl.set_item("attributes", attributes.clone())?;
            impls.append(decl)?;
            if !enabled {
                truncate_list(&impls, len_impls);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // mod
        if i < tokens.len() && tokens[i].1 == "mod" {
            // mod token
            let mod_token = &tokens[i];
            i += 1; // take mod
            // name
            if i >= tokens.len() || tokens[i].0 != "ID" {
                let token = &tokens[i.min(tokens.len().saturating_sub(1))];
                let found = PyString::new(py, &token.1).repr()?.to_string_lossy().into_owned();
                return Err(crate::native_parser::protea_error(py, &format!("{}:{}: expected an identifier, found {}", token.2, token.3, found)));
            }
            if tokens[i].1 == "await" && !allow_await_identifier {
                let token = &tokens[i];
                return Err(crate::native_parser::protea_error(py, &format!("{}:{}: 'await' is a reserved keyword", token.2, token.3)));
            }
            let name = tokens[i].1.clone();
            i += 1;
            if i < tokens.len() && tokens[i].1 == "{" {
                // inline module: parse body via Python helper
                sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
                crate::native_parser::set_parser_i(py, &py_parser, i)?;
                let inline = py_parser.bind(py).call_method0("_parse_inline_module_body")?;
                let next_i: usize = crate::native_parser::parser_i(py, &py_parser)?;
                i = next_i;
                // merge inline module
                sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
                let target = PyDict::new(py);
                target.set_item("imports", imports.clone())?;
                target.set_item("funcs", funcs.clone())?;
                target.set_item("structs", structs.clone())?;
                target.set_item("enums", enums.clone())?;
                target.set_item("constants", constants.clone())?;
                target.set_item("globals", globals.clone())?;
                target.set_item("type_aliases", type_aliases.clone())?;
                py_parser.bind(py).call_method1("_merge_inline_module", (name.clone(), inline, target))?;
                // read back collections? They were mutated in place (same objects). Good.
                // sync struct_names
                sync_struct_names(py, &py_parser, &mut struct_names);
                lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
                saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
                i = crate::native_parser::parser_i(py, &py_parser).unwrap_or(i);
                if !enabled {
                    truncate_list(&imports, len_imports);
                    truncate_list(&externs, len_externs);
                    truncate_list(&globals, len_globals);
                    truncate_list(&funcs, len_funcs);
                    truncate_list(&structs, len_structs);
                    truncate_list(&enums, len_enums);
                    truncate_list(&traits, len_traits);
                    truncate_list(&impls, len_impls);
                    truncate_list(&constants, len_constants);
                    truncate_list(&type_aliases, len_type_aliases);
                    struct_names = struct_names_before;
                    crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
                }
                continue;
            }
            // module import
            // optional semicolon
            if i < tokens.len() && tokens[i].1 == ";" { i += 1; }
            let entry = PyDict::new(py);
            entry.set_item("kind", "module")?;
            entry.set_item("path", name.clone())?;
            entry.set_item("alias", name.clone())?;
            entry.set_item("selected", PyList::empty(py))?;
            entry.set_item("selected_only", false)?;
            entry.set_item("wildcard", false)?;
            entry.set_item("mod", true)?;
            entry.set_item("attributes", attributes.clone())?;
            entry.set_item("line", mod_token.2)?;
            entry.set_item("col", mod_token.3)?;
            imports.append(entry)?;
            if !enabled {
                truncate_list(&imports, len_imports);
                // rollback generated
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // import keyword (removed)
        if i < tokens.len() && tokens[i].1 == "import" {
            let t = &tokens[i];
            return Err(crate::native_parser::protea_error(py, &format!("{}:{}: the `import` keyword was removed; use `use` instead", t.2, t.3)));
        }

        // use
        if i < tokens.len() && tokens[i].1 == "use" {
            let len_imports = imports.len();
            let len_externs = externs.len();
            let len_globals = globals.len();
            let len_funcs = funcs.len();
            let len_structs = structs.len();
            let len_enums = enums.len();
            let len_traits = traits.len();
            let len_impls = impls.len();
            let len_constants = constants.len();
            let len_type_aliases = type_aliases.len();
            let struct_names_before = struct_names.clone();
            let generated_before_py = crate::native_parser::parser_generated_len(py, &py_parser)?;
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let attrs_list = PyList::empty(py);
            for a in &attributes {
                attrs_list.append(a)?;
            }
            let new_imports = py_parser.bind(py).call_method1("_parse_use_imports", (attrs_list,))?;
            let new_imports: Vec<Py<PyAny>> = new_imports.extract()?;
            for item in new_imports {
                imports.append(item)?;
            }
            i = crate::native_parser::parser_i(py, &py_parser)?;
            if !enabled {
                truncate_list(&imports, len_imports);
                truncate_list(&externs, len_externs);
                truncate_list(&globals, len_globals);
                truncate_list(&funcs, len_funcs);
                truncate_list(&structs, len_structs);
                truncate_list(&enums, len_enums);
                truncate_list(&traits, len_traits);
                truncate_list(&impls, len_impls);
                truncate_list(&constants, len_constants);
                truncate_list(&type_aliases, len_type_aliases);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // extern
        if i < tokens.len() && tokens[i].1 == "extern" {
            let len_imports = imports.len();
            let len_externs = externs.len();
            let len_globals = globals.len();
            let len_funcs = funcs.len();
            let len_structs = structs.len();
            let len_enums = enums.len();
            let len_traits = traits.len();
            let len_impls = impls.len();
            let len_constants = constants.len();
            let len_type_aliases = type_aliases.len();
            let struct_names_before = struct_names.clone();
            let generated_before_py = crate::native_parser::parser_generated_len(py, &py_parser)?;
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let decl = py_parser.bind(py).call_method0("_parse_extern_decl")?;
            externs.append(decl)?;
            i = crate::native_parser::parser_i(py, &py_parser)?;
            if !enabled {
                truncate_list(&imports, len_imports);
                truncate_list(&externs, len_externs);
                truncate_list(&globals, len_globals);
                truncate_list(&funcs, len_funcs);
                truncate_list(&structs, len_structs);
                truncate_list(&enums, len_enums);
                truncate_list(&traits, len_traits);
                truncate_list(&impls, len_impls);
                truncate_list(&constants, len_constants);
                truncate_list(&type_aliases, len_type_aliases);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // pub/prot var/let/const
        if i < tokens.len() && (tokens[i].1 == "pub" || tokens[i].1 == "prot")
            && (i + 1 < tokens.len() && ["var","let","const"].contains(&tokens[i+1].1.as_str()))
        {
            let is_prot = tokens[i].1 == "prot";
            let is_const = i + 1 < tokens.len() && tokens[i+1].1 == "const";
            let len_imports = imports.len();
            let len_externs = externs.len();
            let len_globals = globals.len();
            let len_funcs = funcs.len();
            let len_structs = structs.len();
            let len_enums = enums.len();
            let len_traits = traits.len();
            let len_impls = impls.len();
            let len_constants = constants.len();
            let len_type_aliases = type_aliases.len();
            let struct_names_before = struct_names.clone();
            let generated_before_py = crate::native_parser::parser_generated_len(py, &py_parser)?;
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            // take pub/prot
            // delegate the declaration to Python helpers by simulating: advance i by 1 (pub/prot) then call helper
            i += 1;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            if is_const {
                // take const
                i += 1;
                crate::native_parser::set_parser_i(py, &py_parser, i)?;
                let mut attrs_list = PyList::empty(py);
                for a in &attributes { attrs_list.append(a)?; }
                // protected flag: pass as bool to helper? Helper signature (public, protected, attributes). protected is Option. We'll call _parse_module_consts via a wrapper.
                // Use a generic Python call: py_parser._parse_module_consts(True, is_prot, attrs_list)
                let res = py_parser.bind(py).call_method("_parse_module_consts", (true, is_prot, attrs_list), None)?;
                let items: Vec<Py<PyAny>> = res.extract()?;
                for it in items { constants.append(it)?; }
            } else {
                let mutable = i < tokens.len() && tokens[i].1 == "var";
                // take var/let
                i += 1;
                crate::native_parser::set_parser_i(py, &py_parser, i)?;
                let mut attrs_list = PyList::empty(py);
                for a in &attributes { attrs_list.append(a)?; }
                let res = py_parser.bind(py).call_method("_parse_module_globals", (mutable, true, is_prot, attrs_list), None)?;
                let items: Vec<Py<PyAny>> = res.extract()?;
                for it in items { globals.append(it)?; }
            }
            i = crate::native_parser::parser_i(py, &py_parser)?;
            if !enabled {
                truncate_list(&imports, len_imports);
                truncate_list(&externs, len_externs);
                truncate_list(&globals, len_globals);
                truncate_list(&funcs, len_funcs);
                truncate_list(&structs, len_structs);
                truncate_list(&enums, len_enums);
                truncate_list(&traits, len_traits);
                truncate_list(&impls, len_impls);
                truncate_list(&constants, len_constants);
                truncate_list(&type_aliases, len_type_aliases);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // const
        if i < tokens.len() && tokens[i].1 == "const" {
            let len_imports = imports.len();
            let len_externs = externs.len();
            let len_globals = globals.len();
            let len_funcs = funcs.len();
            let len_structs = structs.len();
            let len_enums = enums.len();
            let len_traits = traits.len();
            let len_impls = impls.len();
            let len_constants = constants.len();
            let len_type_aliases = type_aliases.len();
            let struct_names_before = struct_names.clone();
            let generated_before_py = crate::native_parser::parser_generated_len(py, &py_parser)?;
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            i += 1; // const
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let mut attrs_list = PyList::empty(py);
            for a in &attributes { attrs_list.append(a)?; }
            let res = py_parser.bind(py).call_method("_parse_module_consts", (false, py.None(), attrs_list), None)?;
            let items: Vec<Py<PyAny>> = res.extract()?;
            for it in items { constants.append(it)?; }
            i = crate::native_parser::parser_i(py, &py_parser)?;
            if !enabled {
                truncate_list(&imports, len_imports);
                truncate_list(&externs, len_externs);
                truncate_list(&globals, len_globals);
                truncate_list(&funcs, len_funcs);
                truncate_list(&structs, len_structs);
                truncate_list(&enums, len_enums);
                truncate_list(&traits, len_traits);
                truncate_list(&impls, len_impls);
                truncate_list(&constants, len_constants);
                truncate_list(&type_aliases, len_type_aliases);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // var/let
        if i < tokens.len() && (tokens[i].1 == "var" || tokens[i].1 == "let") {
            let mutable = tokens[i].1 == "var";
            let len_imports = imports.len();
            let len_externs = externs.len();
            let len_globals = globals.len();
            let len_funcs = funcs.len();
            let len_structs = structs.len();
            let len_enums = enums.len();
            let len_traits = traits.len();
            let len_impls = impls.len();
            let len_constants = constants.len();
            let len_type_aliases = type_aliases.len();
            let struct_names_before = struct_names.clone();
            let generated_before_py = crate::native_parser::parser_generated_len(py, &py_parser)?;
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            i += 1; // var/let
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            let mut attrs_list = PyList::empty(py);
            for a in &attributes { attrs_list.append(a)?; }
            let res = py_parser.bind(py).call_method("_parse_module_globals", (mutable, false, py.None(), attrs_list), None)?;
            let items: Vec<Py<PyAny>> = res.extract()?;
            for it in items { globals.append(it)?; }
            i = crate::native_parser::parser_i(py, &py_parser)?;
            if !enabled {
                truncate_list(&imports, len_imports);
                truncate_list(&externs, len_externs);
                truncate_list(&globals, len_globals);
                truncate_list(&funcs, len_funcs);
                truncate_list(&structs, len_structs);
                truncate_list(&enums, len_enums);
                truncate_list(&traits, len_traits);
                truncate_list(&impls, len_impls);
                truncate_list(&constants, len_constants);
                truncate_list(&type_aliases, len_type_aliases);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // thread
        if i < tokens.len() && tokens[i].1 == "thread" {
            let t = &tokens[i];
            return Err(crate::native_parser::protea_error(py, &format!("{}:{}: `thread fn` is not supported; use `@thread_entry fn` for a spawn-compatible function", t.2, t.3)));
        }

        // pub/prot/async/noinline/inline/fn
        if i < tokens.len() && (tokens[i].1 == "pub" || tokens[i].1 == "prot" || tokens[i].1 == "async"
            || tokens[i].1 == "noinline" || tokens[i].1 == "inline" || tokens[i].1 == "fn")
        {
            // parse function decl using native Python method
            let mut public = false;
            let mut protected = false;
            if tokens[i].1 == "pub" || tokens[i].1 == "prot" {
                protected = tokens[i].1 == "prot";
                public = true;
                i += 1;
            }
            let mut keyword_noinline = false;
            let mut keyword_inline = false;
            if i < tokens.len() && tokens[i].1 == "noinline" { keyword_noinline = true; i += 1; }
            if i < tokens.len() && tokens[i].1 == "inline" { keyword_inline = true; i += 1; }
            let mut attributes = attributes.clone();
            let attribute_inline = attributes.iter().any(|a| a == "inline" || a == "inline(always)");
            let attribute_noinline = attributes.iter().any(|a| a == "noinline" || a == "inline(never)");
            let noinline = keyword_noinline || attribute_noinline;
            let is_inline = keyword_inline || attribute_inline;
            if noinline && is_inline {
                return Err(crate::native_parser::protea_error(py, &"a function cannot be both inline and noinline"));
            }
            let test_attribute = attributes.iter().any(|a| a == "test");
            // test cfg
            let mut enabled_fn = enabled;
            if test_attribute && !cfg.call_method1("flag", ("test",))?.extract::<bool>().unwrap_or(false) {
                enabled_fn = false;
            }
            sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
            crate::native_parser::set_parser_i(py, &py_parser, i)?;
            // function depth handling: set on parser
            // call _parse_function_decl via Python? Parser._parse_function_decl is Python method. Use it.
            // But we need to pass params. Python _parse_function_decl accepts kwargs. Call with kwargs.
            let kwargs = PyDict::new(py);
            kwargs.set_item("public", public)?;
            kwargs.set_item("protected", protected)?;
            kwargs.set_item("noinline", noinline)?;
            kwargs.set_item("inline", is_inline)?;
            kwargs.set_item("attributes", attributes.clone())?;
            if let Some(ad) = &attribute_data {
                kwargs.set_item("attribute_data", ad.clone_ref(py))?;
            } else {
                kwargs.set_item("attribute_data", py.None())?;
            }
            let decl = py_parser.bind(py).call_method("_parse_function_decl", (), Some(&kwargs))?;
            let next_i: usize = crate::native_parser::parser_i(py, &py_parser)?;
            i = next_i;
            if test_attribute {
                // checks
                let params = decl.get_item("params")?;
                if params.len()? > 0 {
                    return Err(crate::native_parser::protea_error(py, &"@test functions cannot declare parameters"));
                }
                let ret = decl.get_item("ret")?;
                let ret_str = ret.str()?.to_string();
                if ret_str != "void" && ret_str != "infer" {
                    return Err(crate::native_parser::protea_error(py, &"@test functions must not return a value"));
                }
            }
            funcs.append(decl)?;
            if !enabled_fn {
                truncate_list(&funcs, len_funcs);
                struct_names = struct_names_before;
                crate::native_parser::parser_truncate_generated(py, &py_parser, generated_before_py)?;
            }
            sync_struct_names(py, &py_parser, &mut struct_names);
            lambda_id = crate::native_parser::parser_lambda_id(py, &py_parser).unwrap_or(lambda_id);
            saw_regex_literal = crate::native_parser::parser_saw_regex_literal(py, &py_parser).unwrap_or(saw_regex_literal);
            loop_id = crate::native_parser::parser_loop_id(py, &py_parser).unwrap_or(loop_id);
            continue;
        }

        // unknown
        let t = &tokens[i];
        return Err(crate::native_parser::protea_error(py, &format!("{}:{}: expected a type/enum/iface/class declaration, mod, use, extern fn, inline/noinline fn, pub fn, or fn", t.2, t.3)));
    }

    // post-loop: generated_functions extend funcs
    sync_py(py, &py_parser, i, &struct_names, lambda_id, saw_regex_literal, function_depth, f16_allowed, loop_id)?;
    // extend funcs with generated_functions
    let gf = crate::native_parser::parser_generated_functions(py, &py_parser)?;
    let gf = gf.bind(py);
    for idx in 0..gf.len()? {
        let item = gf.get_item(idx)?;
        funcs.append(item)?;
    }
    // impls methods
    for idx in 0..impls.len() {
        let impl_item = impls.get_item(idx)?;
        if let Ok(methods) = impl_item.get_item("methods") {
            for m in 0..methods.len()? {
                funcs.append(methods.get_item(m)?)?;
            }
        }
    }
    // regex import
    if saw_regex_literal {
        let mut found_regex = false;
        for idx in 0..imports.len() {
            let imp = imports.get_item(idx)?;
            if imp.get_item("kind")?.extract::<String>().ok().as_deref() == Some("module")
                && imp.get_item("path")?.extract::<String>().ok().as_deref() == Some("std::regex")
            {
                found_regex = true;
                break;
            }
        }
        if !found_regex {
            let entry = PyDict::new(py);
            entry.set_item("kind", "module")?;
            entry.set_item("path", "std::regex")?;
            entry.set_item("alias", py.None())?;
            entry.set_item("selected", PyList::empty(py))?;
            entry.set_item("selected_only", false)?;
            entry.set_item("wildcard", false)?;
            entry.set_item("attributes", PyList::empty(py))?;
            entry.set_item("line", 0)?;
            entry.set_item("col", 0)?;
            imports.append(entry)?;
        }
    }

    let result = PyDict::new(py);
    result.set_item("imports", imports)?;
    result.set_item("externs", externs)?;
    result.set_item("funcs", funcs)?;
    result.set_item("structs", structs)?;
    result.set_item("enums", enums)?;
    result.set_item("traits", traits)?;
    result.set_item("impls", impls)?;
    result.set_item("constants", constants)?;
    result.set_item("globals", globals)?;
    result.set_item("type_aliases", type_aliases)?;
    Ok(result.into_pyobject(py)?.into_any().unbind())
}

fn truncate_list(list: &Bound<'_, PyList>, len: usize) {
    while list.len() > len {
        let _ = list.call_method0("pop");
    }
}

fn sync_struct_names(py: Python<'_>, py_parser: &Py<PyAny>, struct_names: &mut HashSet<String>) {
    if let Ok(set) = crate::native_parser::parser_struct_names(py, py_parser) {
        if let Ok(py_set) = set.bind(py).cast::<pyo3::types::PySet>() {
            struct_names.clear();
            for item in py_set.iter() {
                if let Ok(s) = item.extract::<String>() {
                    struct_names.insert(s);
                }
            }
        }
    }
}
