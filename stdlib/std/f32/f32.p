// Limits and special values of the `f32` type: the single-precision mirror of
// `std::f64`.

pub const MAX: f32 = 3.4028234663852886e38;
pub const MIN: f32 = -3.4028234663852886e38;

// Smallest normal value (2^-126), and its negation.
pub const MIN_POS: f32 = 1.1754943508222875e-38;
pub const MIN_NEG: f32 = -1.1754943508222875e-38;

pub const EPSILON: f32 = 1.1920928955078125e-7;
pub const BITS: i64 = 32;

// See `std::f64` for why these are functions and not constants.
// See `std::f64` for why these are methods instead of constants.
pub class f32 {
    pub fn nan() -> f32 {
        from_bits_f32(0x7FC00000)
    }

    pub fn inf() -> f32 {
        from_bits_f32(0x7F800000)
    }

    pub fn neg_inf() -> f32 {
        from_bits_f32(0xFF800000)
    }
}
