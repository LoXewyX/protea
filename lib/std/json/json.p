// Minimal JSON support built on std::string.
//
// The module validates complete documents and reads fields from a top-level
// object. There is no generic value tree: callers ask for the field they need
// by name and receive the concrete Protea type, because the language has no
// sum types or dynamic arrays of structs yet. Every read (`*_at`,
// `read_string`, `has_key`) borrows the document as `&str` and never mutates
// it, so the same document can be queried by several callers/threads at once
// without copying; `set`/`rm` return a fresh document instead of editing in
// place. For a full serde-style DOM, use the Rust interop path
// (`examples/interop/cargo_serde`) with `serde_json`.
//
//   * `valid(text)` accepts any JSON value (object, array, string, number,
//     true, false, null) and rejects trailing content.
//   * `has_key`, `string_value`, `i64_value`, `f64_value`, `bool_value` and
//     `raw_value` inspect a field of a top-level object and validate the whole
//     document before returning.
//   * `escape` and `quote` produce JSON string literals for responses.
//   * `push_*`, `push_key`, `push_raw` and `read_string` build and fill
//     documents; `@derive(Json)` uses them to generate `to_json`/`from_json`
//     for a named-field type.
//
// Strings are decoded to UTF-8 (`\n`, `\t`, `\"`, `\\`, `\/`, `\b`, `\f`,
// `\r`, `\uXXXX` with surrogate pairs). A lone surrogate becomes U+FFFD.
// Numbers follow the JSON grammar for validation; `i64_value` accepts only
// integer syntax and `f64_value` accepts fractions and exponents.
// Nesting is limited to 64 levels.

use std::array;
use std::display;
use std::string;

// Maximum object/array nesting accepted by the validator.
const MAX_DEPTH: i64 = 64;

inline fn digit_value(byte: i64) -> i64 {
    if byte >= 48 && byte <= 57 {
        ret byte - 48;
    }
    ret -1;
}

inline fn hex_value(byte: i64) -> i64 {
    if byte >= 48 && byte <= 57 {
        ret byte - 48;
    }
    if byte >= 65 && byte <= 70 {
        ret byte - 55;
    }
    if byte >= 97 && byte <= 102 {
        ret byte - 87;
    }
    ret -1;
}

inline fn hex_char(value: i64) -> i64 {
    if value < 10 {
        ret 48 + value;
    }
    ret 87 + value;
}

// Unsigned byte at `index`, or -1 outside the slice.
inline fn byte_at(source: *i8, length: i64, index: i64) -> i64 {
    if index < 0 || index >= length {
        ret -1;
    }
    var byte: i64 = source[index] as i64;
    if byte < 0 {
        byte += 256;
    }
    ret byte;
}

inline fn skip_whitespace(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = index;
    while cursor < length {
        let byte: i64 = source[cursor] as i64;
        if byte != 32 && byte != 9 && byte != 10 && byte != 13 {
            ret cursor;
        }
        cursor += 1;
    }
    ret cursor;
}

inline fn match_literal(source: *i8, length: i64, index: i64, literal: &str) -> bool {
    let literal_length: i64 = literal.byte_len();
    if index + literal_length > length {
        ret false;
    }
    let literal_pointer: *i8 = literal.as_ptr();
    var offset: i64 = 0;
    while offset < literal_length {
        if source[index + offset] != literal_pointer[offset] {
            ret false;
        }
        offset += 1;
    }
    ret true;
}

// Index after a JSON string's closing quote; `index` points after the opening
// quote. Returns -1 for a malformed string.
fn scan_string(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = index;
    while cursor < length {
        var byte: i64 = source[cursor] as i64;
        if byte < 0 {
            byte += 256;
        }
        if byte == 34 {
            ret cursor + 1;
        }
        if byte == 92 {
            cursor += 1;
            if cursor >= length {
                ret -1;
            }
            let escaped: i64 = byte_at(source, length, cursor);
            if escaped == 117 {
                var count: i64 = 0;
                while count < 4 {
                    cursor += 1;
                    if cursor >= length {
                        ret -1;
                    }
                    if hex_value(byte_at(source, length, cursor)) < 0 {
                        ret -1;
                    }
                    count += 1;
                }
            } else if escaped != 34 && escaped != 92 && escaped != 47
                && escaped != 98 && escaped != 102 && escaped != 110
                && escaped != 114 && escaped != 116
            {
                ret -1;
            }
        } else if byte < 32 {
            ret -1;
        }
        cursor += 1;
    }
    ret -1;
}

// Index after a JSON number, or -1 when the grammar does not match.
fn scan_number(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = index;
    if cursor < length && source[cursor] as i64 == 45 {
        cursor += 1;
    }
    if cursor >= length {
        ret -1;
    }        let first: i64 = source[cursor] as i64;
        if first == 48 {
            cursor += 1;
            if cursor < length && digit_value(source[cursor] as i64) >= 0 {
                ret -1;
            }
        } else if first >= 49 && first <= 57 {
            while cursor < length && digit_value(source[cursor] as i64) >= 0 {
                cursor += 1;
            }
        } else {
            ret -1;
        }

        if cursor < length && source[cursor] as i64 == 46 {
            cursor += 1;
            if cursor >= length || digit_value(source[cursor] as i64) < 0 {
                ret -1;
            }
            while cursor < length && digit_value(source[cursor] as i64) >= 0 {
                cursor += 1;
            }
        }

        if cursor < length {
            let marker: i64 = source[cursor] as i64;
            if marker == 101 || marker == 69 {
                cursor += 1;
                if cursor < length {
                    let sign_byte: i64 = source[cursor] as i64;
                    if sign_byte == 43 || sign_byte == 45 {
                        cursor += 1;
                    }
                }
                if cursor >= length || digit_value(source[cursor] as i64) < 0 {
                    ret -1;
                }
                while cursor < length && digit_value(source[cursor] as i64) >= 0 {
                    cursor += 1;
                }
            }
        }
        ret cursor;
}

