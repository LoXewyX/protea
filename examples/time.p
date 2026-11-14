use std::io;
use std::time;
fn main() -> error {
    var written: i64;
    var err: error;
    written, err = time::print_utc();
    if err != null {
        ret err;
    }

    // Example timing pattern: subtract two monotonic nanosecond readings.
    var started: i64;
    started, err = time::now_ns();
    if err != null {
        ret err;
    }

    var finished: i64;
    finished, err = time::now_ns();
    if err != null {
        ret err;
    }

    io::println(finished - started);
    ret null;
}
