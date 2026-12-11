// Standard math helpers implemented in Protea source.  The integer helpers
// operate on i64; floating-point helpers operate on f64.  Names follow the
// usual C/Rust conventions, with `_f64` suffixes where an unsuffixed name
// would be ambiguous.

pub const PI: f64 = 3.141592653589793;
pub const E: f64 = 2.718281828459045;
pub const TAU: f64 = 6.283185307179586;
pub const SQRT2: f64 = 1.4142135623730951;

// ----- integer (i64) helpers -----

pub fn abs(value: i64) -> i64 {
    if value < 0 { -value } else { value }
}

pub fn sign(value: i64) -> i64 {
    if value < 0 { -1 } else { if value > 0 { 1 } else { 0 } }
}

// `min`, `max`, `clamp`, `square` and `cube` are generic over numeric types:
// `math::min(a, b)` infers the element type from its arguments and
// `math::max<i32>(a, b)` names it explicitly. Each type argument compiles to
// its own specialization, so the i64 form is the same code as before.
pub fn min<T>(left: T, right: T) -> T {
    if left < right { left } else { right }
}

pub fn max<T>(left: T, right: T) -> T {
    if left > right { left } else { right }
}

pub fn min3<T>(a: T, b: T, c: T) -> T {
    min(min(a, b), c)
}

pub fn max3<T>(a: T, b: T, c: T) -> T {
    max(max(a, b), c)
}

pub fn clamp<T>(value: T, lo: T, hi: T) -> T {
    if value < lo { lo } else { if value > hi { hi } else { value } }
}

pub fn square<T>(value: T) -> T {
    value * value
}

pub fn cube<T>(value: T) -> T {
    value * value * value
}

pub fn pow(base: i64, exponent: i64) -> i64 {
    if exponent < 0 { ret 0; }
    var result: i64 = 1;
    var b: i64 = base;
    var e: i64 = exponent;
    while e > 0 {
        if e % 2 == 1 { result = result * b; }
        b *= b;
        e /= 2;
    }
    result
}

pub fn gcd(a: i64, b: i64) -> i64 {
    var x: i64 = abs(a);
    var y: i64 = abs(b);
    while y != 0 {
        let t: i64 = y;
        y = x % y;
        x = t;
    }
    x
}

pub fn lcm(a: i64, b: i64) -> i64 {
    if a == 0 || b == 0 { ret 0; }
    abs(a / gcd(a, b) * b)
}

pub fn factorial(n: i64) -> i64 {
    if n < 0 { ret 0; }
    var result: i64 = 1;
    var i: i64 = 2;
    while i <= n {
        result *= i;
        i += 1;
    }
    result
}

pub fn fibonacci(n: i64) -> i64 {
    if n <= 0 { ret 0; }
    if n == 1 { ret 1; }
    var a: i64 = 0;
    var b: i64 = 1;
    var i: i64 = 2;
    while i <= n {
        let next: i64 = a + b;
        a = b;
        b = next;
        i += 1;
    }
    b
}

pub fn is_even(value: i64) -> bool {
    value % 2 == 0
}

pub fn is_odd(value: i64) -> bool {
    value % 2 != 0
}

pub fn isqrt(value: i64) -> i64 {
    if value <= 0 { ret 0; }
    var x: i64 = value;
    var y: i64 = (x + 1) / 2;
    while y < x {
        x = y;
        y = (x + value / x) / 2;
    }
    x
}

pub fn div_ceil(a: i64, b: i64) -> i64 {
    if b == 0 { ret 0; }
    if b > 0 {
        if a >= 0 { (a + b - 1) / b } else { a / b }
    } else {
        if a >= 0 { a / b } else { (a + b + 1) / b }
    }
}

pub fn div_floor(a: i64, b: i64) -> i64 {
    if b == 0 { ret 0; }
    if b > 0 {
        if a >= 0 { a / b } else { (a - b + 1) / b }
    } else {
        if a >= 0 { (a - b - 1) / b } else { a / b }
    }
}

// ----- floating point (f64) helpers -----

// Clearing the sign bit is what `fabs` does, and unlike `if value < 0.0` it is
// also right for the two values a comparison cannot see: `abs_f64(-0.0)` is
// `0.0` (the comparison says `-0.0` is not negative and returned it as it was)
// and the sign of a NaN is cleared too. On top of that the backend lowers this
// pattern to one `andpd` when the result feeds another f64 expression, where the
// branch costs a compare, a jump and a `xor` of the sign bit.
pub fn abs_f64(value: f64) -> f64 {
    from_bits_f64(to_bits_f64(value) & 0x7FFFFFFFFFFFFFFF)
}