fn scan_value(source: *i8, length: i64, index: i64, depth: i64) -> i64 {
    if depth > MAX_DEPTH {
        ret -1;
    }
    var cursor: i64 = skip_whitespace(source, length, index);
    if cursor >= length {
        ret -1;
    }
    let byte: i64 = source[cursor] as i64;
    if byte == 34 {
        ret scan_string(source, length, cursor + 1);
    }
    if byte == 123 {
        ret scan_object(source, length, cursor, depth + 1);
    }
    if byte == 91 {
        ret scan_array(source, length, cursor, depth + 1);
    }
    if byte == 116 && match_literal(source, length, cursor, "true") {
        ret cursor + 4;
    }
    if byte == 102 && match_literal(source, length, cursor, "false") {
        ret cursor + 5;
    }
    if byte == 110 && match_literal(source, length, cursor, "null") {
        ret cursor + 4;
    }
    ret scan_number(source, length, cursor);
}

fn scan_object(source: *i8, length: i64, index: i64, depth: i64) -> i64 {
    var cursor: i64 = skip_whitespace(source, length, index + 1);
    if cursor < length && source[cursor] as i64 == 125 {
        ret cursor + 1;
    }
    while cursor < length {
        if source[cursor] as i64 != 34 {
            ret -1;
        }
        cursor = scan_string(source, length, cursor + 1);
        if cursor < 0 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor);
        if cursor >= length || source[cursor] as i64 != 58 {
            ret -1;
        }
        cursor = scan_value(source, length, cursor + 1, depth);
        if cursor < 0 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor);
        if cursor >= length {
            ret -1;
        }
        let separator: i64 = source[cursor] as i64;
        if separator == 125 {
            ret cursor + 1;
        }
        if separator != 44 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
    }
    ret -1;
}

// Validate the rest of an object after a member value, including its closing
// brace. `index` points at the separator after the value; returns the index
// after the brace, or -1 when the remainder is malformed.
fn scan_object_remainder(
    source: *i8,
    length: i64,
    index: i64,
    depth: i64
) -> i64 {
    var cursor: i64 = skip_whitespace(source, length, index);
    if cursor >= length {
        ret -1;
    }
    let separator: i64 = source[cursor] as i64;
    if separator == 125 {
        ret cursor + 1;
    }
    if separator != 44 {
        ret -1;
    }
    cursor = skip_whitespace(source, length, cursor + 1);
    while cursor < length {
        if source[cursor] as i64 != 34 {
            ret -1;
        }
        cursor = scan_string(source, length, cursor + 1);
        if cursor < 0 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor);
        if cursor >= length || source[cursor] as i64 != 58 {
            ret -1;
        }
        cursor = scan_value(source, length, cursor + 1, depth);
        if cursor < 0 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor);
        if cursor >= length {
            ret -1;
        }
        let next_separator: i64 = source[cursor] as i64;
        if next_separator == 125 {
            ret cursor + 1;
        }
        if next_separator != 44 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
    }
    ret -1;
}

fn scan_array(source: *i8, length: i64, index: i64, depth: i64) -> i64 {
    var cursor: i64 = skip_whitespace(source, length, index + 1);
    if cursor < length && source[cursor] as i64 == 93 {
        ret cursor + 1;
    }
    while cursor < length {
        cursor = scan_value(source, length, cursor, depth);
        if cursor < 0 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor);
        if cursor >= length {
            ret -1;
        }
        let separator: i64 = source[cursor] as i64;
        if separator == 93 {
            ret cursor + 1;
        }
        if separator != 44 {
            ret -1;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
    }
    ret -1;
}

// True when `text` is exactly one valid JSON value surrounded by whitespace.
pub fn valid(text: &str) -> bool {
    let source: *i8 = text.as_ptr();
    let length: i64 = text.byte_len();
    let end: i64 = scan_value(source, length, 0, 0);
    if end < 0 {
        ret false;
    }
    ret skip_whitespace(source, length, end) == length;
}

fn bytes_equal(text: &str, pointer: *i8, length: i64) -> bool {
    let text_length: i64 = text.byte_len();
    if text_length != length {
        ret false;
    }
    let source: *i8 = text.as_ptr();
    var index: i64 = 0;
    while index < length {
        if byte_at(source, text_length, index) != byte_at(pointer, length, index) {
            ret false;
        }
        index += 1;
    }
    ret true;
}

fn append_utf8(output: &mut String, code: i64) -> void {
    var point: i64 = code;
    if point < 0 || point > 1114111 {
        point = 65533;
    }
    if point <= 127 {
        (*output).push(point as i8);
    } else if point <= 2047 {
        (*output).push((192 + point / 64) as i8);
        (*output).push((128 + point % 64) as i8);
    } else if point <= 65535 {
        (*output).push((224 + point / 4096) as i8);
        (*output).push((128 + (point / 64) % 64) as i8);
        (*output).push((128 + point % 64) as i8);
    } else {
        (*output).push((240 + point / 262144) as i8);
        (*output).push((128 + (point / 4096) % 64) as i8);
        (*output).push((128 + (point / 64) % 64) as i8);
        (*output).push((128 + point % 64) as i8);
    }
}

