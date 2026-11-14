use std::io;
use std::time;
// Keep this value identical to ITERATIONS in benchmark.rs.
fn workload(iterations: i64) -> i64 {
    var state: i64 = 1;
    var i: i64 = 0;

    while i < iterations {
        state = state * 6364136223846793005 + 1442695040888963407;
        i = i + 1;
    }

    ret state;
}

fn main() -> error {
    var started: i64;
    var finished: i64;
    var checksum: i64 = 0;
    var repetition: i64 = 0;
    var err: error;

    started, err = time::thread_ns();
    if err != null {
        ret err;
    }

    // Repeat the logarithmic workload so the timed region is long enough
    // for a stable per-thread CPU-clock measurement. The varying argument
    // prevents the call from becoming a compile-time constant result.
    while repetition < 4096 {
        checksum = checksum + workload(100000000 + repetition);
        repetition = repetition + 1;
    }

    finished, err = time::thread_ns();
    if err != null {
        ret err;
    }

    // Printing occurs after the timed region.
    io::println(finished - started);
    io::println(checksum);
}
