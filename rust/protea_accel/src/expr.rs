//! Native expression parser.
//!
//! `Parser.parse_expr` in Python is the reference. This module parses the same
//! grammar. When it meets a construct that still lives in Python (the `f16`
//! suffix, or a cast without the type converter) it stops with
//! `Failure::Fallback` and the Python parser parses that whole expression. The
//! cursor never moves on a fallback.
//!
//! Errors carry the same `line:col: message` text the Python parser produces.

use crate::ast::ast_fill_locations;
use crate::jsontext::{json_object_text, trait_owner_symbol};
use crate::lexer::TokenTuple;
use crate::literals::{
    decode_bytes_literal, decode_char_literal, decode_number, decode_string_literal,
    parse_integer_token,
};
use crate::typarse::{parse_return_type_into, parse_type_into};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PySet, PyString, PyTuple};

const INTEGER_LITERAL_SUFFIXES: [&str; 8] = ["u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64"];
const STATIC_CALL_TYPES: [&str; 14] = [
    "i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "f16", "f32", "f64", "char", "bool",
    "error",
];
/// The builtin type names a match pattern may test (`_is_type_name`).
const PATTERN_TYPE_NAMES: [&str; 15] = [
    "i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "f16", "f32", "f64", "char", "bool",
    "error", "str",
];
const UNARY_PRECEDENCE: i32 = 12;
/// Above every operator, so `|>` binds one call/postfix stage and no more.
const PIPELINE_STAGE: i32 = 13;

/// Why a native expression parse stopped.
pub(crate) enum Failure {
    /// Let the Python parser parse this expression.
    Fallback,
    /// A real syntax error: `line:col: message`.
    Error(String),
    /// A Python error raised while building nodes.
    Py(PyErr),
}

impl From<PyErr> for Failure {
    fn from(error: PyErr) -> Self {
        Failure::Py(error)
    }
}

type R<T> = Result<T, Failure>;
type Node<'py> = Bound<'py, PyDict>;

fn precedence(op: &str) -> i32 {
    match op {
        "||" | "or" => 1,
        "&&" | "and" => 2,
        "==" | "!=" => 3,
        "<" | "<=" | ">" | ">=" | "in" => 4,
        "|>" | "<|" => 5,
        "|" => 6,
        "^" => 7,
        "&" => 8,
        "<<" | ">>" | ">>>" => 9,
        "+" | "-" => 10,
        "*" | "/" | "%" => 11,
        "**" => 12,
        ".." | "..=" => 0,
        _ => -1,
    }
}

fn fallback<T>() -> R<T> {
    Err(Failure::Fallback)
}

/// Prefix `line:col: ` when the message does not have it yet.
///
/// The Python parser reports a message raised without a position at the token
/// its cursor stopped on, so a native message that lacks one must point there
/// too.
fn located(message: String, token: &TokenTuple) -> String {
    let mut parts = message.splitn(3, ':');
    let has_location = matches!(
        (parts.next(), parts.next()),
        (Some(line), Some(col))
            if !line.is_empty()
                && !col.is_empty()
                && line.bytes().all(|byte| byte.is_ascii_digit())
                && col.bytes().all(|byte| byte.is_ascii_digit())
    );
    if has_location {
        message
    } else {
        format!("{}:{}: {message}", token.2, token.3)
    }
}

struct Expr<'a, 'py> {
    py: Python<'py>,
    toks: &'a [TokenTuple],
    i: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&'a str>,
    type_converter: Option<&'a Py<PyAny>>,
    /// The declared type names, as the Python `Parser.struct_names` set.
    struct_names: Option<&'a Py<PyAny>>,
    /// The Python `Parser`, for the parts that still live there (`parse_block`)
    /// and for its lambda bookkeeping (`lambda_id`, `generated_functions`).
    parser: Option<&'a Py<PyAny>>,
    saw_regex_literal: bool,
}

