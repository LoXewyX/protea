use std::io;
use std::time;

fn workload(span: i64) -> i64 {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < span {
        if ((i & 7) == 0) {
            total = total + i * 3 + 5;
        } else if ((i & 7) < 4) {
            total = total - i + (i & 7);
        } else {
            total = total ^ (i * 11 + (i & 7));
        }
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
    checksum = workload(20000000);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
