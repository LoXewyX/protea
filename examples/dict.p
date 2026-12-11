// std::dict is the map for data structures: string keys, string values,
// O(1) set/get/has/remove, keys and values packed into an arena the dict owns.
// Use std::map instead when the map itself has to be a JSON document.
// Run with:
//   ./proteac.py examples/dict.p -o /tmp/protea-dict && /tmp/protea-dict
use std::dict;
use std::io;
use std::string;

fn main() -> error? {
    var scores: Dict = dict::with_capacity(8);

    let ada: error? = dict::set(&mut scores, "ada", "10");
    if ada != null {
        ret ada;
    }
    let grace: error? = dict::set(&mut scores, "grace", "20");
    if grace != null {
        ret grace;
    }
    let linus: error? = dict::set(&mut scores, "linus", "30");
    if linus != null {
        ret linus;
    }

    // Read into a reused buffer: one lookup, no allocation per member.
    var value: String = string::new(16);
    let found: error? = dict::get_into(&scores, "grace", &mut value);
    if found != null {
        ret found;
    }
    io::println(value.as_str());

    // Owned convenience reads, and the absent case.
    io::println(dict::get_or(&scores, "ada", "?"));
    io::println(dict::get_or(&scores, "missing", "n/a"));
    io::println(dict::has(&scores, "linus"));

    // An update replaces the value in place when it fits.
    let updated: error? = dict::set(&mut scores, "ada", "11");
    if updated != null {
        ret updated;
    }
    io::println(dict::len(&scores));

    // JSON is produced on demand, at the boundary, not kept live.
    io::println(dict::to_json(&scores).as_str());

    let removed: error? = dict::remove(&mut scores, "linus");
    if removed != null {
        ret removed;
    }
    io::println(dict::len(&scores));
    io::println(dict::has(&scores, "linus"));

    dict::free(&mut scores);
    value.free();
    ret null;
}
