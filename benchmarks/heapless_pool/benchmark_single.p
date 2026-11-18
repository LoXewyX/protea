// Heap-free pool allocation benchmark: one thread.
//
// Each round calls array::new_i64, which performs two static-pool
// allocations (header + element storage). The first push fits the
// reserved capacity, so no growth allocation occurs.
//
// Prints the measured interval in nanoseconds and a checksum.
use std::array;
use std::io;
use std::time;

fn main() -> error? {
    var started: i64;
    var started_error: error?;
    started, started_error = time::now_ns();
    if started_error != null { ret started_error; }

    var total: i64 = 0;
    var round: i64 = 0;
    while round < 2000000 {
        var values: i64[] = array::new<i64>(2);
        values.push(round & 3);
        total += values.len();
        round += 1;
    }

    var finished: i64;
    var finished_error: error?;
    finished, finished_error = time::now_ns();
    if finished_error != null { ret finished_error; }

    io::println(finished - started);
    io::println(total);
    ret null;
}