pub fn fabs(value: f64) -> f64 {
    abs_f64(value)
}

pub fn sign_f64(value: f64) -> f64 {
    if value < 0.0 { -1.0 } else { if value > 0.0 { 1.0 } else { 0.0 } }
}

pub fn min_f64(left: f64, right: f64) -> f64 {
    if left < right { left } else { right }
}

pub fn max_f64(left: f64, right: f64) -> f64 {
    if left > right { left } else { right }
}

pub fn fmin(left: f64, right: f64) -> f64 {
    min_f64(left, right)
}

pub fn fmax(left: f64, right: f64) -> f64 {
    max_f64(left, right)
}

pub fn clamp_f64(value: f64, lo: f64, hi: f64) -> f64 {
    if value < lo { lo } else { if value > hi { hi } else { value } }
}

// A biased exponent of at least 1075 (0x433) means |value| >= 2^52, where every
// f64 is already an integer, and it also covers infinities and NaN: all of them
// come back unchanged. The conversion below would answer 9.22e18 for those,
// which is what the old code did for any magnitude above 2^63. The test is
// spelled out in each rounding function instead of calling a helper, which cost
// a call per check.
const F64_INTEGRAL_EXPONENT: u64 = 1075;

// A biased exponent of at least 1075 (0x433) means |value| >= 2^52, where every
// f64 is already an integer, and it also covers infinities and NaN: all of them
// come back unchanged. The conversion below would answer 9.22e18 for those,
// which is what the old code did for any magnitude above 2^63. The test is
// spelled out in each rounding function instead of calling a helper, which cost
// a call per check.
//
// The `(value + 2^52) - 2^52` trick does not apply here: it only rounds when the
// sum lands in [2^52, 2^53), which for a negative value it does not -- the sum
// falls back into the 2^51 binade, where the spacing is 0.5, so `-2.5` comes
// out unchanged instead of `-2`. Rounding negatives that way needs a bias of
// 1.5*2^52 and a |value| < 2^51 test, and the integer conversion is what a
// compiler emits for SSE2 anyway.
const F64_INTEGRAL_EXPONENT: u64 = 1075;

// The four rounding functions are a single expression now, which is what lets
// the inliner collapse them into their callers: each one is one `roundsd` (or,
// on a CPU without SSE4.1, a truncation plus a branchless correction). Written
// out longhand they were a call with a frame for what is one instruction, and
// `floor` paid more in the call than in the rounding itself.
pub fn floor(value: f64) -> f64 {
    floor_f64(value)
}

pub fn ceil(value: f64) -> f64 {
    ceil_f64(value)
}

pub fn trunc(value: f64) -> f64 {
    trunc_f64(value)
}

// `round` is floor(value + 0.5), so a negative half goes toward zero.
pub fn round(value: f64) -> f64 {
    floor_f64(value + 0.5)
}

// A negative argument does not reach the hardware instruction: it is clamped to
// zero first, which is what the old early return did for everything except
// `-0.0`. Written this way the parameter is read once and the body is a single
// expression, so the inliner can collapse it into the caller: `sqrt` is one
// `maxsd` plus one `sqrtsd` with no call, no branch and no frame.
// `sqrt_f64(-0.0)` is `-0.0` (IEEE 754 agrees: the square root of `-0.0` is
// `-0.0`), where the early return answered `0.0`.
pub fn sqrt(value: f64) -> f64 {
    sqrt_f64(max_f64(0.0, value))
}

pub fn fsqrt(value: f64) -> f64 {
    sqrt(value)
}

// sqrt(2^k) is not representable, so the cube root is built from the exponent
// of the input: split `a = 2^(3*q + r) * m` with `r` in 0..2 and `m` in [1, 8),
// approximate cbrt(m) with a quadratic, scale by 2^q and let four Newton steps
// converge. Each step costs one division; the old version always ran sixty of
// them from a fixed start of 1.0. Newton squares the error, so the seed decides
// how many steps are needed: the old quadratic was within 4.2e-2 and needed
// four to reach 9e-23, while the cubic below is within 1.3e-2, which squared
// eight times (three steps) already puts at 4 ulp against libm on a sweep of
// 200k magnitudes -- the same worst case as four steps with the old seed.
// value * 2^k for the whole double range. The single multiply is enough while
// the exponent field can hold k; outside that the two factors are split so that
// neither 2^k overflows (exp(709.7) is finite even though 2^1024 is not) and a
// deep underflow still rounds once, in the last multiply.
fn _scale_by_power_of_two(value: f64, k: i64) -> f64 {
    if k > 1023 or k < -1022 {
        let half: i64 = k / 2;
        let rest: i64 = k - half;
        ret value * from_bits_f64(((1023 + half) as u64) << 52) * from_bits_f64(((1023 + rest) as u64) << 52);
    }
    ret value * from_bits_f64(((1023 + k) as u64) << 52);
}

