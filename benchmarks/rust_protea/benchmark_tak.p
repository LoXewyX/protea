use std::io;
use std::time;

// The Tak function makes three recursive calls per non-base node and then
// tail-calls itself with their results. It stresses call-site staging,
// callee-saved values, and the tail-call path without touching memory.
noinline fn tak(x: i64, y: i64, z: i64) -> i64 {
    if y >= x { ret z; }
    ret tak(
        tak(x - 1, y, z),
        tak(y - 1, z, x),
        tak(z - 1, x, y)
    );
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error?;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = tak(30, 22, 11);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
