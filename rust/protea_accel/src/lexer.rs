//! Native tokenizer mirroring ``protea/lexer.py``.
//!
//! The Python implementation is a single regular expression with a raw-string
//! pre-pass. This module reproduces the same alternatives, in the same order,
//! as a hand-written scanner so the native path and the pure-Python fallback
//! produce identical token streams (kind, spelling, line, column).
//!
//! Error reporting is returned as a payload instead of a Python exception so
//! the caller keeps ownership of the ``ProteaError`` type and message
//! formatting (``repr`` of the offending source snippet).

use pyo3::prelude::*;

pub(crate) type TokenTuple = (String, String, u32, u32);
/// ``(error_kind, snippet, line, col)``; kind 1 means an unterminated raw string.
type LexError = (u8, String, u32, u32);

const INT_SUFFIX: &[&str] = &["u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64"];
const NUM_SUFFIX: &[&str] = &[
    "u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64", "f16", "f32", "f64",
];
const FLOAT_SUFFIX: &[&str] = &["f16", "f32", "f64"];

/// Multi-character operators in the order the Python regex tries them.
const OP_ALTS: &[&str] = &[
    "<<=", ">>>=", ">>=", "..=", "::", "->", "=>", "|>", "<|", "++", "--", "+=", "-=", "*=", "**",
    "/=", "%=", "&=", "|=", "^=", "<<", ">>>", ">>", "..", "==", "!=", "<=", ">=", "&&", "||",
];

const OP_SINGLE: &str = "{}()[],;:.+-*/%&|^~<>=!?";

#[pyfunction]
pub fn tokenize(source: &str) -> (Vec<TokenTuple>, Option<LexError>) {
    let mut lexer = Lexer::new(source);
    match lexer.run() {
        Ok(()) => (lexer.out, None),
        Err(err) => (Vec::new(), Some(err)),
    }
}

struct Lexer {
    chars: Vec<char>,
    pos: usize,
    line: u32,
    col: u32,
    out: Vec<TokenTuple>,
}

impl Lexer {
    fn new(source: &str) -> Self {
        Self {
            chars: source.chars().collect(),
            pos: 0,
            line: 1,
            col: 1,
            out: Vec::new(),
        }
    }

    fn run(&mut self) -> Result<(), LexError> {
        let len = self.chars.len();
        while self.pos < len {
            let start = self.pos;
            if let Some(end) = self.try_raw_string(start)? {
                self.pos = end;
                continue;
            }
            if self.chars[start] == '/' && regex_can_start(&self.out, &self.chars, start) {
                let (end, value) = self.try_regex_literal(start)?;
                let line = self.line;
                let col = self.col;
                self.out.push(("REGEX".to_string(), value, line, col));
                self.col += (end - start) as u32;
                self.pos = end;
                continue;
            }
            let (kind, end) = match match_token(&self.chars, start) {
                Some(found) => found,
                None => {
                    let stop = (start + 20).min(len);
                    let snippet: String = self.chars[start..stop]
                        .iter()
                        .take_while(|c| **c != '\n')
                        .collect();
                    return Err((0, snippet, self.line, self.col));
                }
            };
            if kind != "SPACE" && kind != "NEWLINE" && kind != "COMMENT" {
                let value: String = self.chars[start..end].iter().collect();
                self.out
                    .push((kind.to_string(), value, self.line, self.col));
            }
            if kind == "NEWLINE" {
                self.line += 1;
                self.col = 1;
            } else {
                self.col += (end - start) as u32;
            }
            self.pos = end;
        }
        self.out
            .push(("EOF".to_string(), "<eof>".to_string(), self.line, self.col));
        Ok(())
    }