impl<'a, 'py> Expr<'a, 'py> {
    fn tok(&self) -> &'a TokenTuple {
        &self.toks[self.i.min(self.toks.len().saturating_sub(1))]
    }

    fn kind(&self) -> &'a str {
        &self.tok().0
    }

    fn value(&self) -> &'a str {
        &self.tok().1
    }

    fn at(&self, value: &str) -> bool {
        self.value() == value
    }

    fn peek_kind(&self) -> &'a str {
        &self.toks[(self.i + 1).min(self.toks.len() - 1)].0
    }

    fn peek_value(&self) -> &'a str {
        &self.toks[(self.i + 1).min(self.toks.len() - 1)].1
    }

    /// Text `repr()` gives a string, for the messages the Python parser builds.
    fn repr(&self, text: &str) -> R<String> {
        let quoted = PyString::new(self.py, text).repr()?;
        Ok(quoted.to_string_lossy().into_owned())
    }

    fn take(&mut self) -> R<&'a TokenTuple> {
        if self.at("<eof>") {
            // Python would run past the end of the token list here.
            return fallback();
        }
        let token = self.tok();
        self.i += 1;
        Ok(token)
    }

    fn expect(&mut self, value: &str) -> R<&'a TokenTuple> {
        if !self.at(value) {
            let token = self.tok();
            let found = self.repr(&token.1)?;
            let wanted = self.repr(value)?;
            return Err(Failure::Error(format!(
                "{}:{}: expected {}, found {}",
                token.2, token.3, wanted, found
            )));
        }
        self.take()
    }

    fn ident(&mut self) -> R<String> {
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

    fn node(&self, kind: &str) -> R<Node<'py>> {
        let dict = PyDict::new(self.py);
        dict.set_item("kind", kind)?;
        Ok(dict)
    }

    fn kind_of(&self, node: &Bound<'py, PyAny>) -> R<Option<String>> {
        let Ok(dict) = node.cast::<PyDict>() else {
            return Ok(None);
        };
        Ok(dict
            .get_item("kind")?
            .and_then(|value| value.extract::<String>().ok()))
    }

    fn get(&self, node: &Bound<'py, PyAny>, key: &str) -> R<Option<Bound<'py, PyAny>>> {
        let Ok(dict) = node.cast::<PyDict>() else {
            return Ok(None);
        };
        Ok(dict.get_item(key)?)
    }

    fn item_list(&self, items: Vec<Bound<'py, PyDict>>) -> R<Bound<'py, PyList>> {
        let list = PyList::empty(self.py);
        for item in items {
            list.append(item)?;
        }
        Ok(list)
    }

    fn attach(&self, node: &Node<'py>, token: &TokenTuple) -> R<()> {
        ast_fill_locations(
            node.as_any(),
            token.2 as i64,
            token.3 as i64,
            self.path.map(String::from),
        );
        Ok(())
    }

    fn value_at(&self, index: usize) -> &'a str {
        match self.toks.get(index) {
            Some(token) => &token.1,
            None => "",
        }
    }

    fn in_struct_names(&self, name: &str) -> R<bool> {
        let Some(names) = self.struct_names else {
            return Ok(false);
        };
        let Ok(set) = names.bind(self.py).cast::<PySet>() else {
            return fallback();
        };
        Ok(set.contains(name)?)
    }

    fn is_static_call_type(name: &str) -> bool {
        STATIC_CALL_TYPES.contains(&name)
    }

    /// Disambiguate `value.method<T>()` from `value.field < other`.
    fn looks_like_method_type_args(&self) -> bool {
        let mut depth: i32 = 0;
        let mut bracket_depth: i32 = 0;
        let mut index = self.i;
        while index < self.toks.len() {
            let token = &self.toks[index];
            let value = token.1.as_str();
            if matches!(token.0.as_str(), "NUMBER" | "FLOAT" | "STRING" | "CHAR")
                && bracket_depth == 0
            {
                return false;
            }
            if value == "[" || value == "(" {
                bracket_depth += 1;
            } else if value == "]" || value == ")" {
                bracket_depth = (bracket_depth - 1).max(0);
            } else if bracket_depth == 0
                && matches!(
                    value,
                    "==" | "!=" | "&&" | "||" | "|>" | "<|" | "=" | "+" | "/" | "%"
                )
            {
                return false;
            }
            if value == "<" {
                depth += 1;
            } else if value == ">" {
                depth -= 1;
                if depth == 0 {
                    return matches!(
                        self.value_at(index + 1),
                        "(" | ","
                            | ")"
                            | ";"
                            | "+"
                            | "-"
                            | "*"
                            | "/"
                            | "%"
                            | "=="
                            | "!="
                            | "<="
                            | ">="
                            | "&&"
                            | "||"
                            | "="
                            | "|>"
                            | "<|"
                    );
                }
            } else if matches!(value, ";" | "{" | "}" | "<eof>") {
                return false;
            }
            index += 1;
        }
        false
    }

    /// Recognize `Type { field: ... }` for a type declared in another file.
    fn looks_like_struct_literal(&self) -> bool {
        if !self.at("{") {
            return false;
        }
        let index = self.i + 1;
        index + 1 < self.toks.len() && self.toks[index].0 == "ID" && self.toks[index + 1].1 == ":"
    }

    fn looks_like_map_literal(&self) -> bool {
        if !self.at("{") {
            return false;
        }
        let index = self.i + 1;
        if self.value_at(index) == "}" {
            return true;
        }
        index + 1 < self.toks.len()
            && matches!(self.toks[index].0.as_str(), "STRING" | "ID")
            && self.toks[index + 1].1 == ":"
    }

    /// Free type arguments after a name or a method: `<T, U>`.
    fn parse_type_args(&mut self, empty_message: &str) -> R<Bound<'py, PyList>> {
        let Some(converter) = self.type_converter else {
            // Without the type builder the arguments would not be `typesys`
            // objects, so the Python parser builds them.
            return fallback();
        };
        self.expect("<")?;
        if self.at(">") {
            return Err(Failure::Error(empty_message.to_string()));
        }
        let args = PyList::empty(self.py);
        loop {
            let (target, next_index) =
                parse_type_into(self.toks, self.i, self.function_depth, self.f16_allowed)
                    .map_err(Failure::Error)?;
            self.i = next_index;
            let neutral = target.to_py(self.py)?;
            args.append(converter.bind(self.py).call1((neutral,))?)?;
            if !self.at(",") {
                break;
            }
            self.take()?;
        }
        self.expect(">")?;
        Ok(args)
    }

    /// `_pipeline_call`: lower a pipeline step to the call it abbreviates.
    ///
    /// `value |> f` becomes `f(value)` and `value |> a.b` becomes
    /// `a.b(value)`; `x |> f(a)` becomes `f(x, a)`. `<|` is the mirror form.
    fn pipeline_call(
        &self,
        target: &Node<'py>,
        value: &Node<'py>,
        token: &TokenTuple,
        side: &str,
    ) -> R<Bound<'py, PyDict>> {
        let operator = if side == "right" { "|>" } else { "<|" };
        let kind = self.kind_of(target.as_any())?;
        let node = match kind.as_deref() {
            Some("var") | Some("fn_ref") => {
                let name = match self.get(target.as_any(), "name")? {
                    Some(name) => name.extract::<String>()?,
                    None => return fallback(),
                };
                let parts: Vec<String> = name.split("::").map(String::from).collect();
                let name = if parts.len() == 2
                    && (self.in_struct_names(&parts[0])? || Self::is_static_call_type(&parts[0]))
                {
                    format!("{}__{}", trait_owner_symbol(&parts[0]), parts[1])
                } else {
                    name
                };
                let node = self.node("call")?;
                node.set_item("name", name)?;
                node.set_item("args", self.item_list(vec![value.clone()])?)?;
                if let Some(type_args) = self.get(target.as_any(), "type_args")? {
                    node.set_item("type_args", type_args)?;
                }
                if parts.len() == 1 {
                    // A bare name may be a method; semantic analysis points at
                    // the receiver syntax when the lookup fails.
                    node.set_item("_pipeline", true)?;
                }
                node
            }
            Some("call") => {
                // `{**target, "args": [value, *args]}`: the node keeps every
                // other key, including its location.
                let node = target.copy()?;
                let existing = match self.get(node.as_any(), "args")? {
                    Some(args) => args,
                    None => return fallback(),
                };
                let args = PyList::empty(self.py);
                args.append(value)?;
                for item in existing.try_iter()? {
                    args.append(item?)?;
                }
                node.set_item("args", args)?;
                node
            }
            Some("member") => {
                let (Some(base), Some(name)) = (
                    self.get(target.as_any(), "base")?,
                    self.get(target.as_any(), "name")?,
                ) else {
                    return fallback();
                };
                let node = self.node("method_call")?;
                node.set_item("receiver", base)?;
                node.set_item("method", name)?;
                node.set_item("args", self.item_list(vec![value.clone()])?)?;
                node
            }
            Some("method_call") => {
                return Err(Failure::Error(format!(
                    "{}:{}: '{operator}' cannot pipe into a method call that already has its \
                     receiver; call `receiver.method(...)` directly",
                    token.2, token.3
                )));
            }
            _ => {
                return Err(Failure::Error(format!(
                    "{}:{}: '{operator}' needs a function or method on its {side} side",
                    token.2, token.3
                )));
            }
        };
        self.attach(&node, token)?;
        Ok(node)
    }

    /// `Parser.parse_block(allow_tail)` through the Python parser.
    ///
    /// The block grammar still lives in Python, so this copies the position
    /// into `Parser.i`, calls it and reads the position back.
    fn call_parse_block(&mut self, allow_tail: bool) -> R<Bound<'py, PyAny>> {
        let Some(parser) = self.parser else {
            return fallback();
        };
        crate::native_parser::set_parser_i(self.py, parser, self.i)?;
        let block = parser.bind(self.py).call_method1("parse_block", (allow_tail,))?;
        self.i = crate::native_parser::parser_i(self.py, parser)?;
        Ok(block)
    }

    /// `parse_block(allow_tail)` with `_comma_separated_block` set, so a
    /// statement in the block may end at a comma.
    fn call_parse_comma_block(&mut self, allow_tail: bool) -> R<Bound<'py, PyAny>> {
        let Some(parser) = self.parser else {
            return fallback();
        };
        let previous = crate::native_parser::parser_comma_separated(self.py, parser)?;
        crate::native_parser::set_parser_comma_separated(self.py, parser, Some(true))?;
        let result = self.call_parse_block(allow_tail);
        crate::native_parser::set_parser_comma_separated(self.py, parser, previous)?;
        result
    }

    /// The `name` a call node carries as a string.
    fn call_name(&self, node: &Bound<'py, PyAny>) -> R<String> {
        Ok(self
            .get(node, "name")?
            .and_then(|value| value.extract::<String>().ok())
            .unwrap_or_default())
    }

    /// `name::{f(); g();}`: several calls through one module path.
    fn parse_module_block(&mut self, name: String) -> R<Node<'py>> {
        let path_token = self.tok().clone();
        self.take()?;
        let body = self.call_parse_comma_block(true)?;
        let statements: Vec<Bound<'py, PyAny>> = body.extract()?;
        let mut transformed: Vec<Node<'py>> = Vec::new();
        for statement in statements {
            let statement_kind = self.kind_of(&statement)?;
            let value = self.get(&statement, "value")?;
            let is_call = match &value {
                Some(value) => self.kind_of(value)?.as_deref() == Some("call"),
                None => false,
            };
            if matches!(statement_kind.as_deref(), Some("expr") | Some("tail")) && is_call {
                let value = value.expect("call node");
                let mut call_name = self.call_name(&value)?;
                if !call_name.starts_with(&format!("{name}::")) {
                    call_name = format!("{name}::{call_name}");
                }
                let call_node = value
                    .call_method0("copy")?
                    .extract::<Node<'py>>()
                    .map_err(|e| Failure::Py(e.into()))?;
                call_node.set_item("name", call_name)?;
                let entry = self.node("expr")?;
                entry.set_item("value", call_node)?;
                transformed.push(entry);
            } else {
                return Err(Failure::Error(format!(
                    "{}:{}: a module block may only contain function calls",
                    path_token.2, path_token.3
                )));
            }
        }
        if self.at(";") {
            self.take()?;
        }
        let node = self.node("module_block")?;
        node.set_item("body", self.item_list(transformed)?)?;
        Ok(node)
    }

    /// `receiver.{ a(); b(); }`: several method calls on one receiver.
    fn parse_method_block(&mut self, left: Node<'py>, dot: &TokenTuple) -> R<Node<'py>> {
        let body = self.call_parse_comma_block(false)?;
        let statements: Vec<Bound<'py, PyAny>> = body.extract()?;
        let deepcopy = self.py.import("copy")?.getattr("deepcopy")?;
        let mut transformed: Vec<Node<'py>> = Vec::new();
        for statement in statements {
            let statement_kind = self.kind_of(&statement)?;
            let value = self.get(&statement, "value")?;
            let value_kind = match &value {
                Some(value) => self.kind_of(value)?,
                None => None,
            };
            if matches!(statement_kind.as_deref(), Some("expr") | Some("tail"))
                && value_kind.as_deref() == Some("call")
            {
                let value = value.expect("call node");
                let call_node = self.method_call_from(left.clone(), &value, dot, &deepcopy)?;
                let entry = self.node(statement_kind.as_deref().expect("kind"))?;
                entry.set_item("value", call_node)?;
                transformed.push(entry);
                continue;
            }
            if statement_kind.as_deref() == Some("expr")
                && value_kind.as_deref() == Some("method_call")
            {
                transformed.push(
                    statement
                        .extract::<Node<'py>>()
                        .map_err(|e| Failure::Py(e.into()))?,
                );
                continue;
            }
            return Err(Failure::Error(format!(
                "{}:{}: a method block may only contain method calls",
                dot.2, dot.3
            )));
        }
        let node = self.node("method_block")?;
        node.set_item("body", self.item_list(transformed)?)?;
        Ok(node)
    }

    /// Turn one `f(args)` inside a method block into `receiver.f(args)`.
    fn method_call_from(
        &self,
        left: Node<'py>,
        value: &Bound<'py, PyAny>,
        dot: &TokenTuple,
        deepcopy: &Bound<'py, PyAny>,
    ) -> R<Node<'py>> {
        let method_name = self.call_name(value)?;
        if method_name.contains("::") {
            let quoted = PyString::new(self.py, &method_name).repr()?;
            return Err(Failure::Error(format!(
                "{}:{}: method blocks call methods on the receiver, not module function {}",
                dot.2,
                dot.3,
                quoted.to_string_lossy()
            )));
        }
        let node = self.node("method_call")?;
        node.set_item("receiver", deepcopy.call1((left,))?)?;
        node.set_item("method", method_name)?;
        let args = self.get(value, "args")?;
        node.set_item(
            "args",
            args.unwrap_or_else(|| PyList::empty(self.py).into_any()),
        )?;
        if let Some(type_args) = self.get(value, "type_args")? {
            node.set_item("type_args", type_args)?;
        }
        Ok(node)
    }

    /// `_is_type_name`: a builtin type or a declared type name.
    fn is_type_name(&self, name: &str) -> R<bool> {
        if PATTERN_TYPE_NAMES.contains(&name) {
            return Ok(true);
        }
        self.in_struct_names(name)
    }

    /// `parse_match_pattern_atom`.
    fn parse_match_pattern_atom(&mut self) -> R<Bound<'py, PyDict>> {
        let py = self.py;
        let token = self.tok().clone();
        let pattern = |kind: &str| -> R<Bound<'py, PyDict>> {
            let node = PyDict::new(py);
            node.set_item("pattern_kind", kind)?;
            Ok(node)
        };
        if token.0 == "ID" && self.is_type_name(&token.1)? && !self.at("::") {
            // Potential type pattern (validated in sema against the scrutinee).
            self.take()?;
            let node = pattern("type")?;
            node.set_item("type_name", token.1)?;
            return Ok(node);
        }
        self.take()?;
        if token.1 == "_" && token.0 == "ID" {
            return pattern("wildcard");
        }
        if token.0 == "NUMBER" {
            let node = pattern("int")?;
            node.set_item("value", self.integer_pattern(&token)?)?;
            return Ok(node);
        }
        if token.1 == "-" && self.tok().0 == "NUMBER" {
            let number = self.take()?.clone();
            let node = pattern("int")?;
            node.set_item("value", -self.integer_pattern(&number)?)?;
            return Ok(node);
        }
        if token.0 == "CHAR" {
            let Some(raw) = decode_char_literal(self.py, &token.1)? else {
                return fallback();
            };
            let mut chars = raw.chars();
            let Some(value) = chars.next() else {
                return fallback();
            };
            if chars.next().is_some() {
                return Err(Failure::Error(format!(
                    "{}:{}: invalid Unicode scalar in match pattern",
                    token.2, token.3
                )));
            }
            let node = pattern("char")?;
            node.set_item("value", value as u32)?;
            return Ok(node);
        }
        if token.0 == "ID" && (token.1 == "true" || token.1 == "false") {
            let node = pattern("bool")?;
            node.set_item("value", token.1 == "true")?;
            return Ok(node);
        }
        if token.0 == "ID" && token.1 == "null" {
            return pattern("null");
        }
        if token.0 == "ID" {
            if self.at("::") {
                self.take()?;
                let variant = self.ident()?;
                let node = pattern("enum_variant")?;
                node.set_item("name", format!("{}::{variant}", token.1))?;
                return Ok(node);
            }
            let node = pattern("binding")?;
            node.set_item("name", token.1)?;
            return Ok(node);
        }
        Err(Failure::Error(format!(
            "{}:{}: unsupported match pattern {}",
            token.2,
            token.3,
            self.repr(&token.1)?
        )))
    }

    /// `_parse_integer_token`, for an integer pattern.
    fn integer_pattern(&self, token: &TokenTuple) -> R<i128> {
        match parse_integer_token(&token.1) {
            Ok(Some(value)) => Ok(value),
            Ok(None) => fallback(),
            Err(message) => Err(Failure::Error(format!(
                "{}:{}: {message}",
                token.2, token.3
            ))),
        }
    }

    /// `parse_match_pattern`: one atom, an optional range, joined by `|`.
    fn parse_match_pattern(&mut self) -> R<Bound<'py, PyList>> {
        let patterns = PyList::empty(self.py);
        loop {
            let mut low = self.parse_match_pattern_atom()?;
            if self.at("..") || self.at("..=") {
                let inclusive = self.take()?.1 == "..=";
                let high = self.parse_match_pattern_atom()?;
                let kind = |node: &Bound<'py, PyDict>| {
                    node.get_item("pattern_kind")
                        .ok()
                        .flatten()
                        .and_then(|value| value.extract::<String>().ok())
                };
                let low_kind = kind(&low);
                if !matches!(low_kind.as_deref(), Some("int") | Some("char"))
                    || kind(&high) != low_kind
                {
                    let token = self.tok();
                    return Err(Failure::Error(located(
                        "match ranges require integer or char endpoints of the same type"
                            .to_string(),
                        token,
                    )));
                }
                let node = PyDict::new(self.py);
                node.set_item("pattern_kind", "range")?;
                node.set_item("start", low.get_item("value")?)?;
                node.set_item("end", high.get_item("value")?)?;
                node.set_item("inclusive", inclusive)?;
                low = node;
            }
            patterns.append(low)?;
            if !self.at("|") {
                break;
            }
            self.take()?;
        }
        Ok(patterns)
    }

    /// `parse_match`: `match value { pattern => arm, ... }`.
    fn parse_match(&mut self) -> R<Bound<'py, PyDict>> {
        if self.parser.is_none() {
            return fallback();
        }
        self.take()?;
        let value = self.parse_expr(0)?;
        self.expect("{")?;
        let arms = PyList::empty(self.py);
        while !self.at("}") {
            let patterns = self.parse_match_pattern()?;
            let mut guard: Option<Bound<'py, PyDict>> = None;
            if self.at("if") {
                self.take()?;
                guard = Some(self.parse_expr(0)?);
            }
            self.expect("=>")?;
            let arm = PyDict::new(self.py);
            arm.set_item("patterns", patterns)?;
            arm.set_item("guard", guard)?;
            let mut block: Option<Bound<'py, PyAny>> = None;
            let mut arm_value: Option<Bound<'py, PyAny>> = None;
            if self.at("{") {
                block = Some(self.call_parse_block(true)?);
            } else {
                arm_value = Some(self.parse_expr(0)?.into_any());
            }
            arm.set_item("value", arm_value)?;
            arm.set_item("block", block.as_ref())?;
            arms.append(arm)?;
            if self.at(",") {
                self.take()?;
            } else if block.is_none() && !self.at("}") {
                // A block arm needs no comma; a value arm does.
                let token = self.tok();
                return Err(Failure::Error(format!(
                    "{}:{}: expected ',' or '}}' after match arm",
                    token.2, token.3
                )));
            }
            if self.at("<eof>") {
                return fallback();
            }
        }
        self.expect("}")?;
        if arms.is_empty() {
            let token = self.tok();
            return Err(Failure::Error(located(
                "match must contain at least one arm".to_string(),
                token,
            )));
        }
        let node = self.node("match")?;
        node.set_item("value", value)?;
        node.set_item("arms", arms)?;
        Ok(node)
    }

    /// `parse_if_condition`: optional parentheses and an optional `;`.
    fn parse_if_condition(&mut self) -> R<Bound<'py, PyDict>> {
        let cond = if self.at("(") {
            self.take()?;
            let cond = self.parse_expr(0)?;
            self.expect(")")?;
            cond
        } else {
            self.parse_expr(0)?
        };
        // `if cond; { ... }` is accepted; the block already delimits the body.
        if self.at(";") {
            self.take()?;
        }
        Ok(cond)
    }

    /// `parse_if_expr`: `if cond { ... } else { ... }` as an expression.
    fn parse_if_expr(&mut self) -> R<Bound<'py, PyDict>> {
        if self.parser.is_none() {
            return fallback();
        }
        self.expect("if")?;
        let cond = self.parse_if_condition()?;
        let yes = self.call_parse_block(true)?;
        self.expect("else")?;
        let no: Bound<'py, PyAny> = if self.at("if") {
            let no_expr = self.parse_if_expr()?;
            let tail = self.node("tail")?;
            tail.set_item("value", no_expr)?;
            PyList::new(self.py, [tail.into_any()])?.into_any()
        } else {
            self.call_parse_block(true)?
        };
        let node = self.node("if_expr")?;
        node.set_item("cond", cond)?;
        node.set_item("yes", yes)?;
        node.set_item("no", no)?;
        Ok(node)
    }

    /// `_parse_lambda`: `|a: i64| body` and `|| body`.
    ///
    /// The body is a tail expression or, when it starts with `{`, a block.
    /// `parse_block` still lives in Python, so this calls it and keeps
    /// `Parser.i` in step. The generated function goes into
    /// `Parser.generated_functions` with the next `Parser.lambda_id`.
    fn parse_lambda(&mut self, empty: bool) -> R<Bound<'py, PyDict>> {
        let (Some(converter), Some(parser)) = (self.type_converter, self.parser) else {
            return fallback();
        };
        if empty {
            self.expect("||")?;
        } else {
            self.expect("|")?;
        }
        let mut params: Vec<Bound<'py, PyAny>> = Vec::new();
        if !empty && !self.at("|") {
            loop {
                let name = self.ident()?;
                self.expect(":")?;
                let (neutral, next_index) =
                    parse_type_into(self.toks, self.i, self.function_depth, self.f16_allowed)
                        .map_err(Failure::Error)?;
                self.i = next_index;
                if neutral.is_array() || neutral.is_named("void") {
                    return Err(Failure::Error(
                        "lambda parameters cannot be fixed arrays or void".to_string(),
                    ));
                }
                let built = converter.bind(self.py).call1((neutral.to_py(self.py)?,))?;
                let pair =
                    PyTuple::new(self.py, [PyString::new(self.py, &name).into_any(), built])?;
                params.push(pair.into_any());
                if !self.at(",") {
                    break;
                }
                self.take()?;
            }
        }
        if !empty {
            self.expect("|")?;
        }
        let explicit_ret = self.at("->");
        let ret: Bound<'py, PyAny> = match parse_return_type_into(
            self.toks,
            self.i,
            self.function_depth,
            self.f16_allowed,
            true,
        ) {
            Ok((Some(neutral), next_index)) => {
                self.i = next_index;
                converter.bind(self.py).call1((neutral.to_py(self.py)?,))?
            }
            Ok((None, _)) => PyString::new(self.py, "infer").into_any(),
            Err((message, stop)) => {
                let token = &self.toks[stop.min(self.toks.len() - 1)];
                return Err(Failure::Error(located(message, token)));
            }
        };
        let previous = crate::native_parser::parser_lambda_id(self.py, parser)?;
        let lambda_id = previous + 1;
        crate::native_parser::set_parser_lambda_id(self.py, parser, lambda_id)?;
        let name = format!("__protea_lambda_{lambda_id}");
        let body: Bound<'py, PyAny> = if self.at("{") {
            self.call_parse_block(true)?
        } else {
            let value = self.parse_expr(0)?;
            let tail = self.node("tail")?;
            tail.set_item("value", value)?;
            PyList::new(self.py, [tail.into_any()])?.into_any()
        };
        let function = PyDict::new(self.py);
        function.set_item("name", &name)?;
        function.set_item("params", PyList::new(self.py, params)?)?;
        function.set_item("ret", ret)?;
        function.set_item("explicit_ret", explicit_ret)?;
        function.set_item("body", body)?;
        function.set_item("public", false)?;
        function.set_item("lambda", true)?;
        function.set_item("path", self.path)?;
        crate::native_parser::parser_generated_append(self.py, parser, function.as_any())?;
        let node = self.node("fn_ref")?;
        node.set_item("name", name)?;
        node.set_item("lambda", true)?;
        Ok(node)
    }

    /// `parse_expr`: one prefix form, the postfix and binary loop, one location.
    fn parse_expr(&mut self, min_prec: i32) -> R<Bound<'py, PyDict>> {
        let start = self.tok().clone();
        let left = self.parse_prefix()?;
        let left = self.parse_tail(left, min_prec)?;
        self.attach(&left, &start)?;
        Ok(left)
    }

    fn parse_prefix(&mut self) -> R<Bound<'py, PyDict>> {
        let token = self.tok().clone();
        let value = token.1.as_str();

        if value == "|" || value == "||" {
            return self.parse_lambda(value == "||");
        }
        // `match::x` is a path, not a match expression.
        if token.0 == "ID" && self.peek_value() != "::" {
            if value == "match" || value == "switch" {
                return self.parse_match();
            }
            if value == "if" {
                return self.parse_if_expr();
            }
        }
        if value == "++" || value == "--" {
            let op = self.take()?.1.clone();
            let operand = self.parse_expr(UNARY_PRECEDENCE)?;
            let node = self.node("postfix")?;
            node.set_item("op", op)?;
            node.set_item("target", operand)?;
            node.set_item("prefix", true)?;
            return Ok(node);
        }
        if value == "await" {
            self.take()?;
            let operand = self.parse_expr(UNARY_PRECEDENCE)?;
            let node = self.node("call")?;
            node.set_item("name", "std::async::await")?;
            node.set_item("args", self.item_list(vec![operand])?)?;
            return Ok(node);
        }
        if matches!(value, "-" | "+" | "!" | "not" | "~" | "&" | "*") {
            let mut op = self.take()?.1.clone();
            if op == "not" {
                op = "!".to_string();
            }
            if op == "&" && self.at("mut") {
                self.take()?;
                op = "&mut".to_string();
            } else if op == "&" && self.at("raw") {
                self.take()?;
                op = "&raw".to_string();
            }
            let operand = self.parse_expr(UNARY_PRECEDENCE)?;
            if op == "-" {
                if let Some(folded) = self.fold_signed_literal(&operand)? {
                    return Ok(folded);
                }
            }
            let node = self.node("unary")?;
            node.set_item("op", op)?;
            node.set_item("value", operand)?;
            return Ok(node);
        }
        if token.0 == "NUMBER" || token.0 == "FLOAT" {
            return self.parse_number(&token);
        }
        if token.0 == "BYTES" {
            self.take()?;
            let Some(raw) = decode_bytes_literal(self.py, &token.1)? else {
                return fallback();
            };
            let node = self.node("bytes")?;
            node.set_item("value", PyBytes::new(self.py, &raw))?;
            return Ok(node);
        }
        if token.0 == "STRING" {
            self.take()?;
            let Some(raw) = decode_string_literal(self.py, &token.1)? else {
                return fallback();
            };
            let node = self.node("string")?;
            node.set_item("value", raw)?;
            return Ok(node);
        }
        if token.0 == "REGEX" {
            self.take()?;
            // Only `\/` is unescaped: every other backslash belongs to the
            // engine's syntax and must reach it unchanged.
            let body = token
                .1
                .strip_prefix('/')
                .and_then(|text| text.strip_suffix('/'))
                .unwrap_or(&token.1);
            let raw = body.replace("\\/", "/");
            self.saw_regex_literal = true;
            let text = self.node("string")?;
            text.set_item("value", raw)?;
            let node = self.node("call")?;
            node.set_item("name", "regex::literal")?;
            node.set_item("args", self.item_list(vec![text])?)?;
            node.set_item("_regex_literal", true)?;
            return Ok(node);
        }
        if token.0 == "CHAR" {
            self.take()?;
            let Some(raw) = decode_char_literal(self.py, &token.1)? else {
                return fallback();
            };
            if raw.chars().count() != 1 {
                return Err(Failure::Error(format!(
                    "{}:{}: char literal must contain exactly one Unicode scalar value",
                    token.2, token.3
                )));
            }
            let node = self.node("char")?;
            node.set_item("value", raw.chars().next().expect("one char") as u32)?;
            return Ok(node);
        }
        if value == "<" {
            return self.parse_ufcs_call();
        }
        if token.0 == "ID" {
            return self.parse_identifier();
        }
        if value == "(" {
            self.take()?;
            let first = self.parse_expr(0)?;
            if self.at(",") {
                let mut items = vec![first];
                while self.at(",") {
                    self.take()?;
                    if self.at(")") {
                        break;
                    }
                    items.push(self.parse_expr(0)?);
                }
                self.expect(")")?;
                let node = self.node("tuple_lit")?;
                node.set_item("items", self.item_list(items)?)?;
                return Ok(node);
            }
            self.expect(")")?;
            return Ok(first);
        }
        if value == "{" {
            if !self.looks_like_map_literal() {
                // A block in a place only Python accepts.
                return fallback();
            }
            let open = self.tok().clone();
            let fields = self.parse_map_literal()?;
            let Some(literal) = json_object_text(self.py, fields.as_any()) else {
                return Err(Failure::Error(format!(
                    "{}:{}: a map literal used as an expression requires all of its values to be constants",
                    open.2, open.3
                )));
            };
            let text = self.node("string")?;
            text.set_item("value", literal)?;
            let node = self.node("call")?;
            node.set_item("name", "std::map::from_literal")?;
            node.set_item("args", self.item_list(vec![text])?)?;
            return Ok(node);
        }
        if value == "[" {
            self.take()?;
            let mut items: Vec<Bound<'py, PyDict>> = Vec::new();
            let mut repeat_count: Option<Bound<'py, PyDict>> = None;
            if !self.at("]") {
                items.push(self.parse_expr(0)?);
                if self.at(";") {
                    self.take()?;
                    repeat_count = Some(self.parse_expr(0)?);
                } else {
                    while self.at(",") {
                        self.take()?;
                        items.push(self.parse_expr(0)?);
                    }
                }
            }
            self.expect("]")?;
            let node = self.node("arraylit")?;
            node.set_item("items", self.item_list(items)?)?;
            if let Some(count) = repeat_count {
                node.set_item("repeat_count", count)?;
            }
            return Ok(node);
        }
        let found = self.repr(value)?;
        Err(Failure::Error(format!(
            "{}:{}: expected an expression, found {}",
            token.2, token.3, found
        )))
    }

    /// `_parse_map_literal`: `{key: value, ...}` with literal or bare keys.
    fn parse_map_literal(&mut self) -> R<Bound<'py, PyList>> {
        self.expect("{")?;
        let fields = PyList::empty(self.py);
        let mut seen: Vec<String> = Vec::new();
        while !self.at("}") {
            let token = self.tok().clone();
            let key = if token.0 == "STRING" {
                let Some(key) = decode_string_literal(self.py, &token.1)? else {
                    return fallback();
                };
                key
            } else if token.0 == "ID" {
                // Bare identifier keys, as in `{name: "ada"}`.
                token.1.clone()
            } else {
                return Err(Failure::Error(format!(
                    "{}:{}: map literal keys must be string literals or identifiers",
                    token.2, token.3
                )));
            };
            self.take()?;
            self.expect(":")?;
            let value = self.parse_expr(0)?;
            if seen.contains(&key) {
                return Err(Failure::Error(format!(
                    "{}:{}: duplicate key '{key}' in map literal",
                    token.2, token.3
                )));
            }
            seen.push(key.clone());
            fields.append(PyTuple::new(
                self.py,
                [PyString::new(self.py, &key).into_any(), value.into_any()],
            )?)?;
            if self.at(",") {
                self.take()?;
            } else if !self.at("}") {
                let token = self.tok();
                return Err(Failure::Error(format!(
                    "{}:{}: expected ',' or '}}' in map literal",
                    token.2, token.3
                )));
            }
        }
        self.expect("}")?;
        Ok(fields)
    }

    /// `Name { field: value, ... }` after a name.
    fn parse_struct_fields(&mut self, name: String) -> R<Bound<'py, PyDict>> {
        self.expect("{")?;
        let fields = PyList::empty(self.py);
        while !self.at("}") {
            let field_name = self.ident()?;
            self.expect(":")?;
            let value = self.parse_expr(0)?;
            fields.append(PyTuple::new(
                self.py,
                [
                    PyString::new(self.py, &field_name).into_any(),
                    value.into_any(),
                ],
            )?)?;
            if self.at(",") {
                self.take()?;
            } else if !self.at("}") {
                let token = self.tok();
                return Err(Failure::Error(format!(
                    "{}:{}: expected ',' or '}}' in type literal",
                    token.2, token.3
                )));
            }
        }
        self.expect("}")?;
        let node = self.node("struct_lit")?;
        node.set_item("name", name)?;
        node.set_item("fields", fields)?;
        Ok(node)
    }

    fn parse_number(&mut self, token: &TokenTuple) -> R<Bound<'py, PyDict>> {
        self.take()?;
        let Some((node_kind, value, suffix)) = decode_number(self.py, &token.0, &token.1)? else {
            return fallback();
        };
        if suffix.as_deref() == Some("f16") && self.function_depth && !self.f16_allowed {
            return Err(Failure::Error(format!(
                "{}:{}: f16 is experimental; mark the enclosing function @experimental_f16 to opt in",
                token.2, token.3
            )));
        }
        let node = self.node(&node_kind)?;
        node.set_item("value", value)?;
        let type_text = if node_kind == "float" {
            suffix.clone().unwrap_or_else(|| "f64".to_string())
        } else {
            suffix.clone().unwrap_or_else(|| "i64".to_string())
        };
        node.set_item("_suffix", suffix)?;
        node.set_item("_type", type_text)?;
        Ok(node)
    }

    /// Fold `-127_i8` into one negative literal, as the Python parser does.
    fn fold_signed_literal(&self, operand: &Node<'py>) -> R<Option<Bound<'py, PyDict>>> {
        if self.kind_of(operand.as_any())?.as_deref() != Some("int") {
            return Ok(None);
        }
        let Some(suffix) = self.get(operand.as_any(), "_suffix")? else {
            return Ok(None);
        };
        let Ok(suffix) = suffix.extract::<String>() else {
            return Ok(None);
        };
        if !INTEGER_LITERAL_SUFFIXES.contains(&suffix.as_str()) {
            return Ok(None);
        }
        let Some(value) = self.get(operand.as_any(), "value")? else {
            return Ok(None);
        };
        let negated = value.call_method0("__neg__")?;
        operand.set_item("value", negated)?;
        Ok(Some(operand.clone()))
    }

    fn parse_identifier(&mut self) -> R<Bound<'py, PyDict>> {
        let mut parts = vec![self.take()?.1.clone()];
        while self.at("::") && self.peek_kind() == "ID" {
            self.take()?;
            parts.push(self.take()?.1.clone());
        }
        // A turbofish on a qualified path: `path::foo::<T>`.
        if self.at("::") && self.peek_value() == "<" {
            self.take()?;
        }
        let mut name = parts.join("::");
        let qualified_atomic = name == "std::atomic::AtomicI64" || name == "atomic::AtomicI64";
        if qualified_atomic {
            name = "AtomicI64".to_string();
        }
        if parts.len() == 2
            && self.at("(")
            && (self.in_struct_names(&parts[0])? || Self::is_static_call_type(&parts[0]))
        {
            // `Type::method(args)` is the associated-function spelling of a
            // declared method, lowered to the same mangled call as
            // `<Type>::method(args)`.
            name = format!("{}__{}", trait_owner_symbol(&parts[0]), parts[1]);
        }
        if self.at("::") && self.peek_value() == "{" {
            // `module::{f(); g();}` calls several functions through one path.
            return self.parse_module_block(name);
        }
        if name == "true" || name == "false" {
            let node = self.node("bool")?;
            node.set_item("value", name == "true")?;
            return Ok(node);
        }
        if name == "null" {
            return self.node("null");
        }
        if self.at("{")
            && (self.in_struct_names(&name)?
                || qualified_atomic
                || self.looks_like_struct_literal())
        {
            return self.parse_struct_fields(name);
        }
        if self.at("<") && self.looks_like_method_type_args() {
            let type_args = self.parse_type_args("type arguments cannot be empty")?;
            if self.at("(") {
                let args = self.parse_arguments()?;
                let node = self.node("call")?;
                node.set_item("name", name)?;
                node.set_item("args", args)?;
                node.set_item("type_args", type_args)?;
                return Ok(node);
            }
            // A generic function reference keeps its type arguments for sema.
            let node = self.node("var")?;
            node.set_item("name", name)?;
            node.set_item("type_args", type_args)?;
            return Ok(node);
        }
        if self.at("(") {
            let args = self.parse_arguments()?;
            let node = self.node("call")?;
            node.set_item("name", name)?;
            node.set_item("args", args)?;
            return Ok(node);
        }
        let node = self.node("var")?;
        node.set_item("name", name)?;
        Ok(node)
    }

    /// `( a, b, c )` arguments after a callable name.
    fn parse_arguments(&mut self) -> R<Bound<'py, PyList>> {
        self.expect("(")?;
        let mut args: Vec<Bound<'py, PyDict>> = Vec::new();
        if !self.at(")") {
            loop {
                args.push(self.parse_expr(0)?);
                if !self.at(",") {
                    break;
                }
                self.take()?;
            }
        }
        self.expect(")")?;
        self.item_list(args)
    }

    /// `<Type as Iface>::method(args)` (or `<Type>::method(args)`).
    fn parse_ufcs_call(&mut self) -> R<Node<'py>> {
        self.expect("<")?;
        let Some(converter) = self.type_converter else {
            return fallback();
        };
        let (target, next_index) =
            parse_type_into(self.toks, self.i, self.function_depth, self.f16_allowed)
                .map_err(Failure::Error)?;
        self.i = next_index;
        let mut trait_name = None;
        if self.at("as") {
            self.take()?;
            trait_name = Some(self.ident()?);
        }
        self.expect(">")?;
        self.expect("::")?;
        let method = self.ident()?;
        let args = self.parse_arguments()?;
        let neutral = target.to_py(self.py)?;
        let built = converter.bind(self.py).call1((neutral,))?;
        let type_name = self
            .py
            .import("protea.typesys")?
            .getattr("type_name")?
            .call1((built,))?
            .extract::<String>()?;
        let node = self.node("call")?;
        node.set_item(
            "name",
            format!("{}__{}", trait_owner_symbol(&type_name), method),
        )?;
        node.set_item("args", args)?;
        node.set_item("_ufcs", true)?;
        if let Some(trait_name) = trait_name {
            node.set_item("_ufcs_trait", trait_name)?;
        }
        Ok(node)
    }

    /// The loop that applies postfix forms and binary operators, in that order.
    fn parse_tail(&mut self, mut left: Bound<'py, PyDict>, min_prec: i32) -> R<Bound<'py, PyDict>> {
        loop {
            if self.at("as") {
                let Some(converter) = self.type_converter else {
                    // Without the type builder a cast cannot produce the
                    // `typesys` object the rest of the compiler expects.
                    return fallback();
                };
                self.take()?;
                let (target, next_index) =
                    parse_type_into(self.toks, self.i, self.function_depth, self.f16_allowed)
                        .map_err(Failure::Error)?;
                self.i = next_index;
                let neutral = target.to_py(self.py)?;
                let built = converter.bind(self.py).call1((neutral,))?;
                let node = self.node("cast")?;
                node.set_item("value", left)?;
                node.set_item("target", built)?;
                left = node;
                continue;
            }
            if self.at(".") {
                let dot = self.take()?.clone();
                if self.at("{") {
                    left = self.parse_method_block(left, &dot)?;
                    continue;
                }
                if self.at("await") {
                    self.take()?;
                    let node = self.node("await")?;
                    node.set_item("value", left)?;
                    node.set_item("_line", dot.2)?;
                    node.set_item("_col", dot.3)?;
                    left = node;
                    continue;
                }
                let member_name = if self.kind() == "NUMBER" {
                    let token = self.take()?.clone();
                    let plain = !token.1.is_empty()
                        && token.1.chars().all(|ch| ch.is_ascii_digit())
                        && !(token.1.len() > 1 && token.1.starts_with('0'));
                    if !plain {
                        return fallback();
                    }
                    token
                        .1
                        .parse::<u64>()
                        .map(|value| value.to_string())
                        .map_err(|_| Failure::Fallback)?
                } else {
                    self.ident()?
                };
                let mut type_args: Option<Bound<'py, PyList>> = None;
                if self.at("<") && self.looks_like_method_type_args() {
                    type_args =
                        Some(self.parse_type_args("method type arguments cannot be empty")?);
                }
                if self.at("(") {
                    let args = self.parse_arguments()?;
                    let node = self.node("method_call")?;
                    node.set_item("receiver", left)?;
                    node.set_item("method", member_name)?;
                    node.set_item("args", args)?;
                    if let Some(type_args) = type_args {
                        node.set_item("type_args", type_args)?;
                    }
                    left = node;
                } else {
                    if type_args.is_some() {
                        let token = self.tok();
                        return Err(Failure::Error(format!(
                            "{}:{}: expected '(' after method type arguments",
                            token.2, token.3
                        )));
                    }
                    let node = self.node("member")?;
                    node.set_item("base", left)?;
                    node.set_item("name", member_name)?;
                    left = node;
                }
                continue;
            }
            if self.at("[") {
                self.take()?;
                if self.at("::") {
                    // One lexer token for the module separator; here it means
                    // two omitted slice bounds.
                    self.take()?;
                    let step = if self.at("]") {
                        None
                    } else {
                        Some(self.parse_expr(0)?)
                    };
                    self.expect("]")?;
                    left = self.slice_node(left, None, None, step)?;
                    continue;
                }
                let start = if self.at(":") {
                    None
                } else {
                    Some(self.parse_expr(0)?)
                };
                if self.at("::") {
                    self.take()?;
                    let step = if self.at("]") {
                        None
                    } else {
                        Some(self.parse_expr(0)?)
                    };
                    self.expect("]")?;
                    left = self.slice_node(left, start, None, step)?;
                    continue;
                }
                if self.at(":") {
                    self.take()?;
                    let stop = if self.at(":") || self.at("]") {
                        None
                    } else {
                        Some(self.parse_expr(0)?)
                    };
                    let mut step = None;
                    if self.at(":") {
                        self.take()?;
                        step = if self.at("]") {
                            None
                        } else {
                            Some(self.parse_expr(0)?)
                        };
                    }
                    self.expect("]")?;
                    left = self.slice_node(left, start, stop, step)?;
                    continue;
                }
                let Some(index) = start else {
                    let token = self.tok();
                    return Err(Failure::Error(format!(
                        "{}:{}: expected an array index",
                        token.2, token.3
                    )));
                };
                self.expect("]")?;
                let node = self.node("index")?;
                node.set_item("base", left)?;
                node.set_item("index", index)?;
                left = node;
                continue;
            }
            if self.at("++") || self.at("--") {
                let op = self.take()?.1.clone();
                let node = self.node("postfix")?;
                node.set_item("op", op)?;
                node.set_item("target", left)?;
                left = node;
                continue;
            }
            if self.at("?") {
                self.take()?;
                let node = self.node("try")?;
                node.set_item("value", left)?;
                left = node;
                continue;
            }
            let op = self.value().to_string();
            let prec = precedence(&op);
            if prec < min_prec {
                break;
            }
            let operator_token = self.tok().clone();
            self.take()?;
            if op == "|>" || op == "<|" {
                // The right side of `|>` is one call/postfix stage, so `&` and
                // the other operators stay outside the pipeline.
                let (target, value) = if op == "|>" {
                    let operand = self.parse_expr(PIPELINE_STAGE)?;
                    (operand, left)
                } else {
                    let operand = self.parse_expr(prec)?;
                    (left, operand)
                };
                let side = if op == "|>" { "right" } else { "left" };
                left = self.pipeline_call(&target, &value, &operator_token, side)?;
                continue;
            }
            if op == ".." || op == "..=" {
                if self.kind_of(left.as_any())?.as_deref() == Some("range") {
                    let token = self.tok();
                    return Err(Failure::Error(format!(
                        "{}:{}: range operators cannot be chained",
                        token.2, token.3
                    )));
                }
                let right = self.parse_expr(prec + 1)?;
                let right_kind = self.kind_of(right.as_any())?;
                let (end, range_cast) = if right_kind.as_deref() == Some("cast") {
                    let inner = self.get(right.as_any(), "value")?;
                    let target = self.get(right.as_any(), "target")?;
                    match (inner, target) {
                        (Some(inner), Some(target)) => (inner, Some(target)),
                        _ => return fallback(),
                    }
                } else {
                    (right.as_any().clone(), None)
                };
                let node = self.node("range")?;
                node.set_item("start", left)?;
                node.set_item("end", end)?;
                node.set_item("inclusive", op == "..=")?;
                left = match range_cast {
                    Some(target) => {
                        let cast = self.node("cast")?;
                        cast.set_item("value", node)?;
                        cast.set_item("target", target)?;
                        cast
                    }
                    None => node,
                };
                continue;
            }
            if matches!(op.as_str(), "<" | "<=" | ">" | ">=") {
                let mut operands = vec![left];
                operands.push(self.parse_expr(prec + 1)?);
                let mut operators = vec![op];
                while matches!(self.value(), "<" | "<=" | ">" | ">=") {
                    operators.push(self.take()?.1.clone());
                    operands.push(self.parse_expr(prec + 1)?);
                }
                let node = self.node("compare_chain")?;
                node.set_item("operands", self.item_list(operands)?)?;
                node.set_item("ops", PyList::new(self.py, operators)?)?;
                left = node;
                continue;
            }
            let right_min = if op == "**" { prec } else { prec + 1 };
            let right = self.parse_expr(right_min)?;
            let node = self.node("binary")?;
            node.set_item("op", op)?;
            node.set_item("left", left)?;
            node.set_item("right", right)?;
            left = node;
        }
        Ok(left)
    }

    fn slice_node(
        &self,
        base: Bound<'py, PyDict>,
        start: Option<Bound<'py, PyDict>>,
        stop: Option<Bound<'py, PyDict>>,
        step: Option<Bound<'py, PyDict>>,
    ) -> R<Bound<'py, PyDict>> {
        let node = self.node("slice_expr")?;
        node.set_item("base", base)?;
        node.set_item("start", start)?;
        node.set_item("stop", stop)?;
        node.set_item("step", step)?;
        Ok(node)
    }
}

