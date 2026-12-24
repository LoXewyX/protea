//! Native type grammar, mirroring `Parser.parse_type` and `_parse_type_atom`.
//!
//! The Python parser is still the reference: this module returns a neutral
//! tree (`["array", element, count]`, `["named", "i64"]`, ...) and
//! `protea/accel.py` turns it into the `typesys` objects the compiler uses.
//! `tests/test_parser_parity.py` compares both on a list of spellings, so a
//! slice only lands when it produces the same type and the same rejection.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyList;

use crate::lexer::tokenize;

type TokenTuple = (String, String, u32, u32);

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum T {
    /// A plain type spelling: `i64`, `null`, `Node`, `AtomicI64`.
    Named(String),
    /// A spelling that is already text: pointers such as `*u8`.
    Text(String),
    /// `&T`, `&mut T` and `&str`, with the optional declared lifetime.
    Ref(String, Option<String>),
    Slice(Box<T>, bool),
    Array(Box<T>, i64),
    Dynamic(Box<T>, String),
    Nullable(Box<T>),
    Union(Vec<T>),
    Tuple(Vec<T>),
    Function(Vec<T>, Box<T>),
    MultiReturn(Vec<T>),
    Range(Box<T>),
}

const INTEGER_OR_CHAR: [&str; 9] = ["i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "char"];
const SCALAR_ELEMENTS: [&str; 14] = [
    "i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "f16", "f32", "f64", "bool", "char",
    "error",
];
const NUMERIC: [&str; 11] = [
    "i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "f16", "f32", "f64",
];
const RESERVED_ELEMENT_NAMES: [&str; 5] = ["void", "Self", "str", "null", "infer"];

impl T {
    pub(crate) fn is_named(&self, name: &str) -> bool {
        matches!(self, T::Named(value) if value == name)
    }

    fn is_str_like(&self) -> bool {
        matches!(self, T::Named(_) | T::Text(_) | T::Ref(_, _))
    }

    pub(crate) fn is_array(&self) -> bool {
        matches!(self, T::Array(_, _))
    }

    /// `type_name` for the shapes this grammar can build.
    fn display(&self) -> String {
        match self {
            T::Named(name) => name.clone(),
            T::Text(text) | T::Ref(text, _) => text.clone(),
            T::Slice(element, mutable) => {
                format!(
                    "&{}[{}]",
                    if *mutable { "mut " } else { "" },
                    element.display()
                )
            }
            T::Array(_, _) => {
                let mut dimensions = Vec::new();
                let mut element = self;
                while let T::Array(inner, count) = element {
                    dimensions.push(*count);
                    element = inner;
                }
                let mut out = element.display();
                for count in dimensions {
                    out.push_str(&format!("[{count}]"));
                }
                out
            }
            T::Dynamic(element, _) => format!("{}[]", element.display()),
            T::Nullable(element) => format!("{}?", element.display()),
            T::Union(members) => members
                .iter()
                .map(T::display)
                .collect::<Vec<_>>()
                .join(" | "),
            T::Tuple(items) | T::MultiReturn(items) => {
                format!(
                    "({})",
                    items.iter().map(T::display).collect::<Vec<_>>().join(", ")
                )
            }
            T::Function(params, ret) => format!(
                "fn({}) -> {}",
                params.iter().map(T::display).collect::<Vec<_>>().join(", "),
                ret.display()
            ),
            T::Range(element) => format!("Range<{}>", element.display()),
        }
    }

    pub(crate) fn to_py(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let list = PyList::empty(py);
        match self {
            T::Named(name) => {
                list.append("named")?;
                list.append(name)?;
            }
            T::Text(text) => {
                list.append("text")?;
                list.append(text)?;
            }
            T::Ref(text, lifetime) => {
                list.append("ref")?;
                list.append(text)?;
                match lifetime {
                    Some(value) => list.append(value)?,
                    None => list.append(py.None())?,
                }
            }
            T::Slice(element, mutable) => {
                list.append("slice")?;
                list.append(element.to_py(py)?)?;
                list.append(*mutable)?;
            }
            T::Array(element, count) => {
                list.append("array")?;
                list.append(element.to_py(py)?)?;
                list.append(*count)?;
            }
            T::Dynamic(element, growth) => {
                list.append("dynamic")?;
                list.append(element.to_py(py)?)?;
                list.append(growth)?;
            }
            T::Nullable(element) => {
                list.append("nullable")?;
                list.append(element.to_py(py)?)?;
            }
            T::Union(members) => {
                list.append("union")?;
                list.append(members_to_py(py, members)?)?;
            }
            T::Tuple(items) => {
                list.append("tuple")?;
                list.append(members_to_py(py, items)?)?;
            }
            T::Function(params, ret) => {
                list.append("function")?;
                list.append(members_to_py(py, params)?)?;
                list.append(ret.to_py(py)?)?;
            }
            T::MultiReturn(items) => {
                list.append("multi")?;
                list.append(members_to_py(py, items)?)?;
            }
            T::Range(element) => {
                list.append("range")?;
                list.append(element.to_py(py)?)?;
            }
        }
        Ok(list.into_any().unbind())
    }
}

fn members_to_py(py: Python<'_>, members: &[T]) -> PyResult<Py<PyAny>> {
    let list = PyList::empty(py);
    for member in members {
        list.append(member.to_py(py)?)?;
    }
    Ok(list.into_any().unbind())
}

fn error(line: u32, col: u32, message: &str) -> String {
    format!("{line}:{col}: {message}")
}

struct Cursor<'a> {
    toks: &'a [TokenTuple],
    i: usize,
    function_depth: bool,
    f16_allowed: bool,
}

