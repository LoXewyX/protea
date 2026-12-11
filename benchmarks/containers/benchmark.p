// Protea side of the container comparison in this directory.
//
// The same four phases as `benchmark.c` and `benchmark.rs`, on the same keys
// ("k0".."kN-1", formatted into a reused buffer so the cost is included in
// every row) and the same round counts:
//
//   * `std::hashmap`, an open-addressing table with arena-packed keys;
//   * `std::map`, a canonical JSON object, whose cost is the text scan and
//     validation every operation runs.
//
// `std::hashmap` is created once per size and cleared between rounds, because
// `std::arena` never returns storage: one table per round would exhaust the
// shared 64 MB pool.
//
// Build:
//   ./proteac.py benchmarks/containers/benchmark.p -O2 -o /tmp/containers_p
// Run:
//   taskset -c 0 /tmp/containers_p

use std::hashmap;
use std::io;
use std::map;
use std::string;
use std::time;

fn key_at(buffer: &mut String, value: i64) {
    (*buffer).clear();
    (*buffer).append_str("k");
    (*buffer).append_i64(value);
}

// Formatting only: the baseline every row above includes.
fn keys_phases(members: i64, rounds: i64) {
    var key: String = string::new(24);
    var format_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var err: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            checksum += key.as_str().byte_len();
            i += 1;
        }
        finished, err = time::now_ns();
        format_ns += finished - started;
        r += 1;
    }
    let operations: i64 = members * rounds;
    io::println("protea keys ", members, ": format ", format_ns / operations, " ns/op, checksum ", checksum);
    key.free();
}

fn hashmap_phases(members: i64, rounds: i64) -> i64 {
    var key: String = string::new(24);
    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var err: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    var m: HashMap = hashmap::with_capacity(members);

    while r < rounds {
        hashmap::clear(&mut m);

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            hashmap::set(&mut m, key.as_str(), i);
            i += 1;
        }
        finished, err = time::now_ns();
        insert_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            checksum += hashmap::get_or(&m, key.as_str(), -1);
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            hashmap::set(&mut m, key.as_str(), i + 1);
            i += 1;
        }
        finished, err = time::now_ns();
        update_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            let removed: error? = hashmap::remove(&mut m, key.as_str());
            if removed == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        remove_ns += finished - started;

        r += 1;
    }

    let operations: i64 = members * rounds;
    io::println(
        "protea hashmap ",
        members,
        ": insert ",
        insert_ns / operations,
        " ns, lookup ",
        lookup_ns / operations,
        " ns, update ",
        update_ns / operations,
        " ns, remove ",
        remove_ns / operations,
        " ns/op"
    );
    io::println("protea hashmap checksum ", checksum);
    hashmap::free(&mut m);
    key.free();
    ret checksum;
}

fn map_phases(members: i64, rounds: i64) -> i64 {
    var key: String = string::new(24);
    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var err: error?;
    var i: i64 = 0;
    var r: i64 = 0;

    while r < rounds {
        var m: Map = map::new();

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            map::set(&mut m, key.as_str(), i);
            i += 1;
        }
        finished, err = time::now_ns();
        insert_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            let (hit, hit_error) = map::get_i64(&m, key.as_str());
            if hit_error == null {
                checksum += hit;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            map::set(&mut m, key.as_str(), i + 1);
            i += 1;
        }
        finished, err = time::now_ns();
        update_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            let removed: error? = map::remove(&mut m, key.as_str());
            if removed == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        remove_ns += finished - started;

        map::free(&mut m);
        r += 1;
    }

    let operations: i64 = members * rounds;
    io::println(
        "protea map ",
        members,
        ": insert ",
        insert_ns / operations,
        " ns, lookup ",
        lookup_ns / operations,
        " ns, update ",
        update_ns / operations,
        " ns, remove ",
        remove_ns / operations,
        " ns/op"
    );
    io::println("protea map checksum ", checksum);
    key.free();
    ret checksum;
}

fn main() -> error? {
    keys_phases(1000, 2000);
    keys_phases(10000, 500);
    keys_phases(50000, 100);
    hashmap_phases(1000, 2000);
    hashmap_phases(10000, 500);
    hashmap_phases(50000, 100);
    map_phases(1000, 20);
    map_phases(5000, 2);
    ret null;
}
