// Membership cost: dynamic array scan versus std::hashset probe.
//
// Both containers hold the same N integer keys (the hash set stores them as
// decimal strings, which is its only key type). Each round probes every key
// once as a hit and once as a miss, so the reported number is the average
// membership test for N members.
//
// Build:
//   ./proteac.py benchmarks/collections/benchmark.p -O2 -o /tmp/collections_bench
// Run:
//   taskset -c 0 /tmp/collections_bench

use std::array;
use std::hashset;
use std::io;
use std::string;
use std::time;

fn build_set(members: i64) -> HashSet {
    var set: HashSet = hashset::with_capacity(members);
    var i: i64 = 0;
    while i < members {
        var key: String = string::new(16);
        key.append_i64(i * 2);
        hashset::add(&mut set, key.as_str());
        key.free();
        i += 1;
    }
    ret set;
}

fn probe_set(target: &HashSet, members: i64) -> i64 {
    var hits: i64 = 0;
    var i: i64 = 0;
    while i < members {
        var key: String = string::new(16);
        key.append_i64(i * 2);
        if hashset::has(target, key.as_str()) {
            hits += 1;
        }
        key.free();
        var missing: String = string::new(16);
        missing.append_i64(i * 2 + 1);
        if hashset::has(target, missing.as_str()) {
            hits += 1;
        }
        missing.free();
        i += 1;
    }
    ret hits;
}

fn probe_array(values: &i64[], members: i64) -> i64 {
    var hits: i64 = 0;
    var i: i64 = 0;
    while i < members {
        if values.contains(i * 2) {
            hits += 1;
        }
        if values.contains(i * 2 + 1) {
            hits += 1;
        }
        i += 1;
    }
    ret hits;
}

fn main() {
    let rounds: i64 = 20;
    var sizes: i64[] = array::new<i64>(8);
    sizes.push(8);
    sizes.push(64);
    sizes.push(512);
    sizes.push(4096);

    var hits: i64 = 0;
    var s: i64 = 0;
    while s < sizes.len() {
        let members: i64 = sizes[s];
        var values: i64[] = array::new<i64>(members);
        var i: i64 = 0;
        while i < members {
            values.push(i * 2);
            i += 1;
        }
        var set: HashSet = build_set(members);

        var err: error?;
        var started: i64;
        var finished: i64;

        started, err = time::now_ns();
        var r: i64 = 0;
        while r < rounds {
            hits += probe_array(&values, members);
            r += 1;
        }
        finished, err = time::now_ns();
        let array_ns: i64 = (finished - started) / (rounds * members * 2);

        started, err = time::now_ns();
        r = 0;
        while r < rounds {
            hits += probe_set(&set, members);
            r += 1;
        }
        finished, err = time::now_ns();
        let set_ns: i64 = (finished - started) / (rounds * members * 2);

        io::println(members, " members: array ", array_ns, " ns, hashset ", set_ns, " ns/probe");

        hashset::free(&mut set);
        values.free();
        s += 1;
    }
    io::println("checksum ", hits);
}
