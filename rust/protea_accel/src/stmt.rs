//! Native statement and block parser.
//!
//! `Parser.parse_block` and `Parser._parse_stmt_body` in Python are the
//! reference. This module parses the same grammar and builds the same nodes.
//!
//! Two kinds of statement still live in Python and are called through the
//! `Parser` object: `var`/`let` declarations and the statements that carry
//! attributes (`@uninit`, `@unused`, `@cfg`). Everything else parses here, and
//! each expression inside a statement goes through the native expression
//! parser first (`crate::expr`), then through `Parser.parse_expr` when that
//! parser has no rule for the form.
//!
//! `tests/test_parser_parity.py` compares both trees on the corpus, so a slice
//! only lands when it produces the same statements.

use crate::ast::ast_fill_locations;
use crate::expr::{
    lambda_state, parse_expr_at, parse_match_pattern_at, restore_lambda_state, Failure,
};
use crate::jsontext::{json_object_text, trait_owner_symbol};
use crate::lexer::TokenTuple;
use crate::literals::decode_string_literal;
use crate::parser_support::{normalize_statements, parse_ident_token};
use crate::typarse::{parse_type_into, T};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList, PySet, PyString, PyTuple};

type Node<'py> = Bound<'py, PyDict>;

const ASSIGN_OPS: [&str; 12] = [
    "=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", ">>>=",
];

fn located(token: &TokenTuple, message: &str) -> Failure {
    Failure::Error(format!("{}:{}: {message}", token.2, token.3))
}

struct Stmt<'a, 'py> {
    py: Python<'py>,
    toks: &'a [TokenTuple],
    i: usize,
    path: Option<&'a str>,
    /// The Python `Parser`: `var`/`let` declarations, statement attributes and
    /// the fallback expression parser live there, and so does `loop_id`.
    parser: Option<&'a Py<PyAny>>,
    /// `Parser._allow_tail`: an expression in final position is a block value.
    allow_tail: bool,
    /// `Parser._comma_separated_block`: a statement may end at a comma.
    comma_separated: bool,
    function_depth: bool,
    f16_allowed: bool,
    type_converter: Option<&'a Py<PyAny>>,
    struct_names: Option<&'a Py<PyAny>>,
    /// Mirrors `Parser.loop_id`, for the hidden `for` binding names.
    loop_id: i64,
    saw_regex_literal: bool,
}

impl<'a, 'py> Stmt<'a, 'py> {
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