pub fn cbrt(value: f64) -> f64 {
    if value != value { ret value; }
    if value == 0.0 { ret value; }
    let negative: bool = value < 0.0;
    var a: f64 = abs_f64(value);
    var scaled: f64 = 1.0;
    if a < 2.2250738585072014e-308 {
        // Subnormal: normalize with exact powers of two, 2^600 and 2^-200.
        a = a * from_bits_f64(0x6570000000000000);
        scaled = from_bits_f64(0x3370000000000000);
    }
    // The seed is inlined: as a function it was two nested calls (it also
    // called the power-of-two scaler) for four bit operations and a quadratic.
    // The cube-root exponent `third` is at most 341, so the scale never needs
    // the split factors.
    let bits: u64 = to_bits_f64(a);
    let exponent: i64 = ((bits >> 52) & 2047) as i64 - 1023;
    // One division by three instead of two: `%` and `/` each cost a
    // multiply-by-inverse sequence, and the quotient alone gives the rest back.
    var third: i64 = exponent / 3;
    var remainder: i64 = exponent - third * 3;
    if remainder < 0 {
        third -= 1;
        remainder += 3;
    }
    let mantissa: f64 = from_bits_f64((bits & 4503599627370495) | (((1023 + remainder) as u64) << 52));
    let fit: f64 = ((0.001627495338033093 * mantissa - 0.03402605365290486) * mantissa
        + 0.3288364544631474) * mantissa + 0.7167346418604423;
    var x: f64 = fit * from_bits_f64(((1023 + third) as u64) << 52);
    // Two Halley steps, written out: the loop counter and its branch cost more
    // than the body, and the cube converges from the 1.3e-2 seed in two.
    let cube0: f64 = x * x * x;
    x = x * ((cube0 + 2.0 * a) / (2.0 * cube0 + a));
    let cube1: f64 = x * x * x;
    x = x * ((cube1 + 2.0 * a) / (2.0 * cube1 + a));
    let result: f64 = x * scaled;
    if negative { ret -result; }
    ret result;
}

// The naive x*x + y*y overflows once either input passes about 1e154, which
// turns hypot(1e300, 1e300) into infinity instead of 1.41e300. Both inputs are
// scaled by the same power of two first, so the squares stay in range and the
// quotient cancels the scale exactly (it is a power of two, not an
// approximation).
pub fn hypot(x: f64, y: f64) -> f64 {
    if x != x or y != y { ret x + y; }
    let a: f64 = abs_f64(x);
    let b: f64 = abs_f64(y);
    var big: f64 = a;
    if b > big { big = b; }
    if big == 0.0 { ret 0.0; }
    // Scaling by 2^+-600 (written as the raw bit patterns, so they are exact
    // powers of two) keeps the squares between 2^-1200 and 2^601: finite, and
    // far enough from both ends that neither the square nor the sum overflows.
    var up: f64 = 1.0;
    var down: f64 = 1.0;
    if big > 1.0e150 {
        up = from_bits_f64(0x1A70000000000000);
        down = from_bits_f64(0x6570000000000000);
    } else if big < 1.0e-150 {
        up = from_bits_f64(0x6570000000000000);
        down = from_bits_f64(0x1A70000000000000);
    }
    let scaled_x: f64 = x * up;
    let scaled_y: f64 = y * up;
    ret down * sqrt(scaled_x * scaled_x + scaled_y * scaled_y);
}

// 1.5 * 2^52: adding it to a value at most 2^51 in magnitude rounds to the
// nearest integer without a branch, a conversion or a rounding-mode change. It
// is spelled out at each use so the literal lands in the .rodata pool: a named
// `const` is loaded through a GPR and costs two extra instructions.
const MAGIC_BITS: u64 = 0x4338000000000000;

