use std::io;
use std::time;
// Loop-construct benchmark: same array, body, and trip count as `loops-while`
// and `loops-for-range`, but the value comes from `for value in values` instead
// of an explicit index, so the comparison isolates loop-construct overhead.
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
        for value in values {
            total = (total * 3) + (value ^ (total >> 29));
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
