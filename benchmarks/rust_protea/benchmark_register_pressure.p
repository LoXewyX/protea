use std::io;
use std::time;

fn workload(span: i64) -> i64 {
    var a: i64 = 1;
    var b: i64 = 3;
    var c: i64 = 5;
    var d: i64 = 7;
    var i: i64 = 0;
    while i < span {
        a = a + (i ^ b);
        b = b * 3 + (i >> 2);
        c = c ^ (a + i * 5);
        d = d + c * 11 - a;
        i = i + 1;
    }
    a ^ b ^ c ^ d
}

fn main() -> error {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = workload(8000000);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