    /// Consume a `/pattern/` literal, returning the raw source text including
    /// both slashes. A `/` inside a character class does not close it.
    fn try_regex_literal(&mut self, start: usize) -> Result<(usize, String), LexError> {
        let len = self.chars.len();
        let mut i = start + 1;
        let mut in_class = false;
        while i < len {
            let ch = self.chars[i];
            if ch == '\\' {
                i += 2;
                continue;
            }
            if ch == '\n' {
                break;
            }
            if in_class {
                if ch == ']' {
                    in_class = false;
                }
            } else if ch == '[' {
                in_class = true;
            } else if ch == '/' {
                let end = i + 1;
                let value: String = self.chars[start..end].iter().collect();
                return Ok((end, value));
            }
            i += 1;
        }
        Err((2, String::new(), self.line, self.col))
    }

    /// Consume an ``r"..."`` / ``r#"..."#`` literal. ``Ok(None)`` means the
    /// position is not a raw string and normal token matching should continue.
    fn try_raw_string(&mut self, start: usize) -> Result<Option<usize>, LexError> {
        let len = self.chars.len();
        if self.chars[start] != 'r'
            || start + 1 >= len
            || (self.chars[start + 1] != '"' && self.chars[start + 1] != '#')
        {
            return Ok(None);
        }
        let start_line = self.line;
        let start_col = self.col;
        let mut i = start + 1;
        let mut hashes = 0usize;
        while i < len && self.chars[i] == '#' {
            hashes += 1;
            i += 1;
        }
        if i >= len || self.chars[i] != '"' {
            return Ok(None);
        }
        i += 1;
        let mut close: Option<usize> = None;
        let mut j = i;
        while j < len {
            if self.chars[j] == '"' {
                let mut ok = true;
                for h in 0..hashes {
                    if j + 1 + h >= len || self.chars[j + 1 + h] != '#' {
                        ok = false;
                        break;
                    }
                }
                if ok {
                    close = Some(j + 1 + hashes);
                    break;
                }
            }
            j += 1;
        }
        let end = match close {
            Some(end) => end,
            None => return Err((1, String::new(), start_line, start_col)),
        };
        let value: String = self.chars[start..end].iter().collect();
        self.out
            .push(("STRING".to_string(), value, start_line, start_col));
        for ch in &self.chars[start..end] {
            if *ch == '\n' {
                self.line += 1;
                self.col = 1;
            } else {
                self.col += 1;
            }
        }
        Ok(Some(end))
    }
}

fn regex_can_start(out: &[TokenTuple], chars: &[char], start: usize) -> bool {
    if start + 1 < chars.len() && matches!(chars[start + 1], '/' | '=') {
        return false;
    }
    let last = match out.last() {
        Some(last) => last,
        None => return true,
    };
    let keyword = matches!(
        last.1.as_str(),
        "ret"
            | "return"
            | "let"
            | "var"
            | "if"
            | "else"
            | "while"
            | "for"
            | "in"
            | "match"
            | "case"
            | "skip"
            | "break"
            | "and"
            | "or"
            | "not"
            | "await"
    );
    match last.0.as_str() {
        "NUMBER" | "FLOAT" | "STRING" | "BYTES" | "CHAR" | "REGEX" => false,
        "ID" => keyword,
        _ => !matches!(last.1.as_str(), ")" | "]" | "}"),
    }
}

fn match_token(chars: &[char], start: usize) -> Option<(&'static str, usize)> {
    let len = chars.len();
    let c = chars[start];

    if matches!(c, ' ' | '\t' | '\r') {
        let mut i = start;
        while i < len && matches!(chars[i], ' ' | '\t' | '\r') {
            i += 1;
        }
        return Some(("SPACE", i));
    }
    if c == '\n' {
        return Some(("NEWLINE", start + 1));
    }
    if c == '@'
        && start + 1 < len
        && (chars[start + 1].is_ascii_alphabetic() || chars[start + 1] == '_')
    {
        return Some(("ATTRIBUTE_AT", start + 1));
    }
    if c == '/' && start + 1 < len && chars[start + 1] == '/' {
        let mut i = start + 2;
        while i < len && chars[i] != '\n' {
            i += 1;
        }
        return Some(("COMMENT", i));
    }
    if let Some(end) = try_float(chars, start) {
        return Some(("FLOAT", end));
    }
    if let Some(end) = try_number(chars, start) {
        return Some(("NUMBER", end));
    }
    if c == 'b' && start + 1 < len && chars[start + 1] == '"' {
        if let Some(end) = try_quoted(chars, start + 1) {
            return Some(("BYTES", end));
        }
    }
    if c == '"' {
        if let Some(end) = try_quoted(chars, start) {
            return Some(("STRING", end));
        }
    }
    if c == '\'' {
        if let Some(end) = try_lifetime(chars, start) {
            return Some(("LIFETIME", end));
        }
        if let Some(end) = try_char(chars, start) {
            return Some(("CHAR", end));
        }
    }
    if c.is_ascii_alphabetic() || c == '_' {
        let mut i = start + 1;
        while i < len && (chars[i].is_ascii_alphanumeric() || chars[i] == '_') {
            i += 1;
        }
        return Some(("ID", i));
    }
    if let Some(end) = try_op(chars, start) {
        return Some(("OP", end));
    }
    None
}

