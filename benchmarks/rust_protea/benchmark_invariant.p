use std::io;
use std::time;
fn workload(base: i64, factor: i64, offset: i64, span: i64) -> i64 {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < span {
        total = total + ((base * factor + offset) ^ i);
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

    checksum = workload(10007, 10009, 97, 20000000);

    finished, err = time::thread_ns();
    if err != null {
        ret err;
    }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
