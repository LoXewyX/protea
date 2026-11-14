use std::io;
fn main() {
    var left: i64[4] = [1, 2, 3, 4];
    var right: i64[4] = [10, 20, 30, 40];
    var sum: i64[4] = [0, 0, 0, 0];

    // AVX2: four wrapping 64-bit integer additions. The compiler dispatches
    // to VPADDQ only when CPU + OS YMM-state support are both available.
    avx2_add_i64x4(&raw sum[0], &raw left[0], &raw right[0]);
    for sum_value in sum {
        io::println(sum_value);
    }
    io::println();

    var bits_a: i64[4] = [15, 7, 12, 9];
    var bits_b: i64[4] = [3, 6, 10, 8];
    var bits_out: i64[4] = [0, 0, 0, 0];

    // AVX: 256-bit raw-bitwise AND, with a scalar fallback.
    avx_and_i64x4(&raw bits_out[0], &raw bits_a[0], &raw bits_b[0]);
    for bits_value in bits_out {
        io::println(bits_value);
    }

    0
}
