use std::io;
use std::time;
// Loop-construct benchmark: the same fixed array, trip count, and loop-carried
// recurrence as `loops-for-range` and `loops-for-in`, but driven by a `while`
// over an explicit index. The recurrence keeps `total` in a dependency chain,
// so neither back end can vectorize or hoist the traversal.
fn main() -> error? {
    var values: i64[1024];
    var setup: i64 = 0;
    while setup < 1024 {
        values[setup] = setup * 7 - 3;
        setup += 1;
    }

    var started: i64;
    var finished: i64;
    var total: i64 = 0;
    var repeat: i64 = 0;
    var err: error?;

    started, err = time::thread_ns();
    if err != null {
        ret err;
    }

    while repeat < 100000 {
        var index: i64 = 0;
        while index < 1024 {
            total = (total * 3) + (values[index] ^ (total >> 29));
            index += 1;
        }
        repeat += 1;
    }

    finished, err = time::thread_ns();
    if err != null {
        ret err;
    }

    io::println(finished - started);
    io::println(total);
    ret null;
}
