use pyo3::prelude::*;

#[pyfunction]
pub fn try_fold_unary(
    op: String,
    inner: &Bound<'_, PyAny>,
    type_hint: String,
) -> Option<Py<PyAny>> {
    // inner is an already-folded node dict. Returns a folded node dict or None.
    let py = inner.py();
    if !inner.is_instance_of::<pyo3::types::PyDict>() {
        return None;
    }
    let dict = inner.cast::<pyo3::types::PyDict>().ok()?;
    let kind: Option<String> = dict
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    match (op.as_str(), kind.as_deref()) {
        ("-", Some("int")) => {
            let v: i64 = dict.get_item("value").ok().flatten()?.extract().ok()?;
            let wrapped = ((-(v as i128)) as u64) as i64;
            let out = pyo3::types::PyDict::new(py);
            out.set_item("kind", "int").ok()?;
            out.set_item("value", wrapped).ok()?;
            out.set_item("_type", type_hint).ok()?;
            Some(out.into())
        }
        ("!", Some("bool")) => {
            let v: bool = dict.get_item("value").ok().flatten()?.extract().ok()?;
            let out = pyo3::types::PyDict::new(py);
            out.set_item("kind", "bool").ok()?;
            out.set_item("value", !v).ok()?;
            out.set_item("_type", "bool").ok()?;
            Some(out.into())
        }
        ("~", Some("int")) => {
            let v: i64 = dict.get_item("value").ok().flatten()?.extract().ok()?;
            let out = pyo3::types::PyDict::new(py);
            out.set_item("kind", "int").ok()?;
            out.set_item("value", !v).ok()?;
            out.set_item("_type", type_hint).ok()?;
            Some(out.into())
        }
        ("+", Some("int")) => {
            let v: i64 = dict.get_item("value").ok().flatten()?.extract().ok()?;
            let out = pyo3::types::PyDict::new(py);
            out.set_item("kind", "int").ok()?;
            out.set_item("value", v).ok()?;
            out.set_item("_type", type_hint).ok()?;
            Some(out.into())
        }
        _ => None,
    }
}

fn wrap_i64(value: i128) -> i64 {
    // Truncating to 64 bits and reinterpreting as i64 is exactly what the
    // language's wrapping arithmetic does; the cast performs both steps.
    value as i64
}

const MASK64: u128 = (1 << 64) - 1;

/// Width in bits and signedness for a scalar integer type name.
fn integer_width(typ: &str) -> (u32, bool) {
    match typ {
        "i8" => (8, true),
        "i16" => (16, true),
        "i32" => (32, true),
        "i64" => (64, true),
        "u8" => (8, false),
        "u16" => (16, false),
        "u32" => (32, false),
        "u64" => (64, false),
        "char" => (32, false),
        _ => (64, true),
    }
}

fn normalize_int(value: i128, typ: &str) -> i128 {
    let (bits, signed) = integer_width(typ);
    let mask: u128 = if bits == 128 {
        MASK64
    } else {
        (1u128 << bits) - 1
    };
    let raw = (value as u128) & mask;
    if signed && raw >= (1u128 << (bits - 1)) {
        raw as i128 - (1i128 << bits)
    } else {
        raw as i128
    }
}

#[pyfunction]
pub fn normalize_int_literal(value: i128, typ: String) -> i128 {
    normalize_int(value, &typ)
}

fn checked_quotient(a: i128, b: i128) -> i128 {
    let q = a.abs() / b.abs();
    if (a < 0) != (b < 0) {
        -q
    } else {
        q
    }
}

#[pyfunction]
pub fn fold_integer_binary(op: String, a: i128, b: i128, typ: String) -> Option<i128> {
    let (bits, signed) = integer_width(&typ);
    let a = normalize_int(a, &typ);
    let b = normalize_int(b, &typ);
    let shift_mask = (bits - 1) as i128;
    let signed_min = if signed { -(1i128 << (bits - 1)) } else { 0 };
    let value: i128 = match op.as_str() {
        "+" => a + b,
        "-" => a - b,
        "*" => a * b,
        "/" => {
            if b == 0 || (signed && a == signed_min && b == -1) {
                return None;
            }
            checked_quotient(a, b)
        }
        "%" => {
            // x86 `idiv` also faults on the signed minimum divided by -1, so
            // that case must stay at runtime to keep the controlled trap.
            if b == 0 || (signed && a == signed_min && b == -1) {
                return None;
            }
            a - checked_quotient(a, b) * b
        }
        "&" => a & b,
        "|" => a | b,
        "^" => a ^ b,
        "<<" => a << ((b & shift_mask) as u32),
        ">>" => {
            let shift = (b & shift_mask) as u32;
            if signed {
                a >> shift
            } else {
                ((a as u128 & ((1u128 << bits) - 1)) >> shift) as i128
            }
        }
        ">>>" => {
            let shift = (b & shift_mask) as u32;
            ((a as u128 & ((1u128 << bits) - 1)) >> shift) as i128
        }
        "**" => {
            // Exponentiation is an i64 operation with a non-negative exponent.
            if typ != "i64" || b < 0 {
                return None;
            }
            let mut exponent = b as u64;
            let mut base = (a as u128) & MASK64;
            let mut result: u128 = 1;
            while exponent > 0 {
                if exponent & 1 == 1 {
                    result = result.wrapping_mul(base) & MASK64;
                }
                exponent >>= 1;
                if exponent > 0 {
                    base = base.wrapping_mul(base) & MASK64;
                }
            }
            result as i128
        }
        _ => return None,
    };
    Some(normalize_int(value, &typ))
}

#[pyfunction]
pub fn compare_int_literals(
    op: String,
    a: i128,
    b: i128,
    typ_a: String,
    typ_b: String,
) -> Option<bool> {
    let a = normalize_int(a, &typ_a);
    let b = normalize_int(b, &typ_b);
    let (_, signed_a) = integer_width(&typ_a);
    let (_, signed_b) = integer_width(&typ_b);
    if !signed_a || !signed_b {
        let a = a as u128 & MASK64;
        let b = b as u128 & MASK64;
        return match op.as_str() {
            "<" => Some(a < b),
            "<=" => Some(a <= b),
            ">" => Some(a > b),
            ">=" => Some(a >= b),
            "==" => Some(a == b),
            "!=" => Some(a != b),
            _ => None,
        };
    }
    match op.as_str() {
        "<" => Some(a < b),
        "<=" => Some(a <= b),
        ">" => Some(a > b),
        ">=" => Some(a >= b),
        "==" => Some(a == b),
        "!=" => Some(a != b),
        _ => None,
    }
}

#[pyfunction]
pub fn try_fold_binary(
    op: String,
    left: &Bound<'_, PyAny>,
    right: &Bound<'_, PyAny>,
    type_hint: String,
) -> Option<Py<PyAny>> {
    let py = left.py();
    if !left.is_instance_of::<pyo3::types::PyDict>()
        || !right.is_instance_of::<pyo3::types::PyDict>()
    {
        return None;
    }
    let ld = left.cast::<pyo3::types::PyDict>().ok()?;
    let rd = right.cast::<pyo3::types::PyDict>().ok()?;
    let lk: Option<String> = ld
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    let rk: Option<String> = rd
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    let lv: Option<i64> = ld
        .get_item("value")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    let rv: Option<i64> = rd
        .get_item("value")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    let lb: Option<bool> = ld
        .get_item("value")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    let rb: Option<bool> = rd
        .get_item("value")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());

    // int op int
    if lk.as_deref() == Some("int") && rk.as_deref() == Some("int") {
        let (a, b) = (lv?, rv?);
        // Guard division overflow (MIN / -1).
        let div_overflow = a == i64::MIN && b == -1;
        // Comparisons return bool.
        match op.as_str() {
            "==" => {
                let out = pyo3::types::PyDict::new(py);
                out.set_item("kind", "bool").ok()?;
                out.set_item("value", a == b).ok()?;
                out.set_item("_type", "bool").ok()?;
                return Some(out.into());
            }
            "!=" => {
                let out = pyo3::types::PyDict::new(py);
                out.set_item("kind", "bool").ok()?;
                out.set_item("value", a != b).ok()?;
                out.set_item("_type", "bool").ok()?;
                return Some(out.into());
            }
            "<" => {
                let out = pyo3::types::PyDict::new(py);
                out.set_item("kind", "bool").ok()?;
                out.set_item("value", a < b).ok()?;
                out.set_item("_type", "bool").ok()?;
                return Some(out.into());
            }
            "<=" => {
                let out = pyo3::types::PyDict::new(py);
                out.set_item("kind", "bool").ok()?;
                out.set_item("value", a <= b).ok()?;
                out.set_item("_type", "bool").ok()?;
                return Some(out.into());
            }
            ">" => {
                let out = pyo3::types::PyDict::new(py);
                out.set_item("kind", "bool").ok()?;
                out.set_item("value", a > b).ok()?;
                out.set_item("_type", "bool").ok()?;
                return Some(out.into());
            }
            ">=" => {
                let out = pyo3::types::PyDict::new(py);
                out.set_item("kind", "bool").ok()?;
                out.set_item("value", a >= b).ok()?;
                out.set_item("_type", "bool").ok()?;
                return Some(out.into());
            }
            _ => {}
        }
        let result: Option<i64> = match op.as_str() {
            "+" => Some(wrap_i64(a as i128 + b as i128)),
            "-" => Some(wrap_i64(a as i128 - b as i128)),
            "*" => Some(wrap_i64(a as i128 * b as i128)),
            "/" => {
                if b == 0 || div_overflow {
                    None
                } else {
                    Some(wrap_i64(a as i128 / b as i128))
                }
            }
            "%" => {
                if b == 0 || div_overflow {
                    None
                } else {
                    Some(wrap_i64(a as i128 % b as i128))
                }
            }
            "&" => Some(a & b),
            "|" => Some(a | b),
            "^" => Some(a ^ b),
            "<<" => Some(wrap_i64((a as i128) << (b as u32 & 63))),
            ">>" => Some(a >> (b as u32 & 63)),
            _ => None,
        };
        if let Some(r) = result {
            let out = pyo3::types::PyDict::new(py);
            out.set_item("kind", "int").ok()?;
            out.set_item("value", r).ok()?;
            out.set_item("_type", type_hint).ok()?;
            return Some(out.into());
        }
    }
    // bool op bool
    if lk.as_deref() == Some("bool") && rk.as_deref() == Some("bool") {
        let (a, b) = (lb?, rb?);
        let result: Option<bool> = match op.as_str() {
            "&&" | "and" => Some(a && b),
            "||" | "or" => Some(a || b),
            "==" => Some(a == b),
            "!=" => Some(a != b),
            _ => None,
        };
        if let Some(r) = result {
            let out = pyo3::types::PyDict::new(py);
            out.set_item("kind", "bool").ok()?;
            out.set_item("value", r).ok()?;
            out.set_item("_type", "bool").ok()?;
            return Some(out.into());
        }
    }
    None
}

