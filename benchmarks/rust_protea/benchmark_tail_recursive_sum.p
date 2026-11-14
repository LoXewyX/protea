use std::io;
use std::time;

noinline fn accumulate(n: i64, total: i64) -> i64 {
    if n <= 0 { ret total; }
    ret accumulate(n - 1, total + n);
}

fn main() -> error {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var repetition: i64 = 0;
    var err: error;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = 0;
    while repetition < 1000000 {
        checksum = checksum + accumulate(50000000 + repetition, 0);
        repetition = repetition + 1;
    }
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