    fn peek_value(&self) -> &'a str {
        &self.toks[(self.i + 1).min(self.toks.len() - 1)].1
    }

    fn value_at(&self, index: usize) -> &'a str {
        match self.toks.get(index) {
            Some(token) => &token.1,
            None => "",
        }
    }

    fn repr(&self, text: &str) -> Result<String, Failure> {
        let quoted = pyo3::types::PyString::new(self.py, text).repr()?;
        Ok(quoted.to_string_lossy().into_owned())
    }

    fn take(&mut self) -> Result<&'a TokenTuple, Failure> {
        if self.at("<eof>") {
            // Python would run past the end of the token list here.
            return Err(Failure::Fallback);
        }
        let token = self.tok();
        self.i += 1;
        Ok(token)
    }

    fn expect(&mut self, value: &str) -> Result<&'a TokenTuple, Failure> {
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
            parse_ident_token(self.py, self.toks, self.i, allow_await)?;
        self.i = next_index;
        Ok(name)
    }

    fn node(&self, kind: &str) -> Result<Node<'py>, Failure> {
        let dict = PyDict::new(self.py);
        dict.set_item("kind", kind)?;
        Ok(dict)
    }

    fn bool_node(&self, value: bool) -> Result<Node<'py>, Failure> {
        let node = self.node("bool")?;
        node.set_item("value", value)?;
        Ok(node)
    }

    fn kind_of(&self, node: &Bound<'py, PyAny>) -> Result<Option<String>, Failure> {
        let Ok(dict) = node.cast::<PyDict>() else {
            return Ok(None);
        };
        Ok(dict
            .get_item("kind")?
            .and_then(|value| value.extract::<String>().ok()))
    }

    /// One string field of a node, when it is a dict that has it.
    fn field_str(&self, node: &Bound<'py, PyAny>, key: &str) -> Result<Option<String>, Failure> {
        let Ok(dict) = node.cast::<PyDict>() else {
            return Ok(None);
        };
        Ok(dict
            .get_item(key)?
            .and_then(|value| value.extract::<String>().ok()))
    }

    fn get(
        &self,
        node: &Bound<'py, PyAny>,
        key: &str,
    ) -> Result<Option<Bound<'py, PyAny>>, Failure> {
        let Ok(dict) = node.cast::<PyDict>() else {
            return Ok(None);
        };
        Ok(dict.get_item(key)?)
    }

    fn item_list(&self, items: Vec<Bound<'py, PyAny>>) -> Result<Bound<'py, PyList>, Failure> {
        let list = PyList::empty(self.py);
        for item in items {
            list.append(item)?;
        }
        Ok(list)
    }

    /// `Parser.at_stmt_boundary`: whether the token starts a new statement
    /// without a `;`.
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
            self.take()?;
            return Ok(());
        }
        if self.at_stmt_boundary() {
            return Ok(());
        }
        let token = self.tok();
        let found = self.repr(&token.1)?;
        Err(Failure::Error(format!(
            "{}:{}: expected ';', found {}",
            token.2, token.3, found
        )))
    }

    /// `Parser.parse_expr(0)`: the fallback for a form the native expression
    /// parser does not handle.
    fn call_parse_expr(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        crate::native_parser::set_parser_i(self.py, parser, self.i)?;
        crate::native_parser::set_parser_loop_id(self.py, parser, self.loop_id)?;
        let node = parser.bind(self.py).call_method1("parse_expr", (0,));
        // Read the position back on both paths: `Parser.parse` reports an error
        // at `Parser.i`, so a failed call must leave it where Python stopped.
        self.i = crate::native_parser::parser_i(self.py, parser)?;
        self.loop_id = crate::native_parser::parser_loop_id(self.py, parser)?;
        Ok(node?)
    }

    /// One expression, native first and Python else.
    fn expr(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        match parse_expr_at(
            self.py,
            self.toks,
            self.i,
            0,
            self.function_depth,
            self.f16_allowed,
            self.path,
            self.type_converter,
            self.struct_names,
            self.parser,
        ) {
            Ok(Some((node, next_index, saw_regex_literal))) => {
                self.i = next_index;
                if saw_regex_literal {
                    self.saw_regex_literal = true;
                }
                Ok(node.into_bound(self.py))
            }
            Ok(None) => self.call_parse_expr(),
            Err(error) => Err(error),
        }
    }

    fn parse_block(&mut self, allow_tail: bool) -> Result<Bound<'py, PyList>, Failure> {
        let previous_allow_tail = self.allow_tail;
        self.allow_tail = allow_tail;
        self.expect("{")?;
        let body = PyList::empty(self.py);
        while !self.at("}") {
            if self.at("<eof>") {
                let token = self.tok();
                return Err(located(token, "unterminated block"));
            }
            let Some(statement) = self.parse_stmt()? else {
                continue;
            };
            let kind = self.kind_of(&statement)?;
            if kind.as_deref() == Some("var_group") {
                self.expand_var_group(&body, &statement)?;
                continue;
            }
            body.append(&statement)?;
            if kind.as_deref() == Some("var") {
                self.expand_map_fields(&body, &statement)?;
            }
            if kind.as_deref() == Some("tail") {
                if !allow_tail {
                    let token = &self.toks[self.i - 1];
                    return Err(located(
                        token,
                        "implicit ret expressions are only allowed at the end of a value block",
                    ));
                }
                if !self.at("}") {
                    let token = self.tok();
                    return Err(located(
                        token,
                        "a block's implicit value must be its final statement",
                    ));
                }
            }
        }
        self.expect("}")?;
        self.allow_tail = previous_allow_tail;
        normalize_statements(body.as_any(), allow_tail);
        Ok(body)
    }

    /// A grouped declaration becomes one statement per binding.
    fn expand_var_group(
        &self,
        body: &Bound<'py, PyList>,
        statement: &Bound<'py, PyAny>,
    ) -> Result<(), Failure> {
        let attributes = match self.get(statement, "attributes")? {
            Some(value) if !value.is_none() => {
                let items: Vec<Bound<'py, PyAny>> = value.extract()?;
                if items.is_empty() {
                    None
                } else {
                    Some(self.item_list(items)?)
                }
            }
            _ => None,
        };
        let line = self.get(statement, "_line")?;
        let col = self.get(statement, "_col")?;
        let declarations = self
            .get(statement, "body")?
            .ok_or(Failure::Fallback)?
            .extract::<Vec<Bound<'py, PyAny>>>()?;
        for declaration in declarations {
            let Ok(dict) = declaration.cast::<PyDict>() else {
                return Err(Failure::Fallback);
            };
            if let Some(attributes) = &attributes {
                dict.set_item("attributes", attributes)?;
            }
            if let Some(line) = &line {
                if !line.is_none() {
                    if !dict.contains("_line")? {
                        dict.set_item("_line", line)?;
                    }
                    if !dict.contains("_col")? {
                        if let Some(col) = &col {
                            dict.set_item("_col", col)?;
                        }
                    }
                }
            }
            body.append(dict)?;
        }
        Ok(())
    }

    /// `var m = { "a": 1 }` also emits one `std::map::set` call per field.
    fn expand_map_fields(
        &self,
        body: &Bound<'py, PyList>,
        statement: &Bound<'py, PyAny>,
    ) -> Result<(), Failure> {
        let Some(fields) = self.get(statement, "_map_fields")? else {
            return Ok(());
        };
        if fields.is_none() {
            return Ok(());
        }
        let entries = fields.extract::<Vec<Bound<'py, PyAny>>>()?;
        if entries.is_empty() {
            return Ok(());
        }
        let name = self.get(statement, "name")?.ok_or(Failure::Fallback)?;
        for entry in entries {
            let (key, value): (String, Bound<'py, PyAny>) = entry.extract()?;
            let target = self.node("var")?;
            target.set_item("name", &name)?;
            let unary = self.node("unary")?;
            unary.set_item("op", "&mut")?;
            unary.set_item("value", target)?;
            let key_node = self.node("string")?;
            key_node.set_item("value", key)?;
            let call = self.node("call")?;
            call.set_item("name", "std::map::set")?;
            call.set_item(
                "args",
                self.item_list(vec![unary.into_any(), key_node.into_any(), value])?,
            )?;
            let statement = self.node("expr")?;
            statement.set_item("value", call)?;
            body.append(statement)?;
        }
        Ok(())
    }

    /// One statement, or None when the statement is disabled by `@cfg`.
    fn parse_stmt(&mut self) -> Result<Option<Bound<'py, PyAny>>, Failure> {
        let start = self.tok().clone();
        let (attributes, enabled) = self.parse_statement_attributes()?;
        if !enabled {
            // Like Python: parse the disabled statement, then drop the
            // functions it generated and report nothing.
            let generated_before = self.generated_len()?;
            self.parse_stmt_body(&attributes)?;
            self.truncate_generated(generated_before)?;
            return Ok(None);
        }
        let statement = self.parse_stmt_body(&attributes)?;
        ast_fill_locations(
            statement.as_any(),
            start.2 as i64,
            start.3 as i64,
            self.path.map(String::from),
        );
        Ok(Some(statement.into_any()))
    }

    fn generated_len(&self) -> Result<usize, Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        Ok(crate::native_parser::parser_generated_len(self.py, parser)?)
    }

    fn truncate_generated(&self, length: usize) -> Result<(), Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        crate::native_parser::parser_truncate_generated(self.py, parser, length)?;
        Ok(())
    }

    /// `_parse_statement_attributes`, with its `@cfg` tests evaluated here.
    ///
    /// The attribute specifications and the configuration live in Python data,
    /// so this reads them from the `Parser` and does the checks in Rust.
    fn parse_statement_attributes(&mut self) -> Result<(Vec<String>, bool), Failure> {
        let mut attributes: Vec<String> = Vec::new();
        let mut enabled = true;
        if self.kind() != "ATTRIBUTE_AT" {
            return Ok((attributes, enabled));
        }
        let specs = self.attribute_specs()?;
        let cfg = self.cfg_data()?;
        while self.kind() == "ATTRIBUTE_AT" {
            self.take()?;
            let name = self.ident()?;
            if name == "cfg" {
                self.expect("(")?;
                enabled = self.parse_cfg_expression(&cfg)? && enabled;
                self.expect(")")?;
                continue;
            }
            let mut argument: Option<String> = None;
            if self.at("(") {
                self.take()?;
                argument = Some(self.ident()?);
                self.expect(")")?;
            }
            let (mut supported, mut repeatable) = (false, false);
            if let Some(spec) = specs.get_item(&name)? {
                if let Ok(dict) = spec.cast::<PyDict>() {
                    let kind = dict
                        .get_item("kind")?
                        .and_then(|value| value.extract::<String>().ok());
                    let on_statement = match dict.get_item("targets")? {
                        Some(targets) => targets.contains("statement")?,
                        None => false,
                    };
                    repeatable = dict
                        .get_item("repeatable")?
                        .map(|value| value.is_truthy())
                        .transpose()?
                        .unwrap_or(false);
                    supported =
                        kind.as_deref() == Some("marker") && on_statement && argument.is_none();
                }
            }
            if !supported {
                let suffix = match &argument {
                    Some(argument) => format!("({argument})"),
                    None => String::new(),
                };
                return Err(Failure::Error(format!(
                    "unsupported statement attribute @{name}{suffix}"
                )));
            }
            if attributes.contains(&name) {
                if repeatable {
                    continue;
                }
                return Err(Failure::Error(format!(
                    "duplicate statement attribute @{name}"
                )));
            }
            attributes.push(name);
        }
        Ok((attributes, enabled))
    }

    /// `_load_attribute_specs()`: the attribute names and their targets.
    fn attribute_specs(&self) -> Result<Bound<'py, PyDict>, Failure> {
        let specs = self
            .py
            .import("protea.attributes")?
            .call_method0("load_spec")?;
        let attributes = specs.get_item("attributes")?;
        attributes
            .cast_into::<PyDict>()
            .map_err(|error| Failure::Py(error.into()))
    }

    /// The configuration predicates of `@cfg`, read once per statement.
    fn cfg_data(&self) -> Result<Bound<'py, PyAny>, Failure> {
        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        let cfg = crate::native_parser::parser_cfg(self.py, parser)?;
        Ok(cfg.bind(self.py).clone())
    }

    /// `_parse_cfg_expression`: `all(...)`, `any(...)`, `not(...)`, `true`,
    /// `false`, `name` and `name = "value"`.
    fn parse_cfg_expression(&mut self, cfg: &Bound<'py, PyAny>) -> Result<bool, Failure> {
        let token = self.tok();
        if token.0 != "ID" {
            return Err(located(token, "expected a cfg predicate"));
        }
        let name = self.take()?.1.clone();
        if name == "all" || name == "any" {
            self.expect("(")?;
            let mut items: Vec<bool> = Vec::new();
            if !self.at(")") {
                loop {
                    items.push(self.parse_cfg_expression(cfg)?);
                    if !self.at(",") {
                        break;
                    }
                    self.take()?;
                    if self.at(")") {
                        break;
                    }
                }
            }
            self.expect(")")?;
            return Ok(if name == "all" {
                items.iter().all(|item| *item)
            } else {
                items.iter().any(|item| *item)
            });
        }
        if name == "not" {
            self.expect("(")?;
            let value = self.parse_cfg_expression(cfg)?;
            self.expect(")")?;
            return Ok(!value);
        }
        if name == "true" || name == "false" {
            return Ok(name == "true");
        }
        if self.at("=") {
            self.take()?;
            let value_token = self.take()?;
            if value_token.0 != "STRING" {
                return Err(located(value_token, "cfg values must be string literals"));
            }
            let Some(value) = decode_string_literal(self.py, &value_token.1)? else {
                return Err(Failure::Fallback);
            };
            // `CfgContext.key`: `feature = "x"` tests the features set, any
            // other name tests the values map.
            if name == "feature" {
                let features = cfg.getattr("features")?;
                return Ok(features.contains(&value)?);
            }
            let values = cfg.getattr("values")?;
            let Ok(values) = values.cast::<PyDict>() else {
                return Err(Failure::Fallback);
            };
            return Ok(matches!(
                values.get_item(&name)?,
                Some(found) if found.eq(&value).unwrap_or(false)
            ));
        }
        let flags = cfg.getattr("flags")?;
        Ok(flags.contains(&name)?)
    }

    fn parse_stmt_body(&mut self, attributes: &[String]) -> Result<Node<'py>, Failure> {
        if !attributes.is_empty() {
            if !(self.at("var") || self.at("let")) {
                let token = self.tok();
                return Err(located(
                    token,
                    "@uninit and @unused are only valid on a var or let declaration",
                ));
            }
            let statement = self.parse_var_decl(true, true)?;
            let is_discard =
                self.field_str(statement.as_any(), "kind")?.as_deref() == Some("discard");
            if is_discard && attributes.iter().any(|name| name == "uninit") {
                let token = self.tok();
                return Err(located(
                    token,
                    "@uninit is not valid on a discarded declaration",
                ));
            }
            let names = self.item_list(strings(self.py, attributes)?)?;
            statement.set_item("attributes", names)?;
            return Ok(statement);
        }
        if self.at("var") || self.at("let") {
            return self.parse_var_decl(true, true);
        }
        if self.at("ret") {
            self.take()?;
            let mut values: Vec<Bound<'py, PyAny>> = Vec::new();
            if !(self.at(";") || self.at_stmt_boundary()) {
                values.push(self.expr()?);
                while self.at(",") {
                    self.take()?;
                    values.push(self.expr()?);
                }
            }
            self.optional_semicolon()?;
            let node = self.node("ret")?;
            if values.len() <= 1 {
                match values.pop() {
                    Some(value) => node.set_item("value", value)?,
                    None => node.set_item("value", self.py.None())?,
                }
            } else {
                node.set_item("value", self.py.None())?;
                node.set_item("values", self.item_list(values)?)?;
            }
            return Ok(node);
        }
        if self.at("defer") {
            self.take()?;
            let body = if self.at("{") {
                self.parse_block(false)?.into_any()
            } else {
                let value = self.expr()?;
                self.optional_semicolon()?;
                let entry = self.node("expr")?;
                entry.set_item("value", value)?;
                self.item_list(vec![entry.into_any()])?.into_any()
            };
            let node = self.node("block")?;
            node.set_item("body", body)?;
            node.set_item("defer", true)?;
            return Ok(node);
        }
        if self.at("break") || self.at("skip") {
            let kind = self.take()?.1.clone();
            let label = if self.kind() == "LIFETIME" {
                let value = self.take()?.1.clone();
                Some(value.chars().skip(1).collect::<String>())
            } else {
                None
            };
            self.optional_semicolon()?;
            let node = self.node(&kind)?;
            node.set_item("label", label)?;
            return Ok(node);
        }
        if self.at("continue") {
            let token = self.tok();
            return Err(Failure::Error(format!(
                "{}:{}: 'continue' is not a keyword in Protea; use 'skip' to continue the loop",
                token.2, token.3
            )));
        }
        if self.at("return") {
            let token = self.tok();
            return Err(Failure::Error(format!(
                "{}:{}: 'return' is not a keyword in Protea; use 'ret' to return from a function",
                token.2, token.3
            )));
        }
        if self.kind() == "LIFETIME" && self.peek_value() == ":" {
            return self.parse_labeled_loop();
        }
        if self.at("if") {
            return self.parse_if_statement();
        }
        if self.at("while") {
            self.take()?;
            if self.at("let") {
                return self.parse_while_let_statement();
            }
            let cond = self.parse_if_condition()?;
            let body = self.parse_block(false)?;
            let node = self.node("while")?;
            node.set_item("cond", cond)?;
            node.set_item("body", body)?;
            return Ok(node);
        }
        if self.at("loop") {
            self.take()?;
            let body = self.parse_block(false)?;
            let node = self.node("while")?;
            node.set_item("cond", self.bool_node(true)?)?;
            node.set_item("body", body)?;
            return Ok(node);
        }
        if self.at("for") {
            return self.parse_for();
        }
        if self.at("unsafe") {
            self.take()?;
            if !self.at("{") {
                let token = self.tok();
                return Err(located(token, "expected '{' after unsafe"));
            }
            let body = self.parse_block(false)?;
            let node = self.node("block")?;
            node.set_item("body", body)?;
            node.set_item("unsafe", true)?;
            return Ok(node);
        }
        if self.at("{") {
            let body = self.parse_block(false)?;
            let node = self.node("block")?;
            node.set_item("body", body)?;
            return Ok(node);
        }

        self.parse_expr_statement()
    }

    fn parse_expr_statement(&mut self) -> Result<Node<'py>, Failure> {
        let expr = self.expr()?;
        if self.comma_separated && self.at(",") {
            self.take()?;
            let node = self.node("expr")?;
            node.set_item("value", expr)?;
            return Ok(node);
        }
        let kind = self.kind_of(&expr)?;
        if matches!(kind.as_deref(), Some("method_block") | Some("module_block")) {
            if self.at(";") {
                self.take()?;
            }
            let body = self.get(&expr, "body")?.ok_or(Failure::Fallback)?;
            let node = self.node("block")?;
            node.set_item("body", body)?;
            return Ok(node);
        }
        if self.at(",") {
            let mut targets = vec![expr];
            while self.at(",") {
                self.take()?;
                targets.push(self.expr()?);
            }
            if !self.at("=") {
                // `a, b` in final position is an implicit two-value ret.
                let node = self.node("tail")?;
                node.set_item("value", self.py.None())?;
                node.set_item("values", self.item_list(targets)?)?;
                return Ok(node);
            }
            self.expect("=")?;
            let value = self.expr()?;
            self.optional_semicolon()?;
            if targets.len() < 2 {
                return Err(Failure::Error(
                    "a multiple assignment needs at least two destinations".to_string(),
                ));
            }
            let node = self.node("assign_multi")?;
            node.set_item("targets", self.item_list(targets)?)?;
            node.set_item("value", value)?;
            return Ok(node);
        }
        if ASSIGN_OPS.contains(&self.value()) {
            let op = self.take()?.1.clone();
            let value = self.expr()?;
            self.optional_semicolon()?;
            return self.make_assignment(expr, &op, value);
        }
        if self.at(";") {
            self.take()?;
            return self.expr_node(expr);
        }
        if self.at("}") {
            if self.allow_tail {
                let node = self.node("tail")?;
                node.set_item("value", expr)?;
                return Ok(node);
            }
            self.optional_semicolon()?;
            return self.expr_node(expr);
        }
        if self.at_stmt_boundary() {
            return self.expr_node(expr);
        }
        self.expect(";")?;
        self.expr_node(expr)
    }

    fn expr_node(&self, expr: Bound<'py, PyAny>) -> Result<Node<'py>, Failure> {
        let node = self.node("expr")?;
        node.set_item("value", expr)?;
        Ok(node)
    }

    /// `a += b` becomes the read/modify/write shape the optimizer knows, with
    /// the compact source spelling kept on the node.
    fn make_assignment(
        &self,
        target: Bound<'py, PyAny>,
        op: &str,
        value: Bound<'py, PyAny>,
    ) -> Result<Node<'py>, Failure> {
        let is_var = self.kind_of(&target)?.as_deref() == Some("var");
        if op != "=" && is_var && !matches!(op, "<<=" | ">>=" | ">>>=") {
            let deepcopy = self.py.import("copy")?.getattr("deepcopy")?;
            let left = deepcopy.call1((target.clone(),))?;
            let binary = self.node("binary")?;
            binary.set_item("op", &op[..op.len() - 1])?;
            binary.set_item("left", left)?;
            binary.set_item("right", value)?;
            let node = self.node("assign")?;
            node.set_item("target", target)?;
            node.set_item("value", binary)?;
            node.set_item("op", "=")?;
            node.set_item("_self_update", true)?;
            return Ok(node);
        }
        let node = self.node("assign")?;
        node.set_item("target", target)?;
        node.set_item("value", value)?;
        node.set_item("op", op)?;
        Ok(node)
    }

    /// One type spelling, through the native type grammar and the Python
    /// converter that builds the `typesys` objects.
    fn parse_type(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        Ok(self.parse_type_tree()?.1)
    }

    /// The same, keeping the neutral tree: the checks a signature makes on a
    /// type (arrays, multi-returns, `error`) read the tree, not the object.
    fn parse_type_tree(&mut self) -> Result<(T, Bound<'py, PyAny>), Failure> {
        let Some(converter) = self.type_converter else {
            return Err(Failure::Fallback);
        };
        let (tree, next_index) =
            parse_type_into(self.toks, self.i, self.function_depth, self.f16_allowed)
                .map_err(Failure::Error)?;
        let neutral = tree.to_py(self.py)?;
        let value = converter.bind(self.py).call1((neutral,))?;
        self.i = next_index;
        Ok((tree, value))
    }

    fn infer_type(&self) -> Bound<'py, PyAny> {
        PyString::new(self.py, "infer").into_any()
    }

    fn is_void(&self, typ: &Bound<'py, PyAny>) -> bool {
        typ.eq("void").unwrap_or(false)
    }

    /// `_parse_var_type`: one type, or a tuple type when commas follow.
    ///
    /// The flag says whether a tuple was built, which the value tail needs in
    /// place of an `isinstance` test.
    fn parse_var_type(&mut self) -> Result<(Bound<'py, PyAny>, bool), Failure> {
        let first = self.parse_type()?;
        if !self.at(",") {
            return Ok((first, false));
        }
        let mut items = vec![first];
        while self.at(",") {
            self.take()?;
            items.push(self.parse_type()?);
        }
        if items.len() < 2 {
            return Err(Failure::Error(
                "a tuple type needs at least two elements".to_string(),
            ));
        }
        let tuple = PyTuple::new(self.py, items)?;
        let tuple_type = self.py.import("protea.typesys")?.getattr("TupleTypeSpec")?;
        let value = tuple_type.call1((tuple,))?;
        Ok((value, true))
    }

    /// `_parse_var_multi_types`: the types of a multi-value declaration.
    fn parse_var_multi_types(&mut self) -> Result<Bound<'py, PyList>, Failure> {
        self.expect(":")?;
        let types = PyList::empty(self.py);
        if self.at("(") {
            self.take()?;
            types.append(self.parse_type()?)?;
            while self.at(",") {
                self.take()?;
                types.append(self.parse_type()?)?;
            }
            self.expect(")")?;
            return Ok(types);
        }
        types.append(self.parse_type()?)?;
        while self.at(",") {
            self.take()?;
            types.append(self.parse_type()?)?;
        }
        Ok(types)
    }

    /// `_parse_tuple_value_tail`: `let p: (i64, i64) = 1, 2;`
    fn parse_tuple_value_tail(&mut self, first: Bound<'py, PyAny>) -> Result<Node<'py>, Failure> {
        if !self.at(",") {
            let Ok(node) = first.cast_into::<PyDict>() else {
                return Err(Failure::Fallback);
            };
            return Ok(node);
        }
        let mut items = vec![first];
        while self.at(",") {
            self.take()?;
            items.push(self.expr()?);
        }
        let node = self.node("tuple_lit")?;
        node.set_item("items", self.item_list(items)?)?;
        Ok(node)
    }

    /// `_looks_like_map_literal`: `{ ... }` holding `key: value` pairs.
    fn looks_like_map_literal(&self) -> bool {
        if !self.at("{") {
            return false;
        }
        let index = self.i + 1;
        if self.value_at(index) == "}" {
            return true;
        }
        matches!(
            self.toks.get(index).map(|token| token.0.as_str()),
            Some("STRING") | Some("ID")
        ) && self.value_at(index + 1) == ":"
    }

    /// `_parse_map_literal`: the keys and values of a map literal.
    fn parse_map_literal(&mut self) -> Result<Vec<(String, Bound<'py, PyAny>)>, Failure> {
        self.expect("{")?;
        let mut fields: Vec<(String, Bound<'py, PyAny>)> = Vec::new();
        while !self.at("}") {
            let token = self.tok();
            let key = if token.0 == "STRING" {
                match decode_string_literal(self.py, &token.1)? {
                    Some(key) => key,
                    None => return Err(Failure::Fallback),
                }
            } else if token.0 == "ID" {
                // Bare identifier keys, as in `{name: "ada"}`.
                token.1.clone()
            } else {
                return Err(located(
                    token,
                    "map literal keys must be string literals or identifiers",
                ));
            };
            self.take()?;
            self.expect(":")?;
            let value = self.expr()?;
            if fields.iter().any(|(previous, _)| *previous == key) {
                return Err(located(
                    token,
                    &format!("duplicate key '{key}' in map literal"),
                ));
            }
            fields.push((key, value));
            if self.at(",") {
                self.take()?;
            } else if !self.at("}") {
                let token = self.tok();
                return Err(located(token, "expected ',' or '}' in map literal"));
            }
        }
        self.expect("}")?;
        Ok(fields)
    }

    /// `parse_var_decl`: a `let`/`var` declaration, in every form.
    fn parse_var_decl(
        &mut self,
        consume_semicolon: bool,
        allow_infer: bool,
    ) -> Result<Node<'py>, Failure> {
        let mutable = self.take()?.1 == "var";
        if self.at("{") {
            if !consume_semicolon {
                return Err(Failure::Error(
                    "grouped declarations are not allowed in a for-loop header".to_string(),
                ));
            }
            self.take()?;
            let mut declarations: Vec<Node<'py>> = Vec::new();
            while !self.at("}") {
                let name = self.ident()?;
                let (typ, _) = if self.at(":") {
                    self.take()?;
                    self.parse_var_type()?
                } else {
                    (self.infer_type(), false)
                };
                if self.is_void(&typ) {
                    return Err(Failure::Error(
                        "variables cannot have type void".to_string(),
                    ));
                }
                self.expect("=")?;
                let init = self.expr()?;
                let node = self.node("var")?;
                node.set_item("name", name)?;
                node.set_item("type", typ)?;
                node.set_item("init", init)?;
                node.set_item("mutable", mutable)?;
                declarations.push(node);
                if self.at(",") {
                    self.take()?;
                    if self.at("}") {
                        break;
                    }
                } else if !self.at("}") {
                    let token = self.tok();
                    return Err(located(
                        token,
                        "expected ',' or '}' after grouped declaration",
                    ));
                }
            }
            self.expect("}")?;
            if declarations.is_empty() {
                return Err(Failure::Error(
                    "a grouped declaration needs at least one binding".to_string(),
                ));
            }
            self.optional_semicolon()?;
            if declarations.len() == 1 {
                return Ok(declarations.remove(0));
            }
            let node = self.node("var_group")?;
            node.set_item(
                "body",
                self.item_list(declarations.into_iter().map(Node::into_any).collect())?,
            )?;
            return Ok(node);
        }
        if self.at("[") {
            return self.parse_array_pattern(mutable, consume_semicolon);
        }
        if self.kind() == "ID" && self.peek_value() == "{" {
            return self.parse_struct_pattern(mutable, consume_semicolon);
        }
        if self.at("(") {
            if !consume_semicolon {
                return Err(Failure::Error(
                    "destructuring declarations are not allowed in a for-loop header".to_string(),
                ));
            }
            self.take()?;
            let mut items: Vec<String> = Vec::new();
            loop {
                if self.at("..") {
                    self.take()?;
                    items.push("..".to_string());
                } else {
                    items.push(self.ident()?);
                }
                if !self.at(",") {
                    break;
                }
                self.take()?;
                if self.at(")") {
                    break;
                }
            }
            self.expect(")")?;
            return self.parse_multi_pattern_tail(items, mutable, consume_semicolon);
        }
        if self.at("_") {
            if mutable {
                return Err(Failure::Error(
                    "'_' is a discard pattern and cannot be declared with var; use `let _ = ...`"
                        .to_string(),
                ));
            }
            self.take()?;
            let typ = if self.at(":") {
                self.take()?;
                self.parse_type()?
            } else {
                self.infer_type()
            };
            if self.is_void(&typ) {
                return Err(Failure::Error(
                    "variables cannot have type void".to_string(),
                ));
            }
            if !self.at("=") {
                let token = self.tok();
                return Err(located(
                    token,
                    "a discarded declaration requires an initializer",
                ));
            }
            self.take()?;
            let init = self.expr()?;
            if consume_semicolon {
                self.optional_semicolon()?;
            }
            let node = self.node("discard")?;
            node.set_item("type", typ)?;
            node.set_item("init", init)?;
            return Ok(node);
        }
        if self.at("..") || (self.kind() == "ID" && self.peek_value() == ",") {
            if !consume_semicolon {
                return Err(Failure::Error(
                    "destructuring declarations are not allowed in a for-loop header".to_string(),
                ));
            }
            let mut items: Vec<String> = Vec::new();
            if self.at("..") {
                self.take()?;
                items.push("..".to_string());
            } else {
                items.push(self.ident()?);
            }
            while self.at(",") {
                self.take()?;
                if self.at("..") {
                    self.take()?;
                    items.push("..".to_string());
                } else {
                    items.push(self.ident()?);
                }
            }
            return self.parse_multi_pattern_tail(items, mutable, consume_semicolon);
        }
        let name = self.ident()?;
        let (typ, is_tuple) = if self.at(":") {
            self.take()?;
            self.parse_var_type()?
        } else if allow_infer && self.at("=") {
            (self.infer_type(), false)
        } else {
            let token = self.tok();
            return Err(located(
                token,
                "expected ':' with a type or '=' with an inferred type",
            ));
        };
        if self.is_void(&typ) {
            return Err(Failure::Error(
                "variables cannot have type void".to_string(),
            ));
        }
        let mut init: Option<Bound<'py, PyAny>> = None;
        let mut map_fields: Option<Vec<(String, Bound<'py, PyAny>)>> = None;
        if self.at("=") {
            self.take()?;
            if self.looks_like_map_literal() {
                let fields = self.parse_map_literal()?;
                let pairs = self.pair_list(&fields)?;
                match json_object_text(self.py, pairs.as_any()) {
                    Some(literal) => {
                        // Every value is a constant, so the whole object is one
                        // JSON text the compiler renders here: the run-time
                        // cost is a copy, with no per-member `set`.
                        let text = self.node("string")?;
                        text.set_item("value", literal)?;
                        let call = self.node("call")?;
                        call.set_item("name", "std::map::from_literal")?;
                        call.set_item("args", self.item_list(vec![text.into_any()])?)?;
                        init = Some(call.into_any());
                    }
                    None => {
                        let call = self.node("call")?;
                        call.set_item("name", "std::map::new")?;
                        call.set_item("args", PyList::empty(self.py))?;
                        init = Some(call.into_any());
                        map_fields = Some(fields);
                    }
                }
            } else {
                let first = self.expr()?;
                let value = if is_tuple || (consume_semicolon && self.at(",")) {
                    self.parse_tuple_value_tail(first)?.into_any()
                } else {
                    first
                };
                init = Some(value);
            }
        }
        if init.is_none() && typ.eq("infer").unwrap_or(false) {
            return Err(Failure::Error(
                "inferred declarations require an initializer".to_string(),
            ));
        }
        if consume_semicolon {
            self.optional_semicolon()?;
        }
        let node = self.node("var")?;
        node.set_item("name", name)?;
        node.set_item("type", typ)?;
        node.set_item("init", init)?;
        node.set_item("mutable", mutable)?;
        if let Some(fields) = map_fields {
            node.set_item("_map_fields", self.pair_list(&fields)?)?;
        }
        Ok(node)
    }

    /// The fields of a map literal as the `(key, value)` tuples the JSON text
    /// and the `_map_fields` marker use.
    fn pair_list(
        &self,
        fields: &[(String, Bound<'py, PyAny>)],
    ) -> Result<Bound<'py, PyList>, Failure> {
        let list = PyList::empty(self.py);
        for (key, value) in fields {
            let name: Bound<'py, PyAny> = PyString::new(self.py, key).into_any();
            let pair = PyTuple::new(self.py, vec![name, value.clone()])?;
            list.append(pair)?;
        }
        Ok(list)
    }

    /// `_parse_struct_pattern`: `let Point { x, y: yy, .. } = value;`
    fn parse_struct_pattern(
        &mut self,
        mutable: bool,
        consume_semicolon: bool,
    ) -> Result<Node<'py>, Failure> {
        if !consume_semicolon {
            return Err(Failure::Error(
                "destructuring declarations are not allowed in a for-loop header".to_string(),
            ));
        }
        let type_name = self.ident()?;
        self.expect("{")?;
        let mut fields: Vec<(String, String)> = Vec::new();
        let mut has_rest = false;
        let mut seen: Vec<String> = Vec::new();
        while !self.at("}") {
            if self.at("..") {
                self.take()?;
                has_rest = true;
                if self.at(",") {
                    self.take()?;
                }
                if !self.at("}") {
                    let token = self.tok();
                    return Err(located(
                        token,
                        "'..' must be the last item in a struct pattern",
                    ));
                }
                break;
            }
            let field_name = self.ident()?;
            let binding = if self.at(":") {
                self.take()?;
                self.ident()?
            } else {
                field_name.clone()
            };
            if binding != "_" {
                if seen.contains(&binding) {
                    return Err(Failure::Error(format!(
                        "duplicate destination in destructuring declaration: {binding}"
                    )));
                }
                seen.push(binding.clone());
            }
            fields.push((field_name, binding));
            if self.at(",") {
                self.take()?;
            } else if !self.at("}") {
                let token = self.tok();
                return Err(located(
                    token,
                    "expected ',' or '}' after struct pattern field",
                ));
            }
        }
        self.expect("}")?;
        if fields.is_empty() {
            return Err(Failure::Error(
                "a struct pattern needs at least one field".to_string(),
            ));
        }
        if fields.iter().all(|(_, binding)| binding == "_") {
            return Err(Failure::Error(
                "a destructuring declaration needs at least one binding".to_string(),
            ));
        }
        self.expect("=")?;
        let init = self.expr()?;
        if consume_semicolon {
            self.optional_semicolon()?;
        }
        let pairs = PyList::empty(self.py);
        for (field_name, binding) in &fields {
            let field: Bound<'py, PyAny> = PyString::new(self.py, field_name).into_any();
            let name: Bound<'py, PyAny> = PyString::new(self.py, binding).into_any();
            pairs.append(PyTuple::new(self.py, vec![field, name])?)?;
        }
        let node = self.node("var_pattern")?;
        node.set_item("pattern_kind", "struct")?;
        node.set_item("type_name", type_name)?;
        node.set_item("fields", pairs)?;
        node.set_item("has_rest", has_rest)?;
        node.set_item("init", init)?;
        node.set_item("mutable", mutable)?;
        Ok(node)
    }

    /// `_parse_array_pattern`: `let [first, .., last] = values;`
    fn parse_array_pattern(
        &mut self,
        mutable: bool,
        consume_semicolon: bool,
    ) -> Result<Node<'py>, Failure> {
        if !consume_semicolon {
            return Err(Failure::Error(
                "destructuring declarations are not allowed in a for-loop header".to_string(),
            ));
        }
        self.expect("[")?;
        let mut items: Vec<String> = Vec::new();
        let mut seen: Vec<String> = Vec::new();
        let mut rest_index: i64 = -1;
        while !self.at("]") {
            if self.at("..") {
                self.take()?;
                if rest_index >= 0 {
                    return Err(Failure::Error(
                        "an array pattern can contain only one '..'".to_string(),
                    ));
                }
                rest_index = items.len() as i64;
                items.push("..".to_string());
            } else {
                let binding = self.ident()?;
                if binding != "_" {
                    if seen.contains(&binding) {
                        return Err(Failure::Error(format!(
                            "duplicate destination in destructuring declaration: {binding}"
                        )));
                    }
                    seen.push(binding.clone());
                }
                items.push(binding);
            }
            if self.at(",") {
                self.take()?;
            } else if !self.at("]") {
                let token = self.tok();
                return Err(located(
                    token,
                    "expected ',' or ']' after array pattern item",
                ));
            }
        }
        self.expect("]")?;
        if items
            .iter()
            .all(|item| item == ".." || item.as_str() == "_")
        {
            return Err(Failure::Error(
                "a destructuring declaration needs at least one binding".to_string(),
            ));
        }
        self.expect("=")?;
        let init = self.expr()?;
        if consume_semicolon {
            self.optional_semicolon()?;
        }
        let node = self.node("var_pattern")?;
        node.set_item("pattern_kind", "array")?;
        node.set_item("items", self.item_list(strings(self.py, &items)?)?)?;
        node.set_item("rest_index", rest_index)?;
        node.set_item("init", init)?;
        node.set_item("mutable", mutable)?;
        Ok(node)
    }

    /// `_parse_multi_pattern_tail`: `let a, b, ..rest = triple;`
    fn parse_multi_pattern_tail(
        &mut self,
        items: Vec<String>,
        mutable: bool,
        consume_semicolon: bool,
    ) -> Result<Node<'py>, Failure> {
        if !consume_semicolon {
            return Err(Failure::Error(
                "destructuring declarations are not allowed in a for-loop header".to_string(),
            ));
        }
        if items.iter().filter(|item| *item == "..").count() > 1 {
            return Err(Failure::Error(
                "a destructuring pattern can contain only one '..'".to_string(),
            ));
        }
        let has_rest = items.iter().any(|item| item == "..");
        let names: Vec<String> = items.iter().filter(|item| *item != "..").cloned().collect();
        if names.len() < 2 && !has_rest {
            return Err(Failure::Error(
                "a destructuring declaration needs at least two names".to_string(),
            ));
        }
        let mut seen: Vec<String> = Vec::new();
        for name in &names {
            if name == "_" {
                continue;
            }
            if seen.contains(name) {
                return Err(Failure::Error(
                    "duplicate destination in destructuring declaration".to_string(),
                ));
            }
            seen.push(name.clone());
        }
        let types: Option<Bound<'py, PyAny>> = if self.at(":") {
            Some(self.parse_var_multi_types()?.into_any())
        } else {
            None
        };
        self.expect("=")?;
        let init = self.expr()?;
        if consume_semicolon {
            self.optional_semicolon()?;
        }
        let node = self.node("var_multi")?;
        node.set_item("names", self.item_list(strings(self.py, &names)?)?)?;
        node.set_item("pattern", self.item_list(strings(self.py, &items)?)?)?;
        node.set_item("types", types)?;
        node.set_item("init", init)?;
        node.set_item("mutable", mutable)?;
        Ok(node)
    }

    fn parse_if_condition(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        let cond = if self.at("(") {
            self.take()?;
            let cond = self.expr()?;
            self.expect(")")?;
            cond
        } else {
            self.expr()?
        };
        // Some stdlib conditions end with `;`; the block already delimits them.
        if self.at(";") {
            self.take()?;
        }
        Ok(cond)
    }

    fn parse_if_statement(&mut self) -> Result<Node<'py>, Failure> {
        self.expect("if")?;
        if self.at("let") {
            return self.parse_if_let_statement();
        }
        let cond = self.parse_if_condition()?;
        let yes = self.parse_block(true)?;
        let no = if self.at("else") {
            self.take()?;
            if self.at("if") {
                let inner = self.parse_if_statement()?;
                self.item_list(vec![inner.into_any()])?
            } else {
                self.parse_block(true)?
            }
        } else {
            PyList::empty(self.py)
        };
        let node = self.node("if")?;
        node.set_item("cond", cond)?;
        node.set_item("yes", yes)?;
        node.set_item("no", no)?;
        Ok(node)
    }

    /// `parse_if_let_statement`: `if let PATTERN = value { ... }`.
    fn parse_if_let_statement(&mut self) -> Result<Node<'py>, Failure> {
        self.take()?; // `let`
        let patterns = self.match_patterns()?;
        self.reject_let_binding(&patterns, "if")?;
        self.expect("=")?;
        let value = self.expr()?;
        let yes = self.parse_block(false)?;
        let no = if self.at("else") {
            self.take()?;
            if self.at("if") {
                let inner = self.parse_if_statement()?;
                self.item_list(vec![inner.into_any()])?
            } else {
                self.parse_block(false)?
            }
        } else {
            PyList::empty(self.py)
        };
        let cond = self.pattern_test_expr(patterns, value)?;
        let node = self.node("if")?;
        node.set_item("cond", cond)?;
        node.set_item("yes", yes)?;
        node.set_item("no", no)?;
        Ok(node)
    }

    /// `parse_while_let_statement`: `while let PATTERN = value { ... }`.
    fn parse_while_let_statement(&mut self) -> Result<Node<'py>, Failure> {
        self.take()?; // `let`
        let patterns = self.match_patterns()?;
        self.reject_let_binding(&patterns, "while")?;
        let items = patterns.extract::<Vec<Bound<'py, PyAny>>>()?;
        for pattern in &items {
            if self.field_str(pattern, "pattern_kind")?.as_deref() == Some("wildcard") {
                return Err(Failure::Error(
                    "while let requires a refutable pattern; a wildcard arm never ends the loop"
                        .to_string(),
                ));
            }
        }
        self.expect("=")?;
        let value = self.expr()?;
        let body = self.parse_block(false)?;
        let cond = self.pattern_test_expr(patterns, value)?;
        let node = self.node("while")?;
        node.set_item("cond", cond)?;
        node.set_item("body", body)?;
        Ok(node)
    }

    fn match_patterns(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        match parse_match_pattern_at(self.py, self.toks, self.i) {
            Ok(Some((patterns, next_index))) => {
                self.i = next_index;
                Ok(patterns)
            }
            Ok(None) => Err(Failure::Fallback),
            Err(error) => Err(error),
        }
    }

    fn reject_let_binding(
        &self,
        patterns: &Bound<'py, PyAny>,
        keyword: &str,
    ) -> Result<(), Failure> {
        let items = patterns.extract::<Vec<Bound<'py, PyAny>>>()?;
        for pattern in items {
            if self.field_str(&pattern, "pattern_kind")?.as_deref() == Some("binding") {
                return Err(Failure::Error(format!(
                    "{keyword} let requires a refutable pattern (literal, range, or enum variant); use a plain `let` declaration for a binding"
                )));
            }
        }
        Ok(())
    }

    /// `_pattern_test_expr`: the `bool` match that decides whether a `let`
    /// pattern applies.
    fn pattern_test_expr(
        &self,
        patterns: Bound<'py, PyAny>,
        value: Bound<'py, PyAny>,
    ) -> Result<Node<'py>, Failure> {
        let matched = PyDict::new(self.py);
        matched.set_item("patterns", patterns)?;
        matched.set_item("guard", self.py.None())?;
        matched.set_item("value", self.bool_node(true)?)?;
        let wildcard = PyDict::new(self.py);
        wildcard.set_item("pattern_kind", "wildcard")?;
        let wildcards = PyList::empty(self.py);
        wildcards.append(wildcard)?;
        let other = PyDict::new(self.py);
        other.set_item("patterns", wildcards)?;
        other.set_item("guard", self.py.None())?;
        other.set_item("value", self.bool_node(false)?)?;
        let arms = PyList::empty(self.py);
        arms.append(matched)?;
        arms.append(other)?;
        let node = self.node("match")?;
        node.set_item("value", value)?;
        node.set_item("arms", arms)?;
        Ok(node)
    }

    fn parse_labeled_loop(&mut self) -> Result<Node<'py>, Failure> {
        let label = self.take()?.1.clone();
        self.expect(":")?;
        let statement = if self.at("while") {
            self.take()?;
            if self.at("let") {
                self.parse_while_let_statement()?
            } else {
                let cond = self.parse_if_condition()?;
                let body = self.parse_block(false)?;
                let node = self.node("while")?;
                node.set_item("cond", cond)?;
                node.set_item("body", body)?;
                node
            }
        } else if self.at("for") {
            self.parse_for()?
        } else if self.at("loop") {
            self.take()?;
            let body = self.parse_block(false)?;
            let node = self.node("while")?;
            node.set_item("cond", self.bool_node(true)?)?;
            node.set_item("body", body)?;
            node
        } else {
            let token = self.tok();
            return Err(located(
                token,
                "loop labels can only be applied to while, for, or loop",
            ));
        };
        statement.set_item("label", label.chars().skip(1).collect::<String>())?;
        Ok(statement)
    }

    fn parse_for(&mut self) -> Result<Node<'py>, Failure> {
        self.expect("for")?;
        let parenthesized = self.at("(");
        if parenthesized {
            self.take()?;
        }

        // Indexed range loop: for index, item in array { ... }
        if !parenthesized && self.kind() == "ID" && self.peek_value() == "," {
            let index_name = self.ident()?;
            self.expect(",")?;
            let name = self.ident()?;
            if index_name == "_" || name == "_" {
                return Err(Failure::Error(
                    "indexed for-in bindings must be named; discard an unused result with a separate declaration"
                        .to_string(),
                ));
            }
            if index_name == name {
                return Err(Failure::Error(
                    "indexed for-in requires two distinct binding names".to_string(),
                ));
            }
            self.expect("in")?;
            let iterable = self.expr()?;
            let body = self.parse_block(false)?;
            let node = self.node("for_in")?;
            node.set_item("name", name)?;
            node.set_item("iterable", iterable)?;
            node.set_item("index_name", index_name)?;
            node.set_item("user_index", true)?;
            node.set_item("inclusive_name", self.py.None())?;
            node.set_item("body", body)?;
            return Ok(node);
        }

        // Go-style range loop: for item in array { ... }
        if !parenthesized && self.kind() == "ID" && self.peek_value() == "in" {
            self.loop_id += 1;
            let loop_id = self.loop_id;
            let source_name = self.ident()?;
            let discard = source_name == "_";
            let name = if discard {
                format!("__protea_for_item_{loop_id}")
            } else {
                source_name
            };
            self.expect("in")?;
            let iterable = self.expr()?;
            let body = self.parse_block(false)?;
            let node = self.node("for_in")?;
            node.set_item("name", name)?;
            node.set_item("discard", discard)?;
            node.set_item("iterable", iterable)?;
            node.set_item("index_name", format!("__protea_for_index_{loop_id}"))?;
            node.set_item(
                "inclusive_name",
                format!("__protea_for_inclusive_{loop_id}"),
            )?;
            node.set_item("body", body)?;
            return Ok(node);
        }

        // Three-clause loop: for init1, init2; condition; post1, post2 { ... }
        let init: Vec<Bound<'py, PyAny>>;
        if self.at(";") {
            init = Vec::new();
            self.take()?;
        } else if self.at("{") {
            if parenthesized {
                self.expect(")")?;
            }
            let body = self.parse_block(false)?;
            let node = self.node("while")?;
            node.set_item("cond", self.bool_node(true)?)?;
            node.set_item("body", body)?;
            return Ok(node);
        } else {
            let mut items = vec![self.parse_for_init_item()?];
            while self.at(",") {
                self.take()?;
                items.push(self.parse_for_init_item()?);
            }
            if !self.at(";") {
                // A single expression without semicolons is Go's condition-only for.
                if parenthesized {
                    self.expect(")")?;
                }
                let single_expr =
                    items.len() == 1 && self.kind_of(&items[0])?.as_deref() == Some("expr");
                if !single_expr {
                    let token = self.tok();
                    return Err(located(token, "expected ';' after for-loop initializer"));
                }
                let cond = self.get(&items[0], "value")?.ok_or(Failure::Fallback)?;
                let body = self.parse_block(false)?;
                let node = self.node("while")?;
                node.set_item("cond", cond)?;
                node.set_item("body", body)?;
                return Ok(node);
            }
            self.take()?;
            init = items;
        }

        let cond = if self.at(";") {
            // Go-style empty condition: `for init; ; post` loops forever.
            self.take()?;
            self.bool_node(true)?.into_any()
        } else {
            let cond = self.expr()?;
            self.expect(";")?;
            cond
        };
        let mut post: Vec<Bound<'py, PyAny>> = Vec::new();
        let at_body = if parenthesized {
            self.at(")")
        } else {
            self.at("{")
        };
        if !at_body {
            post.push(self.parse_header_action()?);
            while self.at(",") {
                self.take()?;
                post.push(self.parse_header_action()?);
            }
        }
        if parenthesized {
            self.expect(")")?;
        }
        let body = self.parse_block(false)?;
        let node = self.node("for")?;
        node.set_item("init", self.item_list(init)?)?;
        node.set_item("cond", cond)?;
        node.set_item("post", self.item_list(post)?)?;
        node.set_item("body", body)?;
        Ok(node)
    }

    fn parse_for_init_item(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        if self.at("var") || self.at("let") {
            return Ok(self.parse_var_decl(false, true)?.into_any());
        }
        // `name = expression` introduces a mutable, inferred loop initializer
        // unless semantic name resolution finds an existing binding to assign.
        if self.kind() == "ID" && self.peek_value() == "=" {
            let name = self.ident()?;
            self.expect("=")?;
            let init = self.expr()?;
            let node = self.node("for_init_candidate")?;
            node.set_item("name", name)?;
            node.set_item("init", init)?;
            return Ok(node.into_any());
        }
        self.parse_header_action()
    }

    fn parse_header_action(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        let expr = self.expr()?;
        if ASSIGN_OPS.contains(&self.value()) {
            let op = self.take()?.1.clone();
            let value = self.expr()?;
            return Ok(self.make_assignment(expr, &op, value)?.into_any());
        }
        Ok(self.expr_node(expr)?.into_any())
    }

    // --- Type and enum declarations (phase 4) ------------------------------

    fn struct_name(&self, name: &str) -> Result<bool, Failure> {
        let Some(names) = self.struct_names else {
            return Err(Failure::Fallback);
        };
        let Ok(set) = names.bind(self.py).cast::<PySet>() else {
            return Err(Failure::Fallback);
        };
        Ok(set.contains(name)?)
    }

    fn add_struct_name(&self, name: &str) -> Result<(), Failure> {
        let Some(names) = self.struct_names else {
            return Err(Failure::Fallback);
        };
        let Ok(set) = names.bind(self.py).cast::<PySet>() else {
            return Err(Failure::Fallback);
        };
        set.add(name)?;
        Ok(())
    }

    /// `_parse_type_alias_target`: the right-hand side of `type N = ...;`.
    fn parse_type_alias_target(&mut self) -> Result<Bound<'py, PyAny>, Failure> {
        if !self.at("(") {
            return self.parse_type();
        }
        self.take()?;
        let mut items = vec![self.parse_type()?];
        while self.at(",") {
            self.take()?;
            items.push(self.parse_type()?);
        }
        self.expect(")")?;
        if items.len() < 2 {
            return Err(Failure::Error(
                "a tuple type alias needs at least two values".to_string(),
            ));
        }
        let tuple = PyTuple::new(self.py, items)?;
        let class = self
            .py
            .import("protea.typesys")?
            .getattr("MultiReturnType")?;
        Ok(class.call1((tuple,))?)
    }

    /// `parse_type_decl`: `type Name { ... }` or the alias form.
    fn parse_type_decl(&mut self) -> Result<Node<'py>, Failure> {
        self.expect("type")?;
        let name = self.ident()?;
        if self.struct_name(&name)? {
            return Err(Failure::Error(format!("duplicate type declaration {name}")));
        }
        self.add_struct_name(&name)?;
        if self.at("=") {
            self.take()?;
            let target = self.parse_type_alias_target()?;
            self.optional_semicolon()?;
            let node = PyDict::new(self.py);
            node.set_item("name", name)?;
            node.set_item("alias", target)?;
            return Ok(node);
        }
        self.expect("{")?;
        let mut fields: Vec<(String, Bound<'py, PyAny>)> = Vec::new();
        let visibilities = PyDict::new(self.py);
        let mut seen: Vec<String> = Vec::new();
        while !self.at("}") {
            let mut visibility = "priv";
            if self.at("pub") {
                visibility = "pub";
                self.take()?;
            } else if self.at("prot") {
                visibility = "prot";
                self.take()?;
            }
            if visibility != "priv" && self.at("{") {
                self.take()?;
                while !self.at("}") {
                    let (field_name, field_type) = self.parse_type_field(&name, &mut seen)?;
                    fields.push((field_name.clone(), field_type));
                    visibilities.set_item(field_name, visibility)?;
                    if self.at(",") || self.at(";") {
                        self.take()?;
                    } else if !self.at("}") {
                        let token = self.tok();
                        return Err(located(token, "expected ',' or '}' after type field"));
                    }
                }
                self.expect("}")?;
                if self.at(",") || self.at(";") {
                    self.take()?;
                } else if !self.at("}") {
                    let token = self.tok();
                    return Err(located(token, "expected ',' or '}' after visibility group"));
                }
                continue;
            }
            let (field_name, field_type) = self.parse_type_field(&name, &mut seen)?;
            fields.push((field_name.clone(), field_type));
            visibilities.set_item(field_name, visibility)?;
            if self.at(",") || self.at(";") {
                self.take()?;
            } else if !self.at("}") {
                let token = self.tok();
                return Err(located(token, "expected ',' or '}' after type field"));
            }
        }
        self.expect("}")?;
        if fields.is_empty() {
            return Err(Failure::Error(format!(
                "type {name} must contain at least one field"
            )));
        }
        let pairs = PyList::empty(self.py);
        for (field_name, field_type) in &fields {
            let key: Bound<'py, PyAny> = PyString::new(self.py, field_name).into_any();
            pairs.append(PyTuple::new(self.py, vec![key, field_type.clone()])?)?;
        }
        let node = PyDict::new(self.py);
        node.set_item("name", name)?;
        node.set_item("fields", pairs)?;
        node.set_item("field_visibilities", visibilities)?;
        node.set_item("path", self.path)?;
        Ok(node)
    }

    /// One field of a type declaration: `name: Type`.
    fn parse_type_field(
        &mut self,
        owner: &str,
        seen: &mut Vec<String>,
    ) -> Result<(String, Bound<'py, PyAny>), Failure> {
        let field_name = self.ident()?;
        if seen.contains(&field_name) {
            return Err(Failure::Error(format!(
                "type {owner}: duplicate field {}",
                self.repr(&field_name)?
            )));
        }
        seen.push(field_name.clone());
        self.expect(":")?;
        let field_type = self.parse_type()?;
        if self.is_void(&field_type) {
            return Err(Failure::Error(format!(
                "type {owner}: fields cannot have type void"
            )));
        }
        Ok((field_name, field_type))
    }

    /// `parse_enum_decl`: a fieldless `enum Name { A, B }`.
    fn parse_enum_decl(&mut self) -> Result<Node<'py>, Failure> {
        self.expect("enum")?;
        let name = self.ident()?;
        self.expect("{")?;
        let mut variants: Vec<String> = Vec::new();
        while !self.at("}") {
            let variant = self.ident()?;
            if variants.contains(&variant) {
                return Err(Failure::Error(format!(
                    "enum {name}: duplicate variant {}",
                    self.repr(&variant)?
                )));
            }
            if self.at("(") || self.at("{") {
                return Err(Failure::Error(
                    "enum payload variants are not implemented yet; use fieldless enum variants"
                        .to_string(),
                ));
            }
            variants.push(variant);
            if self.at(",") || self.at(";") {
                self.take()?;
            } else if !self.at("}") {
                let token = self.tok();
                return Err(located(token, "expected ',' or '}' after enum variant"));
            }
        }
        self.expect("}")?;
        if variants.is_empty() {
            return Err(Failure::Error(format!(
                "enum {name} must contain at least one variant"
            )));
        }
        let node = PyDict::new(self.py);
        node.set_item("name", name)?;
        node.set_item("variants", self.item_list(strings(self.py, &variants)?)?)?;
        Ok(node)
    }

    /// `parse_iface_decl`: an interface with method signatures.
    fn parse_iface_decl(&mut self) -> Result<Node<'py>, Failure> {
        self.expect("iface")?;
        let name = self.ident()?;
        self.expect("{")?;
        let mut methods: Vec<Bound<'py, PyDict>> = Vec::new();
        while !self.at("}") {
            let mut visibility = "priv";
            if self.at("pub") {
                visibility = "pub";
                self.take()?;
            } else if self.at("prot") {
                visibility = "prot";
                self.take()?;
            }
            let method = self.parse_function_decl(
                visibility == "pub",
                visibility == "prot",
                None,
                None,
                true,
                false,
                false,
                &[],
                None,
            )?;
            methods.push(method);
        }
        self.expect("}")?;
        let node = PyDict::new(self.py);
        node.set_item("name", name)?;
        let list = PyList::empty(self.py);
        for method in methods {
            list.append(method.into_any())?;
        }
        node.set_item("methods", list)?;
        Ok(node)
    }

    /// `parse_trait_block`: an `impl`/`class` block of methods.
    fn parse_trait_block(&mut self, class_visibility: &str) -> Result<Node<'py>, Failure> {
        if self.at("class") {
            self.take()?;
        } else {
            self.expect("class")?;
        }
        let target_type = self.parse_type()?;
        let mut trait_name: Option<String> = None;
        if self.at(":") {
            self.take()?;
            trait_name = Some(self.ident()?);
        }
        let typesys = self.py.import("protea.typesys")?;
        let owner_name: String = typesys
            .getattr("type_name")?
            .call1((target_type.clone(),))?
            .extract()?;
        let owner_symbol = trait_owner_symbol(&owner_name);
        self.expect("{")?;
        let mut methods: Vec<Bound<'py, PyDict>> = Vec::new();
        while !self.at("}") {
            let (attributes, method_enabled) = self.parse_function_attributes()?;
            let generated_before = self.generated_len()?;
            let mut visibility = "priv";
            if self.at("pub") {
                visibility = "pub";
                self.take()?;
            } else if self.at("prot") {
                visibility = "prot";
                self.take()?;
            }
            let keyword_noinline = self.at("noinline");
            let keyword_inline = self.at("inline");
            if keyword_noinline || keyword_inline {
                self.take()?;
            }
            let attribute_inline = attributes
                .iter()
                .any(|item| item == "inline" || item == "inline(always)");
            let attribute_noinline = attributes
                .iter()
                .any(|item| item == "noinline" || item == "inline(never)");
            let noinline = keyword_noinline || attribute_noinline;
            let inline = keyword_inline || attribute_inline;
            if noinline && inline {
                return Err(Failure::Error(
                    "a function cannot be both inline and noinline".to_string(),
                ));
            }
            let attribute_refs: Vec<String> = attributes.clone();
            let method = self.parse_function_decl(
                visibility == "pub",
                visibility == "prot",
                Some(&owner_name),
                trait_name.as_deref(),
                false,
                noinline,
                inline,
                &attribute_refs,
                None,
            )?;
            let source_name: String = method.get_item("source_name")?.unwrap().extract()?;
            method.set_item("visibility", visibility)?;
            method.set_item("class_visibility", class_visibility)?;
            method.set_item("name", format!("{owner_symbol}__{source_name}"))?;
            if method_enabled {
                methods.push(method);
            } else {
                self.truncate_generated(generated_before)?;
            }
        }
        self.expect("}")?;
        let node = PyDict::new(self.py);
        node.set_item("trait", trait_name)?;
        node.set_item("target", target_type)?;
        let list = PyList::empty(self.py);
        for method in methods {
            list.append(method.into_any())?;
        }
        node.set_item("methods", list)?;
        node.set_item("visibility", class_visibility)?;
        Ok(node)
    }

    // --- Item attributes (phase 4) -----------------------------------------

    /// `_parse_function_attribute`: one marker attribute, canonical spelling.
    fn parse_function_attribute(
        &self,
        name: &str,
        argument: Option<&str>,
        specs: &Bound<'py, PyDict>,
    ) -> Result<String, Failure> {
        let spec = specs.get_item(name)?;
        let mut marker = false;
        let mut values: Vec<String> = Vec::new();
        if let Some(spec) = spec {
            if let Ok(dict) = spec.cast::<PyDict>() {
                let kind = dict
                    .get_item("kind")?
                    .and_then(|value| value.extract::<String>().ok());
                marker = kind.as_deref() == Some("marker");
                if marker {
                    values = match dict.get_item("values")? {
                        Some(values) => values.extract::<Vec<String>>()?,
                        None => Vec::new(),
                    };
                }
            }
        }
        if marker {
            let Some(argument) = argument else {
                return Ok(name.to_string());
            };
            if values.iter().any(|value| value == argument) {
                return Ok(format!("{name}({argument})"));
            }
            if !values.is_empty() {
                let mut allowed: Vec<String> = Vec::new();
                for value in &values {
                    allowed.push(self.repr(value)?);
                }
                return Err(Failure::Error(format!(
                    "@{name} accepts only the optional arguments {}",
                    allowed.join(" or ")
                )));
            }
            return Err(Failure::Error(format!("@{name} does not take an argument")));
        }
        let suffix = match argument {
            Some(argument) => format!("({argument})"),
            None => String::new(),
        };
        Err(Failure::Error(format!(
            "unsupported function attribute @{name}{suffix}"
        )))
    }

    /// `_parse_spec_attribute`: the arguments of a parameterised attribute.
    fn parse_spec_attribute(
        &mut self,
        name: &str,
        spec: &Bound<'py, PyDict>,
    ) -> Result<Bound<'py, PyDict>, Failure> {
        let args: Vec<String> = match spec.get_item("args")? {
            Some(values) => values.extract()?,
            None => Vec::new(),
        };
        let required: Vec<String> = match spec.get_item("required")? {
            Some(values) => values.extract()?,
            None => Vec::new(),
        };
        let mut defaults: Vec<(String, String)> = Vec::new();
        if let Some(found) = spec.get_item("defaults")? {
            if let Ok(found) = found.cast::<PyDict>() {
                for (key, value) in found.iter() {
                    let key: String = key.extract()?;
                    if args.contains(&key) {
                        defaults.push((key, value.str()?.to_string_lossy().into_owned()));
                    }
                }
            }
        }
        let positional = match spec.get_item("positional")? {
            Some(value) => value.is_truthy()?,
            None => false,
        };
        let default_of = |key: &str| {
            defaults
                .iter()
                .find(|(name, _)| name == key)
                .map(|(_, value)| value.clone())
        };
        self.expect("(")?;
        let mut fields: Vec<(String, String)> = Vec::new();
        if positional && self.kind() == "STRING" {
            let mut values: Vec<String> = Vec::new();
            loop {
                let value_token = self.take()?;
                if value_token.0 != "STRING" {
                    return Err(located(
                        value_token,
                        &format!("@{name} positional arguments must be string literals"),
                    ));
                }
                match decode_string_literal(self.py, &value_token.1)? {
                    Some(value) => values.push(value),
                    None => return Err(Failure::Fallback),
                }
                if !self.at(",") {
                    break;
                }
                self.take()?;
                if self.at(")") {
                    break;
                }
                if self.kind() != "STRING" {
                    return Err(Failure::Error(format!(
                        "@{name} cannot mix positional and named arguments"
                    )));
                }
            }
            if values.len() > args.len() {
                let mut expected: Vec<String> = Vec::new();
                for item in &args {
                    expected.push(self.repr(item)?);
                }
                return Err(Failure::Error(format!(
                    "@{name} accepts at most {} positional arguments; expected {}",
                    args.len(),
                    expected.join(", ")
                )));
            }
            let offset = args.len() - values.len();
            for (index, value) in values.iter().enumerate() {
                fields.push((args[offset + index].clone(), value.clone()));
            }
            let mut missing: Vec<String> = Vec::new();
            for key in args.iter().take(offset) {
                if default_of(key).is_none() {
                    missing.push(key.clone());
                }
            }
            if !missing.is_empty() {
                let mut listed: Vec<String> = Vec::new();
                for key in &missing {
                    listed.push(format!("{key}: \"...\""));
                }
                return Err(Failure::Error(format!(
                    "@{name}(...) requires {}",
                    listed.join(" and ")
                )));
            }
            for key in args.iter().take(offset) {
                fields.push((key.clone(), default_of(key).expect("checked default")));
            }
        } else {
            while !self.at(")") {
                let key = self.ident()?;
                if !args.contains(&key) {
                    let mut expected: Vec<String> = Vec::new();
                    for item in &args {
                        expected.push(self.repr(item)?);
                    }
                    return Err(Failure::Error(format!(
                        "unknown @{name} key {}; expected {}",
                        self.repr(&key)?,
                        expected.join(", ")
                    )));
                }
                if fields.iter().any(|(found, _)| *found == key) {
                    return Err(Failure::Error(format!(
                        "duplicate @{name} key {}",
                        self.repr(&key)?
                    )));
                }
                self.expect(":")?;
                let value_token = self.take()?;
                if value_token.0 != "STRING" {
                    return Err(located(
                        value_token,
                        &format!("@{name} {key} must be a string literal"),
                    ));
                }
                let Some(value) = decode_string_literal(self.py, &value_token.1)? else {
                    return Err(Failure::Fallback);
                };
                fields.push((key, value));
                if self.at(",") {
                    self.take()?;
                    if self.at(")") {
                        break;
                    }
                } else {
                    break;
                }
            }
        }
        self.expect(")")?;
        for key in &args {
            if !fields.iter().any(|(found, _)| found == key) {
                if let Some(value) = default_of(key) {
                    fields.push((key.clone(), value));
                }
            }
        }
        let mut missing: Vec<String> = Vec::new();
        for key in &required {
            if !fields.iter().any(|(found, _)| found == key) {
                missing.push(key.clone());
            }
        }
        if !missing.is_empty() {
            let mut listed: Vec<String> = Vec::new();
            for key in &missing {
                listed.push(format!("{key}: \"...\""));
            }
            return Err(Failure::Error(format!(
                "@{name}(...) requires {}",
                listed.join(" and ")
            )));
        }
        // The keys come back in the declared order, not in source order.
        let mut ordered: Vec<(String, String)> = Vec::new();
        for key in &args {
            if let Some((_, value)) = fields.iter().find(|(found, _)| found == key) {
                ordered.push((key.clone(), value.clone()));
            }
        }
        for (key, value) in &ordered {
            let invalid = value.is_empty()
                || value.chars().any(|ch| {
                    let code = ch as u32;
                    !(33..=126).contains(&code) || ch == '"' || ch == '\\'
                });
            if invalid {
                return Err(Failure::Error(format!(
                    "@{name} {key} must be non-empty printable ASCII without quotes or backslashes"
                )));
            }
        }
        if let Some(constraints) = spec.get_item("constraints")? {
            if let Ok(constraints) = constraints.cast::<PyDict>() {
                for (key, rule) in constraints.iter() {
                    let key: String = key.extract()?;
                    let Some((_, value)) = ordered.iter().find(|(found, _)| *found == key) else {
                        continue;
                    };
                    let Ok(rule) = rule.cast::<PyDict>() else {
                        continue;
                    };
                    if let Some(prefix) = rule.get_item("prefix")? {
                        if !prefix.is_none() {
                            let prefix: String = prefix.extract()?;
                            if !value.starts_with(&prefix) {
                                return Err(Failure::Error(format!(
                                    "@{name} {key} must start with \"{prefix}\""
                                )));
                            }
                        }
                    }
                }
            }
        }
        let result = PyDict::new(self.py);
        for (key, value) in ordered {
            result.set_item(key, value)?;
        }
        Ok(result)
    }

    /// `_parse_item_attributes`: the attributes of a top-level item.
    fn parse_item_attributes(
        &mut self,
    ) -> Result<(Vec<String>, bool, bool, Vec<String>, Bound<'py, PyDict>), Failure> {
        let specs = self.attribute_specs()?;
        let cfg = self.cfg_data()?;
        let mut attributes: Vec<String> = Vec::new();
        let mut enabled = true;
        let mut repr_c = false;
        let mut derives: Vec<String> = Vec::new();
        let attribute_data = PyDict::new(self.py);
        while self.kind() == "ATTRIBUTE_AT" {
            self.take()?;
            let name = self.ident()?;
            if name == "cfg" {
                self.expect("(")?;
                let value = self.parse_cfg_expression(&cfg)?;
                enabled = value && enabled;
                self.expect(")")?;
                continue;
            }
            let spec = specs.get_item(&name)?;
            let mut parameterized = false;
            if let Some(spec) = &spec {
                if let Ok(dict) = spec.cast::<PyDict>() {
                    parameterized = dict
                        .get_item("kind")?
                        .and_then(|value| value.extract::<String>().ok())
                        .as_deref()
                        == Some("parameterized");
                }
            }
            if parameterized {
                if attribute_data.contains(&name)? {
                    return Err(Failure::Error(format!("duplicate @{name}(...) attribute")));
                }
                let spec = spec.expect("parameterized spec");
                let values = self.parse_spec_attribute(&name, spec.cast().expect("dict"))?;
                attribute_data.set_item(&name, &values)?;
                let mut rendered = format!("{name}(");
                let mut parts: Vec<String> = Vec::new();
                for (key, value) in values.iter() {
                    let key: String = key.extract()?;
                    let value: String = value.extract()?;
                    parts.push(format!("{key}: {}", crate::jsontext::json_quote(&value)));
                }
                rendered.push_str(&parts.join(", "));
                rendered.push(')');
                attributes.push(rendered);
                continue;
            }
            if name == "derive" {
                self.expect("(")?;
                if self.at(")") {
                    return Err(Failure::Error(
                        "@derive(...) requires at least one derive name".to_string(),
                    ));
                }
                loop {
                    derives.push(self.ident()?);
                    if self.at(",") {
                        self.take()?;
                        if self.at(")") {
                            break;
                        }
                        continue;
                    }
                    break;
                }
                self.expect(")")?;
                continue;
            }
            if name == "repr" {
                if repr_c {
                    return Err(Failure::Error("duplicate @repr(C) attribute".to_string()));
                }
                self.expect("(")?;
                self.expect("C")?;
                self.expect(")")?;
                repr_c = true;
                continue;
            }
            let mut argument: Option<String> = None;
            if self.at("(") {
                self.take()?;
                argument = Some(self.ident()?);
                self.expect(")")?;
            }
            let attribute = self.parse_function_attribute(&name, argument.as_deref(), &specs)?;
            if attributes.contains(&attribute) {
                let repeatable = match &spec {
                    Some(spec) => match spec.cast::<PyDict>() {
                        Ok(dict) => match dict.get_item("repeatable")? {
                            Some(value) => value.is_truthy()?,
                            None => false,
                        },
                        Err(_) => false,
                    },
                    None => false,
                };
                if repeatable {
                    continue;
                }
                return Err(Failure::Error(format!(
                    "duplicate function attribute #{attribute}"
                )));
            }
            attributes.push(attribute);
        }
        Ok((attributes, enabled, repr_c, derives, attribute_data))
    }

    /// `_parse_function_attributes`: the attributes of a function item.
    fn parse_function_attributes(&mut self) -> Result<(Vec<String>, bool), Failure> {
        let specs = self.attribute_specs()?;
        let cfg = self.cfg_data()?;
        let mut attributes: Vec<String> = Vec::new();
        let mut enabled = true;
        while self.kind() == "ATTRIBUTE_AT" {
            self.take()?;
            let name = self.ident()?;
            if name == "cfg" {
                self.expect("(")?;
                let value = self.parse_cfg_expression(&cfg)?;
                enabled = value && enabled;
                self.expect(")")?;
                continue;
            }
            let mut argument: Option<String> = None;
            if self.at("(") {
                self.take()?;
                argument = Some(self.ident()?);
                self.expect(")")?;
            }
            let attribute = self.parse_function_attribute(&name, argument.as_deref(), &specs)?;
            if attributes.contains(&attribute) {
                let repeatable = match specs.get_item(&name)? {
                    Some(spec) => match spec.cast::<PyDict>() {
                        Ok(dict) => match dict.get_item("repeatable")? {
                            Some(value) => value.is_truthy()?,
                            None => false,
                        },
                        Err(_) => false,
                    },
                    None => false,
                };
                if repeatable {
                    continue;
                }
                return Err(Failure::Error(format!(
                    "duplicate function attribute #{attribute}"
                )));
            }
            attributes.push(attribute);
        }
        Ok((attributes, enabled))
    }

    // --- Function declarations (phase 4) -----------------------------------

    /// `parse_params`: `(name: Type, ...)`, at most six.
    fn parse_params(&mut self) -> Result<Bound<'py, PyList>, Failure> {
        let params = PyList::empty(self.py);
        self.expect("(")?;
        if !self.at(")") {
            loop {
                let name = self.ident()?;
                if name == "_" {
                    return Err(Failure::Error(
                        "'_' is reserved as the blank destination in multiple assignment"
                            .to_string(),
                    ));
                }
                self.expect(":")?;
                let (tree, typ) = self.parse_type_tree()?;
                if matches!(tree, T::Array(..)) || tree.is_named("void") {
                    return Err(Failure::Error(
                        "function parameters cannot be fixed-size arrays or void; dynamic arrays are passed by handle"
                            .to_string(),
                    ));
                }
                let key: Bound<'py, PyAny> = PyString::new(self.py, &name).into_any();
                params.append(PyTuple::new(self.py, vec![key, typ])?)?;
                if !self.at(",") {
                    break;
                }
                self.take()?;
            }
        }
        self.expect(")")?;
        if params.len() > 6 {
            return Err(Failure::Error(
                "a function can have at most six declared parameters".to_string(),
            ));
        }
        Ok(params)
    }

    /// `_parse_generic_params`: `<T, U, 'a>` on a function.
    fn parse_generic_params(&mut self) -> Result<(Vec<String>, Vec<String>), Failure> {
        if !self.at("<") {
            return Ok((Vec::new(), Vec::new()));
        }
        self.take()?;
        let mut type_params: Vec<String> = Vec::new();
        let mut lifetimes: Vec<String> = Vec::new();
        while !self.at(">") {
            let token = self.tok();
            if token.0 == "LIFETIME" {
                let lifetime = self.take()?.1.chars().skip(1).collect::<String>();
                if lifetimes.contains(&lifetime) {
                    return Err(Failure::Error(format!(
                        "duplicate lifetime parameter {}",
                        self.repr(&lifetime)?
                    )));
                }
                lifetimes.push(lifetime);
            } else if token.0 == "ID" {
                let name = self.take()?.1.clone();
                if type_params.contains(&name) {
                    return Err(Failure::Error(format!(
                        "duplicate type parameter {}",
                        self.repr(&name)?
                    )));
                }
                type_params.push(name);
            } else {
                return Err(located(token, "expected a type or lifetime parameter"));
            }
            if self.at(",") {
                self.take()?;
            } else if !self.at(">") {
                let token = self.tok();
                return Err(located(
                    token,
                    "expected ',' or '>' after generic parameter",
                ));
            }
        }
        self.take()?;
        Ok((type_params, lifetimes))
    }

    /// `parse_return_type`: the `-> ...` of a function, with its checks.
    fn parse_return_type(
        &mut self,
        default: Bound<'py, PyAny>,
        allow_bare_multi: bool,
    ) -> Result<Bound<'py, PyAny>, Failure> {
        if !self.at("->") {
            return Ok(default);
        }
        self.take()?;
        if self.at("(") {
            self.take()?;
            let mut items = vec![self.parse_type_tree()?];
            while self.at(",") {
                self.take()?;
                items.push(self.parse_type_tree()?);
            }
            self.expect(")")?;
            return self.multi_return_type(items);
        }
        let first = self.parse_type_tree()?;
        if allow_bare_multi && self.at(",") {
            // `-> i64, i64, i64` is shorthand for `-> (i64, i64, i64)`.
            let mut items = vec![first];
            while self.at(",") {
                self.take()?;
                items.push(self.parse_type_tree()?);
            }
            return self.multi_return_type(items);
        }
        if matches!(first.0, T::Array(..)) {
            return Err(Failure::Error(
                "functions cannot ret fixed-size arrays; dynamic arrays are returned as handles"
                    .to_string(),
            ));
        }
        Ok(first.1)
    }

    /// `_multi_return_type`: `(i64, bool, error)` and its checks.
    fn multi_return_type(
        &self,
        items: Vec<(T, Bound<'py, PyAny>)>,
    ) -> Result<Bound<'py, PyAny>, Failure> {
        let is_str_ref = |tree: &T| match tree {
            T::Ref(text, _) => text == "&str",
            _ => tree.is_named("&str"),
        };
        let error_like = |tree: &T| match tree {
            T::Nullable(inner) => inner.is_named("error"),
            _ => tree.is_named("error"),
        };
        for (tree, _) in &items {
            let forbidden = matches!(
                tree,
                T::Array(..) | T::Dynamic(..) | T::MultiReturn(..) | T::Slice(..)
            ) || tree.is_named("void")
                || is_str_ref(tree);
            if forbidden {
                return Err(Failure::Error(
                    "multiple ret values must be scalar values; &str, slices, and arrays are not supported in a multi-ret signature"
                        .to_string(),
                ));
            }
        }
        if items.iter().any(|(tree, _)| error_like(tree))
            && !items
                .last()
                .map(|(tree, _)| error_like(tree))
                .unwrap_or(false)
        {
            return Err(Failure::Error(
                "when present, error must be the final function result (Go-style convention)"
                    .to_string(),
            ));
        }
        let values: Vec<Bound<'py, PyAny>> = items.into_iter().map(|(_, value)| value).collect();
        let tuple = PyTuple::new(self.py, values)?;
        let class = self
            .py
            .import("protea.typesys")?
            .getattr("MultiReturnType")?;
        Ok(class.call1((tuple,))?)
    }

    /// `_thread_fn_error`: `thread fn` is not supported.
    fn thread_fn_error(&self, token: &TokenTuple, method: bool) -> Result<Failure, Failure> {
        let detail = if method {
            "methods cannot be thread entry points; use a free function marked `@thread_entry`"
        } else {
            "use `@thread_entry fn` for a spawn-compatible function"
        };
        let message = format!(
            "{}:{}: `thread fn` is not supported; {detail}",
            token.2, token.3
        );
        self.protea_error(message, Some("E0203"), None)
    }

    /// `_async_fn_error`: `async fn` is only valid on a free function.
    fn async_fn_error(&self, token: &TokenTuple) -> Result<Failure, Failure> {
        let message = format!(
            "{}:{}: `async fn` is only supported as a free function definition",
            token.2, token.3
        );
        self.protea_error(
            message,
            Some("E0204"),
            Some(
                "an async function runs as a coroutine on its own stack; methods and prototype declarations have no coroutine entry yet",
            ),
        )
    }

    /// A `ProteaError` with its diagnostic code, as the Python helpers build it.
    fn protea_error(
        &self,
        message: String,
        code: Option<&str>,
        hint: Option<&str>,
    ) -> Result<Failure, Failure> {
        let error_type = self.py.import("protea.errors")?.getattr("ProteaError")?;
        let kwargs = PyDict::new(self.py);
        if let Some(code) = code {
            kwargs.set_item("code", code)?;
        }
        if let Some(hint) = hint {
            kwargs.set_item("hint", hint)?;
        }
        let instance = error_type.call((message,), Some(&kwargs))?;
        Ok(Failure::Py(PyErr::from_value(instance)))
    }

    /// `_parse_function_decl`: one function or method, with its body.
    ///
    /// `attributes` and `attribute_data` arrive already parsed by the caller
    /// (`_parse_item_attributes` or the trait-block parser).
    #[allow(clippy::too_many_arguments)]
    fn parse_function_decl(
        &mut self,
        public: bool,
        protected: bool,
        method_owner: Option<&str>,
        trait_name: Option<&str>,
        declaration_only: bool,
        noinline: bool,
        inline: bool,
        attributes: &[String],
        attribute_data: Option<&Bound<'py, PyAny>>,
    ) -> Result<Node<'py>, Failure> {
        let start = self.tok().clone();
        let mut is_async = false;
        if self.at("async") {
            let token = self.take()?.clone();
            if method_owner.is_some() || declaration_only {
                return Err(self.async_fn_error(&token)?);
            }
            is_async = true;
        }
        if self.at("thread") {
            let token = self.tok().clone();
            return Err(self.thread_fn_error(&token, method_owner.is_some() || declaration_only)?);
        }
        self.expect("fn")?;

        let Some(parser) = self.parser else {
            return Err(Failure::Fallback);
        };
        let previous_f16 = crate::native_parser::parser_f16_allowed(self.py, parser)?;
        let previous_depth = crate::native_parser::parser_function_depth(self.py, parser)?;
        let f16 = attributes.iter().any(|name| name == "experimental_f16");
        crate::native_parser::set_parser_f16_allowed(self.py, parser, f16)?;
        crate::native_parser::set_parser_function_depth(self.py, parser, previous_depth + 1)?;
        let field_f16 = self.f16_allowed;
        let field_depth = self.function_depth;
        self.f16_allowed = f16;
        self.function_depth = true;
        let result = self.parse_function_body(
            public,
            protected,
            method_owner,
            trait_name,
            declaration_only,
            noinline,
            inline,
            attributes,
            attribute_data,
            is_async,
            &start,
        );
        // The flags belong to the enclosing context; restore them either way.
        crate::native_parser::set_parser_f16_allowed(self.py, parser, previous_f16)?;
        crate::native_parser::set_parser_function_depth(self.py, parser, previous_depth)?;
        self.f16_allowed = field_f16;
        self.function_depth = field_depth;
        result
    }

    #[allow(clippy::too_many_arguments)]
    fn parse_function_body(
        &mut self,
        public: bool,
        protected: bool,
        method_owner: Option<&str>,
        trait_name: Option<&str>,
        declaration_only: bool,
        noinline: bool,
        inline: bool,
        attributes: &[String],
        attribute_data: Option<&Bound<'py, PyAny>>,
        is_async: bool,
        start: &TokenTuple,
    ) -> Result<Node<'py>, Failure> {
        let source_name = self.ident()?;
        let (type_params, lifetimes) = self.parse_generic_params()?;
        let params = self.parse_params()?;
        let explicit_ret = self.at("->");
        let default_text = if declaration_only { "void" } else { "infer" };
        let default: Bound<'py, PyAny> = PyString::new(self.py, default_text).into_any();
        let ret = self.parse_return_type(default, true)?;
        let attribute_data: Bound<'py, PyAny> = match attribute_data {
            Some(data) if data.is_truthy()? => data.clone(),
            _ => PyDict::new(self.py).into_any(),
        };
        let attribute_list = self.item_list(strings(self.py, attributes)?)?;
        if declaration_only {
            self.expect(";")?;
            let node = PyDict::new(self.py);
            node.set_item("name", &source_name)?;
            node.set_item("params", params)?;
            node.set_item("ret", ret)?;
            node.set_item("lifetimes", self.item_list(strings(self.py, &lifetimes)?)?)?;
            node.set_item(
                "type_params",
                self.item_list(strings(self.py, &type_params)?)?,
            )?;
            node.set_item("declaration_only", true)?;
            node.set_item("public", public)?;
            node.set_item("protected", protected)?;
            node.set_item("explicit_ret", explicit_ret)?;
            node.set_item("line", start.2)?;
            node.set_item("col", start.3)?;
            node.set_item("path", self.path)?;
            return Ok(node);
        }
        let body = self.parse_block(true)?;
        let name = match method_owner {
            Some(owner) => format!("{owner}__{source_name}"),
            None => source_name.clone(),
        };
        let node = PyDict::new(self.py);
        node.set_item("name", name)?;
        node.set_item("source_name", source_name)?;
        node.set_item("public", public)?;
        node.set_item("protected", protected)?;
        node.set_item("params", params)?;
        node.set_item("ret", ret)?;
        node.set_item("explicit_ret", explicit_ret)?;
        node.set_item("lifetimes", self.item_list(strings(self.py, &lifetimes)?)?)?;
        node.set_item(
            "type_params",
            self.item_list(strings(self.py, &type_params)?)?,
        )?;
        node.set_item("body", body)?;
        node.set_item("is_async", is_async)?;
        node.set_item("method_owner", method_owner)?;
        node.set_item("trait_name", trait_name)?;
        node.set_item("noinline", noinline)?;
        node.set_item("inline", inline)?;
        node.set_item("attributes", attribute_list)?;
        node.set_item("attribute_data", attribute_data)?;
        node.set_item("line", start.2)?;
        node.set_item("col", start.3)?;
        node.set_item("path", self.path)?;
        Ok(node)
    }
}