#[pyfunction]
pub fn expr_parity(node: &Bound<'_, PyAny>, parity: Vec<(String, i64)>) -> Option<i64> {
    use std::collections::HashMap;
    let pmap: HashMap<String, i64> = parity.into_iter().collect();
    fn go(node: &Bound<'_, PyAny>, pmap: &HashMap<String, i64>) -> Option<i64> {
        if !node.is_instance_of::<pyo3::types::PyDict>() {
            return None;
        }
        let dict = node.cast::<pyo3::types::PyDict>().ok()?;
        let kind: Option<String> = dict
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        match kind.as_deref() {
            Some("int") => {
                let v: Option<i64> = dict
                    .get_item("value")
                    .ok()
                    .flatten()
                    .and_then(|x| x.extract().ok());
                v.map(|x| x & 1)
            }
            Some("var") => {
                let name: Option<String> = dict
                    .get_item("name")
                    .ok()
                    .flatten()
                    .and_then(|x| x.extract().ok());
                name.and_then(|n| pmap.get(&n).copied())
            }
            Some("unary") => {
                let op: Option<String> = dict
                    .get_item("op")
                    .ok()
                    .flatten()
                    .and_then(|x| x.extract().ok());
                if op.as_deref() == Some("+") || op.as_deref() == Some("-") {
                    let inner = dict.get_item("value").ok().flatten()?;
                    go(&inner, pmap)
                } else {
                    None
                }
            }
            Some("binary") => {
                let op: Option<String> = dict
                    .get_item("op")
                    .ok()
                    .flatten()
                    .and_then(|x| x.extract().ok());
                let left = dict.get_item("left").ok().flatten();
                let right = dict.get_item("right").ok().flatten();
                match op.as_deref() {
                    Some("+") | Some("-") | Some("^") => {
                        let l = left.and_then(|n| go(&n, pmap));
                        let r = right.and_then(|n| go(&n, pmap));
                        match (l, r) {
                            (Some(a), Some(b)) => Some(a ^ b),
                            _ => None,
                        }
                    }
                    Some("*") => {
                        let l = left.and_then(|n| go(&n, pmap));
                        let r = right.and_then(|n| go(&n, pmap));
                        match (l, r) {
                            (Some(a), Some(b)) => Some(a & b),
                            _ => None,
                        }
                    }
                    Some("<<") => {
                        // shift = constant_int_value(right); return 0 if shift >= 1
                        if let Some(r) = right.as_ref() {
                            // replicate constant_int_value for r
                            let rd = r.cast::<pyo3::types::PyDict>().ok();
                            if let Some(d) = rd {
                                let rk: Option<String> = d
                                    .get_item("kind")
                                    .ok()
                                    .flatten()
                                    .and_then(|x| x.extract().ok());
                                let shift = match rk.as_deref() {
                                    Some("int") | Some("char") => d
                                        .get_item("value")
                                        .ok()
                                        .flatten()
                                        .and_then(|x| x.extract::<i64>().ok()),
                                    Some("unary") => {
                                        let op2: Option<String> = d
                                            .get_item("op")
                                            .ok()
                                            .flatten()
                                            .and_then(|x| x.extract().ok());
                                        if op2.as_deref() == Some("+")
                                            || op2.as_deref() == Some("-")
                                        {
                                            let inner = d.get_item("value").ok().flatten();
                                            inner.and_then(|i| {
                                                // recurse constant_int_value via a quick eval
                                                let id = i.cast::<pyo3::types::PyDict>().ok()?;
                                                let ik: Option<String> = id
                                                    .get_item("kind")
                                                    .ok()
                                                    .flatten()
                                                    .and_then(|x| x.extract().ok());
                                                if ik.as_deref() == Some("int")
                                                    || ik.as_deref() == Some("char")
                                                {
                                                    let v: Option<i64> = id
                                                        .get_item("value")
                                                        .ok()
                                                        .flatten()
                                                        .and_then(|x| x.extract().ok());
                                                    v.map(|x| {
                                                        if op2.as_deref() == Some("-") {
                                                            -x
                                                        } else {
                                                            x
                                                        }
                                                    })
                                                } else {
                                                    None
                                                }
                                            })
                                        } else {
                                            None
                                        }
                                    }
                                    _ => None,
                                };
                                if let Some(s) = shift {
                                    if s >= 1 {
                                        return Some(0);
                                    }
                                }
                            }
                        }
                        None
                    }
                    Some("&") => {
                        if let Some(r) = right.as_ref() {
                            if let Ok(rd) = r.cast::<pyo3::types::PyDict>() {
                                let rk: Option<String> = rd
                                    .get_item("kind")
                                    .ok()
                                    .flatten()
                                    .and_then(|x| x.extract().ok());
                                if rk.as_deref() == Some("int") {
                                    let mask: i64 = rd
                                        .get_item("value")
                                        .ok()
                                        .flatten()
                                        .and_then(|x| x.extract().ok())
                                        .unwrap_or(0);
                                    if mask & 1 == 0 {
                                        return Some(0);
                                    }
                                    if mask == 1 {
                                        {
                                            let l = left.as_ref()?;
                                            return go(l, pmap);
                                        }
                                    }
                                    return None;
                                }
                            }
                        }
                        if let Some(l) = left.as_ref() {
                            if let Ok(ld) = l.cast::<pyo3::types::PyDict>() {
                                let lk: Option<String> = ld
                                    .get_item("kind")
                                    .ok()
                                    .flatten()
                                    .and_then(|x| x.extract().ok());
                                if lk.as_deref() == Some("int") {
                                    let mask: i64 = ld
                                        .get_item("value")
                                        .ok()
                                        .flatten()
                                        .and_then(|x| x.extract().ok())
                                        .unwrap_or(0);
                                    if mask & 1 == 0 {
                                        return Some(0);
                                    }
                                    if mask == 1 {
                                        {
                                            let r = right.as_ref()?;
                                            return go(r, pmap);
                                        }
                                    }
                                    return None;
                                }
                            }
                        }
                        None
                    }
                    _ => None,
                }
            }
            _ => None,
        }
    }
    go(node, &pmap)
}

#[pyfunction]
pub fn pure_expr(node: &Bound<'_, PyAny>) -> bool {
    if !node.is_instance_of::<pyo3::types::PyDict>() {
        // non-dict (None?) -> True per Python (if not isinstance dict: return True)
        // But node could be None; Python returns True for non-dict.
        return true;
    }
    let dict = match node.cast::<pyo3::types::PyDict>() {
        Ok(d) => d,
        Err(_) => return true,
    };
    let external = dict
        .get_item("_external_global")
        .ok()
        .flatten()
        .and_then(|v| v.extract::<bool>().ok())
        .unwrap_or(false);
    if external {
        return false;
    }
    let kind: Option<String> = dict
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    match kind.as_deref() {
        None => true,
        Some(k)
            if [
                "int", "float", "bool", "char", "null", "string", "bytes", "var", "fn_ref",
            ]
            .contains(&k) =>
        {
            true
        }

        Some("unary") => {
            let op: Option<String> = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            if op.as_deref() == Some("*") {
                return false;
            }
            let inner = dict.get_item("value").ok().flatten();
            inner.map(|n| pure_expr(&n)).unwrap_or(true)
        }
        Some("binary") => {
            let op: Option<String> = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            let left = dict.get_item("left").ok().flatten();
            let right = dict.get_item("right").ok().flatten();
            let op = op.unwrap_or_default();
            if op == "/" || op == "%" {
                let ty: Option<String> = dict
                    .get_item("_type")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract().ok());
                let float_types = ["f16", "f32", "f64"];
                let is_float = ty
                    .as_ref()
                    .map(|t| float_types.contains(&t.as_str()))
                    .unwrap_or(false);
                if !is_float {
                    // constant_int_value of right
                    let denom = right.as_ref().and_then(|r| constant_int_value(r));
                    if denom.is_none() || denom == Some(0) {
                        return false;
                    }
                    if denom == Some(-1) {
                        let num = left.as_ref().and_then(|l| constant_int_value(l));
                        if num.is_none() || num == Some(i64::MIN) {
                            return false;
                        }
                    }
                }
            }
            if op == "**" {
                let exp = right.as_ref().and_then(|r| constant_int_value(r));
                if exp.is_none() || exp.unwrap() < 0 {
                    return false;
                }
            }
            if op == "&&" || op == "||" || op == "and" || op == "or" {
                let lp = left.as_ref().map(|n| pure_expr(n)).unwrap_or(true);
                let rp = right.as_ref().map(|n| pure_expr(n)).unwrap_or(true);
                return lp && rp;
            }
            let lp = left.as_ref().map(|n| pure_expr(n)).unwrap_or(true);
            let rp = right.as_ref().map(|n| pure_expr(n)).unwrap_or(true);
            lp && rp
        }
        Some("compare_chain") | Some("arraylit") => {
            // all items pure
            let key = if kind.as_deref() == Some("compare_chain") {
                "operands"
            } else {
                "items"
            };
            if let Some(items) = dict.get_item(key).ok().flatten() {
                if let Ok(list) = items.cast::<pyo3::types::PyList>() {
                    for item in list.iter() {
                        if !pure_expr(&item) {
                            return false;
                        }
                    }
                    return true;
                }
            }
            true
        }
        Some("range") => {
            let s = dict.get_item("start").ok().flatten();
            let e = dict.get_item("end").ok().flatten();
            let sp = s.as_ref().map(|n| pure_expr(n)).unwrap_or(true);
            let ep = e.as_ref().map(|n| pure_expr(n)).unwrap_or(true);
            sp && ep
        }
        _ => false,
    }
}

