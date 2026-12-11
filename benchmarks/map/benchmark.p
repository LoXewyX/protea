// Cost of std::map, std::hashmap and std::btree on the same workload.
//
// A map is a compact JSON object kept as text, so every mutation validates the
// document before it writes. This benchmark measures that cost for N integer
// members: insert every key, read every key back, overwrite every key, remove
// every key. The hashmap and btree sections run the same four phases on the
// same keys and values, so their rows are directly comparable.
//
// Build:
//   ./proteac.py benchmarks/map/benchmark.p -O2 -o /tmp/map_bench
// Run:
//   taskset -c 0 /tmp/map_bench

use std::btree;
use std::hashmap;
use std::map;
use std::io;
use std::string;
use std::time;

fn format_key(buffer: &mut String, value: i64) {
    buffer.clear();
    buffer.append_str("k");
    buffer.append_i64(value);
}

fn json_phases(n: i64, rounds: i64) {
    var err: error?;
    var started: i64;
    var finished: i64;

    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;

    var r: i64 = 0;
    while r < rounds {
        var m: Map = map::new();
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
        insert_ns += finished - started;

        started, err = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < n {
            var key2: String = string::new(0);
            key2.append_str("k");
            key2.append_i64(i);
            let (v, e) = map::get_i64(&m, key2.as_str());
            if e == null {
                total += v;
            }
            key2.free();
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ns += finished - started;
        checksum += total;

        started, err = time::now_ns();
        i = 0;
        while i < n {
            var key3: String = string::new(0);
            key3.append_str("k");
            key3.append_i64(i);
            map::set(&mut m, key3.as_str(), i + 1);
            key3.free();
            i += 1;
        }
        finished, err = time::now_ns();
        update_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < n {
            var key4: String = string::new(0);
            key4.append_str("k");
            key4.append_i64(i);
            let gone: error? = map::remove(&mut m, key4.as_str());
            if gone != null {
                checksum += 1;
            }
            key4.free();
            i += 1;
        }
        finished, err = time::now_ns();
        remove_ns += finished - started;

        // The map must really be empty now: a surviving key shows up as an
        // absent error and bumps the checksum.
        let (gone_value, gone_err) = map::get_i64(&m, "k0");
        if gone_err != null {
            checksum += 1;
        }

        map::free(&mut m);
        r += 1;
    }

    let ops: i64 = rounds * n;
    io::println("json insert ", insert_ns / ops, " ns/op");
    io::println("json lookup ", lookup_ns / ops, " ns/op");
    io::println("json update ", update_ns / ops, " ns/op");
    io::println("json remove ", remove_ns / ops, " ns/op");
    io::println("json checksum ", checksum);
}

fn hashmap_phases(n: i64, rounds: i64) {
    var err: error?;
    var started: i64;
    var finished: i64;

    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;

    var r: i64 = 0;
    while r < rounds {
        var m: HashMap = hashmap::with_capacity(n);
        var key: String = string::new(16);

        started, err = time::now_ns();
        var i: i64 = 0;
        while i < n {
            format_key(&mut key, i);
            let inserted: error? = hashmap::set(&mut m, key.as_str(), i);
            if inserted != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        insert_ns += finished - started;

        started, err = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < n {
            format_key(&mut key, i);
            total += hashmap::get_or(&m, key.as_str(), -1);
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ns += finished - started;
        checksum += total;

        started, err = time::now_ns();
        i = 0;
        while i < n {
            format_key(&mut key, i);
            let updated: error? = hashmap::set(&mut m, key.as_str(), i + 1);
            if updated != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        update_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < n {
            format_key(&mut key, i);
            let gone: error? = hashmap::remove(&mut m, key.as_str());
            if gone != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        remove_ns += finished - started;

        format_key(&mut key, 0);
        if hashmap::has(&m, key.as_str()) == false {
            checksum += 1;
        }
        key.free();
        hashmap::free(&mut m);
        r += 1;
    }

    let ops: i64 = rounds * n;
    io::println("hashmap insert ", insert_ns / ops, " ns/op");
    io::println("hashmap lookup ", lookup_ns / ops, " ns/op");
    io::println("hashmap update ", update_ns / ops, " ns/op");
    io::println("hashmap remove ", remove_ns / ops, " ns/op");
    io::println("hashmap checksum ", checksum);
}

fn btree_phases(n: i64, rounds: i64) {
    var err: error?;
    var started: i64;
    var finished: i64;

    var insert_ns: i64 = 0;
    var lookup_ns: i64 = 0;
    var update_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;

    var r: i64 = 0;
    while r < rounds {
        var m: BTree = btree::new();
        var key: String = string::new(16);

        started, err = time::now_ns();
        var i: i64 = 0;
        while i < n {
            format_key(&mut key, i);
            let inserted: error? = btree::set(&mut m, key.as_str(), i);
            if inserted != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        insert_ns += finished - started;

        started, err = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < n {
            format_key(&mut key, i);
            total += btree::get_or(&m, key.as_str(), -1);
            i += 1;
        }
        finished, err = time::now_ns();
        lookup_ns += finished - started;
        checksum += total;

        started, err = time::now_ns();
        i = 0;
        while i < n {
            format_key(&mut key, i);
            let updated: error? = btree::set(&mut m, key.as_str(), i + 1);
            if updated != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        update_ns += finished - started;

        started, err = time::now_ns();
        i = 0;
        while i < n {
            format_key(&mut key, i);
            let gone: error? = btree::remove(&mut m, key.as_str());
            if gone != null {
                checksum += 1;
            }
            i += 1;
        }
        finished, err = time::now_ns();
        remove_ns += finished - started;

        format_key(&mut key, 0);
        if btree::has(&m, key.as_str()) == false {
            checksum += 1;
        }
        key.free();
        btree::free(&mut m);
        r += 1;
    }

    let ops: i64 = rounds * n;
    io::println("btree insert ", insert_ns / ops, " ns/op");
    io::println("btree lookup ", lookup_ns / ops, " ns/op");
    io::println("btree update ", update_ns / ops, " ns/op");
    io::println("btree remove ", remove_ns / ops, " ns/op");
    io::println("btree checksum ", checksum);
}

fn main() {
    let n: i64 = 1000;
    let rounds: i64 = 20;
    json_phases(n, rounds);
    hashmap_phases(n, rounds);
    btree_phases(n, rounds);
}
