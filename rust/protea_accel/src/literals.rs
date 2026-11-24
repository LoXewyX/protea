//! Literal decoding shared by the parser and the native accelerator.
//!
//! The pure-Python reference implementations live in ``protea/literals.py``.
//! Every helper here returns ``None`` for a form it does not handle natively
//! (unknown escapes, non-ASCII bytes literals, ``\N{...}``, out-of-range
//! integers, ...), which makes the caller fall back to Python and keeps the
//! two paths byte-for-byte identical.

use pyo3::prelude::*;
use pyo3::IntoPyObjectExt;

const FLOAT_SUFFIXES: &[&str] = &["f16", "f32", "f64"];
const ALL_SUFFIXES: &[&str] = &[
    "u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64", "f16", "f32", "f64",
];

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Str,
    Bytes,
}

fn split_numeric_literal(text: &str) -> (String, Option<String>) {
    for suffix in ALL_SUFFIXES {
        let marker = format!("_{}", suffix);
        if text.ends_with(&marker) {
            let cut = text.len() - marker.len();
            return (text[..cut].to_string(), Some((*suffix).to_string()));
        }
    }
    (text.to_string(), None)
}

/// ``int(digits, 0)`` for the forms a token can contain, without overflow.
fn parse_integer_digits(digits: &str) -> Option<i128> {
    let clean: String = digits.chars().filter(|c| *c != '_').collect();
    if clean.is_empty() {
        return None;
    }
    let (radix, body) = if clean.starts_with("0x") || clean.starts_with("0X") {
        (16u32, &clean[2..])
    } else if clean.starts_with("0b") || clean.starts_with("0B") {
        (2, &clean[2..])
    } else if clean.starts_with("0o") || clean.starts_with("0O") {
        (8, &clean[2..])
    } else {
        // ``int("010", 0)`` rejects leading zeros; let Python report that.
        if clean.len() > 1 && clean.starts_with('0') {
            return None;
        }
        (10, clean.as_str())
    };
    if body.is_empty() {
        return None;
    }
    let mut value: i128 = 0;
    for c in body.chars() {
        let digit = c.to_digit(radix)? as i128;
        value = value.checked_mul(radix as i128)?.checked_add(digit)?;
    }
    Some(value)
}

#[pyfunction]
pub fn parse_integer_digits_py(digits: &str) -> Option<i128> {
    parse_integer_digits(digits)
}

#[pyfunction]
pub fn decode_number(
    py: Python<'_>,
    kind: &str,
    text: &str,
) -> Option<(String, Py<PyAny>, Option<String>)> {
    let (digits, suffix) = split_numeric_literal(text);
    if kind == "NUMBER" {
        match suffix.as_deref() {
            Some(sfx) if FLOAT_SUFFIXES.contains(&sfx) => {
                let value = parse_integer_digits(&digits)?;
                let as_float = value as f64;
                if as_float.is_infinite() && value != 0 {
                    return None; // Python raises OverflowError here.
                }
                let obj = as_float.into_py_any(py).ok()?;
                Some(("float".to_string(), obj, suffix))
            }
            _ => {
                let value = parse_integer_digits(&digits)?;
                let obj = value.into_py_any(py).ok()?;
                Some(("int".to_string(), obj, suffix))
            }
        }
    } else {
        let clean: String = digits.chars().filter(|c| *c != '_').collect();
        let value: f64 = clean.parse().ok()?;
        let suffix = Some(suffix.unwrap_or_else(|| "f64".to_string()));
        let obj = value.into_py_any(py).ok()?;
        Some(("float".to_string(), obj, suffix))
    }
}

fn read_hex(chars: &[char], start: usize, count: usize) -> Option<u32> {
    let mut value: u32 = 0;
    for offset in 0..count {
        value = value * 16 + chars.get(start + offset)?.to_digit(16)?;
    }
    Some(value)
}