#[pyfunction]
pub fn is_literal(node: &Bound<'_, PyAny>) -> bool {
    if !node.is_instance_of::<pyo3::types::PyDict>() {
        return false;
    }
    let dict = match node.cast::<pyo3::types::PyDict>() {
        Ok(d) => d,
        Err(_) => return false,
    };
    let kind: Option<String> = dict
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    match kind.as_deref() {
        Some("int") | Some("bool") | Some("char") | Some("null") | Some("string")
        | Some("bytes") => true,
        Some("range") => {
            let start = dict.get_item("start").ok().flatten();
            let end = dict.get_item("end").ok().flatten();
            let s = start.as_ref().and_then(|n| constant_int_value(n));
            let e = end.as_ref().and_then(|n| constant_int_value(n));
            s.is_some() && e.is_some()
        }
        _ => false,
    }
}

#[pyfunction]
pub fn is_non_negative_expr(node: &Bound<'_, PyAny>, non_negative: Vec<String>) -> bool {
    // Replicate _is_non_negative_expr. Conservative (may return false).
    if !node.is_instance_of::<pyo3::types::PyDict>() {
        return false;
    }
    let dict = match node.cast::<pyo3::types::PyDict>() {
        Ok(d) => d,
        Err(_) => return false,
    };
    let kind: Option<String> = dict
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    match kind.as_deref() {
        Some("int") => {
            let v: Option<i64> = dict
                .get_item("value")
                .ok()
                .flatten()
                .and_then(|x| x.extract().ok());
            v.map(|x| x >= 0).unwrap_or(false)
        }
        Some("var") => {
            let name: Option<String> = dict
                .get_item("name")
                .ok()
                .flatten()
                .and_then(|x| x.extract().ok());
            name.map(|n| non_negative.contains(&n)).unwrap_or(false)
        }
        Some("unary") => {
            let op: Option<String> = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|x| x.extract().ok());
            if op.as_deref() == Some("+") {
                let inner = dict.get_item("value").ok().flatten();
                if let Some(i) = inner {
                    is_non_negative_expr(&i, non_negative)
                } else {
                    false
                }
            } else {
                false
            }
        }
        Some("binary") => {
            let op: Option<String> = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|x| x.extract().ok());
            let left = dict.get_item("left").ok().flatten();
            let right = dict.get_item("right").ok().flatten();
            match op.as_deref() {
                Some("+") => {
                    if let (Some(l), Some(r)) = (left, right) {
                        is_non_negative_expr(&l, non_negative.clone())
                            && is_non_negative_expr(&r, non_negative)
                    } else {
                        false
                    }
                }
                Some("&") => {
                    // non-negative constant mask
                    if let Some(r) = right.as_ref() {
                        if let Ok(rd) = r.cast::<pyo3::types::PyDict>() {
                            let rk: Option<String> = rd
                                .get_item("kind")
                                .ok()
                                .flatten()
                                .and_then(|x| x.extract().ok());
                            if rk.as_deref() == Some("int") {
                                let v: Option<i64> = rd
                                    .get_item("value")
                                    .ok()
                                    .flatten()
                                    .and_then(|x| x.extract().ok());
                                if v.unwrap_or(-1) >= 0 {
                                    return true;
                                }
                            }
                        }
                    }
                    if let Some(l) = left.as_ref() {
                        if let Ok(ld) = l.cast::<pyo3::types::PyDict>() {
                            let lk: Option<String> = ld
                                .get_item("kind")
                                .ok()
                                .flatten()
                                .and_then(|x| x.extract().ok());
                            if lk.as_deref() == Some("int") {
                                let v: Option<i64> = ld
                                    .get_item("value")
                                    .ok()
                                    .flatten()
                                    .and_then(|x| x.extract().ok());
                                if v.unwrap_or(-1) >= 0 {
                                    return true;
                                }
                            }
                        }
                    }
                    false
                }
                Some(">>") => {
                    if let Some(l) = left.as_ref() {
                        is_non_negative_expr(l, non_negative)
                    } else {
                        false
                    }
                }
                _ => false,
            }
        }
        _ => false,
    }
}

#[pyfunction]
pub fn constant_int_value(node: &Bound<'_, PyAny>) -> Option<i64> {
    // Replicate _constant_int_value: handle int/char/unary +/-. Operates on
    // a Python dict mirroring the Protea IR node.
    if !node.is_instance_of::<pyo3::types::PyDict>() {
        return None;
    }
    let dict = node.cast::<pyo3::types::PyDict>().ok()?;
    let kind: Option<String> = dict
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    match kind.as_deref() {
        Some("int") | Some("char") => {
            let v = dict.get_item("value").ok().flatten()?;
            v.extract::<i64>().ok()
        }
        Some("unary") => {
            let op: Option<String> = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            match op.as_deref() {
                Some("+") | Some("-") => {
                    let inner = dict.get_item("value").ok().flatten()?;
                    let val = constant_int_value(&inner)?;
                    if op.as_deref() == Some("-") {
                        Some(-val)
                    } else {
                        Some(val)
                    }
                }
                _ => None,
            }
        }
        _ => None,
    }
}

#[pyfunction]
pub fn replace_constants(
    node: &Bound<'_, PyAny>,
    constants: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let py = node.py();
    // list case
    if let Ok(list) = node.cast::<pyo3::types::PyList>() {
        let out = pyo3::types::PyList::empty(py);
        for item in list.iter() {
            let r = replace_constants(&item, constants)?;
            out.append(r)?;
        }
        return Ok(out.into());
    }
    // non-dict
    if !node.is_instance_of::<pyo3::types::PyDict>() {
        return Ok(node.clone().unbind());
    }
    let dict = node.cast::<pyo3::types::PyDict>().unwrap();
    let kind: Option<String> = dict
        .get_item("kind")
        .ok()
        .flatten()
        .and_then(|v| v.extract().ok());
    // var in constants
    if kind.as_deref() == Some("var") {
        let name: Option<String> = dict
            .get_item("name")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        if let Some(n) = name {
            if let Some(c) = constants
                .cast::<pyo3::types::PyDict>()
                .ok()
                .and_then(|cd| cd.get_item(&n).ok().flatten())
            {
                let copy_mod = py.import("copy")?;
                let deepcopy = copy_mod.getattr("deepcopy")?;
                let repl = deepcopy.call1((c,))?.cast_into::<pyo3::types::PyDict>()?;
                // set _type
                let ty = dict.get_item("_type").ok().flatten();
                if let Some(t) = ty {
                    repl.set_item("_type", t)?;
                } else if let Some(t) = repl.get_item("_type").ok().flatten() {
                    repl.set_item("_type", t)?;
                }
                return Ok(repl.into());
            }
        }
    }
    // if_expr/match/postfix: shallow copy, no recursion
    if kind.as_deref() == Some("if_expr")
        || kind.as_deref() == Some("match")
        || kind.as_deref() == Some("postfix")
    {
        let out = pyo3::types::PyDict::new(py);
        for (k, v) in dict.iter() {
            out.set_item(k, v)?;
        }
        return Ok(out.into());
    }
    // unary &/&mut/&raw: shallow copy, value unchanged
    if kind.as_deref() == Some("unary") {
        let op: Option<String> = dict
            .get_item("op")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        if op.as_deref() == Some("&")
            || op.as_deref() == Some("&mut")
            || op.as_deref() == Some("&raw")
        {
            let out = pyo3::types::PyDict::new(py);
            for (k, v) in dict.iter() {
                out.set_item(k, v)?;
            }
            return Ok(out.into());
        }
    }
    // default: shallow copy + recurse on keys except _type/name/type/mutable
    let out = pyo3::types::PyDict::new(py);
    for (k, v) in dict.iter() {
        let key_str = k.extract::<String>().ok();
        let skip = matches!(
            key_str.as_deref(),
            Some("_type") | Some("name") | Some("type") | Some("mutable")
        );
        if skip {
            out.set_item(k, v)?;
        } else {
            let replaced = replace_constants(&v, constants)?;
            out.set_item(k, replaced)?;
        }
    }
    Ok(out.into())
}

#[pyfunction]
pub fn expr_names(node: &Bound<'_, PyAny>) -> Vec<String> {
    let mut result: std::collections::HashSet<String> = std::collections::HashSet::new();
    fn walk(value: &Bound<'_, PyAny>, result: &mut std::collections::HashSet<String>) {
        if let Ok(dict) = value.cast::<pyo3::types::PyDict>() {
            let kind: Option<String> = dict
                .get_item("kind")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            if kind.as_deref() == Some("var") {
                if let Some(name) = dict
                    .get_item("name")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract::<String>().ok())
                {
                    result.insert(name);
                }
            }
            if kind.as_deref() == Some("call") {
                let indirect = dict
                    .get_item("_indirect")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract::<bool>().ok())
                    .unwrap_or(false);
                if indirect {
                    if let Some(name) = dict
                        .get_item("name")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract::<String>().ok())
                    {
                        result.insert(name);
                    }
                }
            }
            for (k, v) in dict.iter() {
                let key = k.extract::<String>().ok();
                if matches!(
                    key.as_deref(),
                    Some("name") | Some("_type") | Some("type") | Some("mutable")
                ) {
                    continue;
                }
                walk(&v, result);
            }
        } else if let Ok(list) = value.cast::<pyo3::types::PyList>() {
            for item in list.iter() {
                walk(&item, result);
            }
        } else if let Ok(tuple) = value.cast::<pyo3::types::PyTuple>() {
            for item in tuple.iter() {
                walk(&item, result);
            }
        }
    }
    walk(node, &mut result);
    result.into_iter().collect()
}