/// Parse one function declaration at `index`.
///
/// Returns `(declaration, next_index)`, or None when the Python `Parser` object
/// is absent or the native attempt gave up; Python then parses it whole.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_function_decl_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
    public: bool,
    protected: bool,
    method_owner: Option<&str>,
    trait_name: Option<&str>,
    declaration_only: bool,
    noinline: bool,
    inline: bool,
    attributes: &[String],
    attribute_data: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let Some(parser_object) = parser_object else {
        return Ok(None);
    };
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let loop_id = crate::native_parser::parser_loop_id(py, parser_object)?;
    let comma_separated = crate::native_parser::parser_comma_separated(py, parser_object)?
        .unwrap_or(false);
    let attribute_data = attribute_data.map(|data| data.clone_ref(py).into_bound(py));
    let mut parser = Stmt {
        py,
        toks: tokens,
        i: index,
        path,
        parser: Some(parser_object),
        allow_tail: false,
        comma_separated,
        function_depth,
        f16_allowed,
        type_converter,
        struct_names,
        loop_id,
        saw_regex_literal: false,
    };
    let undo = lambda_state(py, parser_object)?;
    let previous_saw = crate::native_parser::parser_saw_regex_literal(py, parser_object)?;
    let result = parser.parse_function_decl(
        public,
        protected,
        method_owner,
        trait_name,
        declaration_only,
        noinline,
        inline,
        attributes,
        attribute_data.as_ref(),
    );
    match result {
        Ok(node) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            if parser.saw_regex_literal {
                crate::native_parser::set_parser_saw_regex_literal(py, parser_object, true)?;
            }
            Ok(Some((node.into_any().unbind(), parser.i)))
        }
        Err(Failure::Fallback) => {
            restore_lambda_state(py, parser_object, undo.0, undo.1)?;
            crate::native_parser::set_parser_saw_regex_literal(py, parser_object, previous_saw)?;
            crate::native_parser::set_parser_i(py, parser_object, index)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, loop_id)?;
            Ok(None)
        }
        Err(other) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Err(other)
        }
    }
}

