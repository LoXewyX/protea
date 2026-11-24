// JSON-object set example: dynamic and fixed-capacity sets, union and
// intersection. Run with:
//   ./proteac.py examples/set.p -o /tmp/protea-set && /tmp/protea-set

use std::io;
use std::json;
use std::set;
use std::string;

fn main() -> error? {
    var letters: String = set::new();
    set::add(&mut letters, "a");
    set::add(&mut letters, "b");
    set::add(&mut letters, "c");

    io::println(letters.as_str());
    io::println(set::len(letters.as_str()));
    io::println(set::has(letters.as_str(), "b"));
    io::println(set::values_json(letters.as_str()).as_str());
    io::println(json::has_key(letters.as_str(), "c"));

    var other: String = set::new();
    set::add(&mut other, "b");
    set::add(&mut other, "d");

    let merged: error? = set::union(&mut letters, other.as_str());
    if merged != null {
        ret merged;
    }
    io::println(set::values_json(letters.as_str()).as_str());

    let common: error? = set::intersection(&mut letters, other.as_str());
    if common != null {
        ret common;
    }
    io::println(set::values_json(letters.as_str()).as_str());

    // Fixed-capacity set: try_add never reallocates.
    var fixed: String = set::new_static(16);
    let first: error? = set::try_add(&mut fixed, "a");
    if first != null {
        ret first;
    }
    let second: error? = set::try_add(&mut fixed, "b");
    io::println(second != null);
    io::println(fixed.as_str());

    set::clear(&mut letters);
    io::println(letters.as_str());
    ret null;
}