#[pyfunction]
pub fn eliminate_dead_stores(
    statements: &Bound<'_, PyAny>,
    live_out: Option<Vec<String>>,
) -> PyResult<Py<PyAny>> {
    let py = statements.py();
    let live_out_set: std::collections::HashSet<String> =
        live_out.unwrap_or_default().into_iter().collect();
    // convert statements list
    let stmts: Vec<Bound<'_, PyAny>> = if let Ok(list) = statements.cast::<pyo3::types::PyList>() {
        list.iter().collect()
    } else {
        vec![]
    };

    // We'll iterate up to 8 times.
    let mut current: Vec<Bound<'_, PyAny>> = stmts;
    for _iter in 0..8 {
        // suffix reads
        let n = current.len();
        let mut running: std::collections::HashSet<String> = live_out_set.clone();
        // compute reversed
        let mut rev_suffix: Vec<std::collections::HashSet<String>> = Vec::with_capacity(n);
        for st in current.iter().rev() {
            rev_suffix.push(running.clone());
            // running |= statement_reads(st)
            running = union_sets(&running, &statement_reads_py(st));
        }
        rev_suffix.reverse();
        let suffix_reads = rev_suffix;

        // processed: recurse into if/block
        let mut processed: Vec<Bound<'_, PyAny>> = Vec::with_capacity(n);
        for (index, original) in current.iter().enumerate() {
            let st = original.clone();
            // mutate nested
            if let Ok(d) = st.cast::<pyo3::types::PyDict>() {
                let kind: Option<String> = d
                    .get_item("kind")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract().ok());
                if kind.as_deref() == Some("if") {
                    if let Some(yes) = d.get_item("yes").ok().flatten() {
                        let sr = suffix_reads.get(index).cloned().unwrap_or_default();
                        let r = eliminate_dead_stores(&yes, Some(sr.into_iter().collect()))?;
                        d.set_item("yes", r)?;
                    }
                    if let Some(no) = d.get_item("no").ok().flatten() {
                        let sr = suffix_reads.get(index).cloned().unwrap_or_default();
                        let r = eliminate_dead_stores(&no, Some(sr.into_iter().collect()))?;
                        d.set_item("no", r)?;
                    }
                } else if kind.as_deref() == Some("block") {
                    if let Some(body) = d.get_item("body").ok().flatten() {
                        let sr = suffix_reads.get(index).cloned().unwrap_or_default();
                        let r = eliminate_dead_stores(&body, Some(sr.into_iter().collect()))?;
                        d.set_item("body", r)?;
                    }
                }
            }
            processed.push(st);
        }

        // backward pass
        let mut live: std::collections::HashSet<String> = live_out_set.clone();
        let mut storage_needed: std::collections::HashSet<String> =
            std::collections::HashSet::new();
        let mut reversed_result: Vec<Bound<'_, PyAny>> = Vec::new();
        for st in processed.iter().rev() {
            let kind: Option<String> = if let Ok(d) = st.cast::<pyo3::types::PyDict>() {
                d.get_item("kind")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract().ok())
            } else {
                None
            };
            match kind.as_deref() {
                Some("var") => {
                    let d = st.cast::<pyo3::types::PyDict>().unwrap();
                    let name: String = d
                        .get_item("name")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract().ok())
                        .unwrap_or_default();
                    let init = d.get_item("init").ok().flatten();
                    let needs_drop = d
                        .get_item("_needs_drop")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract::<bool>().ok())
                        .unwrap_or(false);
                    if needs_drop {
                        if let Some(i) = &init {
                            let en = expr_names(i);
                            for n in en {
                                live.insert(n);
                            }
                        }
                        reversed_result.push(st.clone());
                        continue;
                    }
                    if !live.contains(&name) {
                        // range_to_array check
                        let is_range_to_array = init
                            .as_ref()
                            .and_then(|i| i.cast::<pyo3::types::PyDict>().ok())
                            .and_then(|d| d.get_item("_range_to_array").ok().flatten())
                            .and_then(|v| v.extract::<bool>().ok())
                            .unwrap_or(false);
                        if is_range_to_array {
                            if let Some(i) = &init {
                                let en = expr_names(i);
                                for n in en {
                                    live.insert(n);
                                }
                            }
                            reversed_result.push(st.clone());
                            continue;
                        }
                        if storage_needed.contains(&name) {
                            storage_needed.remove(&name);
                            if let Some(i) = &init {
                                if !pure_expr(i) {
                                    // expr stmt
                                    let es = pyo3::types::PyDict::new(py);
                                    es.set_item("kind", "expr")?;
                                    es.set_item("value", i.clone())?;
                                    reversed_result.push(es.cast::<pyo3::PyAny>().unwrap().clone());
                                    let en = expr_names(i);
                                    for n in en {
                                        live.insert(n);
                                    }
                                }
                            }
                            // set init None
                            d.set_item("init", py.None())?;
                            reversed_result.push(st.clone());
                        } else if let Some(i) = &init {
                            if !pure_expr(i) {
                                let es = pyo3::types::PyDict::new(py);
                                es.set_item("kind", "expr")?;
                                es.set_item("value", i.clone())?;
                                reversed_result.push(es.cast::<pyo3::PyAny>().unwrap().clone());
                                let en = expr_names(i);
                                for n in en {
                                    live.insert(n);
                                }
                            }
                        }
                        continue;
                    }
                    live.remove(&name);
                    storage_needed.remove(&name);
                    if let Some(i) = &init {
                        let en = expr_names(i);
                        for n in en {
                            live.insert(n);
                        }
                    }
                    reversed_result.push(st.clone());
                }
                Some("assign_multi") => {
                    let d = st.cast::<pyo3::types::PyDict>().unwrap();
                    if let Some(targets) = d.get_item("targets").ok().flatten() {
                        if let Ok(tlist) = targets.cast::<pyo3::types::PyList>() {
                            for t in tlist.iter() {
                                let tname: String = t
                                    .cast::<pyo3::types::PyDict>()
                                    .ok()
                                    .and_then(|td| td.get_item("name").ok().flatten())
                                    .and_then(|v| v.extract().ok())
                                    .unwrap_or_else(|| "_".to_string());
                                if tname == "_" {
                                    continue;
                                }
                                if live.contains(&tname) {
                                    live.remove(&tname);
                                    storage_needed.insert(tname);
                                } else {
                                    if let Ok(td) = t.cast::<pyo3::types::PyDict>() {
                                        td.set_item("name", "_")?;
                                    }
                                }
                            }
                        }
                    }
                    if let Some(v) = d.get_item("value").ok().flatten() {
                        let en = expr_names(&v);
                        for n in en {
                            live.insert(n);
                        }
                    }
                    reversed_result.push(st.clone());
                }
                Some("assign") => {
                    let d = st.cast::<pyo3::types::PyDict>().unwrap();
                    let target = d.get_item("target").ok().flatten();
                    let is_var_target = target
                        .as_ref()
                        .and_then(|t| t.cast::<pyo3::types::PyDict>().ok())
                        .and_then(|td| td.get_item("kind").ok().flatten())
                        .and_then(|v| v.extract::<String>().ok())
                        == Some("var".to_string());
                    if is_var_target {
                        let td = target
                            .as_ref()
                            .unwrap()
                            .cast::<pyo3::types::PyDict>()
                            .unwrap();
                        let name: String = td
                            .get_item("name")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_default();
                        let op: String = d
                            .get_item("op")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_else(|| "=".to_string());
                        let rhs = d.get_item("value").ok().flatten();
                        if !live.contains(&name) {
                            if op == "=" {
                                if let Some(r) = &rhs {
                                    if !pure_expr(r) {
                                        let es = pyo3::types::PyDict::new(py);
                                        es.set_item("kind", "expr")?;
                                        es.set_item("value", r.clone())?;
                                        reversed_result
                                            .push(es.cast::<pyo3::PyAny>().unwrap().clone());
                                        let en = expr_names(r);
                                        for n in en {
                                            live.insert(n);
                                        }
                                    }
                                }
                            } else {
                                let discarded = pyo3::types::PyDict::new(py);
                                discarded.set_item("kind", "binary")?;
                                discarded.set_item("op", &op[..op.len() - 1])?;
                                if let Some(t) = &target {
                                    discarded.set_item("left", t.clone())?;
                                }
                                if let Some(r) = &rhs {
                                    discarded.set_item("right", r.clone())?;
                                }
                                discarded.set_item(
                                    "_type",
                                    td.get_item("_type").ok().flatten().unwrap_or_else(|| {
                                        pyo3::types::PyString::new(py, "i64").as_any().clone()
                                    }),
                                )?;
                                if !pure_expr(discarded.cast::<pyo3::PyAny>().unwrap()) {
                                    let es = pyo3::types::PyDict::new(py);
                                    es.set_item("kind", "expr")?;
                                    es.set_item("value", discarded.clone())?;
                                    reversed_result.push(es.cast::<pyo3::PyAny>().unwrap().clone());
                                    let en = expr_names(discarded.cast::<pyo3::PyAny>().unwrap());
                                    for n in en {
                                        live.insert(n);
                                    }
                                }
                            }
                            continue;
                        }
                        live.remove(&name);
                        storage_needed.insert(name.clone());
                        if let Some(r) = &rhs {
                            let en = expr_names(r);
                            for n in en {
                                live.insert(n);
                            }
                        }
                        if op != "=" {
                            live.insert(name.clone());
                        }
                        reversed_result.push(st.clone());
                    } else {
                        reversed_result.push(st.clone());
                        // live |= statement_reads
                        let sr = statement_reads_py(st);
                        for n in sr {
                            live.insert(n);
                        }
                    }
                }
                Some("expr") => {
                    let d = st.cast::<pyo3::types::PyDict>().unwrap();
                    let val = d.get_item("value").ok().flatten();
                    let is_pure = val.as_ref().map(|v| pure_expr(v)).unwrap_or(true);
                    if is_pure {
                        continue;
                    } // skip
                    reversed_result.push(st.clone());
                    if let Some(v) = &val {
                        let sr = expr_names(v);
                        for n in sr {
                            live.insert(n);
                        }
                    }
                }
                _ => {
                    reversed_result.push(st.clone());
                    let sr = statement_reads_py(st);
                    for n in sr {
                        live.insert(n);
                    }
                }
            }
        }
        // reverse
        reversed_result.reverse();
        let result_list = pyo3::types::PyList::new(py, reversed_result.iter().cloned()).unwrap();
        // convergence check
        let cur_list = pyo3::types::PyList::new(py, current.iter().cloned()).unwrap();
        if structural_equal_py(cur_list.as_any(), result_list.as_any()) {
            return Ok(result_list.into());
        }
        current = reversed_result;
    }
    let result_list = pyo3::types::PyList::new(py, current.iter().cloned()).unwrap();
    Ok(result_list.into())
}