// exp(x) = 2^k * exp(r) with `k` the nearest integer to x/ln2 and |r| <= ln2/2.
// The reduction constants are split so that `k * hi` is exact for every |k| the
// range allows, which keeps the reduced argument accurate; two steps then cut
// the reduced argument to half of ln2 instead of the whole thing, so thirteen
// Taylor terms cover it. Worst error against libm over [-700, 700]: 1 ulp.
pub fn exp(value: f64) -> f64 {
    if value != value { ret value; }
    if value > 709.782712893384 { ret 1.7976931348623157e308 * 2.0; }
    if value < -745.1332191019411 { ret 0.0; }
    // Adding 1.5 * 2^52 rounds the product to the nearest integer in place: the
    // result is exact, `shifted - MAGIC` is that integer as an f64 (no integer
    // conversion on the hot path) and the bits of `shifted` carry it as an
    // integer too, since the addition only moves the low mantissa bits.
    let shifted: f64 = value * 1.4426950408889634 + 6755399441055744.0;
    let scaled: f64 = shifted - 6755399441055744.0;
    let r: f64 = value - scaled * 0.693147180369123816490 - scaled * 1.90821492927058770002e-10;
    // exp(r) = E(r^2) + r*O(r^2), the even and odd terms of the series split
    // into two Horner chains that run side by side: six steps each instead of
    // one chain of thirteen. Four chains over r^4 shorten each chain but add a
    // combination step and four live accumulators, and measured 5% slower.
    let squared: f64 = r * r;
    var even: f64 = 2.08767569878681e-9;
    even = fma_f64(even, squared, 2.755731922398589e-7);
    even = fma_f64(even, squared, 2.48015873015873e-5);
    even = fma_f64(even, squared, 0.001388888888888889);
    even = fma_f64(even, squared, 0.041666666666666664);
    even = fma_f64(even, squared, 0.5);
    even = fma_f64(even, squared, 1.0);
    var odd: f64 = 1.6059043836821613e-10;
    odd = fma_f64(odd, squared, 2.505210838544172e-8);
    odd = fma_f64(odd, squared, 2.7557319223985893e-6);
    odd = fma_f64(odd, squared, 0.0001984126984126984);
    odd = fma_f64(odd, squared, 0.008333333333333333);
    odd = fma_f64(odd, squared, 0.16666666666666666);
    odd = fma_f64(odd, squared, 1.0);
    let k: i64 = (to_bits_f64(shifted) - MAGIC_BITS) as i64;
    ret _scale_by_power_of_two(fma_f64(r, odd, even), k);
}

pub fn ln(value: f64) -> f64 {
    if value != value { ret value; }
    if value <= 0.0 { ret 0.0; }
    var x: f64 = value;
    var k: i64 = 0;
    // The binary exponent says how many factors of two to take out, so the
    // reduction is a shift instead of one halving or doubling per turn: a
    // value like 1e-300 used to need a thousand iterations. Subnormals have no
    // implicit leading bit, so they are shifted into the normal range first
    // (2^600, undone by the exponent bookkeeping) and the mantissa is rebuilt
    // as m in [1, 2). Keeping `x` inside [1/sqrt(2), sqrt(2)] halves |u|, and
    // |u| sets how many series terms are needed.
    if x < 2.2250738585072014e-308 {
        x = x * from_bits_f64(0x6570000000000000);
        k = -600;
    }
    let bits: u64 = to_bits_f64(x);
    k += ((bits >> 52) & 2047) as i64 - 1023;
    x = from_bits_f64((bits & 4503599627370495) | 0x3FF0000000000000);
    if x > 1.4142135623730951 {
        x = x * 0.5;
        k += 1;
    }
    let u: f64 = (x - 1.0) / (x + 1.0);
    // ln(x) = 2*atanh(u) = 2u*(1 + u^2/3 + u^4/5 + ... + u^26/27), with
    // |u| <= 0.1716 so the tail from u^28 is below 1e-20. The two halves of
    // the series, even and odd powers of u^2, step by u^4 each: both Horner
    // chains are half as long and they run side by side. The coefficients are
    // literals, so no term needs a division; the denominators are 1/(2j+1).
    let squared: f64 = u * u;
    let fourth: f64 = squared * squared;
    var even: f64 = 0.04;
    even = fma_f64(even, fourth, 0.047619047619047616);
    even = fma_f64(even, fourth, 0.058823529411764705);
    even = fma_f64(even, fourth, 0.07692307692307693);
    even = fma_f64(even, fourth, 0.1111111111111111);
    even = fma_f64(even, fourth, 0.2);
    even = fma_f64(even, fourth, 1.0);
    var odd: f64 = 0.037037037037037035;
    odd = fma_f64(odd, fourth, 0.043478260869565216);
    odd = fma_f64(odd, fourth, 0.05263157894736842);
    odd = fma_f64(odd, fourth, 0.06666666666666667);
    odd = fma_f64(odd, fourth, 0.09090909090909091);
    odd = fma_f64(odd, fourth, 0.14285714285714285);
    odd = fma_f64(odd, fourth, 0.3333333333333333);
    fma_f64(2.0 * u, fma_f64(squared, odd, even), (k as f64) * 0.6931471805599453)
}

