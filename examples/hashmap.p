// Count words with std::hashmap, an O(1) string-to-i64 table.
//
// A HashMap is the in-memory index: keys live in an arena owned by the map and
// an insertion touches one slot, so it stays fast at tens of thousands of
// members. Use std::map instead when the map itself must be a JSON document.
use std::{hashmap, io};

fn tally(counts: &mut HashMap, word: &str) -> error? {
    let previous: i64 = hashmap::get_or(counts, word, 0);
    hashmap::set(counts, word, previous + 1)
}

fn main() -> error? {
    var counts: HashMap = hashmap::with_capacity(8);

    let first: error? = tally(&mut counts, "protea");
    if first != null {
        ret first
    }
    let second: error? = tally(&mut counts, "fast");
    if second != null {
        ret second
    }
    let third: error? = tally(&mut counts, "map");
    if third != null {
        ret third
    }
    let fourth: error? = tally(&mut counts, "protea");
    if fourth != null {
        ret fourth
    }
    let fifth: error? = tally(&mut counts, "protea");
    if fifth != null {
        ret fifth
    }
    let sixth: error? = tally(&mut counts, "small");
    if sixth != null {
        ret sixth
    }

    io::{
        println("members ", hashmap::len(&counts));
        println("protea ", hashmap::get_or(&counts, "protea", 0));
        println("fast ", hashmap::get_or(&counts, "fast", 0));
        println("missing ", hashmap::get_or(&counts, "rust", 0));
    }

    let removed: error? = hashmap::remove(&mut counts, "fast");
    io::{
        println("removed ", removed == null);
        println("has fast ", hashmap::has(&counts, "fast"));
        println("members ", hashmap::len(&counts));
    }

    hashmap::clear(&mut counts);
    io::println("after clear ", hashmap::len(&counts));
    hashmap::free(&mut counts);
}