/// Shared prologue for the one-item declaration parsers.
///
/// Handles the position, the parser state and the fallback restore, so each
/// entry point only names the grammar it parses.
#[allow(clippy::too_many_arguments)]
fn run_decl_at<'py>(
    py: Python<'py>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
    action: impl for<'a> FnOnce(&mut Stmt<'a, 'py>) -> Result<Bound<'py, PyAny>, Failure>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let Some(parser_object) = parser_object else {
        return Ok(None);
    };
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let loop_id = crate::native_parser::parser_loop_id(py, parser_object)?;
    let comma_separated = crate::native_parser::parser_comma_separated(py, parser_object)?
        .unwrap_or(false);
    let mut parser = Stmt {
        py,
        toks: tokens,
        i: index,
        path,
        parser: Some(parser_object),
        allow_tail: false,
        comma_separated,
        function_depth,
        f16_allowed,
        type_converter,
        struct_names,
        loop_id,
        saw_regex_literal: false,
    };
    let undo = lambda_state(py, parser_object)?;
    let previous_saw = crate::native_parser::parser_saw_regex_literal(py, parser_object)?;
    match action(&mut parser) {
        Ok(node) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            if parser.saw_regex_literal {
                crate::native_parser::set_parser_saw_regex_literal(py, parser_object, true)?;
            }
            Ok(Some((node.unbind(), parser.i)))
        }
        Err(Failure::Fallback) => {
            restore_lambda_state(py, parser_object, undo.0, undo.1)?;
            crate::native_parser::set_parser_saw_regex_literal(py, parser_object, previous_saw)?;
            crate::native_parser::set_parser_i(py, parser_object, index)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, loop_id)?;
            Ok(None)
        }
        Err(other) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Err(other)
        }
    }
}