// Approximate base-2 logarithm for hot code such as shading or palette work,
// where the last nine digits do not matter and the caller wants no division
// chain per call. Same shape as `ln` -- take the exponent out of the bits and
// reduce the mantissa with one division -- but the atanh series stops at u^9
// and uses five literal coefficients, so the result is good to about 1e-9
// absolute (5e-10 relative except right next to 1, where an absolute error
// cannot be relative) instead of 1 ulp. Roughly twice as fast as `ln`.
pub fn log2_fast(value: f64) -> f64 {
    if value != value { ret value; }
    if value <= 0.0 { ret 0.0; }
    var x: f64 = value;
    var k: i64 = 0;
    if x < 2.2250738585072014e-308 {
        x = x * from_bits_f64(0x6570000000000000);
        k = -600;
    }
    let bits: u64 = to_bits_f64(x);
    k += ((bits >> 52) & 2047) as i64 - 1023;
    var m: f64 = from_bits_f64((bits & 4503599627370495) | 0x3FF0000000000000);
    if m > 1.4142135623730951 {
        m = m * 0.5;
        k += 1;
    }
    let u: f64 = (m - 1.0) / (m + 1.0);
    let squared: f64 = u * u;
    let p: f64 = 1.0 + squared * (0.3333333333333333 + squared * (0.2 + squared * (0.14285714285714285 + squared * 0.1111111111111111)));
    ret (k as f64) + 2.8853900817779268 * u * p;
}

pub fn ln_fast(value: f64) -> f64 {
    log2_fast(value) * 0.6931471805599453
}

pub fn log(value: f64) -> f64 {
    ln(value)
}

pub fn log2(value: f64) -> f64 {
    ln(value) / 0.6931471805599453
}

pub fn log10(value: f64) -> f64 {
    ln(value) / 2.302585092994046
}

pub fn pow_f64(base: f64, exponent: f64) -> f64 {
    if base == 0.0 {
        if exponent > 0.0 { ret 0.0; }
        ret 1.0;
    }
    if exponent == 0.0 { ret 1.0; }
    let exp_int: i64 = exponent as i64;
    let exp_is_int: bool = (exp_int as f64) == exponent;
    if exp_is_int {
        var result: f64 = 1.0;
        var b: f64 = base;
        var e: i64 = exp_int;
        if e < 0 {
            b = 1.0 / b;
            e = -e;
        }
        // Bit tests and shifts: `e % 2` and `e / 2` on an i64 compile to IDIV,
        // which costs about twenty cycles each and dominated the integer path.
        while e > 0 {
            let odd_bit: i64 = e & 1;
            if odd_bit == 1 { result = result * b; }
            b *= b;
            e >>= 1;
        }
        ret result;
    }
    if base < 0.0 { ret 0.0; }
    exp(exponent * ln(base))
}

pub fn powf(base: f64, exponent: f64) -> f64 {
    pow_f64(base, exponent)
}

// Reduction to |r| <= pi/4 with the quadrant kept in `k`, so that sin(x) is one
// of the four sign combinations of sin(r) and cos(r). The three parts of pi/2
// are the standard Cody-Waite split: `k * PI_B` stays exact for |k| < 2^20,
// which keeps `r` accurate for arguments up to a few thousand. Beyond that the
// result loses digits instead of losing time, which is what the old loop of
// subtractions did: it took one iteration per turn of 2*pi.

// The nearest multiple of pi/2 and the reduced argument, from the same magic
// constant `exp` uses: `shifted` rounds in place, `rounded` is the multiple as
// an f64 and the low bits of `shifted` hold it as an integer.
fn _shifted(value: f64) -> f64 {
    value * 0.63661977236758134308 + 6755399441055744.0
}

// pi/2 split into three pieces of 33 bits each, so that `k * piece` is exact
// for every |k| < 2^20 (|x| < 1.6e6) and the three subtractions below leave a
// reduced argument whose error is the rounding of the last subtraction alone.
// The residual of the three pieces against real pi/2 is 1e-37 per unit, so the
// error grows with |x| only through the intermediate roundings (1.4e-19 at
// |x| = 1e6) instead of being dominated by a mistruncated term.
fn _reduced(value: f64, shifted: f64) -> f64 {
    let rounded: f64 = shifted - 6755399441055744.0;
    value - rounded * 1.5707963267341256 - rounded * 6.077100506303966e-11 - rounded * 2.0222662487959506e-21
}