impl<'a> Cursor<'a> {
    fn new(toks: &'a [TokenTuple], start: usize, function_depth: bool, f16_allowed: bool) -> Self {
        Self {
            toks,
            i: start.min(toks.len().saturating_sub(1)),
            function_depth,
            f16_allowed,
        }
    }

    fn tok(&self) -> &TokenTuple {
        &self.toks[self.i.min(self.toks.len() - 1)]
    }

    fn peek(&self, distance: usize) -> &TokenTuple {
        &self.toks[(self.i + distance).min(self.toks.len() - 1)]
    }

    fn value(&self) -> &str {
        &self.tok().1
    }

    fn line(&self) -> u32 {
        self.tok().2
    }

    fn col(&self) -> u32 {
        self.tok().3
    }

    fn kind(&self) -> &str {
        &self.tok().0
    }

    fn at(&self, value: &str) -> bool {
        self.value() == value
    }

    fn take(&mut self) -> TokenTuple {
        let token = self.tok().clone();
        self.i += 1;
        token
    }

    fn expect(&mut self, value: &str) -> Result<(), String> {
        if !self.at(value) {
            return Err(error(
                self.line(),
                self.col(),
                &format!("expected {value:?}, found {:?}", self.value()),
            ));
        }
        self.take();
        Ok(())
    }

    fn parse_type(&mut self) -> Result<T, String> {
        let mut result = self.parse_type_atom()?;
        loop {
            if self.at("?") {
                self.take();
                result = T::Nullable(Box::new(result));
            } else if self.at("|") && self.peek_starts_type() {
                self.take();
                let other = self.parse_type_atom()?;
                result = combine_union(result, other);
            } else {
                break;
            }
        }
        Ok(result)
    }

    fn peek_starts_type(&self) -> bool {
        let token = self.peek(1);
        matches!(token.1.as_str(), "fn" | "*" | "&" | "(" | "[") || token.0 == "ID"
    }

