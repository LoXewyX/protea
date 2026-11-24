// JSON-object maps for Protea.
//
// Import with `use std::map;`. A map is a canonical JSON object held in an
// owned `String`, so it is directly readable by `std::json`: `json::has_key`,
// `json::raw_value`, `json::i64_value`, `json::has_path` and the `*_at`
// accessors all work on the same text. Nested objects and arrays are stored as
// raw JSON with `set_raw` and reached with the `*_at` path accessors.
//
// Two storage modes mirror fixed and dynamic arrays:
//
//   * `new()` returns a dynamic map. The `set_*` functions grow it as needed.
//   * `new_static(capacity)` returns a pre-sized map. The `try_set_*`
//     functions never reallocate it; an insertion that would exceed its
//     capacity reports an error instead.
//
// New keys append in place; replacements and removals rebuild the object, so
// keys keep insertion order and the output is compact (`{"a":1,"b":2}`). Every
// operation is O(n) in the number of members: this is a small-language
// container, not a hash table. The bulk `merge_nulls`/`retain_nulls` helpers
// build a temporary index and run in O(n + m) expected time. Keys may
// contain dots and other characters because map operations address top-level
// keys literally; use the `*_at` functions when you want `std::json`'s dotted
// path syntax.

use std::array;
use std::display;
use std::json;
use std::string;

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

inline fn skip_ws(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = index;
    while cursor < length {
        let byte: i64 = byte_at(source, length, cursor);
        if byte != 32 && byte != 9 && byte != 10 && byte != 13 {
            ret cursor;
        }
        cursor += 1;
    }
    ret cursor;
}

