use std::io;
use std::time;

// Ackermann's function has two base cases, a single recursive call, and a
// nested recursive call. It exercises branch handling and caller-saved state
// across non-tail calls with almost no memory traffic.
noinline fn ackermann(m: i64, n: i64) -> i64 {
    if m == 0 { ret n + 1; }
    if n == 0 { ret ackermann(m - 1, 1); }
    ret ackermann(m - 1, ackermann(m, n - 1));
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error?;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = ackermann(3, 10);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
