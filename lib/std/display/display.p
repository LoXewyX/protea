// Value-to-string traits for built-in types.
//
// Import with `use std::display;` and call `value.to_string()`. The trait is
// implemented for every integer width, f16/f32/f64, bool, char, error, error?,
// and &str;
// owning String values reach the &str implementation through Deref, so the
// original buffer is not moved.

use std::array;
use std::string;

iface ToString {
    fn to_string(self: Self) -> String;
}

fn signed_text(value: i64) -> String {
    var output: String = string::new(24);
    output.append_i64(value);
    ret output;
}

fn unsigned_text(value: u64) -> String {
    if value == 0 {
        ret string::from_str("0");
    }
    var buffer: u8[20];
    var count: i64 = 0;
    var remaining: u64 = value;
    while remaining > 0 {
        buffer[count] = (48 + ((remaining % 10) as i64)) as u8;
        remaining /= 10;
        count += 1;
    }
    var output: String = string::new(count);
    while count > 0 {
        count -= 1;
        output.push(buffer[count] as i8);
    }
    ret output;
}

inline fn append_digits(output: *u8, length: *i64, value: i64) -> void {
    if value == 0 {
        output[*length] = 48;
        *length = *length + 1;
    } else {
        var digits: u8[20];
        var count: i64 = 0;
        var remaining: i64 = value;
        while remaining > 0 {
            digits[count] = (48 + (remaining % 10)) as u8;
            remaining /= 10;
            count += 1;
        }
        while count > 0 {
            count -= 1;
            output[*length] = digits[count];
            *length = *length + 1;
        }
    }
}

// Append a non-negative magnitude below 10^16. The fractional part keeps at
// most 15 digits and drops trailing zeros; leading zeros after the decimal
// point are preserved. Everything is written to the caller's buffer without
// intermediate calls, so the digit state cannot be clobbered by an append.
inline fn append_fixed(output: *u8, length: *i64, magnitude: f64) -> void {
    let whole: i64 = magnitude as i64;
    append_digits(output, length, whole);

    let fraction: f64 = magnitude - (whole as f64);
    var scaled: i64 = (fraction * 1000000000000000.0) as i64;
    if scaled < 0 {
        scaled = 0;
    }
    if scaled >= 1000000000000000 {
        scaled = 999999999999999;
    }

    if scaled != 0 {
        output[*length] = 46;
        *length = *length + 1;

        var digits: u8[15];
        var remaining: i64 = scaled;
        var index: i64 = 15;
        while index > 0 {
            index -= 1;
            digits[index] = (48 + (remaining % 10)) as u8;
            remaining /= 10;
        }

        var trimmed: i64 = 15;
        var probe: i64 = scaled;
        while trimmed > 0 && probe % 10 == 0 {
            probe /= 10;
            trimmed -= 1;
        }

        var position: i64 = 0;
        while position < trimmed {
            output[*length] = digits[position];
            *length = *length + 1;
            position += 1;
        }
    }
}

fn float_text(value: f64) -> String {
    var buffer: u8[64];
    var length: i64 = 0;

    if value != value {
        buffer[0] = 78;          // N
        buffer[1] = 97;          // a
        buffer[2] = 78;          // N
        length = 3;
    } else {
        var negative: bool = value < 0.0;
        var magnitude: f64 = value;
        if negative {
            magnitude = -magnitude;
        }

        if magnitude == 0.0 {
            buffer[0] = 48;
            length = 1;
        } else if magnitude * 2.0 == magnitude {
            if negative {
                buffer[length] = 45;
                length += 1;
            }
            buffer[length] = 105;    // i
            buffer[length + 1] = 110; // n
            buffer[length + 2] = 102; // f
            length += 3;
        } else {
            if negative {
                buffer[length] = 45;
                length += 1;
            }

            if magnitude >= 10000000000000000.0
                || magnitude < 0.000000000000001
            {
                var exponent: i64 = 0;
                var mantissa: f64 = magnitude;
                while mantissa >= 10.0 {
                    mantissa /= 10.0;
                    exponent += 1;
                }
                while mantissa < 1.0 {
                    mantissa *= 10.0;
                    exponent -= 1;
                }
                append_fixed(&raw buffer[0], &raw length, mantissa);
                buffer[length] = 101; // e
                length += 1;
                if exponent < 0 {
                    buffer[length] = 45;
                    exponent = -exponent;
                } else {
                    buffer[length] = 43;
                }
                length += 1;
                append_digits(&raw buffer[0], &raw length, exponent);
            } else {
                append_fixed(&raw buffer[0], &raw length, magnitude);
            }
        }
    }

    var result: String = string::new(length);
    array::append_bytes(result, &raw buffer[0], length);
    ret result;
}

pub class i8: ToString {
    pub fn to_string(self: i8) -> String {
        ret signed_text(self as i64);
    }
}

pub class i16: ToString {
    pub fn to_string(self: i16) -> String {
        ret signed_text(self as i64);
    }
}

pub class i32: ToString {
    pub fn to_string(self: i32) -> String {
        ret signed_text(self as i64);
    }
}

pub class i64: ToString {
    pub fn to_string(self: i64) -> String {
        ret signed_text(self);
    }
}

pub class u8: ToString {
    pub fn to_string(self: u8) -> String {
        ret unsigned_text(self as u64);
    }
}

pub class u16: ToString {
    pub fn to_string(self: u16) -> String {
        ret unsigned_text(self as u64);
    }
}

pub class u32: ToString {
    pub fn to_string(self: u32) -> String {
        ret unsigned_text(self as u64);
    }
}

pub class u64: ToString {
    pub fn to_string(self: u64) -> String {
        ret unsigned_text(self);
    }
}

pub class f16: ToString {
    @experimental_f16
    pub fn to_string(self: f16) -> String {
        ret float_text(self as f64);
    }
}

pub class f32: ToString {
    pub fn to_string(self: f32) -> String {
        ret float_text(self as f64);
    }
}

pub class f64: ToString {
    pub fn to_string(self: f64) -> String {
        ret float_text(self);
    }
}

pub class bool: ToString {
    pub fn to_string(self: bool) -> String {
        if self {
            ret string::from_str("true");
        }
        ret string::from_str("false");
    }
}

pub class char: ToString {
    pub fn to_string(self: char) -> String {
        var output: String = string::new(4);
        output.append_char(self);
        ret output;
    }
}

pub class error: ToString {
    pub fn to_string(self: error) -> String {
        var output: String = string::new(32);
        output.append_error(self);
        ret output;
    }
}

pub class error?: ToString {
    pub fn to_string(self: error?) -> String {
        var output: String = string::new(32);
        output.append_error(self);
        ret output;
    }
}

pub class &str: ToString {
    pub fn to_string(self: &str) -> String {
        ret string::from_str(self);
    }
}