// Index after a JSON string's closing quote; `index` points after the opening
// quote. Returns -1 for a malformed string.
fn scan_string(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = index;
    while cursor < length {
        let byte: i64 = byte_at(source, length, cursor);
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

// Index after a JSON value. The document has already been validated by
// `json::valid`, so this only has to skip balanced containers and strings.
fn value_end(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = skip_ws(source, length, index);
    if cursor >= length {
        ret -1;
    }
    let byte: i64 = byte_at(source, length, cursor);
    if byte == 34 {
        ret scan_string(source, length, cursor + 1);
    }
    if byte == 123 || byte == 91 {
        var depth: i64 = 0;
        var in_string: bool = false;
        while cursor < length {
            let current: i64 = byte_at(source, length, cursor);
            if in_string {
                if current == 92 {
                    cursor += 2;
                    skip;
                }
                if current == 34 {
                    in_string = false;
                }
            } else {
                if current == 34 {
                    in_string = true;
                } else if current == 123 || current == 91 {
                    depth += 1;
                } else if current == 125 || current == 93 {
                    depth -= 1;
                    if depth == 0 {
                        ret cursor + 1;
                    }
                }
            }
            cursor += 1;
        }
        ret -1;
    }
    while cursor < length {
        let scalar_byte: i64 = byte_at(source, length, cursor);
        if scalar_byte == 44 || scalar_byte == 125 || scalar_byte == 93
            || scalar_byte == 32 || scalar_byte == 9 || scalar_byte == 10
            || scalar_byte == 13
        {
            ret cursor;
        }
        cursor += 1;
    }
    ret cursor;
}

fn copy_span(source: *i8, start: i64, end: i64) -> String {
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

inline fn span_has_escape(source: *i8, length: i64, start: i64, end: i64) -> bool {
    var cursor: i64 = start;
    while cursor < end {
        if byte_at(source, length, cursor) == 92 {
            ret true;
        }
        cursor += 1;
    }
    ret false;
}

// Compare a raw JSON key token (including quotes) with `key`. The common case
// compares bytes directly; only escaped tokens are decoded.
fn key_matches(source: *i8, length: i64, key_start: i64, key_end: i64, key: &str) -> bool {
    let raw_length: i64 = key_end - 1 - key_start;
    if raw_length == key.byte_len() {
        if span_has_escape(source, length, key_start, key_end - 1) == false {
            let key_source: *i8 = key.as_ptr();
            let key_length: i64 = key.byte_len();
            var offset: i64 = 0;
            while offset < raw_length {
                if byte_at(source, length, key_start + offset) != byte_at(key_source, key_length, offset) {
                    ret false;
                }
                offset += 1;
            }
            ret true;
        }
    }
    let token: String = copy_span(source, key_start, key_end);
    let decoded: String = json::string_at(token.as_str(), "");
    ret decoded.as_str() == key;
}

// Length of `map` without its closing brace and surrounding whitespace.
fn trimmed_length(map: &str) -> i64 {
    let source: *i8 = map.as_ptr();
    let length: i64 = map.byte_len();
    var cursor: i64 = length;
    while cursor > 0 {
        let byte: i64 = byte_at(source, length, cursor - 1);
        if byte == 32 || byte == 9 || byte == 10 || byte == 13 {
            cursor -= 1;
        } else {
            break;
        }
    }
    if cursor > 0 && byte_at(source, length, cursor - 1) == 125 {
        cursor -= 1;
    }
    while cursor > 0 {
        let last_byte: i64 = byte_at(source, length, cursor - 1);
        if last_byte == 32 || last_byte == 9 || last_byte == 10 || last_byte == 13 {
            cursor -= 1;
        } else {
            break;
        }
    }
    ret cursor;
}

// Exact byte length after appending an absent member in place.
fn member_append_length(map: &str, key: &str, raw: &str) -> i64 {
    let length: i64 = trimmed_length(map);
    var total: i64 = length + key.byte_len() + raw.byte_len() + 4;
    if length > 1 {
        total += 1;
    }
    ret total;
}

// Append an absent member without rebuilding the object.
fn append_member(map: &mut String, key: &str, raw: &str) {
    let length: i64 = trimmed_length((*map).as_str());
    (*map).truncate(length);
    if length > 1 {
        (*map).push(44 as i8);
    }
    json::push_string(map, key);
    (*map).push(58 as i8);
    (*map).append_str(raw);
    (*map).push(125 as i8);
}

// Append `source`'s member token with a null value, without re-quoting it.
fn append_raw_member(map: &mut String, source: &str, key_start: i64, key_end: i64) {
    let length: i64 = trimmed_length((*map).as_str());
    (*map).truncate(length);
    if length > 1 {
        (*map).push(44 as i8);
    }
    (*map).append_range(source, key_start, key_end);
    (*map).push(58 as i8);
    (*map).append_str("null");
    (*map).push(125 as i8);
}

// Rebuild the object with `key` replaced by `raw`, appending it when absent.
// Untouched members keep their original key token and value text; the separator
// is normalized to a comma with no whitespace.
fn rebuild_set(map: &str, key: &str, raw: &str) -> String {
    let source: *i8 = map.as_ptr();
    let length: i64 = map.byte_len();
    var output: String = string::new(length + key.byte_len() + raw.byte_len() + 8);
    output.push(123 as i8);

    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    var count: i64 = 0;
    var found: bool = false;
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            ret string::from_str("{}");
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            ret string::from_str("{}");
        }

        let matches: bool = key_matches(source, length, key_start, key_end, key);
        if matches {
            found = true;
        }

        if count > 0 {
            output.push(44 as i8);
        }
        if matches {
            json::push_string(&mut output, key);
            output.push(58 as i8);
            output.append_str(raw);
        } else {
            output.append_range(map, key_start, key_end);
            output.push(58 as i8);
            output.append_range(map, value_start, value_end_index);
        }
        count += 1;

        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }

    if found == false {
        if count > 0 {
            output.push(44 as i8);
        }
        json::push_string(&mut output, key);
        output.push(58 as i8);
        output.append_str(raw);
    }

    output.push(125 as i8);
    ret output;
}

// Rebuild the object without `key`. The caller checks that the key exists.
fn rebuild_remove(map: &str, key: &str) -> String {
    let source: *i8 = map.as_ptr();
    let length: i64 = map.byte_len();
    var output: String = string::new(length);
    output.push(123 as i8);

    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    var count: i64 = 0;
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            ret string::from_str("{}");
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            ret string::from_str("{}");
        }

        let matches: bool = key_matches(source, length, key_start, key_end, key);
        if matches == false {
            if count > 0 {
                output.push(44 as i8);
            }
            output.append_range(map, key_start, key_end);
            output.push(58 as i8);
            output.append_range(map, value_start, value_end_index);
            count += 1;
        }

        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }

    output.push(125 as i8);
    ret output;
}

