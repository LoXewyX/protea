// Cost of fixed-size arrays, dynamic arrays and the string hash set on the
// same N values, next to the C and Rust sides of this directory.
//
// Each round runs the same five shapes on `i64` values 0..N-1:
//
//   fixed    -- write N slots of an `i64[10000]`, read them back in order,
//               read every seventh slot, overwrite them;
//   dynamic  -- push N values into an `i64[]` reserved with the exact
//               capacity, read them back in order, read every seventh slot,
//               overwrite them, then pop them all;
//   hashset  -- format `0`..`N-1` as decimal keys, insert, test every member
//               (all hits), test N absent keys, remove every member.
//
// The array rows are one store or load per element. Their loop bounds are
// compile-time constants (`SMALL`/`LARGE`), which is what lets the compiler
// hoist the fixed-array bounds check out of the loop; the C and Rust sides use
// the same literal bounds so the three programs run the same shape. The
// hash-set rows include the key formatting in the timed region, exactly like
// the C and Rust sides, so the three languages pay for the same work. The hash
// set stores strings, so its rows are not directly comparable to the array
// rows; they compare the three languages' sets to each other.
//
// Build:
//   ./proteac.py benchmarks/arrays/benchmark.p -O2 -o /tmp/arrays_bench
// Run:
//   taskset -c 0 /tmp/arrays_bench

use std::array;
use std::hashset;
use std::io;
use std::string;
use std::time;

// Fixed arrays need a literal length; `LIMIT` is the largest size measured.
const LIMIT: i64 = 10000;
const SMALL: i64 = 1000;
const LARGE: i64 = 10000;

fn format_key(buffer: &mut String, value: i64) {
    buffer.clear();
    buffer.append_i64(value);
}

// The time source costs a fixed amount to read, and that cost differs by
// language: Protea's `time::now_ns` issues a raw `clock_gettime` syscall
// (~250 ns), while C's and Rust's clocks answer from the vDSO (~20 ns). Each
// round's interval ends when the second read *starts*, so one read's cost is
// always inside the measurement; subtracting the per-language average of an
// empty interval removes that bias instead of charging it to the loop.
fn clock_bias_ns() -> i64 {
    var e: error?;
    var total: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var r: i64 = 0;
    while r < 20000 {
        started, e = time::now_ns();
        finished, e = time::now_ns();
        total += finished - started;
        r += 1;
    }
    ret total / 20000;
}

fn elapsed(started: i64, finished: i64, bias: i64) -> i64 {
    var delta: i64 = finished - started;
    if delta > bias {
        delta -= bias;
    }
    ret delta;
}

// Cost of building the decimal keys alone, so the hash-set rows can be read
// with that share discounted.
fn key_phase(n: i64, rounds: i64, bias: i64) {
    var key: String = string::new(16);
    var total_ns: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var sink: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        started, e = time::now_ns();
        var i: i64 = 0;
        while i < n {
            format_key(&mut key, i);
            sink += key.byte_len();
            i += 1;
        }
        finished, e = time::now_ns();
        total_ns += elapsed(started, finished, bias);
        r += 1;
    }
    io::println("keys ", n, ": format ", total_ns / (rounds * n), " ns/op, sink ", sink);
    key.free();
}

fn fixed_1000(rounds: i64, bias: i64) {
    var fill_ns: i64 = 0;
    var sum_ns: i64 = 0;
    var stride_ns: i64 = 0;
    var write_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var r: i64 = 0;

    while r < rounds {
        var values: i64[10000];
        var i: i64 = 0;

        started, e = time::now_ns();
        i = 0;
        while i < SMALL {
            values[i] = i;
            i += 1;
        }
        finished, e = time::now_ns();
        fill_ns += elapsed(started, finished, bias);

        started, e = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < SMALL {
            total += values[i];
            i += 1;
        }
        finished, e = time::now_ns();
        sum_ns += elapsed(started, finished, bias);
        checksum += total;

        started, e = time::now_ns();
        var strided: i64 = 0;
        i = 0;
        while i < SMALL {
            strided += values[i];
            i += 7;
        }
        finished, e = time::now_ns();
        stride_ns += elapsed(started, finished, bias);
        checksum += strided;

        started, e = time::now_ns();
        i = 0;
        while i < SMALL {
            values[i] = i + 1;
            i += 1;
        }
        finished, e = time::now_ns();
        write_ns += elapsed(started, finished, bias);

        i = 0;
        while i < SMALL {
            checksum += values[i];
            i += 1;
        }
        r += 1;
    }

    let ops: i64 = rounds * SMALL;
    io::println(
        "fixed ", SMALL, ": fill ", fill_ns * 1000 / ops,
        " ps/op, sum ", sum_ns * 1000 / ops,
        " ps/op, stride ", stride_ns * 1000 / ops,
        " ps/op, write ", write_ns * 1000 / ops, " ps/op"
    );
    io::println("fixed checksum ", checksum);
}