    fn parse_type_atom(&mut self) -> Result<T, String> {
        if self.at("fn") {
            self.take();
            self.expect("(")?;
            let mut params: Vec<T> = Vec::new();
            if !self.at(")") {
                loop {
                    params.push(self.parse_type()?);
                    if !self.at(",") {
                        break;
                    }
                    self.take();
                }
            }
            self.expect(")")?;
            let ret = self.parse_return_type(T::Named("void".to_string()), false)?;
            if params.len() > 6 {
                return Err("a function type can have at most six parameters".to_string());
            }
            if params
                .iter()
                .any(|item| item.is_array() || item.is_named("void"))
            {
                return Err("function type parameters cannot be fixed arrays or void".to_string());
            }
            return Ok(T::Function(params, Box::new(ret)));
        }

        if self.at("(") {
            self.take();
            let mut items: Vec<T> = vec![self.parse_type()?];
            while self.at(",") {
                self.take();
                items.push(self.parse_type()?);
            }
            self.expect(")")?;
            if items.is_empty() {
                return Err("a parenthesized type needs at least one member".to_string());
            }
            return Ok(if items.len() == 1 {
                items.remove(0)
            } else {
                T::Tuple(items)
            });
        }

        if self.at("*") {
            self.take();
            let inner = self.parse_type()?;
            if inner.is_array() {
                let mut leaf = &inner;
                while let T::Array(element, _) = leaf {
                    leaf = element;
                }
                if matches!(leaf, T::Dynamic(_, _)) || leaf.is_named("void") {
                    return Err("arrays of void are not supported".to_string());
                }
                return Ok(self.array_of_pointer(inner));
            }
            if matches!(inner, T::Dynamic(_, _)) || inner.is_named("void") {
                return Err("raw pointers to arrays or void are not supported".to_string());
            }
            return Ok(T::Text(format!("*{}", inner.display())));
        }

        if self.at("&") {
            self.take();
            let mut lifetime: Option<String> = None;
            if self.kind() == "LIFETIME" {
                lifetime = Some(lifetime_text(&self.take().1));
            }
            let mut mutable = false;
            if self.at("mut") {
                self.take();
                mutable = true;
            } else if self.kind() == "LIFETIME" {
                lifetime = Some(lifetime_text(&self.take().1));
            }
            if self.at("[") {
                self.take();
                let element = self.parse_type()?;
                self.expect("]")?;
                if !slice_element_allowed(&element) {
                    return Err(
                        "slices require a supported scalar or &str element type".to_string()
                    );
                }
                return Ok(T::Slice(Box::new(element), mutable));
            }
            if self.kind() != "ID" {
                return Err(error(
                    self.line(),
                    self.col(),
                    "expected a reference target type",
                ));
            }
            if self.value() == "str" && !mutable {
                self.take();
                if self.at("[") {
                    let mut dimensions: Vec<i64> = Vec::new();
                    while self.at("[") {
                        self.take();
                        if self.at("]") || self.at(">") || self.at("..") {
                            let growth = self.growth()?;
                            if !dimensions.is_empty() {
                                return Err(
                                    "dynamic arrays cannot be nested inside fixed-size array dimensions"
                                        .to_string(),
                                );
                            }
                            return Ok(T::Dynamic(Box::new(T::Named("&str".to_string())), growth));
                        }
                        let count = self.array_length()?;
                        dimensions.push(count);
                    }
                    let mut result: T = T::Ref("&str".to_string(), lifetime);
                    for count in dimensions.into_iter().rev() {
                        result = T::Array(Box::new(result), count);
                    }
                    return Ok(result);
                }
                return Ok(T::Ref("&str".to_string(), lifetime));
            }
            let inner = self.parse_type()?;
            if inner.is_array() || inner.is_named("void") || inner.display() == "&str" {
                return Err(
                    "references to fixed arrays, void, or &str are not supported".to_string(),
                );
            }
            let prefix = if mutable { "&mut " } else { "&" };
            return Ok(T::Ref(format!("{prefix}{}", inner.display()), lifetime));
        }

        if self.kind() == "ID" && self.value() == "null" {
            self.take();
            return Ok(T::Named("null".to_string()));
        }
        if self.kind() != "ID" {
            return Err(error(
                self.line(),
                self.col(),
                "expected a numeric, bool, char, error, void, type, enum, function, &str, or pointer/reference type",
            ));
        }
        let token = self.take();
        let mut base = token.1.clone();
        if base == "f16" && self.function_depth && !self.f16_allowed {
            return Err(error(
                token.2,
                token.3,
                "f16 is experimental; mark the enclosing function @experimental_f16 to opt in",
            ));
        }
        let mut qualified_atomic = false;
        if self.at("::") && self.peek(1).0 == "ID" {
            let mut parts = vec![base.clone()];
            while self.at("::") && self.peek(1).0 == "ID" {
                self.take();
                parts.push(self.take().1.clone());
            }
            let qualified = parts.join("::");
            if qualified == "std::atomic::AtomicI64" || qualified == "atomic::AtomicI64" {
                base = "AtomicI64".to_string();
                qualified_atomic = true;
            } else {
                return Err(format!("unknown qualified type `{qualified}`"));
            }
        }
        if base == "AtomicI64" && !qualified_atomic {
            return Err("AtomicI64 is not a global type; use std::atomic::AtomicI64".to_string());
        }
        if base == "Range" && self.at("<") {
            self.take();
            let element = self.parse_type()?;
            self.expect(">")?;
            if !is_integer_type(&element) {
                return Err("Range<T> requires an integer or char element type".to_string());
            }
            return Ok(T::Range(Box::new(element)));
        }

        let mut base: T = T::Named(base);
        if self.at("?") && self.peek(1).1 == "[" {
            self.take();
            base = T::Nullable(Box::new(base));
        }

        if self.at("[") {
            let mut dimensions: Vec<i64> = Vec::new();
            while self.at("[") {
                self.take();
                if self.at("]") || self.at(">") || self.at("..") {
                    let growth = self.growth()?;
                    if !dimensions.is_empty() {
                        return Err(
                            "dynamic arrays cannot be nested inside fixed-size array dimensions"
                                .to_string(),
                        );
                    }
                    let element_name = match &base {
                        T::Named(name) => name.clone(),
                        T::Nullable(inner) => inner.display(),
                        other => other.display(),
                    };
                    let named_field_element = base.is_str_like()
                        && is_identifier(&element_name)
                        && !RESERVED_ELEMENT_NAMES.contains(&element_name.as_str());
                    if !SCALAR_ELEMENTS.contains(&element_name.as_str()) && !named_field_element {
                        return Err(format!(
                            "dynamic arrays do not support elements of type `{element_name}`; use a supported scalar or named-field element type"
                        ));
                    }
                    return Ok(T::Dynamic(Box::new(base), growth));
                }
                let count = self.array_length()?;
                dimensions.push(count);
            }
            if base.is_named("void")
                || matches!(&base, T::Nullable(inner) if inner.display() == "void")
            {
                return Err("arrays of void are not supported".to_string());
            }
            let mut result = base;
            for count in dimensions.into_iter().rev() {
                result = T::Array(Box::new(result), count);
            }
            return Ok(result);
        }
        Ok(base)
    }