/// Parse one `type` declaration at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_type_decl_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_decl_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| Ok(parser.parse_type_decl()?.into_any()),
    )
}

/// Parse one `enum` declaration at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_enum_decl_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_decl_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| Ok(parser.parse_enum_decl()?.into_any()),
    )
}

/// Parse one `iface` declaration at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_iface_decl_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_decl_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| Ok(parser.parse_iface_decl()?.into_any()),
    )
}

/// Parse one `class`/`impl` trait block at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_trait_block_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
    class_visibility: &str,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let class_visibility = class_visibility.to_string();
    run_decl_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        move |parser| Ok(parser.parse_trait_block(&class_visibility)?.into_any()),
    )
}

/// Parse the attributes of one top-level item at `index`.
///
/// Returns `((attributes, enabled, repr_c, derives, attribute_data),
/// next_index)`, or None when the Python `Parser` object is absent or the
/// native attempt gave up.
pub(crate) fn parse_item_attributes_at<'py>(
    py: Python<'py>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let Some(parser_object) = parser_object else {
        return Ok(None);
    };
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let loop_id = crate::native_parser::parser_loop_id(py, parser_object)?;
    let mut parser = Stmt {
        py,
        toks: tokens,
        i: index,
        path,
        parser: Some(parser_object),
        allow_tail: false,
        comma_separated: false,
        function_depth,
        f16_allowed,
        type_converter: None,
        struct_names: None,
        loop_id,
        saw_regex_literal: false,
    };
    let undo = lambda_state(py, parser_object)?;
    match parser.parse_item_attributes() {
        Ok((attributes, enabled, repr_c, derives, attribute_data)) => {
            let mut items: Vec<Bound<'py, PyAny>> = Vec::new();
            items.push(parser.item_list(strings(py, &attributes)?)?.into_any());
            items.push(PyBool::new(py, enabled).to_owned().into_any());
            items.push(PyBool::new(py, repr_c).to_owned().into_any());
            items.push(parser.item_list(strings(py, &derives)?)?.into_any());
            items.push(attribute_data.into_any());
            let tuple = PyTuple::new(py, items)?;
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Ok(Some((tuple.into_any().unbind(), parser.i)))
        }
        Err(Failure::Fallback) => {
            restore_lambda_state(py, parser_object, undo.0, undo.1)?;
            crate::native_parser::set_parser_i(py, parser_object, index)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, loop_id)?;
            Ok(None)
        }
        Err(other) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Err(other)
        }
    }
}

