use std::io;
use std::time;
noinline fn transform(value: i64) -> i64 {
    value / 10 + value % -7 + 17
}

fn workload(span: i64) -> i64 {
    var total: i64 = 0;
    var i: i64 = 1;
    while i <= span {
        total = total + transform(i);
        total = total + transform(-i);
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

    checksum = workload(2000000);

    finished, err = time::thread_ns();
    if err != null {
        ret err;
    }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