    fn array_length(&mut self) -> Result<i64, String> {
        let token = self.take();
        if token.0 != "NUMBER" {
            return Err(error(
                token.2,
                token.3,
                "array length must be an integer literal or empty for a dynamic array",
            ));
        }
        let count = parse_integer(&token.1).ok_or_else(|| {
            error(
                token.2,
                token.3,
                "array length must be an integer literal or empty for a dynamic array",
            )
        })?;
        self.expect("]")?;
        if !(1..=65536).contains(&count) {
            return Err(error(
                token.2,
                token.3,
                "array length must be between 1 and 65536",
            ));
        }
        Ok(count)
    }

    /// Consume the empty, grow or shrink form of a dynamic array dimension.
    fn growth(&mut self) -> Result<String, String> {
        let mut growth = "both".to_string();
        if self.at("]") {
            self.take();
        } else if self.at(">") {
            self.take();
            self.expect("..")?;
            if self.at("<") {
                self.take();
            } else {
                growth = "grow".to_string();
            }
            self.expect("]")?;
        } else {
            self.take();
            self.expect("<")?;
            self.expect("]")?;
            growth = "shrink".to_string();
        }
        Ok(growth)
    }

    fn array_of_pointer(&self, typ: T) -> T {
        match typ {
            T::Array(element, count) => T::Array(Box::new(self.array_of_pointer(*element)), count),
            other => T::Text(format!("*{}", other.display())),
        }
    }