/// Parse the attributes of one function item at `index`.
///
/// Returns `((attributes, enabled), next_index)`, or None like the item form.
pub(crate) fn parse_function_attributes_at<'py>(
    py: Python<'py>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let Some(parser_object) = parser_object else {
        return Ok(None);
    };
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let loop_id = crate::native_parser::parser_loop_id(py, parser_object)?;
    let mut parser = Stmt {
        py,
        toks: tokens,
        i: index,
        path,
        parser: Some(parser_object),
        allow_tail: false,
        comma_separated: false,
        function_depth,
        f16_allowed,
        type_converter: None,
        struct_names: None,
        loop_id,
        saw_regex_literal: false,
    };
    let undo = lambda_state(py, parser_object)?;
    match parser.parse_function_attributes() {
        Ok((attributes, enabled)) => {
            let mut items: Vec<Bound<'py, PyAny>> = Vec::new();
            items.push(parser.item_list(strings(py, &attributes)?)?.into_any());
            items.push(PyBool::new(py, enabled).to_owned().into_any());
            let tuple = PyTuple::new(py, items)?;
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Ok(Some((tuple.into_any().unbind(), parser.i)))
        }
        Err(Failure::Fallback) => {
            restore_lambda_state(py, parser_object, undo.0, undo.1)?;
            crate::native_parser::set_parser_i(py, parser_object, index)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, loop_id)?;
            Ok(None)
        }
        Err(other) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Err(other)
        }
    }
}

