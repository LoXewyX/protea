// JSON-object set example: dynamic and fixed-capacity sets, union and
// intersection. Run with:
//   ./proteac.py examples/set.p -o /tmp/protea-set && /tmp/protea-set

use std::io;
use std::json;
use std::set;
use std::string;

fn main() -> error? {
    var letters: Set = set::new();
    set::add(&mut letters, "a");
    set::add(&mut letters, "b");
    set::add(&mut letters, "c");

    io::println(letters.as_str());
    io::println(set::len(&letters));
    io::println(set::has(&letters, "b"));
    io::println(set::values_json(&letters).as_str());
    io::println(json::has_key(letters.as_str(), "c"));

    var other: Set = set::new();
    set::add(&mut other, "b");
    set::add(&mut other, "d");

    let merged: error? = set::union(&mut letters, &other);
    if merged != null {
        ret merged;
    }
    io::println(set::values_json(&letters).as_str());

    let common: error? = set::intersection(&mut letters, &other);
    if common != null {
        ret common;
    }
    io::println(set::values_json(&letters).as_str());

    // Fixed-capacity set: try_add never reallocates.
    var fixed: Set = set::new_static(16);
    let first: error? = set::try_add(&mut fixed, "a");
    if first != null {
        ret first;
    }
    let second: error? = set::try_add(&mut fixed, "b");
    io::println(second != null);
    io::println(fixed.as_str());

    set::clear(&mut letters);
    io::println(letters.as_str());

    set::free(&mut letters);
    set::free(&mut other);
    set::free(&mut fixed);
    ret null;
}
