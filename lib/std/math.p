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

pub fn min(left: i64, right: i64) -> i64 {
    if left < right { left } else { right }
}

pub fn max(left: i64, right: i64) -> i64 {
    if left > right { left } else { right }
}

pub fn min3(a: i64, b: i64, c: i64) -> i64 {
    min(min(a, b), c)
}

pub fn max3(a: i64, b: i64, c: i64) -> i64 {
    max(max(a, b), c)
}

pub fn clamp(value: i64, lo: i64, hi: i64) -> i64 {
    if value < lo { lo } else { if value > hi { hi } else { value } }
}

pub fn square(value: i64) -> i64 {
    value * value
}

pub fn cube(value: i64) -> i64 {
    value * value * value
}

pub fn pow(base: i64, exp: i64) -> i64 {
    if exp < 0 { ret 0; }
    var result: i64 = 1;
    var b: i64 = base;
    var e: i64 = exp;
    while e > 0 {
        if e % 2 == 1 { result = result * b; }
        b = b * b;
        e = e / 2;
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
        result = result * i;
        i = i + 1;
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
        i = i + 1;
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

pub fn abs_f64(value: f64) -> f64 {
    if value < 0.0 { -value } else { value }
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

pub fn floor(value: f64) -> f64 {
    let truncated: i64 = value as i64;
    if value < 0.0 && (truncated as f64) != value {
        (truncated - 1) as f64
    } else {
        truncated as f64
    }
}

pub fn ceil(value: f64) -> f64 {
    let truncated: i64 = value as i64;
    if value > 0.0 && (truncated as f64) != value {
        (truncated + 1) as f64
    } else {
        truncated as f64
    }
}

pub fn trunc(value: f64) -> f64 {
    (value as i64) as f64
}

pub fn round(value: f64) -> f64 {
    floor(value + 0.5)
}

pub fn sqrt(value: f64) -> f64 {
    if value <= 0.0 { ret 0.0; }
    var x: f64 = value;
    var i: i64 = 0;
    while i < 40 {
        x = (x + value / x) / 2.0;
        i += 1;
    }
    x
}

pub fn fsqrt(value: f64) -> f64 {
    sqrt(value)
}

pub fn cbrt(value: f64) -> f64 {
    if value == 0.0 { ret 0.0; }
    var x: f64 = if value < 0.0 { -1.0 } else { 1.0 };
    let a: f64 = abs_f64(value);
    var i: i64 = 0;
    while i < 60 {
        x = (2.0 * x + a / (x * x)) / 3.0;
        i += 1;
    }
    if value < 0.0 { -x } else { x }
}

pub fn hypot(x: f64, y: f64) -> f64 {
    sqrt(x * x + y * y)
}

pub fn exp(value: f64) -> f64 {
    // scale to keep series accurate
    var k: i64 = 0;
    var x: f64 = value;
    while x > 1.0 {
        x = x / 2.0;
        k = k + 1;
    }
    while x < -1.0 {
        x = x / 2.0;
        k = k - 1;
    }
    // Taylor for e^x
    var term: f64 = 1.0;
    var sum: f64 = 1.0;
    var n: i64 = 1;
    while n < 40 {
        term = term * x / (n as f64);
        sum = sum + term;
        n = n + 1;
    }
    // 2^k
    var pow2: f64 = 1.0;
    if k >= 0 {
        var j: i64 = 0;
        while j < k {
            pow2 = pow2 * 2.0;
            j += 1;
        }
    } else {
        var m: i64 = 0;
        while m < -k {
            pow2 = pow2 / 2.0;
            m = m + 1;
        }
    }
    sum * pow2
}

pub fn ln(value: f64) -> f64 {
    if value <= 0.0 { ret 0.0; }
    var x: f64 = value;
    var k: i64 = 0;
    while x > 2.0 {
        x /= 2.0;
        k += 1;
    }
    while x < 0.5 {
        x *= 2.0;
        k -= 1;
    }
    let u: f64 = (x - 1.0) / (x + 1.0);
    var term: f64 = u;
    var sum: f64 = u;
    var n: i64 = 1;
    while n < 60 {
        term *= u * u;
        sum += term / ((2 * n + 1) as f64);
        n += 1;
    }
    2.0 * sum + (k as f64) * 0.6931471805599453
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

pub fn pow_f64(base: f64, exp: f64) -> f64 {
    if base == 0.0 {
        if exp > 0.0 { ret 0.0; }
        ret 1.0;
    }
    if exp == 0.0 { ret 1.0; }
    let exp_int: i64 = exp as i64;
    let exp_is_int: bool = (exp_int as f64) == exp;
    if exp_is_int {
        var result: f64 = 1.0;
        var b: f64 = base;
        var e: i64 = exp_int;
        if e < 0 {
            b = 1.0 / b;
            e = -e;
        }
        while e > 0 {
            if e % 2 == 1 { result = result * b; }
            b = b * b;
            e = e / 2;
        }
        ret result;
    }
    if base < 0.0 { ret 0.0; }
    exp(exp * ln(base))
}

pub fn powf(base: f64, exp: f64) -> f64 {
    pow_f64(base, exp)
}

pub fn sin(value: f64) -> f64 {
    var x: f64 = value;
    while x > PI { x = x - 2.0 * PI; }
    while x < -PI { x = x + 2.0 * PI; }
    var term: f64 = x;
    var sum: f64 = x;
    var k: i64 = 1;
    while k < 16 {
        term = -term * x * x / ((2 * k) * (2 * k + 1)) as f64;
        sum = sum + term;
        k = k + 1;
    }
    sum
}

pub fn cos(value: f64) -> f64 {
    var x: f64 = value;
    while x > PI { x = x - 2.0 * PI; }
    while x < -PI { x = x + 2.0 * PI; }
    var term: f64 = 1.0;
    var sum: f64 = 1.0;
    var k: i64 = 1;
    while k < 16 {
        term = -term * x * x / ((2 * k - 1) * (2 * k)) as f64;
        sum = sum + term;
        k = k + 1;
    }
    sum
}

pub fn tan(value: f64) -> f64 {
    let c: f64 = cos(value);
    if c == 0.0 { ret 0.0; }
    sin(value) / c
}

pub fn asin(value: f64) -> f64 {
    // approximate via atan2
    if value >= 1.0 { ret PI / 2.0; }
    if value <= -1.0 { ret -PI / 2.0; }
    atan(value / sqrt(1.0 - value * value))
}

pub fn acos(value: f64) -> f64 {
    PI / 2.0 - asin(value)
}

pub fn atan(value: f64) -> f64 {
    // Taylor with range reduction
    if value > 1.0 { ret PI / 2.0 - atan(1.0 / value); }
    if value < -1.0 { ret -PI / 2.0 - atan(1.0 / value); }
    var term: f64 = value;
    var sum: f64 = value;
    var k: i64 = 1;
    while k < 60 {
        term = -term * value * value;
        sum += term / (2 * k + 1) as f64;
        k += 1;
    }
    sum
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

pub fn sinh(value: f64) -> f64 {
    (exp(value) - exp(-value)) / 2.0
}

pub fn cosh(value: f64) -> f64 {
    (exp(value) + exp(-value)) / 2.0
}

pub fn tanh(value: f64) -> f64 {
    let e: f64 = exp(2.0 * value);
    (e - 1.0) / (e + 1.0)
}
