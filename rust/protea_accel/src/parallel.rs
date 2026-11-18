use pyo3::prelude::*;
use rayon::prelude::*;

#[pyfunction]
pub fn parallel_sum(values: Vec<i64>) -> i64 {
    values.par_iter().sum()
}

#[pyfunction]
pub fn parallel_sum_f64(values: Vec<f64>) -> f64 {
    values.par_iter().sum()
}

#[pyfunction]
pub fn fast_count_lines(text: &str) -> usize {
    text.lines().count()
}

#[pyfunction]
pub fn count_byte(text: &str, needle: u8) -> usize {
    text.as_bytes().par_iter().filter(|&&b| b == needle).count()
}

#[pyfunction]
pub fn fnv1a_64(text: &str) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325;
    for &b in text.as_bytes() {
        hash ^= b as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

#[pyfunction]
pub fn parallel_map_add(values: Vec<i64>, delta: i64) -> Vec<i64> {
    values.par_iter().map(|&v| v + delta).collect()
}
