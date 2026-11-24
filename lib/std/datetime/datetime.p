// Date and time formatting helpers.
//
// Import with `use std::datetime;`. Formatting is performed in UTC unless an
// explicit offset in seconds is supplied.

use std::string;
use std::time;

@unsafe
inline fn append_two(builder: &mut String, value: i64) -> void {
    if value < 10 {
        builder.append_char('0');
    }
    builder.append_i64(value);
}

@unsafe
pub fn now_utc() -> i64 {
    var value: i64 = 0;
    var err: error? = null;
    value, err = time::unix_ns();
    if err != null {
        ret 0;
    }
    ret value / 1000000000;
}

@unsafe
pub fn format_utc(seconds: i64) -> String {
    ret format_utc_offset(seconds, 0);
}

@unsafe
pub fn format_utc_offset(seconds: i64, offset_seconds: i64) -> String {
    var total: i64 = seconds + offset_seconds;
    var days: i64 = total / 86400;
    if total < 0 && total % 86400 != 0 {
        days -= 1;
    }
    var rem: i64 = total - days * 86400;

    var z: i64 = days + 719468;
    var era: i64 = 0;
    if z < 0 {
        era = (z - 146096) / 146097;
    } else {
        era = z / 146097;
    }
    var doe: i64 = z - era * 146097;
    var yoe: i64 = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    var year: i64 = yoe + era * 400;
    var doy: i64 = doe - (365 * yoe + yoe / 4 - yoe / 100);
    var mp: i64 = (5 * doy + 2) / 153;
    var day: i64 = doy - (153 * mp + 2) / 5 + 1;
    var month: i64 = 0;
    if mp < 10 {
        month = mp + 3;
    } else {
        month = mp - 9;
    }
    if month <= 2 {
        year += 1;
    }

    var hour: i64 = rem / 3600;
    var minute: i64 = (rem % 3600) / 60;
    var second: i64 = rem % 60;

    var result: String = string::new(0);
    result.append_i64(year);
    result.append_str("-");
    append_two(&mut result, month);
    result.append_str("-");
    append_two(&mut result, day);
    result.append_str(" ");
    append_two(&mut result, hour);
    result.append_str(":");
    append_two(&mut result, minute);
    result.append_str(":");
    append_two(&mut result, second);
    result.append_str(" UTC");
    ret result;
}

@unsafe
fn floor_div(value: i64, divisor: i64) -> i64 {
    var quotient: i64 = value / divisor;
    if value % divisor != 0 && ((value < 0) != (divisor < 0)) {
        quotient -= 1;
    }
    ret quotient;
}

@unsafe
fn is_leap_year(year: i64) -> bool {
    if year % 400 == 0 {
        ret true;
    }
    if year % 100 == 0 {
        ret false;
    }
    if year % 4 == 0 {
        ret true;
    }
    ret false;
}

@unsafe
fn days_in_month(year: i64, month: i64) -> i64 {
    if month == 2 {
        if is_leap_year(year) {
            ret 29;
        }
        ret 28;
    }
    if month == 4 || month == 6 || month == 9 || month == 11 {
        ret 30;
    }
    ret 31;
}

@unsafe
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    var adjusted_year: i64 = year;
    if month <= 2 {
        adjusted_year -= 1;
    }
    var era: i64 = floor_div(adjusted_year, 400);
    var year_of_era: i64 = adjusted_year - era * 400;
    var month_index: i64 = 0;
    if month > 2 {
        month_index = month - 3;
    } else {
        month_index = month + 9;
    }
    var day_of_year: i64 = (153 * month_index + 2) / 5 + day - 1;
    var day_of_era: i64 = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    ret era * 146097 + day_of_era - 719468;
}

@unsafe
inline fn parse_two_digits(source: *u8, index: i64) -> i64 {
    ret (source[index] - 48) * 10 + (source[index + 1] - 48);
}