    fn parse_return_type(&mut self, default: T, allow_bare_multi: bool) -> Result<T, String> {
        if !self.at("->") {
            return Ok(default);
        }
        self.take();
        if self.at("(") {
            self.take();
            let mut items = vec![self.parse_type()?];
            while self.at(",") {
                self.take();
                items.push(self.parse_type()?);
            }
            self.expect(")")?;
            return multi_return(items);
        }
        let typ = self.parse_type()?;
        if allow_bare_multi && self.at(",") {
            // `-> i64, i64, i64` is shorthand for `-> (i64, i64, i64)`.
            let mut items = vec![typ];
            while self.at(",") {
                self.take();
                items.push(self.parse_type()?);
            }
            return multi_return(items);
        }
        if typ.is_array() {
            return Err(
                "functions cannot ret fixed-size arrays; dynamic arrays are returned as handles"
                    .to_string(),
            );
        }
        Ok(typ)
    }
}

fn lifetime_text(spelling: &str) -> String {
    spelling.chars().skip(1).collect()
}

fn slice_element_allowed(element: &T) -> bool {
    match element {
        T::Named(name) => {
            NUMERIC.contains(&name.as_str())
                || matches!(name.as_str(), "bool" | "char" | "error" | "&str")
        }
        T::Ref(text, _) => text == "&str",
        _ => false,
    }
}

fn is_integer_type(element: &T) -> bool {
    matches!(element, T::Named(name) if INTEGER_OR_CHAR.contains(&name.as_str()))
}

fn is_identifier(name: &str) -> bool {
    let mut chars = name.chars();
    match chars.next() {
        Some(first) if first == '_' || first.is_ascii_alphabetic() => {}
        _ => return false,
    }
    chars.all(|ch| ch == '_' || ch.is_ascii_alphanumeric())
}

fn combine_union(left: T, right: T) -> T {
    let mut members: Vec<T> = match left {
        T::Union(items) => items,
        other => vec![other],
    };
    match right {
        T::Union(items) => members.extend(items),
        other => members.push(other),
    }
    let nulls = members.iter().filter(|item| item.is_named("null")).count();
    let non_nulls: Vec<T> = members
        .into_iter()
        .filter(|item| !item.is_named("null"))
        .collect();
    if non_nulls.is_empty() {
        return T::Nullable(Box::new(T::Named("null".to_string())));
    }
    if non_nulls.len() == 1 && nulls > 0 {
        let single = non_nulls.into_iter().next().expect("one member");
        return T::Nullable(Box::new(single));
    }
    if nulls > 0 {
        return T::Nullable(Box::new(T::Union(non_nulls)));
    }
    if non_nulls.len() == 1 {
        return non_nulls.into_iter().next().expect("one member");
    }
    T::Union(non_nulls)
}

fn multi_return(items: Vec<T>) -> Result<T, String> {
    for item in &items {
        if item.is_array()
            || matches!(item, T::Dynamic(_, _) | T::Slice(_, _) | T::MultiReturn(_))
            || item.is_named("void")
            || item.display() == "&str"
        {
            return Err(
                "multiple ret values must be scalar values; &str, slices, and arrays are not supported in a multi-ret signature"
                    .to_string(),
            );
        }
    }
    let error_like = |item: &T| {
        item.is_named("error") || matches!(item, T::Nullable(inner) if inner.is_named("error"))
    };
    if items.iter().any(error_like) && !items.last().map(error_like).unwrap_or(false) {
        return Err(
            "when present, error must be the final function result (Go-style convention)"
                .to_string(),
        );
    }
    Ok(T::MultiReturn(items))
}

fn parse_integer(text: &str) -> Option<i64> {
    let cleaned: String = text.chars().filter(|ch| *ch != '_').collect();
    let body = cleaned.as_str();
    let (radix, digits) =
        if let Some(rest) = body.strip_prefix("0x").or_else(|| body.strip_prefix("0X")) {
            (16i64, rest)
        } else if let Some(rest) = body.strip_prefix("0b").or_else(|| body.strip_prefix("0B")) {
            (2, rest)
        } else if let Some(rest) = body.strip_prefix("0o").or_else(|| body.strip_prefix("0O")) {
            (8, rest)
        } else {
            (10, body)
        };
    if digits.is_empty() {
        return None;
    }
    i64::from_str_radix(digits, radix as u32).ok()
}

