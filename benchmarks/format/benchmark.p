// Cost of formatting integers into a string.
//
// `append_i64` is the only string helper left on the hot path of a `Display`
// implementation: one call per number, and until now one `div` per digit.
//
// Build:
//   ./proteac.py benchmarks/format/benchmark.p -O2 -o /tmp/format_bench
// Run:
//   taskset -c 0 /tmp/format_bench

use std::io;
use std::string;
use std::time;

fn main() {
    let rounds: i64 = 20000;
    var out: String = string::new(64);
    var err: error?;
    var started: i64;
    var finished: i64;
    var checksum: i64 = 0;

    // Warm the buffer so the timed loop never grows it.
    var i: i64 = 0;
    while i < 16 {
        out.append_i64(1234567890);
        i += 1;
    }

    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        out.truncate(0);
        out.append_i64(1234567890);
        i += 1;
    }
    finished, err = time::now_ns();
    io::println("append_i64 10 digits:   ", (finished - started) / rounds, " ns");

    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        out.truncate(0);
        out.append_i64(-73);
        i += 1;
    }
    finished, err = time::now_ns();
    io::println("append_i64 2 digits:    ", (finished - started) / rounds, " ns");

    out.truncate(0);
    out.append_i64(-9223372036854775808);
    out.append_str(" ");
    out.append_i64(0);
    out.append_str(" ");
    out.append_i64(9223372036854775807);
    io::println(out.as_str());
    checksum += out.byte_len();
    io::println("checksum ", checksum);
}