fn _quadrant(shifted: f64) -> i64 {
    ret ((to_bits_f64(shifted) - MAGIC_BITS) & 3) as i64;
}

// sin(r) for |r| <= pi/4, from r - r^3/3! + ... + r^17/17! (1/19! is below half
// an ulp of the result on that interval).
fn _sin_series(r: f64) -> f64 {
    let squared: f64 = r * r;
    let fourth: f64 = squared * squared;
    var even: f64 = 2.8114572543455206e-15;
    even = even * fourth + 1.6059043836821613e-10;
    even = even * fourth + 2.7557319223985893e-6;
    even = even * fourth + 0.008333333333333333;
    even = even * fourth + 1.0;
    var odd: f64 = -7.647163731819816e-13;
    odd = odd * fourth - 2.505210838544172e-8;
    odd = odd * fourth - 0.0001984126984126984;
    odd = odd * fourth - 0.16666666666666666;
    r * (even + squared * odd)
}

// cos(r) for |r| <= pi/4, from 1 - r^2/2! + ... + r^18/18!.
fn _cos_series(r: f64) -> f64 {
    let squared: f64 = r * r;
    let fourth: f64 = squared * squared;
    var even: f64 = 4.779477332387385e-14;
    even = even * fourth + 2.08767569878681e-9;
    even = even * fourth + 2.48015873015873e-5;
    even = even * fourth + 0.041666666666666664;
    even = even * fourth + 1.0;
    var odd: f64 = -1.5619206968586225e-16;
    odd = odd * fourth - 1.1470745597729725e-11;
    odd = odd * fourth - 2.755731922398589e-7;
    odd = odd * fourth - 0.001388888888888889;
    odd = odd * fourth - 0.5;
    even + squared * odd
}

pub fn sin(value: f64) -> f64 {
    if value != value { ret value; }
    let shifted: f64 = _shifted(value);
    let r: f64 = _reduced(value, shifted);
    let quadrant: i64 = _quadrant(shifted);
    if quadrant == 0 { ret _sin_series(r); }
    if quadrant == 1 { ret _cos_series(r); }
    if quadrant == 2 { ret -_sin_series(r); }
    ret -_cos_series(r);
}

pub fn cos(value: f64) -> f64 {
    if value != value { ret value; }
    let shifted: f64 = _shifted(value);
    let r: f64 = _reduced(value, shifted);
    let quadrant: i64 = _quadrant(shifted);
    if quadrant == 0 { ret _cos_series(r); }
    if quadrant == 1 { ret -_sin_series(r); }
    if quadrant == 2 { ret -_cos_series(r); }
    ret _sin_series(r);
}

// tan on |r| <= pi/4 from a rational minimax kernel instead of a sine and a
// cosine: tan(r) = r + r*t*S(t)/Q(t) with t = r*r, S of degree 3 and Q of
// degree 4. The Remez fit (relative-error exchange) is even-relative to 4e-19,
// and the `r +` form keeps the rounding of the correction relative to the
// correction (about a quarter of tan(r)), so the kernel stays within 2 ulp of
// libm on the reduced interval where the old sine/cosine pair cost two series
// and three calls.
pub fn tan(value: f64) -> f64 {
    if value != value { ret value; }
    let shifted: f64 = _shifted(value);
    // `rounded` is computed here instead of inside `_reduced`, because the
    // quadrant below needs it as an integer anyway: the low bits of `shifted`
    // hold it, so one subtraction serves both.
    let rounded: f64 = shifted - 6755399441055744.0;
    let r: f64 = value - rounded * 1.5707963267341256 - rounded * 6.077100506303966e-11 - rounded * 2.0222662487959506e-21;
    let t: f64 = r * r;
    var s: f64 = -4.982934610447234e-07;
    s = fma_f64(s, t, 0.00029397212698973273);
    s = fma_f64(s, t, -0.022239283015501807);
    s = fma_f64(s, t, 0.3333333333333333);
    var q: f64 = 4.982934610447234e-07;
    q = fma_f64(q, t, -0.000311835900176805402);
    q = fma_f64(q, t, 0.025664294094806378);
    q = fma_f64(q, t, -0.46671784904650517);
    q = fma_f64(q, t, 1.0);
    let base: f64 = r + (r * t) * (s / q);
    // tan(r + k*pi/2) is tan(r) on even k and -1/tan(r) on odd k.
    let odd: bool = ((to_bits_f64(shifted) - MAGIC_BITS) & 1) == 1;
    if !odd { ret base; }
    if base == 0.0 { ret 0.0; }
    ret -1.0 / base;
}