// Decode the string body in [start, end), excluding the quotes.
fn decode_string(source: *i8, length: i64, start: i64, end: i64) -> String {
    var capacity: i64 = end - start;
    if capacity < 0 {
        capacity = 0;
    }
    var output: String = string::new(capacity);
    var cursor: i64 = start;
    while cursor < end {
        var byte: i64 = source[cursor] as i64;
        if byte < 0 {
            byte += 256;
        }
        if byte == 92 && cursor + 1 < end {
            let escaped: i64 = byte_at(source, length, cursor + 1);
            if escaped == 117 && cursor + 5 < end {
                var code: i64 = 0;
                var code_index: i64 = 0;
                while code_index < 4 {
                    let digit: i64 = hex_value(
                        byte_at(source, length, cursor + 2 + code_index)
                    );
                    if digit < 0 {
                        code = 65533;
                        code_index = 4;
                    } else {
                        code = code * 16 + digit;
                        code_index += 1;
                    }
                }

                var next_cursor: i64 = cursor + 6;
                if code >= 55296 && code <= 56319 && next_cursor + 6 <= end {
                    if byte_at(source, length, next_cursor) == 92
                        && byte_at(source, length, next_cursor + 1) == 117
                    {
                        var low: i64 = 0;
                        var low_index: i64 = 0;
                        while low_index < 4 {
                            let low_digit: i64 = hex_value(
                                byte_at(source, length, next_cursor + 2 + low_index)
                            );
                            if low_digit < 0 {
                                low = -1;
                                low_index = 4;
                            } else {
                                low = low * 16 + low_digit;
                                low_index += 1;
                            }
                        }
                        if low >= 56320 && low <= 57343 {
                            code = 65536 + (code - 55296) * 1024 + (low - 56320);
                            next_cursor += 6;
                        }
                    }
                }
                if code >= 55296 && code <= 57343 {
                    code = 65533;
                }
                append_utf8(&mut output, code);
                cursor = next_cursor;
                skip;
            }
            if escaped == 34 || escaped == 92 || escaped == 47
                || escaped == 98 || escaped == 102 || escaped == 110
                || escaped == 114 || escaped == 116
            {
                var decoded: i64 = escaped;
                if escaped == 98 {
                    decoded = 8;
                }
                if escaped == 102 {
                    decoded = 12;
                }
                if escaped == 110 {
                    decoded = 10;
                }
                if escaped == 114 {
                    decoded = 13;
                }
                if escaped == 116 {
                    decoded = 9;
                }
                output.push(decoded as i8);
                cursor += 2;
                skip;
            }
        }
        output.push(byte as i8);
        cursor += 1;
    }
    ret output;
}

fn copy_span(source: *i8, length: i64, start: i64, end: i64) -> String {
    var capacity: i64 = end - start;
    if capacity < 0 {
        capacity = 0;
    }
    var output: String = string::new(capacity);
    var cursor: i64 = start;
    while cursor < end {
        output.push(source[cursor]);
        cursor += 1;
    }
    ret output;
}

// Compare a raw key span with a key that needs no unescaping.
inline fn span_equals(
    source: *i8,
    length: i64,
    start: i64,
    end: i64,
    text: &str
) -> bool {
    let text_length: i64 = text.byte_len();
    if end - start != text_length {
        ret false;
    }
    let pointer: *i8 = text.as_ptr();
    var index: i64 = 0;
    while index < text_length {
        if source[start + index] != pointer[index] {
            ret false;
        }
        index += 1;
    }
    ret true;
}

inline fn span_has_escape(source: *i8, length: i64, start: i64, end: i64) -> bool {
    var index: i64 = start;
    while index < end {
        if source[index] as i64 == 92 {
            ret true;
        }
        index += 1;
    }
    ret false;
}

