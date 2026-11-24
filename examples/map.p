// JSON-object map example: dynamic and fixed-capacity maps that std::json can
// read directly. Run with:
//   ./proteac.py examples/map.p -o /tmp/protea-map && /tmp/protea-map

use std::io;
use std::json;
use std::map;
use std::string;

fn main() -> error? {
    // Dynamic map: setters grow the buffer as needed.
    var person: String = map::new();
    map::set(&mut person, "name", "ada");
    map::set(&mut person, "age", 36);
    map::set(&mut person, "engineer", true);
    map::set_raw(&mut person, "languages", "[\"protea\",\"rust\"]");
    map::set_raw(&mut person, "address", "{\"city\":\"london\"}");

    io::println(person.as_str());
    io::println(map::len(person.as_str()));
    io::println(map::get_str(person.as_str(), "name").as_str());
    io::println(map::get_raw_at(person.as_str(), "address.city").as_str());

    // The same text is a normal JSON document.
    io::println(json::has_key(person.as_str(), "age"));
    io::println(json::string_at(person.as_str(), "address.city").as_str());

    // Fixed-capacity map: try_set_* never reallocates.
    var fixed: String = map::new_static(8);
    let first: error? = map::try_set(&mut fixed, "a", 1);
    if first != null {
        ret first;
    }
    let second: error? = map::try_set(&mut fixed, "b", 2);
    io::println(second != null);
    io::println(fixed.as_str());

    // Keys are exposed as a JSON array, in insertion order.
    io::println(map::keys_json(person.as_str()).as_str());

    // Remove one member and print the compact result.
    let removed: error? = map::remove(&mut person, "age");
    if removed != null {
        ret removed;
    }
    io::println(person.as_str());
    ret null;
}