fn union_sets(
    a: &std::collections::HashSet<String>,
    b: &std::collections::HashSet<String>,
) -> std::collections::HashSet<String> {
    let mut r = a.clone();
    for x in b {
        r.insert(x.clone());
    }
    r
}

fn statement_reads_py(st: &Bound<'_, PyAny>) -> std::collections::HashSet<String> {
    let mut reads = std::collections::HashSet::new();
    if let Ok(d) = st.cast::<pyo3::types::PyDict>() {
        let kind: Option<String> = d
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        match kind.as_deref() {
            Some("assign") => {
                if let Some(v) = d.get_item("value").ok().flatten() {
                    for n in expr_names(&v) {
                        reads.insert(n);
                    }
                }
                let target = d.get_item("target").ok().flatten();
                let op: String = d
                    .get_item("op")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract().ok())
                    .unwrap_or_else(|| "=".to_string());
                if op != "=" {
                    if let Some(t) = target {
                        for n in expr_names(&t) {
                            reads.insert(n);
                        }
                    }
                } else if let Some(t) = &target {
                    if let Ok(td) = t.cast::<pyo3::types::PyDict>() {
                        let tk: Option<String> = td
                            .get_item("kind")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok());
                        if tk.as_deref() != Some("var") {
                            for n in expr_names(t) {
                                reads.insert(n);
                            }
                        }
                    }
                }
            }
            Some("assign_multi") => {
                if let Some(v) = d.get_item("value").ok().flatten() {
                    for n in expr_names(&v) {
                        reads.insert(n);
                    }
                }
            }
            Some("var") => {
                if let Some(v) = d.get_item("init").ok().flatten() {
                    for n in expr_names(&v) {
                        reads.insert(n);
                    }
                }
            }
            _ => {
                for n in expr_names(st) {
                    reads.insert(n);
                }
            }
        }
    }
    reads
}

fn is_location_key(key: &Bound<'_, PyAny>) -> bool {
    let text: Option<String> = key.extract().ok();
    matches!(
        text.as_deref(),
        Some("_line") | Some("_col") | Some("_path")
    )
}

fn structural_equal_py(a: &Bound<'_, PyAny>, b: &Bound<'_, PyAny>) -> bool {
    if a.is(b) {
        return true;
    }
    if let (Ok(left), Ok(right)) = (
        a.cast::<pyo3::types::PyDict>(),
        b.cast::<pyo3::types::PyDict>(),
    ) {
        let mut left_count = 0usize;
        for (key, value) in left.iter() {
            if is_location_key(&key) {
                continue;
            }
            left_count += 1;
            match right.get_item(&key).ok().flatten() {
                Some(other) if structural_equal_py(&value, &other) => {}
                _ => return false,
            }
        }
        let right_count = right
            .iter()
            .filter(|(key, _value)| !is_location_key(key))
            .count();
        return left_count == right_count;
    }
    if let (Ok(left), Ok(right)) = (
        a.cast::<pyo3::types::PyList>(),
        b.cast::<pyo3::types::PyList>(),
    ) {
        if left.len() != right.len() {
            return false;
        }
        return left
            .iter()
            .zip(right.iter())
            .all(|(x, y)| structural_equal_py(&x, &y));
    }
    if let (Ok(left), Ok(right)) = (
        a.cast::<pyo3::types::PyTuple>(),
        b.cast::<pyo3::types::PyTuple>(),
    ) {
        if left.len() != right.len() {
            return false;
        }
        return left
            .iter()
            .zip(right.iter())
            .all(|(x, y)| structural_equal_py(&x, &y));
    }
    if a.cast::<pyo3::types::PyDict>().is_ok()
        || a.cast::<pyo3::types::PyList>().is_ok()
        || a.cast::<pyo3::types::PyTuple>().is_ok()
        || b.cast::<pyo3::types::PyDict>().is_ok()
        || b.cast::<pyo3::types::PyList>().is_ok()
        || b.cast::<pyo3::types::PyTuple>().is_ok()
    {
        return false;
    }
    a.eq(b).unwrap_or(false)
}
#[pyfunction]
pub fn propagate_constants(statements: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let py = statements.py();
    let blocked_vec = crate::nasm::address_taken(statements);
    let blocked = blocked_vec; // Vec<String>
    let env = pyo3::types::PyDict::new(py);
    let result = run_block_pc(py, statements, env, &blocked)?;
    Ok(result.into())
}

fn copy_env_pc<'py>(
    py: Python<'py>,
    env: &Bound<'py, pyo3::types::PyDict>,
) -> Bound<'py, pyo3::types::PyDict> {
    let new_env = pyo3::types::PyDict::new(py);
    for (k, v) in env.iter() {
        let _ = new_env.set_item(k, v);
    }
    new_env
}

fn fold_expr_pc<'py>(py: Python<'py>, node: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let m = py.import("protea.optimizer")?;
    let f = m.getattr("fold_expr")?;
    f.call1((node,))
}

fn deepcopy_pc<'py>(py: Python<'py>, obj: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let m = py.import("copy")?;
    let f = m.getattr("deepcopy")?;
    f.call1((obj,))
}