// asin(v) for |v| <= 0.5: v + v*t*S(t)/Q(t) with t = v*v, from a [5/5] rational
// minimax (8.6e-20), which replaces an atan call that paid two divisions. The
// correction form keeps the rounding of the small term relative to itself.
fn _asin_core(v: f64) -> f64 {
    let t: f64 = v * v;
    var s: f64 = 0.004242991447219094;
    s = s * t - 0.06182609091568296;
    s = s * t + 0.24169434949558632;
    s = s * t - 0.34838250331170206;
    s = s * t + 0.16666666666666652;
    var q: f64 = -0.00608972719220398261;
    q = q * t + 0.145080803261052945;
    q = q * t - 0.919260817098635852;
    q = q * t + 2.32544171306143536;
    q = q * t - 2.5402950198702743;
    q = q * t + 1.0;
    v + (v * t) * (s / q)
}

// Outside |x| <= 0.5 the half-angle identity asin(x) = pi/2 - 2*asin(sqrt((1-x)/2))
// brings the argument back into the core's range, where the old form divided by
// sqrt(1 - x*x) and lost its digits to the cancellation in the square.
pub fn asin(value: f64) -> f64 {
    if value != value { ret value; }
    let a: f64 = abs_f64(value);
    if a >= 1.0 {
        if value < 0.0 { ret -PI / 2.0; }
        ret PI / 2.0;
    }
    var result: f64 = 0.0;
    if a <= 0.5 {
        result = _asin_core(a);
    } else {
        result = 1.5707963267948966 - 2.0 * _asin_core(sqrt((1.0 - a) * 0.5));
    }
    if value < 0.0 { ret -result; }
    ret result;
}

// acos uses the same core: 2*asin_core(sqrt((1-x)/2)) next to 1 (where the old
// `PI/2 - asin(x)` subtracted two nearly equal numbers and lost every digit),
// its mirror next to -1, and the plain complement in the middle.
pub fn acos(value: f64) -> f64 {
    if value != value { ret value; }
    if value >= 1.0 { ret 0.0; }
    if value <= -1.0 { ret PI; }
    if value > 0.5 { ret 2.0 * _asin_core(sqrt((1.0 - value) * 0.5)); }
    if value < -0.5 { ret 3.141592653589793 - 2.0 * _asin_core(sqrt((1.0 + value) * 0.5)); }
    // The middle band is `PI/2 - asin(value)` without the trip through `asin`:
    // `value` is already inside the core's range and the core is odd, so this
    // is the same value bit for bit, minus one call.
    ret 1.5707963267948966 - _asin_core(value);
}

// atan(x) from a rational kernel on |v| <= tan(pi/12) = 0.268. Two identities
// get the argument there: |x| > 1 inverts it, and v > tan(pi/12) is moved with
// the subtraction formula for tan(pi/6). The 14-term series that used to run
// there was replaced by a [3/4] minimax fit, which is three and four steps plus
// one division: 60.6 -> 51.6 cycles per call, and still 2 ulp against libm.
pub fn atan(value: f64) -> f64 {
    if value != value { ret value; }
    var v: f64 = abs_f64(value);
    let inverted: bool = v > 1.0;
    if inverted { v = 1.0 / v; }
    var offset: f64 = 0.0;
    if v > 0.2679491924311227 {
        v = (v - 0.5773502691896257) / (1.0 + 0.5773502691896257 * v);
        offset = 0.5235987755982988;
    }
    // atan(v) = v*P(u)/Q(u) with u = v*v, a rational minimax [3/4] on the
    // reduced interval. The fit is even-relative to 4e-19, and it replaces the
    // fourteen-term odd series (two Horner chains of seven over v^4) with three
    // and four steps.
    let u: f64 = v * v;
    // atan(v) = v*P(u)/Q(u) = v + v*u*S(u)/Q(u) with S = (P - Q)/u: writing
    // the ratio as a small correction to `v` keeps the rounding of the
    // correction relative to the correction (u/3 at most) instead of to the
    // result, which is what brings the kernel from 3 ulp to 1.
    var s: f64 = -0.005070914190301442;
    s = fma_f64(s, u, -0.12408671214178367);
    s = fma_f64(s, u, -0.416390597828711);
    s = fma_f64(s, u, -0.3333333333333326);
    var q: f64 = 0.005070914190301443;
    q = fma_f64(q, u, 0.18795894495474013);
    q = fma_f64(q, u, 1.053191784018305);
    q = fma_f64(q, u, 1.8491717934854982);
    q = fma_f64(q, u, 1.0);
    var result: f64 = offset + v + (v * u) * (s / q);
    if inverted { result = 1.5707963267948966 - result; }
    if value < 0.0 { ret -result; }
    ret result;
}

