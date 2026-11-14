use std::io;
use std::time;

fn workload(span: i64) -> i64 {
    var state: i64 = 1311768467463790320;
    var total: i64 = 0;
    var i: i64 = 0;
    while i < span {
        state = state ^ (state >> 12);
        state = state ^ (state << 25);
        state = state ^ (state >> 27);
        total = total + state * 2685821657736338717;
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
    if err != null { ret err; }
    checksum = workload(8000000);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