// Locate a field in the top-level object. Returns 0 on success and writes the
// raw value span to `start`/`end`, -1 when the key is absent, and -2 when the
// document is malformed. On success the rest of the document is validated, so
// callers do not need a separate `valid` pass.
fn field_span(
    source: *i8,
    length: i64,
    key: *i8,
    key_length: i64,
    start: *i64,
    end: *i64
) -> i64 {
    var cursor: i64 = skip_whitespace(source, length, 0);
    if cursor >= length || source[cursor] as i64 != 123 {
        ret -2;
    }
    cursor = skip_whitespace(source, length, cursor + 1);
    if cursor < length && source[cursor] as i64 == 125 {
        if skip_whitespace(source, length, cursor + 1) != length {
            ret -2;
        }
        ret -1;
    }
    while cursor < length {
        if source[cursor] as i64 != 34 {
            ret -2;
        }
        let key_start: i64 = cursor + 1;
        let key_end: i64 = scan_string(source, length, key_start);
        if key_end < 0 {
            ret -2;
        }
        cursor = skip_whitespace(source, length, key_end);
        if cursor >= length || source[cursor] as i64 != 58 {
            ret -2;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
        let value_start: i64 = cursor;
        let value_end: i64 = scan_value(source, length, cursor, 1);
        if value_end < 0 {
            ret -2;
        }

        var key_matches: bool = false;
        let raw_key_length: i64 = key_end - 1 - key_start;
        if raw_key_length == key_length {
            key_matches = true;
            var key_offset: i64 = 0;
            while key_offset < key_length {
                if source[key_start + key_offset] != key[key_offset] {
                    key_matches = false;
                    key_offset = key_length;
                } else {
                    key_offset += 1;
                }
            }
        } else if span_has_escape(source, length, key_start, key_end - 1) {
            let decoded_key: String = decode_string(
                source, length, key_start, key_end - 1
            );
            key_matches = bytes_equal(decoded_key.as_str(), key, key_length);
        }
        if key_matches {
            let remainder_end: i64 = scan_object_remainder(
                source, length, value_end, 1
            );
            if remainder_end < 0 {
                ret -2;
            }
            if skip_whitespace(source, length, remainder_end) != length {
                ret -2;
            }
            *start = value_start;
            *end = value_end;
            ret 0;
        }

        cursor = skip_whitespace(source, length, value_end);
        if cursor >= length {
            ret -2;
        }
        let separator: i64 = source[cursor] as i64;
        if separator == 125 {
            if skip_whitespace(source, length, cursor + 1) != length {
                ret -2;
            }
            ret -1;
        }
        if separator != 44 {
            ret -2;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
    }
    ret -2;
}

// Locate a member of the object starting at `object_start`. Returns the value
// start index and writes its end to `end_pointer`, or -1 when the key is absent
// and -2 for malformed input.
fn object_member(
    source: *i8,
    length: i64,
    object_start: i64,
    key: &str,
    end_pointer: *i64
) -> i64 {
    var cursor: i64 = skip_whitespace(source, length, object_start + 1);
    if cursor < length && source[cursor] as i64 == 125 {
        ret -1;
    }
    while cursor < length {
        if source[cursor] as i64 != 34 {
            ret -2;
        }
        let member_key_start: i64 = cursor + 1;
        let member_key_end: i64 = scan_string(source, length, member_key_start);
        if member_key_end < 0 {
            ret -2;
        }
        cursor = skip_whitespace(source, length, member_key_end);
        if cursor >= length || source[cursor] as i64 != 58 {
            ret -2;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
        let member_value_start: i64 = cursor;
        let member_value_end: i64 = scan_value(source, length, cursor, 0);
        if member_value_end < 0 {
            ret -2;
        }

        var member_matches: bool = false;
        let raw_member_length: i64 = member_key_end - 1 - member_key_start;
        if raw_member_length == key.byte_len() {
            member_matches = span_equals(
                source, length, member_key_start, member_key_end - 1, key
            );
        } else if span_has_escape(
            source, length, member_key_start, member_key_end - 1
        ) {
            let member_key: String = decode_string(
                source, length, member_key_start, member_key_end - 1
            );
            member_matches = member_key.as_str() == key;
        }
        if member_matches {
            *end_pointer = member_value_end;
            ret member_value_start;
        }

        cursor = skip_whitespace(source, length, member_value_end);
        if cursor >= length {
            ret -2;
        }
        let member_separator: i64 = source[cursor] as i64;
        if member_separator == 125 {
            ret -1;
        }
        if member_separator != 44 {
            ret -2;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
    }
    ret -2;
}

// Locate element `index` of the array starting at `array_start`. Returns the
// element start index and writes its end to `end_pointer`, or -1 when the index
// is out of range and -2 for malformed input.
fn array_element(
    source: *i8,
    length: i64,
    array_start: i64,
    index: i64,
    end_pointer: *i64
) -> i64 {
    var cursor: i64 = skip_whitespace(source, length, array_start + 1);
    if cursor < length && source[cursor] as i64 == 93 {
        ret -1;
    }
    var position: i64 = 0;
    while cursor < length {
        let element_start: i64 = cursor;
        let element_end: i64 = scan_value(source, length, cursor, 0);
        if element_end < 0 {
            ret -2;
        }
        if position == index {
            *end_pointer = element_end;
            ret element_start;
        }
        cursor = skip_whitespace(source, length, element_end);
        if cursor >= length {
            ret -2;
        }
        let array_separator: i64 = source[cursor] as i64;
        if array_separator == 93 {
            ret -1;
        }
        if array_separator != 44 {
            ret -2;
        }
        cursor = skip_whitespace(source, length, cursor + 1);
        position += 1;
    }
    ret -2;
}

// Resolve a dot-separated path such as `user.name` or `items.0`. Numeric
// segments index arrays; other segments index object members. Returns the value
// start index and writes its end to `end_pointer`, or a negative error.
fn path_span(
    source: *i8,
    length: i64,
    path: &str,
    end_pointer: *i64
) -> i64 {
    let path_source: *i8 = path.as_ptr();
    let path_length: i64 = path.byte_len();
    if path_length == 0 {
        *end_pointer = length;
        ret 0;
    }

    var current_start: i64 = 0;
    var current_end: i64 = length;
    var segment_start: i64 = 0;
    while segment_start <= path_length {
        var segment_end: i64 = segment_start;
        while segment_end < path_length
            && path_source[segment_end] as i64 != 46
        {
            segment_end += 1;
        }
        if segment_end == segment_start {
            ret -1;
        }

        let segment_owner: String = copy_span(
            path_source, path_length, segment_start, segment_end
        );
        let container: i64 = skip_whitespace(source, length, current_start);
        if container >= length {
            ret -2;
        }
        let container_byte: i64 = source[container] as i64;
        var next_start: i64 = -1;
        var next_end: i64 = 0;
        if container_byte == 123 {
            next_start = object_member(
                source, length, container, segment_owner.as_str(), &raw next_end
            );
        } else if container_byte == 91 {
            var index_value: i64 = 0;
            var index_digits: i64 = 0;
            var index_cursor: i64 = 0;
            var index_valid: bool = true;
            while index_cursor < segment_owner.byte_len() {
                let index_digit: i64 = digit_value(
                    path_source[segment_start + index_cursor] as i64
                );
                if index_digit < 0 || index_value > 100000000 {
                    index_valid = false;
                    index_cursor = segment_owner.byte_len();
                } else {
                    index_value = index_value * 10 + index_digit;
                    index_digits += 1;
                    index_cursor += 1;
                }
            }
            if !index_valid || index_digits == 0 {
                ret -1;
            }
            next_start = array_element(
                source, length, container, index_value, &raw next_end
            );
        } else {
            ret -1;
        }
        if next_start < 0 {
            ret next_start;
        }
        current_start = next_start;
        current_end = next_end;
        if segment_end >= path_length {
            *end_pointer = current_end;
            ret current_start;
        }
        segment_start = segment_end + 1;
    }
    ret current_start;
}

// Validate the whole document and resolve a path; -2 for invalid documents.
fn lookup_span(document: &str, path: &str, end_pointer: *i64) -> i64 {
    if !valid(document) {
        ret -2;
    }
    ret path_span(document.as_ptr(), document.byte_len(), path, end_pointer);
}

// Status of a top-level field: 0 when present, -1 when absent, and -2 when
// `document` is not a valid JSON object. Validates the whole document.
pub fn field_status(document: &str, key: &str) -> i64 {
    var value_start: i64 = 0;
    var value_end: i64 = 0;
    ret field_span(
        document.as_ptr(),
        document.byte_len(),
        key.as_ptr(),
        key.byte_len(),
        &raw value_start,
        &raw value_end
    );
}

// True when the top-level object contains `key`.
pub fn has_key(document: &str, key: &str) -> bool {
    var value_start: i64 = 0;
    var value_end: i64 = 0;
    let found: i64 = field_span(
        document.as_ptr(),
        document.byte_len(),
        key.as_ptr(),
        key.byte_len(),
        &raw value_start,
        &raw value_end
    );
    ret found == 0;
}

// Decoded string value of a field, or an empty string when the field is
// absent or is not a JSON string.
pub fn str_value(document: &str, key: &str) -> String {
    ret string_value(document, key);
}

pub fn string_value(document: &str, key: &str) -> String {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var value_start: i64 = 0;
    var value_end: i64 = 0;
    let found: i64 = field_span(
        source,
        length,
        key.as_ptr(),
        key.byte_len(),
        &raw value_start,
        &raw value_end
    );
    if found != 0 {
        ret string::new(0);
    }
    if byte_at(source, length, value_start) != 34 {
        ret string::new(0);
    }
    ret decode_string(source, length, value_start + 1, value_end - 1);
}

// Raw JSON text of a field, or an empty string when the field is absent.
pub fn raw_value(document: &str, key: &str) -> String {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var value_start: i64 = 0;
    var value_end: i64 = 0;
    let found: i64 = field_span(
        source,
        length,
        key.as_ptr(),
        key.byte_len(),
        &raw value_start,
        &raw value_end
    );
    if found != 0 {
        ret string::new(0);
    }
    ret copy_span(source, length, value_start, value_end);
}

fn parse_i64(source: *i8, length: i64, start: i64, end: i64) -> (i64, error?) {
    var cursor: i64 = start;
    var negative: bool = false;
    if cursor < end && source[cursor] as i64 == 45 {
        negative = true;
        cursor += 1;
    }
    if cursor >= end {
        ret 0, error("json: invalid number");
    }
    var value: i64 = 0;
    var digits: i64 = 0;
    var overflow: bool = false;
    var minimum_value: bool = false;
    while cursor < end {
        let digit: i64 = digit_value(source[cursor] as i64);
        if digit < 0 {
            ret 0, error("json: expected an integer");
        }
        if minimum_value {
            overflow = true;
        }
        if !overflow && !minimum_value {
            if value > 922337203685477580 {
                overflow = true;
            } else if value == 922337203685477580 {
                if negative {
                    if digit > 8 {
                        overflow = true;
                    } else if digit == 8 {
                        minimum_value = true;
                    }
                } else if digit > 7 {
                    overflow = true;
                }
            }
            if !overflow && !minimum_value {
                value = value * 10 + digit;
            }
        }
        digits += 1;
        cursor += 1;
    }
    if digits == 0 {
        ret 0, error("json: invalid number");
    }
    if overflow {
        ret 0, error("json: integer out of range");
    }
    if minimum_value {
        ret -9223372036854775807 - 1, null;
    }
    if negative {
        ret -value, null;
    }
    ret value, null;
}

// Integer value of a field. Fraction or exponent syntax is rejected.
pub fn i64_value(document: &str, key: &str) -> (i64, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var value_start: i64 = 0;
    var value_end: i64 = 0;
    let found: i64 = field_span(
        source,
        length,
        key.as_ptr(),
        key.byte_len(),
        &raw value_start,
        &raw value_end
    );
    if found != 0 {
        ret 0, error("json: missing field");
    }
    ret parse_i64(source, length, value_start, value_end);
}

fn parse_u64(source: *i8, length: i64, start: i64, end: i64) -> (u64, error?) {
    var cursor: i64 = start;
    if cursor >= end {
        ret 0, error("json: invalid number");
    }
    let limit: u64 = 1844674407370955161_u64;
    var value: u64 = 0;
    var overflow: bool = false;
    while cursor < end {
        let digit: i64 = digit_value(source[cursor] as i64);
        if digit < 0 {
            ret 0, error("json: expected an unsigned integer");
        }
        let step: u64 = digit as u64;
        if value > limit {
            overflow = true;
        } else if value == limit && step > 5 {
            overflow = true;
        } else {
            value = value * 10 + step;
        }
        cursor += 1;
    }
    if overflow {
        ret 0, error("json: integer out of range");
    }
    ret value, null;
}

fn parse_f64(source: *i8, length: i64, start: i64, end: i64) -> (f64, error?) {
    var cursor: i64 = start;
    var negative: bool = false;
    if cursor < end && source[cursor] as i64 == 45 {
        negative = true;
        cursor += 1;
    }
    var value: f64 = 0.0;
    var digits: i64 = 0;
    var scanning: bool = true;
    while scanning && cursor < end {
        let integer_digit: i64 = digit_value(source[cursor] as i64);
        if integer_digit < 0 {
            scanning = false;
        } else {
            value = value * 10.0 + (integer_digit as f64);
            digits += 1;
            cursor += 1;
        }
    }
    if cursor < end && source[cursor] as i64 == 46 {
        cursor += 1;
        var scale: f64 = 0.1;
        scanning = true;
        while scanning && cursor < end {
            let fraction_digit: i64 = digit_value(source[cursor] as i64);
            if fraction_digit < 0 {
                scanning = false;
            } else {
                value += (fraction_digit as f64) * scale;
                scale *= 0.1;
                cursor += 1;
            }
        }
    }
    if cursor < end {
        let marker: i64 = source[cursor] as i64;
        if marker != 101 && marker != 69 {
            ret 0.0, error("json: invalid number");
        }
        cursor += 1;
        var exponent_negative: bool = false;
        if cursor < end {
            let sign_byte: i64 = source[cursor] as i64;
            if sign_byte == 43 {
                cursor += 1;
            } else if sign_byte == 45 {
                exponent_negative = true;
                cursor += 1;
            }
        }
        var exponent: i64 = 0;
        var exponent_digits: i64 = 0;
        while cursor < end {
            let exponent_digit: i64 = digit_value(source[cursor] as i64);
            if exponent_digit < 0 {
                ret 0.0, error("json: invalid number");
            }
            if exponent < 10000 {
                exponent = exponent * 10 + exponent_digit;
            }
            exponent_digits += 1;
            cursor += 1;
        }
        if exponent_digits == 0 {
            ret 0.0, error("json: invalid number");
        }
        if exponent > 308 {
            exponent = 308;
        }
        var factor: f64 = 1.0;
        var step: i64 = 0;
        while step < exponent {
            factor *= 10.0;
            step += 1;
        }
        if exponent_negative {
            value /= factor;
        } else {
            value *= factor;
        }
    }
    if cursor != end || digits == 0 {
        ret 0.0, error("json: invalid number");
    }
    if negative {
        ret -value, null;
    }
    ret value, null;
}

// Floating-point value of a field, including fraction and exponent syntax.
pub fn f64_value(document: &str, key: &str) -> (f64, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var value_start: i64 = 0;
    var value_end: i64 = 0;
    let found: i64 = field_span(
        source,
        length,
        key.as_ptr(),
        key.byte_len(),
        &raw value_start,
        &raw value_end
    );
    if found != 0 {
        ret 0.0, error("json: missing field");
    }
    ret parse_f64(source, length, value_start, value_end);
}

// Boolean value of a field. Only `true` and `false` are accepted.
pub fn bool_value(document: &str, key: &str) -> (bool, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var value_start: i64 = 0;
    var value_end: i64 = 0;
    let found: i64 = field_span(
        source,
        length,
        key.as_ptr(),
        key.byte_len(),
        &raw value_start,
        &raw value_end
    );
    if found != 0 {
        ret false, error("json: missing field");
    }
    if value_end - value_start == 4
        && match_literal(source, length, value_start, "true")
    {
        ret true, null;
    }
    if value_end - value_start == 5
        && match_literal(source, length, value_start, "false")
    {
        ret false, null;
    }
    ret false, error("json: expected a boolean");
}

// True when `path` resolves inside a valid document.
pub fn has_path(document: &str, path: &str) -> bool {
    var path_end: i64 = 0;
    ret lookup_span(document, path, &raw path_end) >= 0;
}

// Raw JSON text at `path`, or an empty string when absent or invalid. An empty
// path returns the whole document.
pub fn raw_at(document: &str, path: &str) -> String {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret string::new(0);
    }
    ret copy_span(source, length, found, path_end);
}

// Decode a quoted JSON string token in [start, end). Returns an empty string
// when the span is not a string token.
pub fn string_span(text: &str, start: i64, end: i64) -> String {
    let source: *i8 = text.as_ptr();
    let length: i64 = text.byte_len();
    if start < 0 || end > length || start >= end {
        ret string::new(0);
    }
    if byte_at(source, length, start) != 34 {
        ret string::new(0);
    }
    ret decode_string(source, length, start + 1, end - 1);
}

// Decoded string at `path`, or an empty string when absent, invalid, or not a
// JSON string.
pub fn str_at(document: &str, path: &str) -> String {
    ret string_at(document, path);
}

pub fn string_at(document: &str, path: &str) -> String {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret string::new(0);
    }
    if byte_at(source, length, found) != 34 {
        ret string::new(0);
    }
    ret decode_string(source, length, found + 1, path_end - 1);
}

// Integer at `path`; reports missing paths, invalid documents, and integers
// outside the i64 range.
pub fn i64_at(document: &str, path: &str) -> (i64, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret 0, error("json: missing path");
    }
    ret parse_i64(source, length, found, path_end);
}

// Unsigned 64-bit integer at `path`. Only integer syntax without a sign is
// accepted; values above 2^64-1 report an error.
pub fn u64_at(document: &str, path: &str) -> (u64, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret 0_u64, error("json: missing path");
    }
    ret parse_u64(source, length, found, path_end);
}