/// Parse one expression at `index`.
///
/// Returns `(node, next_index, saw_regex_literal)`, or None when the
/// expression uses a construct that still lives in Python.
pub(crate) fn parse_expr_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    min_prec: i32,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize, bool)>, Failure> {
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    // A lambda records state on the Python parser. If this attempt later falls
    // back, the Python parser parses everything again, so undo that state.
    let undo = match parser_object {
        Some(handle) => Some(lambda_state(py, handle)?),
        None => None,
    };
    let mut parser = Expr {
        py,
        toks: tokens,
        i: index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser: parser_object,
        saw_regex_literal: false,
    };
    match parser.parse_expr(min_prec) {
        Ok(node) => Ok(Some((
            node.into_any().unbind(),
            parser.i,
            parser.saw_regex_literal,
        ))),
        Err(Failure::Fallback) => {
            if let (Some(handle), Some((lambda_id, generated))) = (parser_object, undo) {
                restore_lambda_state(py, handle, lambda_id, generated)?;
            }
            Ok(None)
        }
        Err(other) => Err(other),
    }
}

/// Parse one lambda at `index`, as `Parser._parse_lambda`.
///
/// Returns `(node, next_index, saw_regex_literal)`, or None when the lambda
/// still needs the Python parser; the parser state the attempt wrote is
/// restored before returning None.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_lambda_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    empty: bool,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize, bool)>, Failure> {
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let undo = match parser_object {
        Some(handle) => Some(lambda_state(py, handle)?),
        None => None,
    };
    let mut parser = Expr {
        py,
        toks: tokens,
        i: index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser: parser_object,
        saw_regex_literal: false,
    };
    match parser.parse_lambda(empty) {
        Ok(node) => Ok(Some((
            node.into_any().unbind(),
            parser.i,
            parser.saw_regex_literal,
        ))),
        Err(Failure::Fallback) => {
            if let (Some(handle), Some((lambda_id, generated))) = (parser_object, undo) {
                restore_lambda_state(py, handle, lambda_id, generated)?;
            }
            Ok(None)
        }
        Err(other) => Err(other),
    }
}