fn fixed_10000(rounds: i64, bias: i64) {
    var fill_ns: i64 = 0;
    var sum_ns: i64 = 0;
    var stride_ns: i64 = 0;
    var write_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var r: i64 = 0;

    while r < rounds {
        var values: i64[10000];
        var i: i64 = 0;

        started, e = time::now_ns();
        i = 0;
        while i < LARGE {
            values[i] = i;
            i += 1;
        }
        finished, e = time::now_ns();
        fill_ns += elapsed(started, finished, bias);

        started, e = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < LARGE {
            total += values[i];
            i += 1;
        }
        finished, e = time::now_ns();
        sum_ns += elapsed(started, finished, bias);
        checksum += total;

        started, e = time::now_ns();
        var strided: i64 = 0;
        i = 0;
        while i < LARGE {
            strided += values[i];
            i += 7;
        }
        finished, e = time::now_ns();
        stride_ns += elapsed(started, finished, bias);
        checksum += strided;

        started, e = time::now_ns();
        i = 0;
        while i < LARGE {
            values[i] = i + 1;
            i += 1;
        }
        finished, e = time::now_ns();
        write_ns += elapsed(started, finished, bias);

        i = 0;
        while i < LARGE {
            checksum += values[i];
            i += 1;
        }
        r += 1;
    }

    let ops: i64 = rounds * LARGE;
    io::println(
        "fixed ", LARGE, ": fill ", fill_ns * 1000 / ops,
        " ps/op, sum ", sum_ns * 1000 / ops,
        " ps/op, stride ", stride_ns * 1000 / ops,
        " ps/op, write ", write_ns * 1000 / ops, " ps/op"
    );
    io::println("fixed checksum ", checksum);
}

