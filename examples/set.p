// JSON-object set example: dynamic and fixed-capacity sets, union and
// intersection. Run with:
//   ./proteac.py examples/set.p -o /tmp/protea-set && /tmp/protea-set

use std::{io, json, set, string};

fn main() -> error? {
    var letters: Set = set::new();
    set::{
        add(&mut letters, "a");
        add(&mut letters, "b");
        add(&mut letters, "c");
    }

    io::{
        println(letters.as_str());
        println(set::len(&letters));
        println(set::has(&letters, "b"));
        println(set::values_json(&letters).as_str());
        println(json::has_key(letters.as_str(), "c"));
    }

    var other: Set = set::new();
    set::{
        add(&mut other, "b");
        add(&mut other, "d");
    }

    let merged: error? = set::union(&mut letters, &other);
    if merged != null {
        ret merged
    }
    io::println(set::values_json(&letters).as_str());

    let common: error? = set::intersection(&mut letters, &other);
    if common != null {
        ret common
    }
    io::println(set::values_json(&letters).as_str());

    // Fixed-capacity set: try_add never reallocates.
    var fixed: Set = set::new_static(16);
    let first: error? = set::try_add(&mut fixed, "a");
    if first != null {
        ret first
    }
    let second: error? = set::try_add(&mut fixed, "b");
    io::{
        println(second != null);
        println(fixed.as_str());
    }

    set::clear(&mut letters);
    io::println(letters.as_str());

    set::{
        free(&mut letters);
        free(&mut other);
        free(&mut fixed);
    }
}
