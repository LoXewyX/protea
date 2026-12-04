use std::io;
use std::time;

noinline fn solve(n: i64, row: i64, cols: i64, diag1: i64, diag2: i64) -> i64 {
    if row == n {
        ret 1;
    }
    var mask: i64 = (1 << n) - 1;
    var available: i64 = mask ^ ((cols | diag1 | diag2) & mask);
    var count: i64 = 0;
    while available != 0 {
        var bit: i64 = available & (0 - available);
        available ^= bit;
        count += solve(
            n,
            row + 1,
            cols | bit,
            (diag1 | bit) << 1,
            (diag2 | bit) >> 1
        );
    }
    count
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var err: error?;
    var checksum: i64;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = solve(14, 0, 0, 0, 0);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
