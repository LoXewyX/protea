use std::io;
use std::time;

fn workload(span: i64) -> i64 {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < span {
        if ((i % 2) == 0) {
            total = total + i;
        } else {
            total = total - i;
        }
        total = total ^ ((i & 1431655765) | (i >> 3));
        total = total + ((i ^ (i >> 1)) & 7);
        total = total + ((i ^ 1) & 1);
        i = i + 1;
    }
    total
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error?;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = workload(20000000);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}