// Floating-point value at `path`, including fraction and exponent syntax.
pub fn f64_at(document: &str, path: &str) -> (f64, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret 0.0, error("json: missing path");
    }
    ret parse_f64(source, length, found, path_end);
}

// Boolean at `path`; only `true` and `false` are accepted.
pub fn bool_at(document: &str, path: &str) -> (bool, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret false, error("json: missing path");
    }
    if path_end - found == 4
        && match_literal(source, length, found, "true")
    {
        ret true, null;
    }
    if path_end - found == 5
        && match_literal(source, length, found, "false")
    {
        ret false, null;
    }
    ret false, error("json: expected a boolean");
}

// Number of elements in the array at `path`.
pub fn array_length(document: &str, path: &str) -> (i64, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret 0, error("json: missing path");
    }
    if source[found] as i64 != 91 {
        ret 0, error("json: expected an array");
    }
    var cursor: i64 = skip_whitespace(source, length, found + 1);
    if cursor < length && source[cursor] as i64 == 93 {
        ret 0, null;
    }
    var count: i64 = 0;
    while cursor < length {
        let element_end: i64 = scan_value(source, length, cursor, 0);
        if element_end < 0 {
            ret 0, error("json: invalid document");
        }
        count += 1;
        cursor = skip_whitespace(source, length, element_end);
        if cursor >= length {
            ret 0, error("json: invalid document");
        }
        let separator: i64 = source[cursor] as i64;
        if separator == 93 {
            ret count, null;
        }
        if separator != 44 {
            ret 0, error("json: invalid document");
        }
        cursor = skip_whitespace(source, length, cursor + 1);
    }
    ret 0, error("json: invalid document");
}