/// A list of Python strings, for the node fields that carry names.
fn strings<'py>(py: Python<'py>, items: &[String]) -> Result<Vec<Bound<'py, PyAny>>, Failure> {
    Ok(items
        .iter()
        .map(|item| PyString::new(py, item).into_any())
        .collect())
}

/// Parse one block at `index`.
///
/// Returns `(statements, next_index)`, or None when the Python `Parser` object
/// Shared prologue for the signature helpers: `parse_params` and
/// `parse_return_type` only need the token stream and the type converter.
#[allow(clippy::too_many_arguments)]
fn run_signature_at<'py>(
    py: Python<'py>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
    action: impl for<'a> FnOnce(&mut Stmt<'a, 'py>) -> Result<Bound<'py, PyAny>, Failure>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let Some(parser_object) = parser_object else {
        return Ok(None);
    };
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let loop_id = crate::native_parser::parser_loop_id(py, parser_object)?;
    let comma_separated = crate::native_parser::parser_comma_separated(py, parser_object)?
        .unwrap_or(false);
    let mut parser = Stmt {
        py,
        toks: tokens,
        i: index,
        path,
        parser: Some(parser_object),
        allow_tail: false,
        comma_separated,
        function_depth,
        f16_allowed,
        type_converter,
        struct_names,
        loop_id,
        saw_regex_literal: false,
    };
    match action(&mut parser) {
        Ok(value) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Ok(Some((value.unbind(), parser.i)))
        }
        Err(Failure::Fallback) => {
            crate::native_parser::set_parser_i(py, parser_object, index)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, loop_id)?;
            Ok(None)
        }
        Err(other) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Err(other)
        }
    }
}

