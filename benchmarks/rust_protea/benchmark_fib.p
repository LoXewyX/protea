use std::io;
use std::time;

// Fib(38) makes about 126 million calls. Every non-base node performs two
// non-tail recursive calls and keeps the first result live across the second,
// exercising call/return and callee-saved state with no memory traffic.
noinline fn fib(n: i64) -> i64 {
    if n < 2 { ret n; }
    fib(n - 1) + fib(n - 2)
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error?;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = fib(38);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
