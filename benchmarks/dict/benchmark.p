// Protea side of the string-map comparison in this directory.
//
// Same phases as `benchmark.c` and `benchmark.rs`, on the same keys
// ("k0".."kN-1") and values ("v<i>", replaced by "value-<i>"):
//
//   * `std::dict`, an open-addressing table with arena-packed keys and values;
//   * `std::map`, a canonical JSON object, for the same workload at 1000
//     members: its cost is the text scan and validation every operation runs.
//
// `Dict::get` returns an owned copy of the value, so the lookup row includes
// that copy; the `has` row is the same probe without it. A `dict` is created
// once per size and cleared between rounds, because `std::arena` never returns
// storage: one per round would exhaust the shared 64 MB pool.
//
// Build:
//   ./proteac.py benchmarks/dict/benchmark.p -O2 -o /tmp/dict_p
// Run:
//   taskset -c 0 /tmp/dict_p

use std::dict;
use std::io;
use std::map;
use std::string;
use std::time;

fn key_at(buffer: &mut String, value: i64) {
    (*buffer).clear();
    (*buffer).append_str("k");
    (*buffer).append_i64(value);
}

fn value_at(buffer: &mut String, value: i64, prefix: &str) {
    (*buffer).clear();
    (*buffer).append_str(prefix);
    (*buffer).append_i64(value);
}

// Formatting only: the baseline every row above includes.
fn keys_phases(members: i64, rounds: i64) {
    var key: String = string::new(24);
    var value: String = string::new(24);
    var total_ns: i64 = 0;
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
            value_at(&mut value, i, "v");
            checksum += value.as_str().byte_len();
            i += 1;
        }
        finished, err = time::now_ns();
        total_ns += finished - started;
        r += 1;
    }
    io::println(
        "protea keys ",
        members,
        ": format ",
        total_ns / (members * rounds),
        " ns/op, checksum ",
        checksum
    );
    key.free();
    value.free();
}

fn dict_phases(members: i64, rounds: i64) -> i64 {
    var key: String = string::new(24);
    var value: String = string::new(24);
    var miss: String = string::new(24);
    var found: String = string::new(24);
    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var has_ns: i64 = 0;
    var miss_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var err: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    var table: Dict = dict::with_capacity(members);

    while r < rounds {
        dict::clear(&mut table);

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            value_at(&mut value, i, "v");
            let inserted: error? = dict::set(&mut table, key.as_str(), value.as_str());
            if inserted != null {
                ret -1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        insert_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            let lookup_error: error? = dict::get_into(&table, key.as_str(), &mut found);
            if lookup_error == null {
                checksum += found.byte_len();
            }
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            value_at(&mut value, i, "value-");
            let update_error: error? = dict::set(&mut table, key.as_str(), value.as_str());
            if update_error != null {
                ret -1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        update_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            if dict::has(&table, key.as_str()) {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        has_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            miss.clear();
            miss.append_str("m");
            miss.append_i64(i);
            let miss_error: error? = dict::get_into(&table, miss.as_str(), &mut found);
            if miss_error == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        miss_ns += finished - started;

        r += 1;
    }

    let operations: i64 = members * rounds;
    io::println(
        "protea dict ",
        members,
        ": insert ",
        insert_ns / operations,
        " ns, lookup ",
        lookup_ns / operations,
        " ns, update ",
        update_ns / operations,
        " ns, has ",
        has_ns / operations,
        " ns, miss ",
        miss_ns / operations,
        " ns/op"
    );
    io::println("protea dict checksum ", checksum);
    dict::free(&mut table);
    key.free();
    value.free();
    miss.free();
    found.free();
    ret checksum;
}

// The same workload through std::map, which is a JSON document: one row at
// 1000 members is enough to show what the representation costs.
fn map_phases(members: i64, rounds: i64) {
    var key: String = string::new(24);
    var value: String = string::new(24);
    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var err: error?;
    var i: i64 = 0;
    var r: i64 = 0;

    while r < rounds {
        var text: Map = map::new();

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            value_at(&mut value, i, "v");
            let map_error: error? = map::set(&mut text, key.as_str(), value.as_str());
            if map_error != null {
                ret;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        insert_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < members {
            key_at(&mut key, i);
            checksum += map::get_str(&text, key.as_str()).byte_len();
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ns += finished - started;

        map::free(&mut text);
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
        " ns/op"
    );
    io::println("protea map checksum ", checksum);
    key.free();
    value.free();
}

fn main() -> error? {
    keys_phases(1000, 2000);
    keys_phases(10000, 500);
    keys_phases(50000, 100);
    dict_phases(1000, 2000);
    dict_phases(10000, 500);
    dict_phases(50000, 100);
    map_phases(1000, 5);
    ret null;
}