/// Parse one type from a token slice that starts at the current position.
///
/// Returns the neutral tree and how many tokens it consumed. The slice may end
/// without the `<eof>` token (the caller passes a window); a type that needs
/// more tokens fails, and the caller retries with the full remainder.
#[pyfunction]
#[pyo3(signature = (tokens, function_depth=false, f16_allowed=false))]
pub fn parse_type_tokens(
    py: Python<'_>,
    tokens: Vec<TokenTuple>,
    function_depth: bool,
    f16_allowed: bool,
) -> PyResult<(Py<PyAny>, usize)> {
    if tokens.is_empty() {
        return Err(PyValueError::new_err(
            "1:1: expected a numeric, bool, char, error, void, type, enum, function, &str, or pointer/reference type",
        ));
    }
    let (parsed, next_index) =
        parse_type_into(&tokens, 0, function_depth, f16_allowed).map_err(PyValueError::new_err)?;
    Ok((parsed.to_py(py)?, next_index))
}

/// Parse a standalone type spelling and return the neutral tree.
#[pyfunction]
#[pyo3(signature = (source, function_depth=false, f16_allowed=false))]
pub fn parse_type(
    py: Python<'_>,
    source: &str,
    function_depth: bool,
    f16_allowed: bool,
) -> PyResult<Py<PyAny>> {
    let (tokens, failure) = tokenize(source);
    if let Some((kind, snippet, line, col)) = failure {
        let message = match kind {
            1 => "unterminated raw string".to_string(),
            2 => "unterminated regex literal".to_string(),
            _ => format!("unexpected character near {snippet:?}"),
        };
        return Err(PyValueError::new_err(error(line, col, &message)));
    }
    let mut cursor = Cursor::new(&tokens, 0, function_depth, f16_allowed);
    let parsed = cursor.parse_type().map_err(PyValueError::new_err)?;
    if !cursor.at("<eof>") {
        return Err(PyValueError::new_err(error(
            cursor.line(),
            cursor.col(),
            &format!("unexpected token after the type: {:?}", cursor.value()),
        )));
    }
    parsed.to_py(py)
}

/// Parse one type from `tokens` starting at `start`.
///
/// Returns the neutral tree and the index of the first token after the type.
/// `tokens` must be the complete token stream: the cursor never needs a window.
/// Parse an optional `-> type` at `start`, as `Parser.parse_return_type`.
///
/// Returns `None` for the tree when the tokens do not start with `->`; the
/// caller then applies its own default.
pub(crate) fn parse_return_type_into(
    tokens: &[TokenTuple],
    start: usize,
    function_depth: bool,
    f16_allowed: bool,
    allow_bare_multi: bool,
) -> Result<(Option<T>, usize), (String, usize)> {
    let mut cursor = Cursor::new(tokens, start, function_depth, f16_allowed);
    if !cursor.at("->") {
        return Ok((None, cursor.i));
    }
    match cursor.parse_return_type(T::Named("void".to_string()), allow_bare_multi) {
        Ok(parsed) => Ok((Some(parsed), cursor.i)),
        // The index lets the caller report the position the Python cursor
        // would be at, for the messages that carry no location.
        Err(message) => Err((message, cursor.i)),
    }
}

pub(crate) fn parse_type_into(
    tokens: &[TokenTuple],
    start: usize,
    function_depth: bool,
    f16_allowed: bool,
) -> Result<(T, usize), String> {
    if tokens.is_empty() {
        return Err(
            "1:1: expected a numeric, bool, char, error, void, type, enum, function, &str, or pointer/reference type"
                .to_string(),
        );
    }
    let mut cursor = Cursor::new(tokens, start, function_depth, f16_allowed);
    let parsed = cursor.parse_type()?;
    Ok((parsed, cursor.i))
}