// True when `text` is a valid JSON object.
pub fn is_map(text: &str) -> bool {
    if json::valid(text) == false {
        ret false;
    }
    let source: *i8 = text.as_ptr();
    let length: i64 = text.byte_len();
    let start: i64 = skip_ws(source, length, 0);
    if start >= length {
        ret false;
    }
    ret byte_at(source, length, start) == 123;
}

// Empty dynamic map.
pub fn new() -> String {
    ret string::from_str("{}");
}

// Empty map with `capacity` bytes reserved. Combined with `try_set_*` this is
// the static mode: the map never reallocates and reports an error when full.
pub fn new_static(capacity: i64) -> String {
    var map: String = string::new(capacity);
    map.append_str("{}");
    ret map;
}

// Replace `output` with a validated JSON object. Reports an error instead of
// returning an empty map.
pub fn from_json(output: &mut String, text: &str) -> error? {
    if is_map(text) == false {
        ret error("map: expected a JSON object");
    }
    (*output).clear();
    (*output).append_str(text);
    ret null;
}

// The map text; it is already a JSON document.
pub fn to_json(map: &str) -> &str {
    ret map;
}

// Number of top-level members.
pub fn len(map: &str) -> i64 {
    if is_map(map) == false {
        ret 0;
    }
    let source: *i8 = map.as_ptr();
    let length: i64 = map.byte_len();
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    var count: i64 = 0;
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_end: i64 = scan_string(source, length, cursor + 1);
        if key_end < 0 {
            ret count;
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            ret count;
        }
        count += 1;
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    ret count;
}

// True when the top-level object contains `key`.
pub fn has(map: &str, key: &str) -> bool {
    ret json::has_key(map, key);
}

// True when a dotted path resolves inside the map.
pub fn has_path(map: &str, path: &str) -> bool {
    ret json::has_path(map, path);
}

// Top-level keys as a JSON array of strings, in insertion order.
pub fn keys_json(map: &str) -> String {
    var output: String = string::new(0);
    output.push(91 as i8);
    if is_map(map) {
        let source: *i8 = map.as_ptr();
        let length: i64 = map.byte_len();
        var cursor: i64 = skip_ws(source, length, 0);
        cursor = skip_ws(source, length, cursor + 1);
        var count: i64 = 0;
        while cursor < length {
            if byte_at(source, length, cursor) == 125 {
                break;
            }
            let key_start: i64 = cursor;
            let key_end: i64 = scan_string(source, length, key_start + 1);
            if key_end < 0 {
                break;
            }
            if count > 0 {
                output.push(44 as i8);
            }
            output.append_range(map, key_start, key_end);
            count += 1;

            let colon: i64 = skip_ws(source, length, key_end);
            let value_start: i64 = skip_ws(source, length, colon + 1);
            let value_end_index: i64 = value_end(source, length, value_start);
            if value_end_index < 0 {
                break;
            }
            cursor = skip_ws(source, length, value_end_index);
            if cursor < length && byte_at(source, length, cursor) == 44 {
                cursor = skip_ws(source, length, cursor + 1);
            } else {
                break;
            }
        }
    }
    output.push(93 as i8);
    ret output;
}

// Short aliases for ergonomic call sites.
pub fn rm(map: &mut String, key: &str) -> error? {
    ret remove(map, key);
}

// Raw JSON text of a top-level member, or an empty string when absent.
pub fn get_raw(map: &str, key: &str) -> String {
    ret json::raw_value(map, key);
}