/// ``1+(?:_?1)*``-style digit run: underscores are only valid between digits.
fn scan_underscored<F: Fn(char) -> bool>(chars: &[char], start: usize, pred: F) -> usize {
    let len = chars.len();
    let mut i = start + 1;
    while i < len {
        if chars[i] == '_' && i + 1 < len && pred(chars[i + 1]) {
            i += 2;
        } else if pred(chars[i]) {
            i += 1;
        } else {
            break;
        }
    }
    i
}

/// Optional ``_(u8|u16|...)`` suffix; the first alternative that matches wins.
fn match_suffix(chars: &[char], start: usize, options: &[&str]) -> Option<usize> {
    if start >= chars.len() || chars[start] != '_' {
        return None;
    }
    for option in options {
        let mut i = start + 1;
        let mut ok = true;
        for c in option.chars() {
            if i >= chars.len() || chars[i] != c {
                ok = false;
                break;
            }
            i += 1;
        }
        if ok {
            return Some(i);
        }
    }
    None
}

fn try_exponent(chars: &[char], start: usize) -> Option<usize> {
    let len = chars.len();
    let mut i = start + 1;
    if i < len && (chars[i] == '+' || chars[i] == '-') {
        i += 1;
    }
    if i < len && chars[i].is_ascii_digit() {
        Some(scan_underscored(chars, i, |c| c.is_ascii_digit()))
    } else {
        None
    }
}

fn try_float(chars: &[char], start: usize) -> Option<usize> {
    let len = chars.len();
    if start >= len || !chars[start].is_ascii_digit() {
        return None;
    }
    let mut i = scan_underscored(chars, start, |c| c.is_ascii_digit());
    if i < len && chars[i] == '.' && i + 1 < len && chars[i + 1].is_ascii_digit() {
        i = scan_underscored(chars, i + 1, |c| c.is_ascii_digit());
        if i < len && (chars[i] == 'e' || chars[i] == 'E') {
            if let Some(end) = try_exponent(chars, i) {
                i = end;
            }
        }
    } else if i < len && (chars[i] == 'e' || chars[i] == 'E') {
        i = try_exponent(chars, i)?;
    } else {
        return None;
    }
    if let Some(end) = match_suffix(chars, i, FLOAT_SUFFIX) {
        i = end;
    }
    Some(i)
}

fn try_number(chars: &[char], start: usize) -> Option<usize> {
    let len = chars.len();
    let c = chars[start];
    if c == '0' && start + 1 < len {
        match chars[start + 1] {
            'x' | 'X' if start + 2 < len && chars[start + 2].is_ascii_hexdigit() => {
                let mut i = scan_underscored(chars, start + 2, |ch| ch.is_ascii_hexdigit());
                if let Some(end) = match_suffix(chars, i, INT_SUFFIX) {
                    i = end;
                }
                return Some(i);
            }
            'b' | 'B' if start + 2 < len && matches!(chars[start + 2], '0' | '1') => {
                let mut i = scan_underscored(chars, start + 2, |ch| ch == '0' || ch == '1');
                if let Some(end) = match_suffix(chars, i, INT_SUFFIX) {
                    i = end;
                }
                return Some(i);
            }
            'o' | 'O' if start + 2 < len && ('0'..='7').contains(&chars[start + 2]) => {
                let mut i = scan_underscored(chars, start + 2, |ch| ('0'..='7').contains(&ch));
                if let Some(end) = match_suffix(chars, i, INT_SUFFIX) {
                    i = end;
                }
                return Some(i);
            }
            _ => {}
        }
    }
    if c.is_ascii_digit() {
        let mut i = scan_underscored(chars, start, |ch| ch.is_ascii_digit());
        if let Some(end) = match_suffix(chars, i, NUM_SUFFIX) {
            i = end;
        }
        return Some(i);
    }
    None
}

