// Python-style text indexing and slicing.
//
// `text[i]` returns the code point at `i` as a `char`; negative indexes count
// from the end, and an out-of-range index yields `'\0'`. `text[a:b]` returns a
// new owned `String` with Python's clamping and negative-bound rules; a step
// other than 1 is rejected by the compiler.
//
// Both helpers walk UTF-8 one code point at a time, so they are O(n) in the
// byte length. Invalid bytes decode as a single U+FFFD-width step, which keeps
// slicing total on byte buffers that are not valid UTF-8.

inline fn lead_width(value: i64) -> i64 {
    if value < 128 {
        ret 1;
    }
    if value >= 192 && value <= 223 {
        ret 2;
    }
    if value >= 224 && value <= 239 {
        ret 3;
    }
    if value >= 240 && value <= 247 {
        ret 4;
    }
    ret 1;
}

// Decode the code point starting at `index`. Returns (code point, next index);
// a malformed sequence reports U+FFFD and advances one byte.
fn decode_at(source: *u8, length: i64, index: i64) -> (i64, i64) {
    let first: i64 = source[index] as i64;
    let width: i64 = lead_width(first);
    if width == 1 || index + width > length {
        ret first, index + 1;
    }
    var cursor: i64 = index + 1;
    while cursor < index + width {
        let byte: i64 = source[cursor] as i64;
        if byte < 128 || byte > 191 {
            ret 65533, index + 1;
        }
        cursor += 1;
    }
    var code: i64 = 0;
    if width == 2 {
        code = ((first & 31) << 6) | (source[index + 1] as i64 & 63);
    } else if width == 3 {
        code = ((first & 15) << 12)
            | (((source[index + 1] as i64) & 63) << 6)
            | ((source[index + 2] as i64) & 63);
    } else {
        code = ((first & 7) << 18)
            | (((source[index + 1] as i64) & 63) << 12)
            | (((source[index + 2] as i64) & 63) << 6)
            | ((source[index + 3] as i64) & 63);
    }
    ret code, index + width;
}

fn code_point_count(source: *u8, length: i64) -> i64 {
    var cursor: i64 = 0;
    var count: i64 = 0;
    while cursor < length {
        let (_, next_index) = decode_at(source, length, cursor);
        cursor = next_index;
        count += 1;
    }
    ret count;
}

fn byte_index_of(source: *u8, length: i64, target: i64) -> i64 {
    // Fast path: a prefix of ASCII bytes has one byte per code point.
    var prefix: i64 = 0;
    while prefix < target && prefix < length && source[prefix] as i64 < 128 {
        prefix += 1;
    }
    if prefix == target {
        ret prefix;
    }
    var cursor: i64 = 0;
    var position: i64 = 0;
    while cursor < length && position < target {
        let (_, next_index) = decode_at(source, length, cursor);
        cursor = next_index;
        position += 1;
    }
    ret cursor;
}

pub fn char_at(text: &str, index: i64) -> char {
    let source: *u8 = text.as_ptr() as *u8;
    let length: i64 = text.byte_len();
    if index >= 0 && index < length {
        let byte: i64 = source[index] as i64;
        if byte < 128 {
            ret byte as char;
        }
    }
    var target: i64 = index;
    if target < 0 {
        target += code_point_count(source, length);
    }
    if target < 0 {
        ret 0 as char;
    }
    let start: i64 = byte_index_of(source, length, target);
    if start >= length {
        ret 0 as char;
    }
    let (code, _) = decode_at(source, length, start);
    ret code as char;
}

pub fn slice_text(text: &str, start: i64, stop: i64) -> String {
    if start == 0 && stop == 9223372036854775807 {
        // The full-range slice of a runtime string is a plain copy: no UTF-8
        // scan and no code-point bookkeeping, one allocation.
        ret text.to_owned();
    }
    let source: *u8 = text.as_ptr() as *u8;
    let length: i64 = text.byte_len();
    var from: i64 = start;
    var to: i64 = stop;
    if from < 0 || to < 0 {
        let count: i64 = code_point_count(source, length);
        if from < 0 {
            from += count;
        }
        if to < 0 {
            to += count;
        }
    }
    if from < 0 {
        from = 0;
    }
    if to < 0 {
        to = 0;
    }
    if to < from {
        to = from;
    }
    let first: i64 = byte_index_of(source, length, from);
    let last: i64 = byte_index_of(source, length, to);
    ret text.slice_span(first, last).to_owned();
}