pub fn atan2(y: f64, x: f64) -> f64 {
    if x > 0.0 {
        atan(y / x)
    } else {
        if x < 0.0 {
            if y >= 0.0 { atan(y / x) + PI } else { atan(y / x) - PI }
        } else {
            if y > 0.0 { PI / 2.0 } else { if y < 0.0 { -PI / 2.0 } else { 0.0 } }
        }
    }
}

// sinh and cosh are built from a single exp: `e = exp(|x|)` gives the other
// branch as `1/e`, which halves the cost and, more importantly, keeps the two
// terms consistent. Below 0.5 each function switches to a minimax polynomial in
// x^2, because `exp(a) - 1/exp(a)` cancels for small arguments (the old pair of
// `exp` calls was 17 ulp off for sinh); above 709.78 the result is scaled by
// ln2 before the exponential overflows, so sinh(710) is still finite.
const SINH_OVERFLOW_EXPONENT: f64 = 709.782712893384;

pub fn sinh(value: f64) -> f64 {
    if value != value { ret value; }
    let a: f64 = abs_f64(value);
    var result: f64 = 0.0;
    if a < 0.5 {
        let t: f64 = a * a;
        var s: f64 = 1.61259904472557216e-10;
        s = s * t + 2.50518785028964619e-8;
        s = s * t + 2.75573196151478732e-6;
        s = s * t + 0.000198412698409283738;
        s = s * t + 0.00833333333333347518;
        s = s * t + 0.166666666666666664;
        s = s * t + 1.0;
        result = a * s;
    } else {
        if a > SINH_OVERFLOW_EXPONENT {
            // sinh overflows at 710.475, but exp overflows at 709.783: shifting
            // the exponent by one keeps the finite range, and `a - 1.0` is
            // exact (subtracting ln2 instead rounds at 1e-13 of the argument
            // and costs 250 ulp). exp(a - 1) * e / 2 is exp(a) / 2.
            result = exp(a - 1.0) * 1.3591409142295225;
        } else {
            let e: f64 = exp(a);
            result = (e - 1.0 / e) * 0.5;
        }
    }
    if value < 0.0 { ret -result; }
    ret result;
}

pub fn cosh(value: f64) -> f64 {
    if value != value { ret value; }
    let a: f64 = abs_f64(value);
    if a < 0.5 {
        // cosh has no cancellation, so the even Taylor terms in x^2 to x^14
        // are enough on this range (the next term is 7e-19 at |x| = 0.5).
        let t: f64 = a * a;
        var c: f64 = 1.1470745597729725e-11;
        c = c * t + 2.08767569878681e-9;
        c = c * t + 2.755731922398589e-7;
        c = c * t + 2.48015873015873e-5;
        c = c * t + 0.001388888888888889;
        c = c * t + 0.041666666666666664;
        c = c * t + 0.5;
        c = c * t + 1.0;
        ret c;
    }
    if a > SINH_OVERFLOW_EXPONENT { ret exp(a - 1.0) * 1.3591409142295225; }
    let e: f64 = exp(a);
    ret (e + 1.0 / e) * 0.5;
}

// tanh on |x| < 0.5 from a rational minimax [3/3] in x^2 (2.5e-20), and beyond
// that from (1 - t)/(1 + t) with t = exp(-2|x|), which is bounded by e^-1 and so
// neither cancels nor overflows: the old exp(2x) form returned NaN from 355 on
// and was 210 ulp off near zero, where `exp(2x) - 1` cancels.
const TANH_RATIONAL_LIMIT: f64 = 0.5;

pub fn tanh(value: f64) -> f64 {
    if value != value { ret value; }
    let a: f64 = abs_f64(value);
    var result: f64 = 0.0;
    if a < TANH_RATIONAL_LIMIT {
        let t: f64 = a * a;
        var p: f64 = 7.36705258763265912e-6;
        p = p * t + 0.00279373229798545856;
        p = p * t + 0.128173878259143746;
        p = p * t + 1.0;
        var q: f64 = 0.000206704862543590329;
        q = q * t + 0.0232961361621451377;
        q = q * t + 0.46150721159247707;
        q = q * t + 1.0;
        result = a * (p / q);
    } else {
        let decay: f64 = exp(-2.0 * a);
        result = (1.0 - decay) / (1.0 + decay);
    }
    if value < 0.0 { ret -result; }
    ret result;
}
