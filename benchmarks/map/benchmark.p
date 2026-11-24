// Cost of std::map dynamic insertion and lookup.
//
// A map is a compact JSON object rebuilt on every mutation, so insertion is
// O(n) in the number of members. This benchmark measures that cost for a
// growing map of N integer members, plus a lookup pass over every key.
//
// Build:
//   ./proteac.py benchmarks/map/benchmark.p -O2 -o /tmp/map_bench
// Run:
//   taskset -c 0 /tmp/map_bench

use std::map;
use std::io;
use std::string;
use std::time;

fn main() {
    let n: i64 = 1000;
    let rounds: i64 = 20;
    var err: error?;
    var started: i64;
    var finished: i64;

    var insert_ms: i64 = 0;
    var lookup_ms: i64 = 0;

    var r: i64 = 0;
    while r < rounds {
        var m: String = map::new();
        started, err = time::now_ns();
        var i: i64 = 0;
        while i < n {
            var key: String = string::new(0);
            key.append_str("k");
            key.append_i64(i);
            map::set(&mut m, key.as_str(), i);
            key.free();
            i += 1;
        }
        finished, err = time::now_ns();
        insert_ms += (finished - started) / 1000000;

        started, err = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < n {
            var key2: String = string::new(0);
            key2.append_str("k");
            key2.append_i64(i);
            let (v, e) = map::get_i64(m.as_str(), key2.as_str());
            if e == null {
                total += v;
            }
            key2.free();
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ms += (finished - started) / 1000000;

        m.free();
        r += 1;
    }

    io::println("insert ", insert_ms / rounds, " ms per ", n, " members");
    io::println("lookup ", lookup_ms / rounds, " ms per ", n, " members");
}
