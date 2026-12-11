// std::map versus std::hashmap: the same four operations on both containers.
//
// `std::map` is a canonical JSON object, so every insertion and removal walks
// or rebuilds the whole document. `std::hashmap` is an open-addressing table
// with arena-packed keys, so the same operations touch one slot. Both
// containers build the same keys by formatting "k<i>" into a reused String,
// and that formatting cost is included in every row (it is identical for the
// two containers).
//
// Build:
//   ./proteac.py benchmarks/hashmap/benchmark.p -O2 -o /tmp/hashmap_bench
// Run:
//   taskset -c 0 /tmp/hashmap_bench

use std::hashmap;
use std::io;
use std::map;
use std::string;
use std::time;

fn set_key(buffer: &mut String, value: i64) {
    (*buffer).clear();
    (*buffer).append_str("k");
    (*buffer).append_i64(value);
}

fn map_phase(members: i64, rounds: i64) -> i64 {
    var key: String = string::new(16);
    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var m: Map = map::new();

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            map::set(&mut m, key.as_str(), i);
            i += 1;
        }
        finished, e = time::now_ns();
        insert_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            let (hit, hit_error) = map::get_i64(&m, key.as_str());
            if hit_error == null {
                checksum += hit;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        lookup_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            map::set(&mut m, key.as_str(), i + 1);
            i += 1;
        }
        finished, e = time::now_ns();
        update_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            let removed: error? = map::remove(&mut m, key.as_str());
            if removed != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        remove_ns += finished - started;

        map::free(&mut m);
        r += 1;
    }
    let ops: i64 = rounds * members;
    io::println(
        "map ",
        members,
        ": insert ",
        insert_ns / ops,
        " ns, lookup ",
        lookup_ns / ops,
        " ns, update ",
        update_ns / ops,
        " ns, remove ",
        remove_ns / ops,
        " ns/op"
    );
    key.free();
    ret checksum;
}

fn hashmap_phase(members: i64, rounds: i64) -> i64 {
    var key: String = string::new(16);
    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var m: HashMap = hashmap::with_capacity(members);

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            hashmap::set(&mut m, key.as_str(), i);
            i += 1;
        }
        finished, e = time::now_ns();
        insert_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            checksum += hashmap::get_or(&m, key.as_str(), -1);
            i += 1;
        }
        finished, e = time::now_ns();
        lookup_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            checksum += hashmap::get_or(&m, "missing", -1);
            i += 1;
        }
        finished, e = time::now_ns();
        checksum += hashmap::len(&m);

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            hashmap::set(&mut m, key.as_str(), i + 1);
            i += 1;
        }
        finished, e = time::now_ns();
        update_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, i);
            let removed: error? = hashmap::remove(&mut m, key.as_str());
            if removed != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        remove_ns += finished - started;

        hashmap::free(&mut m);
        r += 1;
    }
    let ops: i64 = rounds * members;
    io::println(
        "hashmap ",
        members,
        ": insert ",
        insert_ns / ops,
        " ns, lookup ",
        lookup_ns / ops,
        " ns, update ",
        update_ns / ops,
        " ns, remove ",
        remove_ns / ops,
        " ns/op"
    );
    key.free();
    ret checksum;
}

fn main() -> error? {
    var checksum: i64 = 0;
    checksum += map_phase(1000, 5);
    checksum += hashmap_phase(1000, 5);
    checksum += hashmap_phase(10000, 5);
    checksum += hashmap_phase(50000, 5);
    io::println("checksum ", checksum);
    ret null;
}
