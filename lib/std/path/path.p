// Path manipulation helpers for Unix-style paths.
//
// Import with `use std::path;`. These functions operate on byte strings and
// do not touch the filesystem.

use std::string;
use std::array;

@unsafe
inline fn trimmed_length(path: &str) -> i64 {
    let source: *u8 = path.as_ptr() as *u8;
    var length: i64 = path.byte_len();
    while length > 0 && source[length - 1] == 47 {
        length -= 1;
    }
    ret length;
}

@unsafe
pub fn basename(path: &str) -> String {
    let source: *u8 = path.as_ptr() as *u8;
    let length: i64 = trimmed_length(path);
    var start: i64 = 0;
    var index: i64 = 0;
    while index < length {
        if source[index] == 47 {
            start = index + 1;
        }
        index += 1;
    }
    if length == 0 && path.byte_len() > 0 {
        ret string::from_str("/");
    }
    var result: String = string::new(0);
    result.append_range(path, start, length);
    ret result;
}

@unsafe
pub fn dirname(path: &str) -> String {
    let source: *u8 = path.as_ptr() as *u8;
    let length: i64 = trimmed_length(path);
    if length == 0 {
        if path.byte_len() > 0 {
            ret string::from_str("/");
        }
        ret string::from_str(".");
    }
    var last: i64 = -1;
    var index: i64 = 0;
    while index < length {
        if source[index] == 47 {
            last = index;
        }
        index += 1;
    }
    if last < 0 {
        ret string::from_str(".");
    }
    if last == 0 {
        ret string::new(1); // "/"
    }
    var result: String = string::new(0);
    result.append_range(path, 0, last);
    ret result;
}

@unsafe
pub fn extension(path: &str) -> String {
    let source: *u8 = path.as_ptr() as *u8;
    let length: i64 = trimmed_length(path);
    var slash: i64 = -1;
    var index: i64 = 0;
    while index < length {
        if source[index] == 47 {
            slash = index;
        }
        index += 1;
    }
    var dot: i64 = -1;
    index = slash + 1;
    while index < length {
        if source[index] == 46 {
            dot = index;
        }
        index += 1;
    }
    if dot <= slash + 1 {
        ret string::new(0);
    }
    var result: String = string::new(0);
    result.append_range(path, dot + 1, length);
    ret result;
}

@unsafe
pub fn join(left: &str, right: &str) -> String {
    let left_length: i64 = left.byte_len();
    let right_length: i64 = right.byte_len();
    let right_source: *u8 = right.as_ptr() as *u8;
    var result: String = string::new(0);
    if right_length > 0 && right_source[0] == 47 {
        result.append_str(right);
        ret result;
    }
    if left_length == 0 {
        result.append_str(right);
        ret result;
    }
    let left_source: *u8 = left.as_ptr() as *u8;
    result.append_str(left);
    if left_source[left_length - 1] != 47 && right_length > 0 {
        result.append_str("/");
    }
    result.append_str(right);
    ret result;
}

@unsafe
pub fn normalize(path: &str) -> String {
    let source: *u8 = path.as_ptr() as *u8;
    let length: i64 = path.byte_len();
    var absolute: bool = false;
    if length > 0 && source[0] == 47 {
        absolute = true;
    }

    var starts: i64[] = array::new<i64>(0);
    var lengths: i64[] = array::new<i64>(0);
    var count: i64 = 0;
    var capacity_count: i64 = 0;

    var component_start: i64 = 0;
    if absolute {
        component_start = 1;
    }
    var index: i64 = component_start;
    while index <= length {
        var at_sep: bool = index == length || source[index] == 47;
        if at_sep {
            let part_length: i64 = index - component_start;
            if part_length > 0 {
                var is_dot: bool = part_length == 1 && source[component_start] == 46;
                var is_dotdot: bool = part_length == 2 && source[component_start] == 46 && source[component_start + 1] == 46;
                if is_dot {
                    // skip
                } else if is_dotdot {
                    if count > 0 {
                        count -= 1;
                    } else if !absolute {
                        if count < capacity_count {
                            starts[count] = component_start;
                            lengths[count] = part_length;
                        } else {
                            starts.push(component_start);
                            lengths.push(part_length);
                            capacity_count += 1;
                        }
                        count += 1;
                    }
                } else {
                    if count < capacity_count {
                        starts[count] = component_start;
                        lengths[count] = part_length;
                    } else {
                        starts.push(component_start);
                        lengths.push(part_length);
                        capacity_count += 1;
                    }
                    count += 1;
                }
            }
            component_start = index + 1;
        }
        index += 1;
    }

    var result: String = string::new(0);
    if absolute {
        result.append_str("/");
    }
    var i: i64 = 0;
    while i < count {
        if result.byte_len() > 0 && result.as_ptr()[result.byte_len() - 1] != 47 {
            result.append_str("/");
        }
        result.append_range(path, starts[i], starts[i] + lengths[i]);
        i += 1;
    }
    if result.byte_len() == 0 {
        if absolute {
            ret string::from_str("/");
        }
        ret string::from_str(".");
    }
    if result.byte_len() > 1 && result.as_ptr()[result.byte_len() - 1] == 47 {
        // Remove a trailing slash by rebuilding without it.
        var trimmed: String = string::new(0);
        trimmed.append_range(result.as_str(), 0, result.byte_len() - 1);
        ret trimmed;
    }
    ret result;
}