fn run_block_pc<'py>(
    py: Python<'py>,
    items: &Bound<'py, PyAny>,
    env: Bound<'py, pyo3::types::PyDict>,
    blocked: &Vec<String>,
) -> PyResult<Bound<'py, pyo3::types::PyList>> {
    let out = pyo3::types::PyList::empty(py);
    let list = items.cast::<pyo3::types::PyList>()?;
    for st_any in list.iter() {
        let st = st_any.cast::<pyo3::types::PyDict>()?;
        let kind: Option<String> = st
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        let kind = kind.unwrap_or_default();
        if kind == "var" {
            let name: String = st
                .get_item("name")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok())
                .unwrap_or_default();
            let init = st.get_item("init").ok().flatten();
            if let Some(initv) = init {
                let replaced = replace_constants(&initv, env.as_any())?;
                let folded = fold_expr_pc(py, &replaced.into_bound(py))?;
                st.set_item("init", folded.clone())?;
                // env.pop(name)
                let _ = env.del_item(&name);
                if !blocked.contains(&name) {
                    // _literal
                    let lit = is_literal(&folded);
                    if lit {
                        let dc = deepcopy_pc(py, &folded)?;
                        env.set_item(&name, dc)?;
                    }
                }
            } else {
                let _ = env.del_item(&name);
            }
            out.append(st.as_any().clone())?;
        } else if kind == "assign" {
            let value = st.get_item("value").ok().flatten();
            if let Some(v) = value {
                let replaced = replace_constants(&v, env.as_any())?;
                let folded = fold_expr_pc(py, &replaced.into_bound(py))?;
                st.set_item("value", folded.clone())?;
            }
            let target = st.get_item("target").ok().flatten();
            if let Some(t) = target {
                if t.is_instance_of::<pyo3::types::PyDict>() {
                    let td = t.cast::<pyo3::types::PyDict>().unwrap();
                    let tkind: Option<String> = td
                        .get_item("kind")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract().ok());
                    if tkind.as_deref() == Some("var") {
                        let tname: String = td
                            .get_item("name")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_default();
                        let previous = env.get_item(&tname).ok().flatten();
                        let op: String = st
                            .get_item("op")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_else(|| "=".to_string());
                        if let Some(prev) = previous.filter(|_| op != "=") {
                            let val_now = st.get_item("value").ok().flatten().unwrap();
                            let combined = pyo3::types::PyDict::new(py);
                            combined.set_item("kind", "binary")?;
                            // op[:-1]
                            let binop = if op.ends_with('=') {
                                &op[..op.len() - 1]
                            } else {
                                op.as_str()
                            };
                            combined.set_item("op", binop)?;
                            let dc_prev = deepcopy_pc(py, &prev)?;
                            combined.set_item("left", dc_prev)?;
                            combined.set_item("right", val_now.clone())?;
                            let ty = val_now
                                .cast::<pyo3::types::PyDict>()
                                .ok()
                                .and_then(|d| d.get_item("_type").ok().flatten())
                                .and_then(|v| v.extract::<String>().ok())
                                .unwrap_or_else(|| "i64".to_string());
                            combined.set_item("_type", ty)?;
                            let folded = fold_expr_pc(py, &combined.as_any().clone())?;
                            st.set_item("value", folded.clone())?;
                            st.set_item("op", "=")?;
                        }
                        let _ = env.del_item(&tname);
                        let val_now = st.get_item("value").ok().flatten();
                        if let Some(vn) = val_now {
                            if !blocked.contains(&tname) && is_literal(&vn) {
                                let dc = deepcopy_pc(py, &vn)?;
                                env.set_item(&tname, dc)?;
                            }
                        }
                    } else {
                        // target = replace_constants(target, env)
                        let replaced_t = replace_constants(&t, env.as_any())?;
                        st.set_item("target", replaced_t.into_bound(py))?;
                        env.clear();
                    }
                } else {
                    env.clear();
                }
            }
            out.append(st.as_any().clone())?;
        } else if kind == "expr" || kind == "tail" || kind == "ret" {
            let is_ret_values = kind == "ret"
                && st
                    .get_item("values")
                    .ok()
                    .flatten()
                    .map(|v| v.is_instance_of::<pyo3::types::PyList>())
                    .unwrap_or(false);
            if is_ret_values {
                let vals_opt = st.get_item("values").unwrap();
                let vals_bound = vals_opt.unwrap();
                let vals = vals_bound.cast::<pyo3::types::PyList>().unwrap();
                let new_vals = pyo3::types::PyList::empty(py);
                for v in vals.iter() {
                    let replaced = replace_constants(&v, env.as_any())?;
                    let folded = fold_expr_pc(py, &replaced.into_bound(py))?;
                    new_vals.append(folded)?;
                }
                st.set_item("values", new_vals)?;
            } else {
                let v = st.get_item("value").ok().flatten();
                if let Some(val) = v {
                    let replaced = replace_constants(&val, env.as_any())?;
                    let folded = fold_expr_pc(py, &replaced.into_bound(py))?;
                    st.set_item("value", folded.clone())?;
                    // postfix handling
                    // check kind of folded
                    let fk: Option<String> = folded
                        .cast::<pyo3::types::PyDict>()
                        .ok()
                        .and_then(|d| d.get_item("kind").ok().flatten())
                        .and_then(|x| x.extract().ok());
                    if fk.as_deref() == Some("postfix") {
                        let tgt = folded
                            .cast::<pyo3::types::PyDict>()
                            .unwrap()
                            .get_item("target")
                            .ok()
                            .flatten();
                        if let Some(tgtv) = tgt {
                            if tgtv.is_instance_of::<pyo3::types::PyDict>() {
                                let ttd = tgtv.cast::<pyo3::types::PyDict>().unwrap();
                                let tk: Option<String> = ttd
                                    .get_item("kind")
                                    .ok()
                                    .flatten()
                                    .and_then(|x| x.extract().ok());
                                if tk.as_deref() == Some("var") {
                                    let tn: String = ttd
                                        .get_item("name")
                                        .ok()
                                        .flatten()
                                        .and_then(|x| x.extract().ok())
                                        .unwrap_or_default();
                                    let _ = env.del_item(&tn);
                                }
                            }
                        }
                    }
                } else {
                    st.set_item("value", py.None())?;
                }
            }
            out.append(st.as_any().clone())?;
            if kind == "tail" || kind == "ret" {
                env.clear();
            }
        } else if kind == "assign_multi" {
            let value = st.get_item("value").ok().flatten();
            if let Some(v) = value {
                let replaced = replace_constants(&v, env.as_any())?;
                let folded = fold_expr_pc(py, &replaced.into_bound(py))?;
                st.set_item("value", folded)?;
            }
            let targets = st.get_item("targets").ok().flatten();
            if let Some(ts) = targets {
                if let Ok(tlist) = ts.cast::<pyo3::types::PyList>() {
                    for t in tlist.iter() {
                        if t.is_instance_of::<pyo3::types::PyDict>() {
                            let td = t.cast::<pyo3::types::PyDict>().unwrap();
                            let tk: Option<String> = td
                                .get_item("kind")
                                .ok()
                                .flatten()
                                .and_then(|x| x.extract().ok());
                            if tk.as_deref() == Some("var") {
                                let tn: String = td
                                    .get_item("name")
                                    .ok()
                                    .flatten()
                                    .and_then(|x| x.extract().ok())
                                    .unwrap_or_default();
                                let _ = env.del_item(&tn);
                            }
                        }
                    }
                }
            }
            out.append(st.as_any().clone())?;
        } else if kind == "if" {
            let cond = st.get_item("cond").ok().flatten();
            if let Some(c) = cond {
                let replaced = replace_constants(&c, env.as_any())?;
                let folded = fold_expr_pc(py, &replaced.into_bound(py))?;
                st.set_item("cond", folded)?;
            }
            let yes = st.get_item("yes").ok().flatten();
            if let Some(y) = yes {
                let new_yes = run_block_pc(py, &y, copy_env_pc(py, &env), blocked)?;
                st.set_item("yes", new_yes)?;
            }
            let no = st.get_item("no").ok().flatten();
            if let Some(n) = no {
                let new_no = run_block_pc(py, &n, copy_env_pc(py, &env), blocked)?;
                st.set_item("no", new_no)?;
            }
            out.append(st.as_any().clone())?;
            env.clear();
        } else if kind == "while" {
            let cond = st.get_item("cond").ok().flatten();
            if let Some(c) = cond {
                let folded = fold_expr_pc(py, &c)?;
                st.set_item("cond", folded)?;
            }
            let body = st.get_item("body").ok().flatten();
            if let Some(b) = body {
                let new_body = run_block_pc(py, &b, pyo3::types::PyDict::new(py), blocked)?;
                st.set_item("body", new_body)?;
            }
            out.append(st.as_any().clone())?;
            env.clear();
        } else if kind == "for" {
            let init = st.get_item("init").ok().flatten();
            if let Some(i) = init {
                let new_init = run_block_pc(py, &i, pyo3::types::PyDict::new(py), blocked)?;
                st.set_item("init", new_init)?;
            } else {
                st.set_item("init", pyo3::types::PyList::empty(py))?;
            }
            let cond = st.get_item("cond").ok().flatten();
            if let Some(c) = cond {
                let folded = fold_expr_pc(py, &c)?;
                st.set_item("cond", folded)?;
            }
            let body = st.get_item("body").ok().flatten();
            if let Some(b) = body {
                let new_body = run_block_pc(py, &b, pyo3::types::PyDict::new(py), blocked)?;
                st.set_item("body", new_body)?;
            }
            let post = st.get_item("post").ok().flatten();
            if let Some(pst) = post {
                let new_post = run_block_pc(py, &pst, pyo3::types::PyDict::new(py), blocked)?;
                st.set_item("post", new_post)?;
            } else {
                st.set_item("post", pyo3::types::PyList::empty(py))?;
            }
            out.append(st.as_any().clone())?;
            env.clear();
        } else if kind == "for_in" {
            let iterable = st.get_item("iterable").ok().flatten();
            if let Some(it) = iterable {
                let replaced = replace_constants(&it, env.as_any())?;
                st.set_item("iterable", replaced.into_bound(py))?;
            }
            let body = st.get_item("body").ok().flatten();
            if let Some(b) = body {
                let new_body = run_block_pc(py, &b, pyo3::types::PyDict::new(py), blocked)?;
                st.set_item("body", new_body)?;
            }
            out.append(st.as_any().clone())?;
            env.clear();
        } else if kind == "block" {
            let body = st.get_item("body").ok().flatten();
            if let Some(b) = body {
                let new_body = run_block_pc(py, &b, env.clone(), blocked)?;
                st.set_item("body", new_body)?;
            }
            out.append(st.as_any().clone())?;
        } else {
            out.append(st.as_any().clone())?;
        }
    }
    Ok(out)
}
/// ``protea.optimizer._expr_names`` returns a ``set``, so extract it by
/// iteration. Extracting it as a sequence fails and silently yields an empty
/// set, which would classify live loop variables as dead accumulators.
fn call_expr_names(py: Python<'_>, value: &Bound<'_, PyAny>) -> std::collections::HashSet<String> {
    let mut names = std::collections::HashSet::new();
    let Ok(module) = py.import("protea.optimizer") else {
        return names;
    };
    let Ok(function) = module.getattr("_expr_names") else {
        return names;
    };
    let Ok(result) = function.call1((value,)) else {
        return names;
    };
    if let Ok(iter) = result.try_iter() {
        for item in iter.flatten() {
            if let Ok(name) = item.extract::<String>() {
                names.insert(name);
            }
        }
    }
    names
}

fn is_scalar_type_pc(t: &str) -> bool {
    matches!(
        t,
        "i8" | "i16"
            | "i32"
            | "i64"
            | "u8"
            | "u16"
            | "u32"
            | "u64"
            | "f16"
            | "f32"
            | "f64"
            | "bool"
            | "char"
    )
}