fn escape_into(text: &str, output: &mut String) -> void {
    let source: *i8 = text.as_ptr();
    let length: i64 = text.byte_len();
    var cursor: i64 = 0;
    while cursor < length {
        var byte: i64 = source[cursor] as i64;
        if byte < 0 {
            byte += 256;
        }
        if byte == 34 {
            (*output).push(92 as i8);
            (*output).push(34 as i8);
        } else if byte == 92 {
            (*output).push(92 as i8);
            (*output).push(92 as i8);
        } else if byte == 8 {
            (*output).push(92 as i8);
            (*output).push(98 as i8);
        } else if byte == 12 {
            (*output).push(92 as i8);
            (*output).push(102 as i8);
        } else if byte == 10 {
            (*output).push(92 as i8);
            (*output).push(110 as i8);
        } else if byte == 13 {
            (*output).push(92 as i8);
            (*output).push(114 as i8);
        } else if byte == 9 {
            (*output).push(92 as i8);
            (*output).push(116 as i8);
        } else if byte < 32 {
            (*output).push(92 as i8);
            (*output).push(117 as i8);
            (*output).push(hex_char(byte / 4096) as i8);
            (*output).push(hex_char((byte / 256) % 16) as i8);
            (*output).push(hex_char((byte / 16) % 16) as i8);
            (*output).push(hex_char(byte % 16) as i8);
        } else {
            (*output).push(byte as i8);
        }
        cursor += 1;
    }
}