@unsafe
pub fn parse_utc(text: &str) -> (i64, error?) {
    var source: *u8 = text.as_ptr() as *u8;
    var length: i64 = text.byte_len();
    if length < 19 {
        ret 0, error("datetime: expected YYYY-MM-DD HH:MM:SS");
    }
    if source[4] != 45 || source[7] != 45 {
        ret 0, error("datetime: expected '-' date separators");
    }
    if source[10] != 32 && source[10] != 84 {
        ret 0, error("datetime: expected ' ' or 'T' between date and time");
    }
    if source[13] != 58 || source[16] != 58 {
        ret 0, error("datetime: expected ':' time separators");
    }

    if source[0] < 48 || source[0] > 57 || source[1] < 48 || source[1] > 57 ||
       source[2] < 48 || source[2] > 57 || source[3] < 48 || source[3] > 57 ||
       source[5] < 48 || source[5] > 57 || source[6] < 48 || source[6] > 57 ||
       source[8] < 48 || source[8] > 57 || source[9] < 48 || source[9] > 57 ||
       source[11] < 48 || source[11] > 57 || source[12] < 48 || source[12] > 57 ||
       source[14] < 48 || source[14] > 57 || source[15] < 48 || source[15] > 57 ||
       source[17] < 48 || source[17] > 57 || source[18] < 48 || source[18] > 57 {
        ret 0, error("datetime: expected ASCII digits");
    }

    var year: i64 = parse_two_digits(source, 0) * 100 + parse_two_digits(source, 2);
    var month: i64 = parse_two_digits(source, 5);
    var day: i64 = parse_two_digits(source, 8);
    var hour: i64 = parse_two_digits(source, 11);
    var minute: i64 = parse_two_digits(source, 14);
    var second: i64 = parse_two_digits(source, 17);

    if month < 1 || month > 12 {
        ret 0, error("datetime: month out of range");
    }
    if day < 1 || day > days_in_month(year, month) {
        ret 0, error("datetime: day out of range");
    }
    if hour > 23 || minute > 59 || second > 60 {
        ret 0, error("datetime: time out of range");
    }

    var cursor: i64 = 19;
    if cursor < length && source[cursor] == 46 {
        cursor += 1;
        while cursor < length {
            var frac: u8 = source[cursor];
            if frac < 48 || frac > 57 {
                break;
            }
            cursor += 1;
        }
    }

    var offset_seconds: i64 = 0;
    if cursor < length {
        if source[cursor] == 90 || source[cursor] == 122 {
            cursor += 1;
        } else if source[cursor] == 43 || source[cursor] == 45 {
            var sign: i64 = 1;
            if source[cursor] == 45 {
                sign = -1;
            }
            cursor += 1;
            if cursor + 2 > length {
                ret 0, error("datetime: incomplete timezone offset");
            }
            var offset_hour: i64 = parse_two_digits(source, cursor);
            cursor += 2;
            var offset_minute: i64 = 0;
            if cursor < length {
                if source[cursor] == 58 {
                    cursor += 1;
                    if cursor + 2 > length {
                        ret 0, error("datetime: incomplete timezone offset");
                    }
                    offset_minute = parse_two_digits(source, cursor);
                    cursor += 2;
                } else if cursor + 2 <= length {
                    offset_minute = parse_two_digits(source, cursor);
                    cursor += 2;
                } else {
                    ret 0, error("datetime: incomplete timezone offset");
                }
            }
            if offset_hour > 14 || offset_minute > 59 {
                ret 0, error("datetime: timezone offset out of range");
            }
            offset_seconds = sign * (offset_hour * 3600 + offset_minute * 60);
        } else {
            ret 0, error("datetime: invalid timezone suffix");
        }
    }
    if cursor != length {
        ret 0, error("datetime: trailing characters");
    }

    var days: i64 = days_from_civil(year, month, day);
    var utc: i64 = days * 86400 + hour * 3600 + minute * 60 + second - offset_seconds;
    ret utc, null;
}

@unsafe
pub fn parse(text: &str) -> (i64, error?) {
    ret parse_utc(text);
}

@unsafe
pub fn parse_iso8601(text: &str) -> (i64, error?) {
    ret parse_utc(text);
}

@unsafe
pub fn from_str(text: &str) -> (i64, error?) {
    ret parse_utc(text);
}