/// `parse_match_pattern` on its own, for the `if let`/`while let` statements.
///
/// The pattern grammar reads tokens only, so it needs no `Parser` object.
pub(crate) fn parse_match_pattern_at<'py>(
    py: Python<'py>,
    tokens: &[TokenTuple],
    index: usize,
) -> Result<Option<(Bound<'py, PyAny>, usize)>, Failure> {
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let mut parser = Expr {
        py,
        toks: tokens,
        i: index,
        function_depth: false,
        f16_allowed: false,
        path: None,
        type_converter: None,
        struct_names: None,
        parser: None,
        saw_regex_literal: false,
    };
    match parser.parse_match_pattern() {
        Ok(patterns) => Ok(Some((patterns.into_any(), parser.i))),
        Err(Failure::Fallback) => Ok(None),
        Err(other) => Err(other),
    }
}

/// `Parser.lambda_id` and the length of `Parser.generated_functions`.
pub(crate) fn lambda_state(
    py: Python<'_>,
    parser: &Py<PyAny>,
) -> Result<(i64, usize), Failure> {
    Ok(crate::native_parser::parser_lambda_state(py, parser)?)
}

pub(crate) fn restore_lambda_state(
    py: Python<'_>,
    parser: &Py<PyAny>,
    lambda_id: i64,
    generated: usize,
) -> Result<(), Failure> {
    crate::native_parser::parser_restore_lambda_state(py, parser, lambda_id, generated)?;
    Ok(())
}
