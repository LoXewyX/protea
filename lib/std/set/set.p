// JSON-object sets for Protea.
//
// Import with `use std::set;`. A set is a `std::map` whose members are stored
// as `null` values, so the text is an ordinary JSON object:
//
//   {"a":null,"b":null}
//
// `std::json` can inspect it with `has_key`, and `values_json` returns the
// members as a JSON array in insertion order. `new`/`add` are the dynamic
// mode; `new_static`/`try_add` are the fixed-capacity mode and report an error
// instead of growing.
//
// Single-member operations are O(n) in the member count, like `std::map`.
// `union` and `intersection` build a temporary index and run in O(n + m)
// expected time. For O(1) expected membership without JSON as the live
// representation, use `std::hashset` and convert with `to_json`/`from_json`
// when needed.

use std::display;
use std::json;
use std::map;
use std::string;

// Empty dynamic set.
pub fn new() -> String {
    ret map::new();
}

// Empty set with `capacity` bytes reserved. Combined with `try_add` this is the
// static mode: the set never reallocates and reports an error when full.
pub fn new_static(capacity: i64) -> String {
    ret map::new_static(capacity);
}

// Copy a validated JSON object into a fresh set. Any object is accepted; its
// values are ignored. Returns an empty string for invalid input.
pub fn parse(text: &str) -> String {
    if map::is_map(text) == false {
        ret string::new(0);
    }
    ret string::from_str(text);
}

// Replace `output` with a validated JSON object used as a set.
pub fn from_json(output: &mut String, text: &str) -> error? {
    ret map::from_json(output, text);
}

// True when `text` is a valid JSON object usable as a set.
pub fn is_set(text: &str) -> bool {
    ret map::is_map(text);
}

// Add a member. Adding an existing member is a no-op.
pub fn add(target: &mut String, value: &str) -> error? {
    ret map::add_null(target, value);
}

// Static-mode add: never grows the set buffer.
pub fn try_add(target: &mut String, value: &str) -> error? {
    ret map::try_add_null(target, value);
}

// True when `value` is a member.
pub fn has(target: &str, value: &str) -> bool {
    ret map::has(target, value);
}

// Remove a member. Reports an error when it is absent.
pub fn remove(target: &mut String, value: &str) -> error? {
    ret map::remove(target, value);
}

// Number of members.
pub fn len(target: &str) -> i64 {
    ret map::len(target);
}

// Members as a JSON array of strings, in insertion order.
pub fn values_json(target: &str) -> String {
    ret map::keys_json(target);
}

// Remove every member, keeping the current allocation.
pub fn clear(target: &mut String) {
    map::clear(target);
}

// Add every member of `other` to `target`.
pub fn union(target: &mut String, other: &str) -> error? {
    if is_set(other) == false {
        ret error("set: expected a JSON object");
    }
    ret map::merge_nulls(target, other);
}

// Keep only members that are also present in `other`.
pub fn intersection(target: &mut String, other: &str) -> error? {
    if is_set(other) == false {
        ret error("set: expected a JSON object");
    }
    ret map::retain_nulls(target, other);
}