/// Parse one `(name: Type, ...)` parameter list at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_params_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_signature_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| Ok(parser.parse_params()?.into_any()),
    )
}

/// Parse one optional `-> Type` return type at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_return_type_at<'py>(
    py: Python<'py>,
    tokens: &[TokenTuple],
    index: usize,
    default: Bound<'py, PyAny>,
    allow_bare_multi: bool,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_signature_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| parser.parse_return_type(default, allow_bare_multi),
    )
}

/// Parse one optional `<T, U, 'a>` generic list at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_generic_params_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_signature_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| {
            let (type_params, lifetimes) = parser.parse_generic_params()?;
            let pair = PyTuple::new(
                parser.py,
                [
                    PyList::new(parser.py, type_params)?.into_any(),
                    PyList::new(parser.py, lifetimes)?.into_any(),
                ],
            )?;
            Ok(pair.into_any())
        },
    )
}

/// Parse one `type N = ...` right-hand side at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_type_alias_target_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_signature_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| parser.parse_type_alias_target(),
    )
}

/// Parse one `@cfg(...)` predicate at `index`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn parse_cfg_expression_at<'py>(
    py: Python<'py>,
    tokens: &[TokenTuple],
    index: usize,
    cfg: Bound<'py, PyAny>,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    run_signature_at(
        py,
        tokens,
        index,
        function_depth,
        f16_allowed,
        path,
        type_converter,
        struct_names,
        parser_object,
        |parser| {
            let value = parser.parse_cfg_expression(&cfg)?;
            Ok(PyBool::new(parser.py, value).to_owned().into_any())
        },
    )
}

/// is absent: the `var`/`let` and attribute statements still need it.
pub(crate) fn parse_block_at(
    py: Python<'_>,
    tokens: &[TokenTuple],
    index: usize,
    allow_tail: bool,
    function_depth: bool,
    f16_allowed: bool,
    path: Option<&str>,
    type_converter: Option<&Py<PyAny>>,
    struct_names: Option<&Py<PyAny>>,
    parser_object: Option<&Py<PyAny>>,
) -> Result<Option<(Py<PyAny>, usize)>, Failure> {
    let Some(parser_object) = parser_object else {
        return Ok(None);
    };
    if tokens.is_empty() || index >= tokens.len() {
        return Ok(None);
    }
    let loop_id = crate::native_parser::parser_loop_id(py, parser_object)?;
    let comma_separated = crate::native_parser::parser_comma_separated(py, parser_object)?
        .unwrap_or(false);
    let mut parser = Stmt {
        py,
        toks: tokens,
        i: index,
        path,
        parser: Some(parser_object),
        allow_tail,
        comma_separated,
        function_depth,
        f16_allowed,
        type_converter,
        struct_names,
        loop_id,
        saw_regex_literal: false,
    };
    // A fallback re-parses this whole block in Python, so the state the native
    // attempt left on the parser must go back first: the functions a lambda
    // generated and the regex flag.
    let undo = lambda_state(py, parser_object)?;
    let previous_saw = crate::native_parser::parser_saw_regex_literal(py, parser_object)?;
    let result = parser.parse_block(allow_tail);
    match result {
        Ok(body) => {
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            if parser.saw_regex_literal {
                crate::native_parser::set_parser_saw_regex_literal(py, parser_object, true)?;
            }
            Ok(Some((body.into_any().unbind(), parser.i)))
        }
        Err(Failure::Fallback) => {
            restore_lambda_state(py, parser_object, undo.0, undo.1)?;
            crate::native_parser::set_parser_saw_regex_literal(py, parser_object, previous_saw)?;
            crate::native_parser::set_parser_i(py, parser_object, index)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, loop_id)?;
            Ok(None)
        }
        Err(other) => {
            // `Parser.parse` reports an error at `Parser.i`, so sync it here too.
            crate::native_parser::set_parser_i(py, parser_object, parser.i)?;
            crate::native_parser::set_parser_loop_id(py, parser_object, parser.loop_id)?;
            Err(other)
        }
    }
}
