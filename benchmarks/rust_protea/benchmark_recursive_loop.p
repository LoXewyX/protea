use std::io;
use std::time;

// A loop inside a recursive function whose body calls the function again.
// The four carried values stay live across the call, so this exercises
// callee-saved register spills and call-site staging on the hot path.
noinline fn walk(depth: i64, seed: i64) -> i64 {
    var a: i64 = seed;
    var b: i64 = seed ^ 23130;
    var c: i64 = seed + 3;
    var d: i64 = seed * 7;
    var index: i64 = 0;
    while index < 8 {
        a = (a * 3) + (index ^ (a >> 29));
        b = b ^ (a + index);
        c = c + (b >> 7);
        d = (d * 5) + c;
        if depth > 0 {
            d = d + walk(depth - 1, a ^ b);
        }
        index += 1;
    }
    a + b + c + d
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error?;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = walk(7, 1);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
