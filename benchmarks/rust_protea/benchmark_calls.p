use std::io;
use std::time;
noinline fn combine(a: i64, b: i64) -> i64 {
    a * 17 + b * 31 + 11
}

fn workload(span: i64) -> i64 {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < span {
        total = total + combine(i, i * 3 + 7);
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

    checksum = workload(10000000);

    finished, err = time::thread_ns();
    if err != null {
        ret err;
    }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