// Raw JSON text at a dotted path, or an empty string when absent.
pub fn get_raw_at(map: &str, path: &str) -> String {
    ret json::raw_at(map, path);
}

// Decoded string member, or an empty string when absent or not a string.
pub fn get_str(map: &str, key: &str) -> String {
    ret json::string_value(map, key);
}

// Decoded string at a dotted path.
pub fn get_str_at(map: &str, path: &str) -> String {
    ret json::string_at(map, path);
}

pub fn get_i64(map: &str, key: &str) -> (i64, error?) {
    ret json::i64_value(map, key);
}

pub fn get_i64_at(map: &str, path: &str) -> (i64, error?) {
    ret json::i64_at(map, path);
}

pub fn get_f64(map: &str, key: &str) -> (f64, error?) {
    ret json::f64_value(map, key);
}

pub fn get_f64_at(map: &str, path: &str) -> (f64, error?) {
    ret json::f64_at(map, path);
}

pub fn get_bool(map: &str, key: &str) -> (bool, error?) {
    ret json::bool_value(map, key);
}

pub fn get_bool_at(map: &str, path: &str) -> (bool, error?) {
    ret json::bool_at(map, path);
}

// Insert or replace a member with JSON text. The value must be a complete,
// valid JSON value (object, array, string, number, boolean, or null).
pub fn set_raw(map: &mut String, key: &str, raw: &str) -> error? {
    if is_map((*map).as_str()) == false {
        ret error("map: expected a JSON object");
    }
    if json::valid(raw) == false {
        ret error("map: invalid JSON value");
    }
    if json::has_key((*map).as_str(), key) == false {
        append_member(map, key, raw);
        ret null;
    }
    let next: String = rebuild_set((*map).as_str(), key, raw);
    (*map).clear();
    (*map).append_str(next.as_str());
    ret null;
}

// Static-mode insertion: never grows the map buffer. Reports an error when the
// new document would not fit in the current capacity.
pub fn try_set_raw(map: &mut String, key: &str, raw: &str) -> error? {
    if is_map((*map).as_str()) == false {
        ret error("map: expected a JSON object");
    }
    if json::valid(raw) == false {
        ret error("map: invalid JSON value");
    }
    if json::has_key((*map).as_str(), key) == false {
        if member_append_length((*map).as_str(), key, raw) > (*map).capacity() {
            ret error("map: capacity exceeded");
        }
        append_member(map, key, raw);
        ret null;
    }
    let next: String = rebuild_set((*map).as_str(), key, raw);
    if next.byte_len() > (*map).capacity() {
        ret error("map: capacity exceeded");
    }
    (*map).clear();
    (*map).append_str(next.as_str());
    ret null;
}

pub fn set_null(map: &mut String, key: &str) -> error? {
    ret set_raw(map, key, "null");
}

// Add `key` with a null value in one scan. An existing member is left as-is.
pub fn add_null(map: &mut String, key: &str) -> error? {
    let status: i64 = json::field_status((*map).as_str(), key);
    if status == -2 {
        ret error("map: expected a JSON object");
    }
    if status == 0 {
        ret null;
    }
    append_member(map, key, "null");
    ret null;
}

// Temporary open-addressing index for set operations. Layout:
// [capacity, count, slots..., key starts..., key ends...]. Keys are hashed in
// decoded form, so escaped spellings of the same key collide correctly.
fn index_capacity(count: i64) -> i64 {
    var capacity: i64 = 8;
    while capacity < count * 2 {
        capacity *= 2;
    }
    ret capacity;
}

fn index_new(capacity: i64) -> i64[] {
    var index: i64[] = array::new<i64>(2 + capacity * 3);
    index.push(capacity);
    index.push(0);
    var position: i64 = 0;
    while position < capacity * 3 {
        index.push(0);
        position += 1;
    }
    ret index;
}