// Escape `text` for use inside a JSON string, without the surrounding quotes.
pub fn escape(text: &str) -> String {
    var output: String = string::new(text.byte_len());
    escape_into(text, &mut output);
    ret output;
}

// Return `text` as a complete quoted JSON string literal.
pub fn quote(text: &str) -> String {
    var output: String = string::new(text.byte_len() + 2);
    output.push(34 as i8);
    escape_into(text, &mut output);
    output.push(34 as i8);
    ret output;
}

// ---------------------------------------------------------------------------
// Document builders. `@derive(Json)` emits calls to these when it serializes
// a named-field type; they are public so hand-written code can build documents
// the same way.
// ---------------------------------------------------------------------------

// Append `value` to `output` as a quoted, escaped JSON string.
pub fn push_string(output: &mut String, value: &str) -> void {
    (*output).push(34 as i8);
    escape_into(value, output);
    (*output).push(34 as i8);
}

// Append `name` as an object key, including the trailing colon.
pub fn push_key(output: &mut String, name: &str) -> void {
    push_string(output, name);
    (*output).push(58 as i8);
}

// Append a JSON boolean literal.
pub fn push_bool(output: &mut String, value: bool) -> void {
    if value {
        (*output).append_str("true");
    } else {
        (*output).append_str("false");
    }
}

// Append JSON text that is already formatted, such as a nested document
// produced by `to_json`. The caller is responsible for valid JSON syntax.
pub fn push_raw(output: &mut String, text: &str) -> void {
    (*output).append_str(text);
}

// Append a signed integer. Unsigned and floating-point widths have their own
// entry points so the value is formatted in its own type instead of through a
// lossy cast.
pub fn push_i64(output: &mut String, value: i64) -> void {
    let text: String = value.to_string();
    (*output).append_str(text.as_str());
}

// Append an unsigned integer.
pub fn push_u64(output: &mut String, value: u64) -> void {
    let text: String = value.to_string();
    (*output).append_str(text.as_str());
}

// Append an f32 value.
pub fn push_f32(output: &mut String, value: f32) -> void {
    let text: String = value.to_string();
    (*output).append_str(text.as_str());
}

// Append an f64 value.
pub fn push_f64(output: &mut String, value: f64) -> void {
    let text: String = value.to_string();
    (*output).append_str(text.as_str());
}

// Decode the JSON string at `path` into `output`, replacing its contents. A
// JSON `null` clears `output`; a missing path or a non-string value reports an
// error. The document is validated before it is read. The output buffer is
// mutated in place because owned dynamic arrays cannot be returned alongside
// an error half; use `string_at` when you need a fresh value for several
// independent reads against the same document.
pub fn read_string(output: &mut String, document: &str, path: &str) -> error? {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var path_end: i64 = 0;
    let found: i64 = lookup_span(document, path, &raw path_end);
    if found < 0 {
        ret error("json: missing path");
    }
    let byte: i64 = byte_at(source, length, found);
    if byte == 110 && path_end - found == 4 {
        (*output).clear();
        ret null;
    }
    if byte != 34 {
        ret error("json: expected a string");
    }
    let value: String = decode_string(source, length, found + 1, path_end - 1);
    (*output).clear();
    (*output).append_str(value.as_str());
    ret null;
}

// ---------------------------------------------------------------------------
// Short convenience aliases. These keep the same zero-copy implementation as
// the `*_at` functions but are much easier to type and read.
// ---------------------------------------------------------------------------

// True when `path` resolves inside a valid document.
pub fn has(document: &str, path: &str) -> bool {
    ret has_path(document, path);
}

// Raw JSON text at `path`, or an empty string when absent or invalid. An empty
// path returns the whole document.
pub fn get(document: &str, path: &str) -> String {
    ret raw_at(document, path);
}

// Decoded string at `path`, or an empty string when absent, invalid, or not a
// JSON string.
pub fn str(document: &str, path: &str) -> String {
    ret string_at(document, path);
}

// Integer at `path`; reports missing paths, invalid documents, and integers
// outside the i64 range.
pub fn int(document: &str, path: &str) -> (i64, error?) {
    ret i64_at(document, path);
}

// Floating-point value at `path`, including fraction and exponent syntax.
pub fn float(document: &str, path: &str) -> (f64, error?) {
    ret f64_at(document, path);
}

// Boolean at `path`; only `true` and `false` are accepted.
pub fn boolean(document: &str, path: &str) -> (bool, error?) {
    ret bool_at(document, path);
}

// Number of elements in the array at `path`.
pub fn len(document: &str, path: &str) -> (i64, error?) {
    ret array_length(document, path);
}
// ---------------------------------------------------------------------------
// Immutable mutation. These never modify the input: they return a fresh
// document, or a copy of the input when the operation cannot be applied.
// ---------------------------------------------------------------------------

// Helper: is a byte JSON whitespace?
// (inlined below)

