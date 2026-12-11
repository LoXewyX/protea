// Cost of a `{...}` map literal.
//
// A literal whose values are all constants is rendered to one compact JSON
// object by the compiler, so building it is one allocation and one copy. A
// literal that mentions a runtime value still lowers to `map::new()` plus one
// `map::set` per member, which is what every literal did before the constant
// path existed: each `set` validates the whole document, so the members cost
// O(n^2) bytes scanned.
//
// Three functions build the same twelve members three ways and report the cost
// of one map. `checksum` keeps the maps alive.
//
// Build:
//   ./proteac.py benchmarks/map/literal.p -O2 -o /tmp/map_literal
// Run:
//   taskset -c 0 /tmp/map_literal

use std::io;
use std::map;
use std::string;
use std::time;

fn literal_rounds(rounds: i64) {
    var started: i64;
    var finished: i64;
    var err: error?;
    var total: i64 = 0;
    var checksum: i64 = 0;

    var r: i64 = 0;
    started, err = time::now_ns();
    while r < rounds {
        var m: Map = {
            id: 1,
            name: "ada",
            age: 36,
            email: "ada@example.com",
            country: "uk",
            active: true,
            score: 91.5,
            tier: 3,
            team: "core",
            role: "engineer",
            level: 7,
            rate: 0.25,
        };
        checksum += m.as_str().byte_len();
        map::free(&mut m);
        r += 1;
    }
    finished, err = time::now_ns();
    total = finished - started;
    io::println("literal constant: ", total / rounds, " ns/map, checksum ", checksum);
}

fn set_rounds(rounds: i64) {
    var started: i64;
    var finished: i64;
    var err: error?;
    var total: i64 = 0;
    var checksum: i64 = 0;

    var r: i64 = 0;
    started, err = time::now_ns();
    while r < rounds {
        var m: Map = map::new();
        map::set(&mut m, "id", 1);
        map::set(&mut m, "name", "ada");
        map::set(&mut m, "age", 36);
        map::set(&mut m, "email", "ada@example.com");
        map::set(&mut m, "country", "uk");
        map::set(&mut m, "active", true);
        map::set(&mut m, "score", 91.5);
        map::set(&mut m, "tier", 3);
        map::set(&mut m, "team", "core");
        map::set(&mut m, "role", "engineer");
        map::set(&mut m, "level", 7);
        map::set(&mut m, "rate", 0.25);
        checksum += m.as_str().byte_len();
        map::free(&mut m);
        r += 1;
    }
    finished, err = time::now_ns();
    total = finished - started;
    io::println("set per member: ", total / rounds, " ns/map, checksum ", checksum);
}

fn dynamic_rounds(rounds: i64) {
    var started: i64;
    var finished: i64;
    var err: error?;
    var total: i64 = 0;
    var checksum: i64 = 0;
    var live: i64 = 1;

    var r: i64 = 0;
    started, err = time::now_ns();
    while r < rounds {
        var m: Map = {
            id: live,
            name: "ada",
            age: 36,
            email: "ada@example.com",
            country: "uk",
            active: true,
            score: 91.5,
            tier: 3,
            team: "core",
            role: "engineer",
            level: 7,
            rate: 0.25,
        };
        checksum += m.as_str().byte_len();
        map::free(&mut m);
        r += 1;
    }
    finished, err = time::now_ns();
    total = finished - started;
    io::println("literal with one runtime value: ", total / rounds, " ns/map, checksum ", checksum);
}

fn main() -> error? {
    literal_rounds(2000);
    set_rounds(2000);
    dynamic_rounds(2000);
    ret null;
}