fn hash_string(value: &str) -> i64 {
    let source: *i8 = value.as_ptr();
    let length: i64 = value.byte_len();
    var hash: i64 = -3750763034362895579;
    var position: i64 = 0;
    while position < length {
        var byte: i64 = source[position] as i64;
        if byte < 0 {
            byte += 256;
        }
        hash = (hash ^ byte) * 1099511628211;
        position += 1;
    }
    ret hash;
}

fn index_build(document: &str, capacity: i64) -> i64[] {
    var index: i64[] = index_new(capacity);
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            break;
        }
        let key: String = json::string_span(document, key_start, key_end);
        let table_capacity: i64 = index[0];
        let mask: i64 = table_capacity - 1;
        var slot: i64 = hash_string(key.as_str()) & mask;
        while index[2 + slot] != 0 {
            slot = (slot + 1) & mask;
        }
        index[2 + slot] = 1;
        index[2 + table_capacity + slot] = key_start;
        index[2 + table_capacity * 2 + slot] = key_end;
        index[1] += 1;
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            break;
        }
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    ret index;
}

// Add every member of `other` with a null value. A temporary hash index of the
// target's decoded keys makes the operation O(n + m) instead of O(n * m).
pub fn merge_nulls(target: &mut String, other: &str) -> error? {
    if is_map((*target).as_str()) == false || is_map(other) == false {
        ret error("map: expected a JSON object");
    }
    let target_count: i64 = len((*target).as_str());
    let other_count: i64 = len(other);
    var index: i64[] = index_build((*target).as_str(), index_capacity(target_count + other_count));
    let source: *i8 = other.as_ptr();
    let length: i64 = other.byte_len();
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let key: String = json::string_span(other, key_start, key_end);
        let capacity: i64 = index[0];
        let mask: i64 = capacity - 1;
        var slot: i64 = hash_string(key.as_str()) & mask;
        var present: bool = false;
        while index[2 + slot] != 0 {
            let candidate_start: i64 = index[2 + capacity + slot];
            let candidate_end: i64 = index[2 + capacity * 2 + slot];
            let candidate: String = json::string_span((*target).as_str(), candidate_start, candidate_end);
            if candidate.as_str() == key.as_str() {
                present = true;
                break;
            }
            slot = (slot + 1) & mask;
        }
        if present == false {
            let before: i64 = trimmed_length((*target).as_str());
            append_raw_member(target, other, key_start, key_end);
            var start: i64 = before;
            if before > 1 {
                start += 1;
            }
            var insert_slot: i64 = hash_string(key.as_str()) & mask;
            while index[2 + insert_slot] != 0 {
                insert_slot = (insert_slot + 1) & mask;
            }
            index[2 + insert_slot] = 1;
            index[2 + capacity + insert_slot] = start;
            index[2 + capacity * 2 + insert_slot] = start + key_end - key_start;
            index[1] += 1;
        }
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    index.free();
    ret null;
}

// Keep only members whose key is also present in `other`, rebuilding once. A
// temporary hash index of `other` makes the operation O(n + m).
pub fn retain_nulls(target: &mut String, other: &str) -> error? {
    if is_map((*target).as_str()) == false || is_map(other) == false {
        ret error("map: expected a JSON object");
    }
    let other_count: i64 = len(other);
    var index: i64[] = index_build(other, index_capacity(other_count));
    let source: *i8 = (*target).as_ptr();
    let length: i64 = (*target).byte_len();
    var output: String = string::new(length);
    output.push(123 as i8);
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    var count: i64 = 0;
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let key: String = json::string_span((*target).as_str(), key_start, key_end);
        let capacity: i64 = index[0];
        let mask: i64 = capacity - 1;
        var slot: i64 = hash_string(key.as_str()) & mask;
        var present: bool = false;
        while index[2 + slot] != 0 {
            let candidate_start: i64 = index[2 + capacity + slot];
            let candidate_end: i64 = index[2 + capacity * 2 + slot];
            let candidate: String = json::string_span(other, candidate_start, candidate_end);
            if candidate.as_str() == key.as_str() {
                present = true;
                break;
            }
            slot = (slot + 1) & mask;
        }
        if present {
            if count > 0 {
                output.push(44 as i8);
            }
            output.append_range((*target).as_str(), key_start, key_end);
            output.push(58 as i8);
            output.append_range((*target).as_str(), value_start, value_end_index);
            count += 1;
        }
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    output.push(125 as i8);
    index.free();
    (*target).clear();
    (*target).append_str(output.as_str());
    ret null;
}

