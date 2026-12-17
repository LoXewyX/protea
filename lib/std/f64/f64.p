// Limits and special values of the `f64` type. They live here rather than in
// `std::math` because they describe the format, not a mathematical function:
// `f64::MAX` says nothing about arithmetic.

// Largest finite value, and its negation.
pub const MAX: f64 = 1.7976931348623157e308;
pub const MIN: f64 = -1.7976931348623157e308;

// Smallest normal value (2^-1022), and its negation. Below this magnitude the
// format slowly loses significand bits down to the subnormal range.
pub const MIN_POS: f64 = 2.2250738585072014e-308;
pub const MIN_NEG: f64 = -2.2250738585072014e-308;

// Difference between 1.0 and the next representable value.
pub const EPSILON: f64 = 2.220446049250313e-16;
pub const BITS: i64 = 64;

// A module constant must be a literal and no literal spells NaN or an infinity,
// so the three specials are zero-cost functions: each body is the `from_bits`
// intrinsic, which the inliner collapses into one constant load. Call them as
// `f64::nan()`, `f64::inf()`, `f64::neg_inf()`.
// A module constant must be a literal and no literal spells NaN or an infinity,
// so the three specials are methods on the type instead: each body is the
// `from_bits` intrinsic, which the inliner collapses into one constant load.
// They are called as `f64::nan()`, `f64::inf()` and `f64::neg_inf()`.
pub class f64 {
    pub fn nan() -> f64 {
        from_bits_f64(0x7FF8000000000000)
    }

    pub fn inf() -> f64 {
        from_bits_f64(0x7FF0000000000000)
    }

    pub fn neg_inf() -> f64 {
        from_bits_f64(0xFFF0000000000000)
    }
}
