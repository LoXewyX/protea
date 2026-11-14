use std::io;
use std::time;
fn workload(span: i64, multiplier: i64, increment: i64) -> i64 {
    var total: i64 = 0;
    var state: i64 = 1;
    var i: i64 = 0;
    while i < span {
        // Keep the multiply-add identical in both consumers so Protea's CSE
        // pass can materialize it once per iteration.  This deliberately
        // avoids the separate (x ^ y) + (x & y) -> (x | y) algebraic rewrite.
        total = total
            + ((state * multiplier + increment) * (i + 1))
            + ((state * multiplier + increment) ^ (i + 2));
        state = state * 7 + i + 3;
        i = i + 1;
    }
    total
}

fn main() -> error {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error;

    started, err = time::thread_ns();
    if err != null {
        ret err;
    }

    checksum = workload(5000000, 6364136223846793005, 1442695040888963407);

    finished, err = time::thread_ns();
    if err != null {
        ret err;
    }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