pub fn try_set_null(map: &mut String, key: &str) -> error? {
    ret try_set_raw(map, key, "null");
}

// Static-mode `add_null`: one scan, no growth, error when full.
pub fn try_add_null(map: &mut String, key: &str) -> error? {
    let status: i64 = json::field_status((*map).as_str(), key);
    if status == -2 {
        ret error("map: expected a JSON object");
    }
    if status == 0 {
        ret null;
    }
    if member_append_length((*map).as_str(), key, "null") > (*map).capacity() {
        ret error("map: capacity exceeded");
    }
    append_member(map, key, "null");
    ret null;
}

// Remove a top-level member. Reports an error when the key is absent.
pub fn remove(map: &mut String, key: &str) -> error? {
    if is_map((*map).as_str()) == false {
        ret error("map: expected a JSON object");
    }
    if json::has_key((*map).as_str(), key) == false {
        ret error("map: missing key");
    }
    let next: String = rebuild_remove((*map).as_str(), key);
    (*map).clear();
    (*map).append_str(next.as_str());
    ret null;
}

// Remove every member, keeping the current allocation.
pub fn clear(map: &mut String) {
    (*map).clear();
    (*map).append_str("{}");
}

// --- Generic insertion -------------------------------------------------------
//
// `set`/`try_set` accept any value that can be turned into JSON via the
// `ToJson` trait, so callers no longer need to pick `set_string`, `set_i64`,
// etc. by hand. The concrete type is resolved at compile time.

pub iface ToJson {
    fn to_json_value(self: Self) -> String;
}

pub class i8: ToJson {
    pub fn to_json_value(self: i8) -> String {
        ret self.to_string();
    }
}

pub class i16: ToJson {
    pub fn to_json_value(self: i16) -> String {
        ret self.to_string();
    }
}

pub class i32: ToJson {
    pub fn to_json_value(self: i32) -> String {
        ret self.to_string();
    }
}

pub class i64: ToJson {
    pub fn to_json_value(self: i64) -> String {
        ret self.to_string();
    }
}

pub class u8: ToJson {
    pub fn to_json_value(self: u8) -> String {
        ret self.to_string();
    }
}

pub class u16: ToJson {
    pub fn to_json_value(self: u16) -> String {
        ret self.to_string();
    }
}

pub class u32: ToJson {
    pub fn to_json_value(self: u32) -> String {
        ret self.to_string();
    }
}

pub class u64: ToJson {
    pub fn to_json_value(self: u64) -> String {
        ret self.to_string();
    }
}

pub class f32: ToJson {
    pub fn to_json_value(self: f32) -> String {
        ret self.to_string();
    }
}

pub class f64: ToJson {
    pub fn to_json_value(self: f64) -> String {
        ret self.to_string();
    }
}

pub class bool: ToJson {
    pub fn to_json_value(self: bool) -> String {
        if self {
            ret string::from_str("true");
        }
        ret string::from_str("false");
    }
}

pub class char: ToJson {
    pub fn to_json_value(self: char) -> String {
        ret self.to_string();
    }
}

pub class &str: ToJson {
    pub fn to_json_value(self: &str) -> String {
        ret json::quote(self);
    }
}

pub fn set<T>(map: &mut String, key: &str, value: T) -> error? {
    let raw: String = value.to_json_value();
    ret set_raw(map, key, raw.as_str());
}

pub fn try_set<T>(map: &mut String, key: &str, value: T) -> error? {
    let raw: String = value.to_json_value();
    ret try_set_raw(map, key, raw.as_str());
}
