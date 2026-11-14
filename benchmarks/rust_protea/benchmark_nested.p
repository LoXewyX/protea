use std::io;
use std::time;

fn workload(outer_bound: i64, inner_bound: i64) -> i64 {
    var total: i64 = 0;
    var outer: i64 = 0;
    while outer < outer_bound {
        var inner: i64 = 0;
        while inner < inner_bound {
            total = total + ((outer * 31 + inner * 17) ^ (inner << 3));
            inner = inner + 1;
        }
        outer = outer + 1;
    }
    total
}

fn main() -> error {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var outer_bound: i64 = 3000;
    var inner_bound: i64 = 2000;
    var err: error;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = workload(outer_bound, inner_bound);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