/// ``"(?:\\.|[^"\\])*"`` starting at the opening quote.
fn try_quoted(chars: &[char], start: usize) -> Option<usize> {
    let len = chars.len();
    let mut i = start + 1;
    while i < len {
        let c = chars[i];
        if c == '"' {
            return Some(i + 1);
        }
        if c == '\\' {
            // ``\\.`` does not match newline: a backslash-newline escapes nothing.
            if i + 1 >= len || chars[i + 1] == '\n' {
                return None;
            }
            i += 2;
        } else {
            i += 1;
        }
    }
    None
}

/// ``'[A-Za-z_][A-Za-z0-9_]*(?!')``
///
/// The greediest identifier run backtracks one character when a quote follows
/// (``'ab'`` lexes as the lifetime ``'a`` followed by the id ``b``), matching
/// the backtracking behaviour of the Python regular expression.
fn try_lifetime(chars: &[char], start: usize) -> Option<usize> {
    let len = chars.len();
    let mut i = start + 1;
    if i >= len || !(chars[i].is_ascii_alphabetic() || chars[i] == '_') {
        return None;
    }
    i += 1;
    while i < len && (chars[i].is_ascii_alphanumeric() || chars[i] == '_') {
        i += 1;
    }
    if i < len && chars[i] == '\'' {
        return if i > start + 2 { Some(i - 1) } else { None };
    }
    Some(i)
}

/// ``'(?:\\(?:[\\'"abfnrtv0]|x..|u....|U........)|[^'\\])'``
fn try_char(chars: &[char], start: usize) -> Option<usize> {
    let len = chars.len();
    let mut i = start + 1;
    if i >= len {
        return None;
    }
    if chars[i] == '\\' {
        i += 1;
        if i >= len {
            return None;
        }
        match chars[i] {
            '\\' | '\'' | '"' | 'a' | 'b' | 'f' | 'n' | 'r' | 't' | 'v' | '0' => i += 1,
            'x' => {
                if i + 2 >= len
                    || !chars[i + 1].is_ascii_hexdigit()
                    || !chars[i + 2].is_ascii_hexdigit()
                {
                    return None;
                }
                i += 3;
            }
            'u' => {
                if i + 4 >= len {
                    return None;
                }
                for offset in 1..=4 {
                    if !chars[i + offset].is_ascii_hexdigit() {
                        return None;
                    }
                }
                i += 5;
            }
            'U' => {
                if i + 8 >= len {
                    return None;
                }
                for offset in 1..=8 {
                    if !chars[i + offset].is_ascii_hexdigit() {
                        return None;
                    }
                }
                i += 9;
            }
            _ => return None,
        }
    } else if chars[i] == '\'' {
        return None;
    } else {
        i += 1;
    }
    if i < len && chars[i] == '\'' {
        Some(i + 1)
    } else {
        None
    }
}

fn try_op(chars: &[char], start: usize) -> Option<usize> {
    let len = chars.len();
    for alt in OP_ALTS {
        let mut i = start;
        let mut ok = true;
        for c in alt.chars() {
            if i >= len || chars[i] != c {
                ok = false;
                break;
            }
            i += 1;
        }
        if ok {
            return Some(i);
        }
    }
    if OP_SINGLE.contains(chars[start]) {
        return Some(start + 1);
    }
    None
}
