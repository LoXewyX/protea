mod ast;
mod lexer;
mod literals;
mod nasm;
mod optimizer;
mod parallel;
mod text;

use ast::*;
use lexer::*;
use literals::*;
use nasm::*;
use optimizer::*;
use parallel::*;
use pyo3::prelude::*;
use text::*;

#[pymodule]
fn protea_accel(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(parallel_sum, m)?)?;
    m.add_function(wrap_pyfunction!(parallel_sum_f64, m)?)?;
    m.add_function(wrap_pyfunction!(fast_count_lines, m)?)?;
    m.add_function(wrap_pyfunction!(count_byte, m)?)?;
    m.add_function(wrap_pyfunction!(fnv1a_64, m)?)?;
    m.add_function(wrap_pyfunction!(parallel_map_add, m)?)?;
    m.add_function(wrap_pyfunction!(parse_integer, m)?)?;
    m.add_function(wrap_pyfunction!(split_lines, m)?)?;
    m.add_function(wrap_pyfunction!(is_identifier, m)?)?;
    m.add_function(wrap_pyfunction!(find_substring, m)?)?;
    m.add_function(wrap_pyfunction!(constant_int_value, m)?)?;
    m.add_function(wrap_pyfunction!(try_fold_unary, m)?)?;
    m.add_function(wrap_pyfunction!(try_fold_binary, m)?)?;
    m.add_function(wrap_pyfunction!(is_non_negative_expr, m)?)?;
    m.add_function(wrap_pyfunction!(is_literal, m)?)?;
    m.add_function(wrap_pyfunction!(replace_constants, m)?)?;
    m.add_function(wrap_pyfunction!(address_taken, m)?)?;
    m.add_function(wrap_pyfunction!(expr_names, m)?)?;
    m.add_function(wrap_pyfunction!(eliminate_dead_stores, m)?)?;
    m.add_function(wrap_pyfunction!(propagate_constants, m)?)?;
    m.add_function(wrap_pyfunction!(eliminate_dead_loop_accumulators, m)?)?;
    m.add_function(wrap_pyfunction!(expr_parity, m)?)?;
    m.add_function(wrap_pyfunction!(licm_loop_writes, m)?)?;
    m.add_function(wrap_pyfunction!(reassigned_to_unknown_sign, m)?)?;
    m.add_function(wrap_pyfunction!(pure_expr, m)?)?;
    m.add_function(wrap_pyfunction!(scan_nasm_file, m)?)?;
    m.add_function(wrap_pyfunction!(scan_nasm_files, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize, m)?)?;
    m.add_function(wrap_pyfunction!(decode_number, m)?)?;
    m.add_function(wrap_pyfunction!(decode_string_literal, m)?)?;
    m.add_function(wrap_pyfunction!(decode_bytes_literal, m)?)?;
    m.add_function(wrap_pyfunction!(decode_char_literal, m)?)?;
    m.add_function(wrap_pyfunction!(parse_integer_digits_py, m)?)?;
    m.add_function(wrap_pyfunction!(set_intrinsic_names, m)?)?;
    m.add_function(wrap_pyfunction!(ast_var_counts, m)?)?;
    m.add_function(wrap_pyfunction!(ast_names, m)?)?;
    m.add_function(wrap_pyfunction!(ast_updated_var_names, m)?)?;
    m.add_function(wrap_pyfunction!(ast_call_count, m)?)?;
    m.add_function(wrap_pyfunction!(ast_contains_call, m)?)?;
    m.add_function(wrap_pyfunction!(xmm_f64_loops_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(set_builtin_names, m)?)?;
    m.add_function(wrap_pyfunction!(ast_nonintrinsic_call_count, m)?)?;
    m.add_function(wrap_pyfunction!(ast_nested_call_staging_pressure, m)?)?;
    m.add_function(wrap_pyfunction!(ast_call_end_positions, m)?)?;
    m.add_function(wrap_pyfunction!(ast_written_names, m)?)?;
    m.add_function(wrap_pyfunction!(ast_find_range_call_args, m)?)?;
    m.add_function(wrap_pyfunction!(ast_find_slice_literal_nodes, m)?)?;
    m.add_function(wrap_pyfunction!(ast_address_taken_by_block, m)?)?;
    m.add_function(wrap_pyfunction!(ast_address_taken_names, m)?)?;
    m.add_function(wrap_pyfunction!(ast_fill_locations, m)?)?;
    Ok(())
}