/// Decode a quoted body starting at ``start`` (the opening quote).
fn decode_body(chars: &[char], start: usize, quote: char, mode: Mode) -> Option<Vec<char>> {
    let mut out: Vec<char> = Vec::new();
    let mut i = start + 1;
    while i < chars.len() {
        let c = chars[i];
        if c == quote {
            return Some(out);
        }
        if c != '\\' {
            if mode == Mode::Bytes && !c.is_ascii() {
                return None;
            }
            out.push(c);
            i += 1;
            continue;
        }
        let escape = *chars.get(i + 1)?;
        match escape {
            '\\' => {
                out.push('\\');
                i += 2;
            }
            '\'' => {
                out.push('\'');
                i += 2;
            }
            '"' => {
                out.push('"');
                i += 2;
            }
            'a' => {
                out.push('\u{7}');
                i += 2;
            }
            'b' => {
                out.push('\u{8}');
                i += 2;
            }
            'f' => {
                out.push('\u{c}');
                i += 2;
            }
            'n' => {
                out.push('\n');
                i += 2;
            }
            'r' => {
                out.push('\r');
                i += 2;
            }
            't' => {
                out.push('\t');
                i += 2;
            }
            'v' => {
                out.push('\u{b}');
                i += 2;
            }
            'x' => {
                let value = read_hex(chars, i + 2, 2)?;
                out.push(char::from_u32(value)?);
                i += 4;
            }
            'u' if mode == Mode::Str => {
                let value = read_hex(chars, i + 2, 4)?;
                out.push(char::from_u32(value)?);
                i += 6;
            }
            'U' if mode == Mode::Str => {
                let value = read_hex(chars, i + 2, 8)?;
                out.push(char::from_u32(value)?);
                i += 10;
            }
            '0'..='7' => {
                let mut value = escape.to_digit(8)?;
                let mut used = 1;
                while used < 3 {
                    match chars.get(i + 1 + used) {
                        Some(d @ '0'..='7') => {
                            value = value * 8 + d.to_digit(8)?;
                            used += 1;
                        }
                        _ => break,
                    }
                }
                out.push(char::from_u32(value)?);
                i += 1 + used;
            }
            _ => return None,
        }
    }
    None
}

fn raw_string_content(chars: &[char]) -> Option<String> {
    if chars.first() != Some(&'r') {
        return None;
    }
    let mut i = 1;
    let mut hashes = 0;
    while i < chars.len() && chars[i] == '#' {
        hashes += 1;
        i += 1;
    }
    if chars.get(i) != Some(&'"') {
        return None;
    }
    i += 1;
    let marker_len = 1 + hashes;
    let mut end = None;
    let mut cursor = chars.len();
    while cursor >= i + marker_len {
        let start = cursor - marker_len;
        if chars[start] == '"' && (0..hashes).all(|h| chars[start + 1 + h] == '#') {
            end = Some(start);
            break;
        }
        cursor -= 1;
    }
    let end = end?;
    Some(chars[i..end].iter().collect())
}

#[pyfunction]
pub fn decode_string_literal(raw: &str) -> Option<String> {
    let chars: Vec<char> = raw.chars().collect();
    if chars.first() == Some(&'r') {
        return raw_string_content(&chars);
    }
    if chars.first() != Some(&'"') {
        return None;
    }
    decode_body(&chars, 0, '"', Mode::Str).map(|out| out.into_iter().collect())
}

#[pyfunction]
pub fn decode_bytes_literal(raw: &str) -> Option<Vec<u8>> {
    let chars: Vec<char> = raw.chars().collect();
    if chars.first() != Some(&'b') || chars.get(1) != Some(&'"') {
        return None;
    }
    let out = decode_body(&chars, 1, '"', Mode::Bytes)?;
    out.iter()
        .map(|c| u8::try_from(*c as u32).ok())
        .collect()
}

#[pyfunction]
pub fn decode_char_literal(raw: &str) -> Option<String> {
    let chars: Vec<char> = raw.chars().collect();
    if chars.first() != Some(&'\'') {
        return None;
    }
    decode_body(&chars, 0, '\'', Mode::Str).map(|out| out.into_iter().collect())
}

