// A map with keys. In Protea a map has its own `Map` type and the `map`
// module supplies the operations.
// Run with:
//   ./proteac.py examples/map_keys.p -o /tmp/protea-map-keys && /tmp/protea-map-keys
use std::{io, map};

fn main() -> error? {
    // Literal: identifier keys, constant values, folded to one JSON text at
    // compile time and copied once into the map.
    var user: Map = { name: "ada", age: 36, engineer: true };

    // Read a key. get_* returns the value and an error?, since the key may be
    // missing or hold another JSON type.
    var age: i64;
    var age_error: error?;
    age, age_error = map::get_i64(&user, "age");
    if age_error != null {
        ret age_error
    }
    io::println(age);

    // The map text and its keys (as a JSON array, in insertion order).
    io::{
        println(user.as_str());
        println(map::keys_json(&user).as_str());
    }

    // Update an existing key, add a new one, ask whether it exists.
    map::{
        set(&mut user, "age", 37);
        set(&mut user, "city", "london");
    }
    io::{
        println(map::has(&user, "city"));
        println(map::get_str(&user, "city").as_str());
    }

    // Remove a key: the remaining members keep their order.
    let removed: error? = map::remove(&mut user, "engineer");
    if removed != null {
        ret removed
    }
    io::println(user.as_str());

    // Same thing without a literal: start empty and add keys at run time.
    var scores: Map = map::new();
    map::{
        set(&mut scores, "ada", 10);
        set(&mut scores, "grace", 20);
    }
    io::println(scores.as_str());

    map::{
        free(&mut user);
        free(&mut scores);
    }
}
