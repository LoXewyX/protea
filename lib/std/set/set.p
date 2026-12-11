// JSON-object sets for Protea.
//
// Import with `use std::set;`. A `Set` is its own type backed by a
// `std::map::Map` whose members are stored as `null` values, so the text is an
// ordinary JSON object:
//
//   {"a":null,"b":null}
//
// `std::json` can inspect it with `has_key` through `Set::as_str`, and
// `values_json` returns the members as a JSON array in insertion order.
// `new`/`add` are the dynamic mode; `new_static`/`try_add` are the
// fixed-capacity mode and report an error instead of growing.
//
// Members are text (`&str`), the same key rule as `std::map`: integers, floats,
// structs and function pointers are not accepted as members directly.
//
// A set owns one map arena; release it with `set::free`. Copies of the handle
// alias the same text.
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

pub type Set {
    handle: Map,
}

// Empty dynamic set.
pub fn new() -> Set {
    ret Set { handle: map::new() };
}

// Empty set with `capacity` bytes reserved. Combined with `try_add` this is the
// static mode: the set never reallocates and reports an error when full.
pub fn new_static(capacity: i64) -> Set {
    ret Set { handle: map::new_static(capacity) };
}

// Copy a validated JSON object into a fresh set. Any object is accepted; its
// values are ignored. Returns an empty set for invalid input.
pub fn parse(text: &str) -> Set {
    var output: Set = Set { handle: map::from_literal("{}") };
    if map::is_map(text) == false {
        ret output;
    }
    let copied: error? = map::from_json(&mut output.handle, text);
    if copied != null {
        map::free(&mut output.handle);
        ret Set { handle: map::new() };
    }
    ret output;
}

// Replace `output` with a validated JSON object used as a set.
pub fn from_json(output: &mut Set, text: &str) -> error? {
    ret map::from_json(&mut output.handle, text);
}

// True when `text` is a valid JSON object usable as a set.
pub fn is_set(text: &str) -> bool {
    ret map::is_map(text);
}

// Add a member. Adding an existing member is a no-op.
pub fn add(target: &mut Set, value: &str) -> error? {
    ret map::add_null(&mut target.handle, value);
}

// Static-mode add: never grows the set buffer.
pub fn try_add(target: &mut Set, value: &str) -> error? {
    ret map::try_add_null(&mut target.handle, value);
}

// True when `value` is a member.
pub fn has(target: &Set, value: &str) -> bool {
    ret map::has(&target.handle, value);
}

// Remove a member. Reports an error when it is absent.
pub fn remove(target: &mut Set, value: &str) -> error? {
    ret map::remove(&mut target.handle, value);
}

// Number of members.
pub fn len(target: &Set) -> i64 {
    ret map::len(&target.handle);
}

// Members as a JSON array of strings, in insertion order.
pub fn values_json(target: &Set) -> String {
    ret map::keys_json(&target.handle);
}

// Remove every member, keeping the current allocation.
pub fn clear(target: &mut Set) {
    map::clear(&mut target.handle);
}

// Add every member of `other` to `target`.
pub fn union(target: &mut Set, other: &Set) -> error? {
    ret map::merge_nulls(&mut target.handle, &other.handle);
}

// Keep only members that are also present in `other`.
pub fn intersection(target: &mut Set, other: &Set) -> error? {
    ret map::retain_nulls(&mut target.handle, &other.handle);
}

// Borrowed JSON text, for `std::json` readers.
pub fn as_str(target: &Set) -> &str {
    ret map::as_str(&target.handle);
}

// Release the set's arena block. Do not use a copy of the handle afterwards.
pub fn free(target: &mut Set) {
    map::free(&mut target.handle);
}

pub class Set {
    pub fn as_str(self: &Set) -> &str {
        ret map::as_str(&self.handle);
    }
}
