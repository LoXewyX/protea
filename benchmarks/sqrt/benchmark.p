// Square-root benchmark.
//
// Build:
//   ./proteac.py benchmarks/sqrt/benchmark.p -O2 -o /tmp/sqrt_bench
// Run a few times and compare the two elapsed columns.

use std::io;
use std::math;
use std::time;

fn newton(value: f64) -> f64 {
    if value <= 0.0 {
        ret 0.0;
    }
    var guess: f64 = value;
    var i: i64 = 0;
    while i < 40 {
        guess = 0.5 * (guess + value / guess);
        i += 1;
    }
    ret guess;
}

fn main() -> error? {
    var started: i64;
    var err: error?;
    started, err = time::now_ns();
    if err != null {
        ret err;
    }

    var total: i64 = 0;
    var i: i64 = 0;
    while i < 200000 {
        total += (newton((i as f64) + 1.0) as i64);
        i += 1;
    }

    var finished: i64;
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }
    io::println(total);
    io::println((finished - started) / 1000000);

    started, err = time::now_ns();
    if err != null {
        ret err;
    }
    total = 0;
    i = 0;
    while i < 200000 {
        total += (math::sqrt((i as f64) + 1.0) as i64);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }
    io::println(total);
    io::println((finished - started) / 1000000);
    ret null;
}