#[pyfunction]
pub fn eliminate_dead_loop_accumulators(statements: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let py = statements.py();
    let processed = pyo3::types::PyList::empty(py);
    // First recurse into nested structures
    let list = statements.cast::<pyo3::types::PyList>()?;
    for st_any in list.iter() {
        let st = st_any.cast::<pyo3::types::PyDict>()?;
        let kind: Option<String> = st
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        let kind = kind.unwrap_or_default();
        if kind == "if" {
            let yes = st.get_item("yes").ok().flatten();
            if let Some(y) = yes {
                let r = eliminate_dead_loop_accumulators(&y)?;
                st.set_item("yes", r.into_bound(py))?;
            }
            let no = st.get_item("no").ok().flatten();
            if let Some(n) = no {
                let r = eliminate_dead_loop_accumulators(&n)?;
                st.set_item("no", r.into_bound(py))?;
            }
        } else if kind == "block" || kind == "while" {
            let body = st.get_item("body").ok().flatten();
            if let Some(b) = body {
                let r = eliminate_dead_loop_accumulators(&b)?;
                st.set_item("body", r.into_bound(py))?;
            }
        } else if kind == "for" {
            for field in ["init", "body", "post"] {
                let v = st.get_item(field).ok().flatten();
                if let Some(val) = v {
                    let r = eliminate_dead_loop_accumulators(&val)?;
                    st.set_item(field, r.into_bound(py))?;
                }
            }
        } else if kind == "for_in" {
            let body = st.get_item("body").ok().flatten();
            if let Some(b) = body {
                let r = eliminate_dead_loop_accumulators(&b)?;
                st.set_item("body", r.into_bound(py))?;
            }
        }
        processed.append(st.as_any().clone())?;
    }

    // declarations
    let mut declarations: Vec<String> = Vec::new();
    for st_any in processed.iter() {
        let st = st_any.cast::<pyo3::types::PyDict>().unwrap();
        let kind: Option<String> = st
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        if kind.as_deref() == Some("var") {
            let ty: Option<String> = st
                .get_item("type")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            let ty = ty.unwrap_or_default();
            if is_scalar_type_pc(&ty) {
                let needs_drop = st
                    .get_item("_needs_drop")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract::<bool>().ok())
                    .unwrap_or(false);
                if !needs_drop {
                    let name: String = st
                        .get_item("name")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract().ok())
                        .unwrap_or_default();
                    if !declarations.contains(&name) {
                        declarations.push(name);
                    }
                }
            }
        }
    }
    let blocked = crate::nasm::address_taken(processed.as_any());

    // helper: read_names
    // We'll implement as a recursive function capturing nothing (pure function).
    // Need include_compound_targets flag.
    // Define as nested fn.
    fn read_names(
        value: &Bound<'_, PyAny>,
        include_compound: bool,
    ) -> std::collections::HashSet<String> {
        let mut names = std::collections::HashSet::new();
        if let Ok(list) = value.cast::<pyo3::types::PyList>() {
            for item in list.iter() {
                names.extend(read_names(&item, include_compound));
            }
            return names;
        }
        if !value.is_instance_of::<pyo3::types::PyDict>() {
            return names;
        }
        let dict = value.cast::<pyo3::types::PyDict>().unwrap();
        let kind: Option<String> = dict
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        let kind = kind.unwrap_or_default();
        if kind == "var" && dict.get_item("init").ok().flatten().is_some() {
            let init = dict.get_item("init").unwrap().unwrap();
            return read_names(&init, include_compound);
        }
        if kind == "var" {
            let name: String = dict
                .get_item("name")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok())
                .unwrap_or_default();
            names.insert(name);
            return names;
        }
        if kind == "assign" {
            let target = dict.get_item("target").ok().flatten().unwrap_or_else(|| {
                pyo3::types::PyDict::new(value.py())
                    .into_any()
                    .unbind()
                    .into_bound(value.py())
            });
            let self_update = dict
                .get_item("_self_update")
                .ok()
                .flatten()
                .and_then(|v| v.extract::<bool>().ok())
                .unwrap_or(false);
            if target.is_instance_of::<pyo3::types::PyDict>() {
                let td = target.cast::<pyo3::types::PyDict>().unwrap();
                let tkind: Option<String> = td
                    .get_item("kind")
                    .ok()
                    .flatten()
                    .and_then(|v| v.extract().ok());
                if tkind.as_deref() == Some("var") {
                    if include_compound
                        && (dict
                            .get_item("op")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract::<String>().ok())
                            .unwrap_or_else(|| "=".to_string())
                            != "="
                            || self_update)
                    {
                        let tn: String = td
                            .get_item("name")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_default();
                        names.insert(tn);
                    }
                } else {
                    names.extend(read_names(&target, include_compound));
                }
            } else {
                names.extend(read_names(&target, include_compound));
            }
            let rhs = dict.get_item("value").ok().flatten();
            if let Some(ref rv) = rhs {
                if self_update {
                    if let Ok(rd) = rv.cast::<pyo3::types::PyDict>() {
                        let rkind: Option<String> = rd
                            .get_item("kind")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok());
                        if rkind.as_deref() == Some("binary") {
                            let right = rd.get_item("right").ok().flatten();
                            if let Some(rr) = right {
                                names.extend(read_names(&rr, include_compound));
                                // skip normal rhs
                                return names;
                            }
                        }
                    }
                }
                if let Some(ref rv2) = rhs {
                    names.extend(read_names(rv2, include_compound));
                }
            }
            return names;
        }
        if kind == "assign_multi" {
            let val = dict.get_item("value").ok().flatten();
            if let Some(v) = val {
                names.extend(read_names(&v, include_compound));
            }
            return names;
        }
        if kind == "while" || kind == "for" || kind == "for_in" {
            // A nested loop is a separate data-flow region: collect every
            // reference through the Python helper, as the reference pass does.
            names.extend(call_expr_names(value.py(), value));
            return names;
        }
        // generic
        for (k, v) in dict.iter() {
            let key: String = k.extract().unwrap_or_default();
            if key == "name" || key == "_type" || key == "type" || key == "mutable" {
                continue;
            }
            names.extend(read_names(&v, include_compound));
        }
        names
    }

    // helper: assignments
    fn assignments(value: &Bound<'_, PyAny>) -> std::collections::BTreeMap<String, Vec<Py<PyAny>>> {
        let mut found: std::collections::BTreeMap<String, Vec<Py<PyAny>>> =
            std::collections::BTreeMap::new();
        let _py = value.py();
        if let Ok(list) = value.cast::<pyo3::types::PyList>() {
            for item in list.iter() {
                let sub = assignments(&item);
                for (name, nodes) in sub {
                    found.entry(name).or_default().extend(nodes);
                }
            }
            return found;
        }
        if !value.is_instance_of::<pyo3::types::PyDict>() {
            return found;
        }
        let dict = value.cast::<pyo3::types::PyDict>().unwrap();
        let kind: Option<String> = dict
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        let kind = kind.unwrap_or_default();
        if kind == "assign" {
            let target = dict.get_item("target").ok().flatten();
            if let Some(t) = target {
                if t.is_instance_of::<pyo3::types::PyDict>() {
                    let td = t.cast::<pyo3::types::PyDict>().unwrap();
                    let tkind: Option<String> = td
                        .get_item("kind")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract().ok());
                    if tkind.as_deref() == Some("var") {
                        let name: String = td
                            .get_item("name")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_default();
                        found
                            .entry(name)
                            .or_default()
                            .push(dict.as_any().clone().unbind());
                    }
                }
            }
        } else if kind == "while" || kind == "for" || kind == "for_in" {
            return found;
        } else {
            for (k, v) in dict.iter() {
                let key: String = k.extract().unwrap_or_default();
                if key == "target" || key == "_type" || key == "type" || key == "name" {
                    continue;
                }
                let sub = assignments(&v);
                for (name, nodes) in sub {
                    found.entry(name).or_default().extend(nodes);
                }
            }
        }
        found
    }

    // helper: remove_targets
    fn remove_targets(
        value: &Bound<'_, PyAny>,
        dead: &std::collections::HashSet<String>,
    ) -> Option<Py<PyAny>> {
        let py = value.py();
        if let Ok(list) = value.cast::<pyo3::types::PyList>() {
            let out = pyo3::types::PyList::empty(py);
            for item in list.iter() {
                if let Some(r) = remove_targets(&item, dead) {
                    out.append(r.into_bound(py)).ok();
                }
            }
            return Some(out.into());
        }
        if !value.is_instance_of::<pyo3::types::PyDict>() {
            return Some(value.clone().unbind());
        }
        let dict = value.cast::<pyo3::types::PyDict>().unwrap();
        let kind: Option<String> = dict
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        let kind = kind.unwrap_or_default();
        if kind == "assign" {
            let target = dict.get_item("target").ok().flatten();
            if let Some(t) = target {
                if t.is_instance_of::<pyo3::types::PyDict>() {
                    let td = t.cast::<pyo3::types::PyDict>().unwrap();
                    let tkind: Option<String> = td
                        .get_item("kind")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract().ok());
                    if tkind.as_deref() == Some("var") {
                        let tname: String = td
                            .get_item("name")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_default();
                        let op: String = dict
                            .get_item("op")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok())
                            .unwrap_or_else(|| "=".to_string());
                        let ops = [
                            "=", "+=", "-=", "*=", "&=", "|=", "^=", "<<=", ">>=", ">>>=",
                        ];
                        let pure = dict
                            .get_item("value")
                            .ok()
                            .flatten()
                            .map(|v| {
                                // call Python _pure_expr
                                let m = py.import("protea.optimizer").ok();
                                m.and_then(|mm| mm.getattr("_pure_expr").ok())
                                    .and_then(|f| f.call1((v,)).ok())
                                    .and_then(|r| r.extract::<bool>().ok())
                                    .unwrap_or(false)
                            })
                            .unwrap_or(false);
                        let self_update = dict
                            .get_item("_self_update")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract::<bool>().ok())
                            .unwrap_or(false);
                        let value_names = dict
                            .get_item("value")
                            .ok()
                            .flatten()
                            .map(|v| call_expr_names(py, &v))
                            .unwrap_or_default();
                        if dead.contains(&tname)
                            && ops.contains(&op.as_str())
                            && pure
                            && (self_update || !value_names.contains(&tname))
                        {
                            return None;
                        }
                    }
                }
            }
        }
        if kind == "while" || kind == "for" || kind == "for_in" {
            return Some(dict.as_any().clone().unbind());
        }
        // recurse
        let new_dict = pyo3::types::PyDict::new(py);
        for (k, v) in dict.iter() {
            let _key: String = k.extract().unwrap_or_default();
            if v.is_instance_of::<pyo3::types::PyDict>()
                || v.is_instance_of::<pyo3::types::PyList>()
            {
                if let Some(r) = remove_targets(&v, dead) {
                    new_dict.set_item(k, r.into_bound(py)).ok();
                }
            } else {
                new_dict.set_item(k, v).ok();
            }
        }
        Some(new_dict.into())
    }

    // helper to compare PyList equality via Python? We'll use structural_repr?
    // Main loop
    let mut changed = true;
    while changed {
        changed = false;
        // iterate loops by index
        let n = processed.len();
        for index in 0..n {
            let loop_item = processed.get_item(index).unwrap();
            let loop_dict = match loop_item.cast::<pyo3::types::PyDict>() {
                Ok(d) => d,
                _ => continue,
            };
            let lkind: Option<String> = loop_dict
                .get_item("kind")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            if !matches!(
                lkind.as_deref(),
                Some("while") | Some("for") | Some("for_in")
            ) {
                continue;
            }
            let body = loop_dict.get_item("body").ok().flatten();
            let body = match body {
                Some(b) => b,
                None => continue,
            };
            let body_list = match body.cast::<pyo3::types::PyList>() {
                Ok(l) => l,
                _ => continue,
            };
            if body_list.is_empty() {
                continue;
            }
            let body_assigns = assignments(&body);
            if body_assigns.is_empty() {
                continue;
            }
            // outside reads: read_names of processed except index
            let mut outside = std::collections::HashSet::new();
            // build list without index
            let others = pyo3::types::PyList::empty(py);
            for i in 0..n {
                if i == index {
                    continue;
                }
                others.append(processed.get_item(i).unwrap()).ok();
            }
            outside.extend(read_names(others.as_any(), true));
            if lkind.as_deref() == Some("while") {
                let cond = loop_dict.get_item("cond").ok().flatten();
                if let Some(c) = cond {
                    outside.extend(read_names(&c, true));
                }
            } else if lkind.as_deref() == Some("for_in") {
                let it = loop_dict.get_item("iterable").ok().flatten();
                if let Some(i) = it {
                    outside.extend(read_names(&i, true));
                }
            } else {
                let cond = loop_dict.get_item("cond").ok().flatten();
                if let Some(c) = cond {
                    outside.extend(read_names(&c, true));
                }
                let init = loop_dict.get_item("init").ok().flatten();
                if let Some(i) = init {
                    outside.extend(read_names(&i, true));
                }
                let post = loop_dict.get_item("post").ok().flatten();
                if let Some(pst) = post {
                    outside.extend(read_names(&pst, true));
                }
            }
            let body_reads = read_names(body.as_any(), false);
            let mut dead_names: std::collections::HashSet<String> =
                std::collections::HashSet::new();
            for (name, writes) in body_assigns.iter() {
                if !declarations.contains(name) {
                    continue;
                }
                if blocked.contains(name) {
                    continue;
                }
                if outside.contains(name) {
                    continue;
                }
                if body_reads.contains(name) {
                    continue;
                }
                // check writes
                let mut ok = true;
                for w in writes {
                    let wbound = w.bind(py);
                    let wdict = wbound.cast::<pyo3::types::PyDict>().unwrap();
                    let op: String = wdict
                        .get_item("op")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract().ok())
                        .unwrap_or_else(|| "=".to_string());
                    let ops = [
                        "=", "+=", "-=", "*=", "&=", "|=", "^=", "<<=", ">>=", ">>>=",
                    ];
                    if !ops.contains(&op.as_str()) {
                        ok = false;
                        break;
                    }
                    let val = wdict.get_item("value").ok().flatten();
                    let pure = val
                        .as_ref()
                        .map(|v| {
                            let m = py.import("protea.optimizer").ok();
                            m.and_then(|mm| mm.getattr("_pure_expr").ok())
                                .and_then(|f| f.call1((v,)).ok())
                                .and_then(|r| r.extract::<bool>().ok())
                                .unwrap_or(false)
                        })
                        .unwrap_or(false);
                    if !pure {
                        ok = false;
                        break;
                    }
                    let self_update = wdict
                        .get_item("_self_update")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract::<bool>().ok())
                        .unwrap_or(false);
                    if !self_update {
                        let vnames = val
                            .as_ref()
                            .map(|v| call_expr_names(py, v))
                            .unwrap_or_default();
                        if vnames.contains(name) {
                            ok = false;
                            break;
                        }
                    }
                }
                if ok {
                    dead_names.insert(name.clone());
                }
            }
            if !dead_names.is_empty() {
                let updated = remove_targets(body.as_any(), &dead_names);
                if let Some(u) = updated {
                    let ubound = u.into_bound(py);
                    // compare via Python equality? Check if changed
                    if !structural_equal_py(body.as_any(), ubound.as_any()) {
                        loop_dict.set_item("body", ubound).ok();
                        changed = true;
                    }
                }
            }
        }
    }

    Ok(processed.into())
}

