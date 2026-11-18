use pyo3::prelude::*;
use rayon::prelude::*;

#[pyfunction]
pub fn scan_nasm_file(path: &str, directive: &str) -> Vec<String> {
    let content = std::fs::read_to_string(path).unwrap_or_default();
    let mut symbols: Vec<String> = Vec::new();
    for raw in content.lines() {
        let code = raw.split(';').next().unwrap_or("").trim();
        // match "directive ..."
        let prefix = format!("{} ", directive);
        if !code.starts_with(&prefix) {
            continue;
        }
        let rest = &code[prefix.len()..];
        for item in rest.split(',') {
            let item = item.trim();
            if item.is_empty() {
                continue;
            }
            let token = item.split_whitespace().next().unwrap_or("");
            let symbol = token.split(':').next().unwrap_or("");
            if !symbol.is_empty() {
                symbols.push(symbol.to_string());
            }
        }
    }
    symbols
}

#[pyfunction]
pub fn scan_nasm_files(paths: Vec<String>, directive: String) -> Vec<Vec<String>> {
    paths
        .par_iter()
        .map(|p| scan_nasm_file(p, &directive))
        .collect()
}

#[pyfunction]
pub fn address_taken(statements: &Bound<'_, PyAny>) -> Vec<String> {
    let mut result: std::collections::HashSet<String> = std::collections::HashSet::new();
    fn walk(value: &Bound<'_, PyAny>, result: &mut std::collections::HashSet<String>) {
        if let Ok(dict) = value.cast::<pyo3::types::PyDict>() {
            let kind: Option<String> = dict
                .get_item("kind")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            let op: Option<String> = dict
                .get_item("op")
                .ok()
                .flatten()
                .and_then(|v| v.extract().ok());
            if kind.as_deref() == Some("unary")
                && (op.as_deref() == Some("&")
                    || op.as_deref() == Some("&mut")
                    || op.as_deref() == Some("&raw"))
            {
                let mut target = dict.get_item("value").ok().flatten();
                while let Some(t) = &target {
                    if let Ok(td) = t.cast::<pyo3::types::PyDict>() {
                        let tk: Option<String> = td
                            .get_item("kind")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok());
                        if tk.as_deref() == Some("index") {
                            target = td.get_item("base").ok().flatten();
                            continue;
                        }
                    }
                    break;
                }
                if let Some(t) = target {
                    if let Ok(td) = t.cast::<pyo3::types::PyDict>() {
                        let tk: Option<String> = td
                            .get_item("kind")
                            .ok()
                            .flatten()
                            .and_then(|v| v.extract().ok());
                        if tk.as_deref() == Some("var") {
                            if let Some(name) = td
                                .get_item("name")
                                .ok()
                                .flatten()
                                .and_then(|v| v.extract::<String>().ok())
                            {
                                result.insert(name);
                            }
                        }
                    }
                }
            }
            for (_, v) in dict.iter() {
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
    walk(statements, &mut result);
    result.into_iter().collect()
}