fn dynamic_1000(rounds: i64, bias: i64) {
    var push_ns: i64 = 0;
    var sum_ns: i64 = 0;
    var stride_ns: i64 = 0;
    var write_ns: i64 = 0;
    var pop_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var r: i64 = 0;
    // Allocate once and clear between rounds: the arena hands out fresh pages
    // that the process has never touched, and paying those page faults inside
    // every round would measure the allocator, not the push.
    var values: i64[] = array::new<i64>(SMALL);

    while r < rounds {
        values.clear();
        var i: i64 = 0;

        started, e = time::now_ns();
        i = 0;
        while i < SMALL {
            if !values.push(i) {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        push_ns += elapsed(started, finished, bias);

        started, e = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < SMALL {
            total += values[i];
            i += 1;
        }
        finished, e = time::now_ns();
        sum_ns += elapsed(started, finished, bias);
        checksum += total;

        started, e = time::now_ns();
        var strided: i64 = 0;
        i = 0;
        while i < SMALL {
            strided += values[i];
            i += 7;
        }
        finished, e = time::now_ns();
        stride_ns += elapsed(started, finished, bias);
        checksum += strided;

        started, e = time::now_ns();
        i = 0;
        while i < SMALL {
            values[i] = i + 1;
            i += 1;
        }
        finished, e = time::now_ns();
        write_ns += elapsed(started, finished, bias);

        started, e = time::now_ns();
        i = 0;
        while i < SMALL {
            let (popped, pop_error) = values.pop();
            if pop_error == null {
                checksum += popped;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        pop_ns += elapsed(started, finished, bias);

        r += 1;
    }
    values.free();

    let ops: i64 = rounds * SMALL;
    io::println(
        "dynamic ", SMALL, ": push ", push_ns * 1000 / ops,
        " ps/op, sum ", sum_ns * 1000 / ops,
        " ps/op, stride ", stride_ns * 1000 / ops,
        " ps/op, write ", write_ns * 1000 / ops,
        " ps/op, pop ", pop_ns * 1000 / ops, " ps/op"
    );
    io::println("dynamic checksum ", checksum);
}

fn dynamic_10000(rounds: i64, bias: i64) {
    var push_ns: i64 = 0;
    var sum_ns: i64 = 0;
    var stride_ns: i64 = 0;
    var write_ns: i64 = 0;
    var pop_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var r: i64 = 0;
    var values: i64[] = array::new<i64>(LARGE);

    while r < rounds {
        values.clear();
        var i: i64 = 0;

        started, e = time::now_ns();
        i = 0;
        while i < LARGE {
            if !values.push(i) {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        push_ns += elapsed(started, finished, bias);

        started, e = time::now_ns();
        var total: i64 = 0;
        i = 0;
        while i < LARGE {
            total += values[i];
            i += 1;
        }
        finished, e = time::now_ns();
        sum_ns += elapsed(started, finished, bias);
        checksum += total;

        started, e = time::now_ns();
        var strided: i64 = 0;
        i = 0;
        while i < LARGE {
            strided += values[i];
            i += 7;
        }
        finished, e = time::now_ns();
        stride_ns += elapsed(started, finished, bias);
        checksum += strided;

        started, e = time::now_ns();
        i = 0;
        while i < LARGE {
            values[i] = i + 1;
            i += 1;
        }
        finished, e = time::now_ns();
        write_ns += elapsed(started, finished, bias);

        started, e = time::now_ns();
        i = 0;
        while i < LARGE {
            let (popped, pop_error) = values.pop();
            if pop_error == null {
                checksum += popped;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        pop_ns += elapsed(started, finished, bias);

        r += 1;
    }
    values.free();

    let ops: i64 = rounds * LARGE;
    io::println(
        "dynamic ", LARGE, ": push ", push_ns * 1000 / ops,
        " ps/op, sum ", sum_ns * 1000 / ops,
        " ps/op, stride ", stride_ns * 1000 / ops,
        " ps/op, write ", write_ns * 1000 / ops,
        " ps/op, pop ", pop_ns * 1000 / ops, " ps/op"
    );
    io::println("dynamic checksum ", checksum);
}

fn hashset_phases(n: i64, rounds: i64, bias: i64) {
    var insert_ns: i64 = 0;
    var hit_ns: i64 = 0;
    var miss_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var r: i64 = 0;

    while r < rounds {
        var set: HashSet = hashset::with_capacity(n);
        var key: String = string::new(16);
        var i: i64 = 0;

        started, e = time::now_ns();
        i = 0;
        while i < n {
            format_key(&mut key, i);
            let added: error? = hashset::add(&mut set, key.as_str());
            if added == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        insert_ns += elapsed(started, finished, bias);

        started, e = time::now_ns();
        var hits: i64 = 0;
        i = 0;
        while i < n {
            format_key(&mut key, i);
            if hashset::has(&set, key.as_str()) {
                hits += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        hit_ns += elapsed(started, finished, bias);
        checksum += hits;

        started, e = time::now_ns();
        var absent: i64 = 0;
        i = 0;
        while i < n {
            format_key(&mut key, i + LIMIT);
            if hashset::has(&set, key.as_str()) {
                absent += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        miss_ns += elapsed(started, finished, bias);
        checksum += absent;

        started, e = time::now_ns();
        i = 0;
        while i < n {
            format_key(&mut key, i);
            let gone: error? = hashset::remove(&mut set, key.as_str());
            if gone == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        remove_ns += elapsed(started, finished, bias);

        key.free();
        hashset::free(&mut set);
        r += 1;
    }

    let ops: i64 = rounds * n;
    io::println(
        "hashset ", n, ": insert ", insert_ns / ops,
        " ns/op, has ", hit_ns / ops,
        " ns/op, miss ", miss_ns / ops,
        " ns/op, remove ", remove_ns / ops, " ns/op"
    );
    io::println("hashset checksum ", checksum);
}

fn main() {
    let bias: i64 = clock_bias_ns();
    key_phase(1000, 200, bias);
    key_phase(10000, 50, bias);
    fixed_1000(200, bias);
    fixed_10000(50, bias);
    dynamic_1000(200, bias);
    dynamic_10000(50, bias);
    hashset_phases(1000, 200, bias);
    hashset_phases(10000, 50, bias);
}