#[pyfunction]
pub fn licm_loop_writes(value: &Bound<'_, PyAny>) -> Vec<String> {
    use std::collections::HashSet;
    fn target_name(target: &Bound<'_, PyAny>) -> Option<String> {
        let dict = target.cast::<pyo3::types::PyDict>().ok()?;
        let kind: Option<String> = dict
            .get_item("kind")
            .ok()
            .flatten()
            .and_then(|v| v.extract().ok());
        if kind.as_deref() != Some("var") {
            return None;
        }
        dict.get_item("name")
            .ok()
            .flatten()
            .and_then(|v| v.extract::<String>().ok())
    }
    fn walk(value: &Bound<'_, PyAny>, written: &mut HashSet<String>) {
        if let Ok(dict) = value.cast::<pyo3::types::PyDict>() {
            let kind: Option<String> = dict
                .get_item("kind")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            match kind.as_deref() {
                Some("assign") | Some("postfix") => {
                    if let Some(target) = dict.get_item("target").ok().flatten() {
                        if let Some(name) = target_name(&target) {
                            written.insert(name);
                        }
                    }
                }
                Some("assign_multi") => {
                    if let Some(targets) = dict.get_item("targets").ok().flatten() {
                        if let Ok(list) = targets.cast::<pyo3::types::PyList>() {
                            for target in list.iter() {
                                if let Some(name) = target_name(&target) {
                                    written.insert(name);
                                }
                            }
                        }
                    }
                }
                Some("call") => {
                    let is_method = dict
                        .get_item("_method")
                        .ok()
                        .flatten()
                        .and_then(|v| v.extract::<bool>().ok())
                        .unwrap_or(false);
                    if is_method {
                        let method_name: Option<String> = dict
                            .get_item("_method_name")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok());
                        if matches!(
                            method_name.as_deref(),
                            Some("push")
                                | Some("set")
                                | Some("pop")
                                | Some("insert")
                                | Some("remove")
                                | Some("clear")
                                | Some("free")
                        ) {
                            if let Some(args) = dict.get_item("args").ok().flatten() {
                                if let Ok(list) = args.cast::<pyo3::types::PyList>() {
                                    if let Some(first) = list.iter().next() {
                                        if let Some(name) = target_name(&first) {
                                            written.insert(name);
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                _ => {}
            }
            for (_key, child) in dict.iter() {
                if child.cast::<pyo3::types::PyDict>().is_ok()
                    || child.cast::<pyo3::types::PyList>().is_ok()
                    || child.cast::<pyo3::types::PyTuple>().is_ok()
                {
                    walk(&child, written);
                }
            }
        } else if let Ok(list) = value.cast::<pyo3::types::PyList>() {
            for item in list.iter() {
                if item.cast::<pyo3::types::PyDict>().is_ok()
                    || item.cast::<pyo3::types::PyList>().is_ok()
                    || item.cast::<pyo3::types::PyTuple>().is_ok()
                {
                    walk(&item, written);
                }
            }
        } else if let Ok(tuple) = value.cast::<pyo3::types::PyTuple>() {
            for item in tuple.iter() {
                if item.cast::<pyo3::types::PyDict>().is_ok()
                    || item.cast::<pyo3::types::PyList>().is_ok()
                    || item.cast::<pyo3::types::PyTuple>().is_ok()
                {
                    walk(&item, written);
                }
            }
        }
    }
    let mut written: HashSet<String> = HashSet::new();
    walk(value, &mut written);
    written.into_iter().collect()
}

#[pyfunction]
pub fn reassigned_to_unknown_sign(
    value: &Bound<'_, PyAny>,
    non_negative: Vec<String>,
) -> Vec<String> {
    use std::collections::HashSet;
    fn walk<'py>(value: &Bound<'py, PyAny>, non_negative: &Vec<String>, bad: &mut HashSet<String>) {
        if let Ok(dict) = value.cast::<pyo3::types::PyDict>() {
            let kind: Option<String> = dict
                .get_item("kind")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            match kind.as_deref() {
                Some("var") => {
                    if dict.contains("type").unwrap_or(false) {
                        if let Some(name) = dict
                            .get_item("name")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract::<String>().ok())
                        {
                            bad.insert(name);
                        }
                    }
                }
                Some("for_in") => {
                    for key in ["name", "index_name"] {
                        if let Some(name) = dict
                            .get_item(key)
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract::<String>().ok())
                        {
                            bad.insert(name);
                        }
                    }
                }
                Some("match") => {
                    bad.insert("*".to_string());
                    return;
                }
                Some("assign") => {
                    if let Some(target) = dict.get_item("target").ok().flatten() {
                        if let Ok(target_dict) = target.cast::<pyo3::types::PyDict>() {
                            let target_kind: Option<String> = target_dict
                                .get_item("kind")
                                .ok()
                                .flatten()
                                .and_then(|v| v.extract().ok());
                            if target_kind.as_deref() == Some("var") {
                                if let Some(name) = target_dict
                                    .get_item("name")
                                    .ok()
                                    .flatten()
                                    .and_then(|v| v.extract::<String>().ok())
                                {
                                    let op: String = dict
                                        .get_item("op")
                                        .ok()
                                        .flatten()
                                        .and_then(|v| v.extract().ok())
                                        .unwrap_or_else(|| "=".to_string());
                                    let right = dict.get_item("value").ok().flatten();
                                    let keeps_sign = (op == "=" || op == "+=")
                                        && right
                                            .as_ref()
                                            .map(|r| is_non_negative_expr(r, non_negative.clone()))
                                            .unwrap_or(false);
                                    if !keeps_sign {
                                        bad.insert(name);
                                    }
                                }
                            }
                        }
                    }
                }
                _ => {}
            }
            for (_key, child) in dict.iter() {
                if child.cast::<pyo3::types::PyDict>().is_ok()
                    || child.cast::<pyo3::types::PyList>().is_ok()
                    || child.cast::<pyo3::types::PyTuple>().is_ok()
                {
                    walk(&child, non_negative, bad);
                }
            }
        } else if let Ok(list) = value.cast::<pyo3::types::PyList>() {
            for item in list.iter() {
                if item.cast::<pyo3::types::PyDict>().is_ok()
                    || item.cast::<pyo3::types::PyList>().is_ok()
                    || item.cast::<pyo3::types::PyTuple>().is_ok()
                {
                    walk(&item, non_negative, bad);
                }
            }
        } else if let Ok(tuple) = value.cast::<pyo3::types::PyTuple>() {
            for item in tuple.iter() {
                if item.cast::<pyo3::types::PyDict>().is_ok()
                    || item.cast::<pyo3::types::PyList>().is_ok()
                    || item.cast::<pyo3::types::PyTuple>().is_ok()
                {
                    walk(&item, non_negative, bad);
                }
            }
        }
    }
    let mut bad: HashSet<String> = HashSet::new();
    walk(value, &non_negative, &mut bad);
    bad.into_iter().collect()
}
