// JSON-object map example: dynamic and fixed-capacity maps that std::json can
// read directly. Run with:
//   ./proteac.py examples/map.p -o /tmp/protea-map && /tmp/protea-map

use std::{io, json, map, string};

fn main() -> error? {
    // Dynamic map: setters grow the buffer as needed.
    var person: Map = map::new();
    map::{
        set(&mut person, "name", "ada");
        set(&mut person, "age", 36);
        set(&mut person, "engineer", true);
        set_raw(&mut person, "languages", "[\"protea\",\"rust\"]");
        set_raw(&mut person, "address", "{\"city\":\"london\"}");
    }

    io::{
        println(person.as_str());
        println(map::len(&person));
        println(map::get_str(&person, "name").as_str());
        println(map::get_raw_at(&person, "address.city").as_str());
    }

    // Bracket access returns a borrowed JSON view, so nested reads allocate
    // nothing: person["address"] is the raw object, ["city"] its member.
    io::{
        println(person["name"]);
        println(person["address"]["city"]);
    }

    // The same text is a normal JSON document.
    io::{
        println(json::has_key(person.as_str(), "age"));
        println(json::string_at(person.as_str(), "address.city").as_str());
    }

    // Fixed-capacity map: try_set_* never reallocates.
    var fixed: Map = map::new_static(8);
    let first: error? = map::try_set(&mut fixed, "a", 1);
    if first != null {
        ret first
    }
    let second: error? = map::try_set(&mut fixed, "b", 2);
    io::{
        println(second != null);
        println(fixed.as_str());
    }

    // Keys are exposed as a JSON array, in insertion order.
    io::println(map::keys_json(&person).as_str());

    // Remove one member and print the compact result.
    let removed: error? = map::remove(&mut person, "age");
    if removed != null {
        ret removed
    }
    io::println(person.as_str());

    // A `{...}` literal: constant values are rendered to one JSON text at
    // compile time, so the whole map arrives in one copy. Identifier keys are
    // allowed, and the result is an ordinary map.
    var literal: Map = { name: "ada", age: 36, engineer: true };
    io::println(literal.as_str());
    var literal_age: i64;
    var literal_error: error?;
    literal_age, literal_error = map::get_i64(&literal, "age");
    io::println(literal_age);

    map::{
        free(&mut person);
        free(&mut fixed);
        free(&mut literal);
    }
}
