use std::{hashset, io, json, set, string};

fn main() -> error? {
    var members: HashSet = hashset::new();
    hashset::{
        add(&mut members, "alpha");
        add(&mut members, "beta");
        add(&mut members, "alpha");
    }
    io::{
        println(hashset::len(&members));
        println(hashset::has(&members, "beta"));
        println(hashset::values_json(&members).as_str());
    }

    // The same members can cross the std::json boundary as an object.
    let document: String = hashset::to_json(&members);
    io::{
        println(document.as_str());
        println(set::is_set(document.as_str()));
        println(json::has_key(document.as_str(), "alpha"));
    }

    var other: HashSet = hashset::parse("{\"beta\":null,\"gamma\":null}");
    hashset::union(&mut members, &other);
    io::println(hashset::len(&members));
    hashset::intersection(&mut members, &other);
    io::println(hashset::len(&members));

    hashset::{
        free(&mut members);
        free(&mut other);
    }
}
