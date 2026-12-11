// What a call into a C library through the assembly boundary costs.
//
//   c noop     -> the call and the ABI, with an empty body
//   c sin      -> glibc's sin through the boundary
//   protea sin -> std::math::sin, Protea's own assembly
//   c sqrt     -> glibc's sqrt, which is a single instruction on x86-64
//   protea sqrt-> std::math::sqrt
//
// Build (the driver cannot link libm on its own, see link.py):
//   bash benchmarks/interop_math/build.sh
// Run:
//   taskset -c 0 /tmp/interop_math_bench

use std::io;
use std::math;
use std::time;
use "helper.s" {
    extern "C" fn c_sin(value: f64) -> f64;
    extern "C" fn c_sqrt(value: f64) -> f64;
    extern "C" fn c_noop(value: f64) -> f64;
}

const ROUNDS: i64 = 2000000;

@unsafe
fn main() -> error? {
    var acc: f64 = 0.0;
    var i: i64 = 0;
    var started: i64;
    var finished: i64;
    var err: error?;

    while i < 1000 {
        acc += helper::c_noop(0.5) + helper::c_sin(0.5) + math::sin(0.5);
        i += 1;
    }

    started, err = time::now_ns();
    if err != null {
        ret err;
    }
    i = 0;
    while i < ROUNDS {
        acc += helper::c_noop(0.5);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }
    io::println("c interop noop:  ", (finished - started) * 10 / ROUNDS, " tenths of ns per call");

    started, err = time::now_ns();
    if err != null {
        ret err;
    }
    i = 0;
    while i < ROUNDS {
        acc += helper::c_sin(0.5);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }
    io::println("c interop sin:   ", (finished - started) * 10 / ROUNDS, " tenths of ns per call");

    started, err = time::now_ns();
    if err != null {
        ret err;
    }
    i = 0;
    while i < ROUNDS {
        acc += math::sin(0.5);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }
    io::println("protea sin:      ", (finished - started) * 10 / ROUNDS, " tenths of ns per call");

    started, err = time::now_ns();
    if err != null {
        ret err;
    }
    i = 0;
    while i < ROUNDS {
        acc += helper::c_sqrt(2.0);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }
    io::println("c interop sqrt:  ", (finished - started) * 10 / ROUNDS, " tenths of ns per call");

    started, err = time::now_ns();
    if err != null {
        ret err;
    }
    i = 0;
    while i < ROUNDS {
        acc += math::sqrt(2.0);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }
    io::println("protea sqrt:     ", (finished - started) * 10 / ROUNDS, " tenths of ns per call");
    io::println("checksum ok: ", acc == acc);
    ret null;
}
