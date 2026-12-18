// Limits and special values of the `f16` type (binary16). Experimental: every
// declaration that names the type opts in with `@experimental_f16`.

@experimental_f16
pub const MAX: f16 = 65504.0;

@experimental_f16
pub const MIN: f16 = -65504.0;

@experimental_f16
pub const BITS: i64 = 16;

// Smallest normal value (2^-14), and its negation.
@experimental_f16
pub const MIN_POS: f16 = 6.103515625e-5;

@experimental_f16
pub const MIN_NEG: f16 = -6.103515625e-5;

// See `std::f64` for why these are methods instead of constants.
pub class f16 {
    @experimental_f16
    pub fn nan() -> f16 {
        from_bits_f32(0x7FC00000) as f16
    }

    @experimental_f16
    pub fn inf() -> f16 {
        from_bits_f32(0x7F800000) as f16
    }

    @experimental_f16
    pub fn neg_inf() -> f16 {
        from_bits_f32(0xFF800000) as f16
    }
}