// Set `path` to the JSON value `value` (given as JSON text). Replaces an
// existing value, inserts into an existing object, or returns a copy of the
// input when the path/parent is invalid.
pub fn set(document: &str, path: &str, value: &str) -> String {
    if !valid(value) {
        ret raw_at(document, "");
    }
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    if path.byte_len() == 0 {
        ret raw_at(value, "");
    }

    var end_ptr: i64 = 0;
    let start: i64 = lookup_span(document, path, &raw end_ptr);

    // Replace existing value.
    if start >= 0 {
        var out: String = string::new(length - (end_ptr - start) + value.byte_len());
        var i: i64 = 0;
        while i < start {
            out.push(source[i]);
            i += 1;
        }
        var vi: i64 = 0;
        let vsrc: *i8 = value.as_ptr();
        let vlen: i64 = value.byte_len();
        while vi < vlen {
            out.push(vsrc[vi]);
            vi += 1;
        }
        i = end_ptr;
        while i < length {
            out.push(source[i]);
            i += 1;
        }
        ret out;
    }

    // Insert into parent object. Resolve parent path.
    let path_source: *i8 = path.as_ptr();
    let path_length: i64 = path.byte_len();
    var last_dot: i64 = -1;
    var pi: i64 = 0;
    while pi < path_length {
        if path_source[pi] as i64 == 46 {
            last_dot = pi;
        }
        pi += 1;
    }
    var parent_start: i64 = 0;
    var parent_end: i64 = 0;
    var have_parent: bool = false;
    if last_dot < 0 {
        // parent is the root value
        var root_ws: i64 = 0;
        while root_ws < length && (source[root_ws] as i64 == 32 || source[root_ws] as i64 == 9 || source[root_ws] as i64 == 10 || source[root_ws] as i64 == 13) {
            root_ws += 1;
        }
        if root_ws < length && source[root_ws] as i64 == 123 {
            parent_start = root_ws;
            parent_end = scan_value(source, length, parent_start, 0);
            have_parent = parent_end > 0;
        }
    } else {
        var parent_path: String = copy_span(path_source, path_length, 0, last_dot);
        var pend: i64 = 0;
        let pstart: i64 = lookup_span(document, parent_path.as_str(), &raw pend);
        if pstart >= 0 {
            parent_start = pstart;
            parent_end = pend;
            have_parent = true;
        }
    }
    if !have_parent {
        ret raw_at(document, "");
    }
    if parent_start >= length || source[parent_start] as i64 != 123 {
        ret raw_at(document, "");
    }

    // leaf key = last segment
    var leaf_start: i64 = 0;
    if last_dot >= 0 {
        leaf_start = last_dot + 1;
    }
    var leaf_len: i64 = path_length - leaf_start;

    // find closing brace
    var close_idx: i64 = parent_end - 1;
    if close_idx < 0 || close_idx >= length || source[close_idx] as i64 != 125 {
        ret raw_at(document, "");
    }

    // empty object?
    var after_open: i64 = parent_start + 1;
    while after_open < close_idx && (source[after_open] as i64 == 32 || source[after_open] as i64 == 9 || source[after_open] as i64 == 10 || source[after_open] as i64 == 13) {
        after_open += 1;
    }
    var non_empty: bool = after_open < close_idx;

    var result: String = string::new(length + leaf_len + value.byte_len() + 8);
    var k: i64 = 0;
    while k < close_idx {
        result.push(source[k]);
        k += 1;
    }
    if non_empty {
        result.push(44 as i8); // ,
    }
    result.push(34 as i8); // "
    var li: i64 = leaf_start;
    while li < path_length {
        result.push(path_source[li]);
        li += 1;
    }
    result.push(34 as i8); // "
    result.push(58 as i8); // :
    var wi: i64 = 0;
    let vsrc2: *i8 = value.as_ptr();
    let vlen2: i64 = value.byte_len();
    while wi < vlen2 {
        result.push(vsrc2[wi]);
        wi += 1;
    }
    result.push(125 as i8); // }
    k = close_idx + 1;
    while k < length {
        result.push(source[k]);
        k += 1;
    }
    ret result;
}

// Remove the value at `path`. Returns a fresh document, or a copy of the input
// when the path is absent or invalid.
pub fn rm(document: &str, path: &str) -> String {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    if path.byte_len() == 0 {
        ret raw_at(document, "");
    }
    var end_ptr: i64 = 0;
    let start: i64 = lookup_span(document, path, &raw end_ptr);
    if start < 0 {
        ret raw_at(document, "");
    }

    // find key opening quote by walking back from `start`
    var i: i64 = start - 1;
    while i >= 0 && (source[i] as i64 == 32 || source[i] as i64 == 9 || source[i] as i64 == 10 || source[i] as i64 == 13) {
        i -= 1;
    }
    var ra: i64 = start;
    if i >= 0 && source[i] as i64 == 58 {
        // object member: find the key's opening quote
        i -= 1;
        while i >= 0 && (source[i] as i64 == 32 || source[i] as i64 == 9 || source[i] as i64 == 10 || source[i] as i64 == 13) {
            i -= 1;
        }
        if i < 0 || source[i] as i64 != 34 {
            ret raw_at(document, "");
        }
        var key_close: i64 = i;
        var key_open: i64 = -1;
        var j: i64 = key_close - 1;
        while j >= 0 {
            if source[j] as i64 == 34 {
                var bs: i64 = 0;
                var k: i64 = j - 1;
                while k >= 0 && source[k] as i64 == 92 {
                    bs += 1;
                    k -= 1;
                }
                if bs % 2 == 0 {
                    key_open = j;
                    break;
                }
            }
            j -= 1;
        }
        if key_open < 0 {
            ret raw_at(document, "");
        }
        ra = key_open;
    } else if !(i >= 0 && (source[i] as i64 == 91 || source[i] as i64 == 44)) {
        ret raw_at(document, "");
    }
    var rb: i64 = end_ptr;
    // handle trailing comma
    var after: i64 = rb;
    while after < length && (source[after] as i64 == 32 || source[after] as i64 == 9 || source[after] as i64 == 10 || source[after] as i64 == 13) {
        after += 1;
    }
    if after < length && source[after] as i64 == 44 {
        rb = after + 1;
    } else {
        var before: i64 = ra - 1;
        while before >= 0 && (source[before] as i64 == 32 || source[before] as i64 == 9 || source[before] as i64 == 10 || source[before] as i64 == 13) {
            before -= 1;
        }
        if before >= 0 && source[before] as i64 == 44 {
            ra = before;
        }
    }

    var out: String = string::new(length - (rb - ra));
    var idx: i64 = 0;
    while idx < ra {
        out.push(source[idx]);
        idx += 1;
    }
    idx = rb;
    while idx < length {
        out.push(source[idx]);
        idx += 1;
    }
    ret out;
}
