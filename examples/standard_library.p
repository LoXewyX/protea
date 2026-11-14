use std::io;
use std::array;
use std::time;

fn main() -> error {
    // Fallible writes append to the shared output buffer. Explicit flush below
    // reports errors; ordinary print/println calls use the same buffer.
    var accepted: i64;
    var write_error: error;
    accepted, write_error = io::write_str("buffered write: ");
    if write_error != null {
        ret write_error;
    }
    accepted, write_error = io::write_i64(123);
    if write_error != null {
        ret write_error;
    }
    accepted, write_error = io::write_newline();
    if write_error != null {
        ret write_error;
    }

    var values: i64[] = array::new_i64(2);
    if values == null {
        ret error("could not allocate values");
    }

    if !values.push(10) {
        values.free();
        ret error("could not append first value");
    }
    if !values.push(20) {
        values.free();
        ret error("could not append second value");
    }

    var started: i64;
    var finished: i64;
    var clock_error: error;
    started, clock_error = time::now_ns();
    if clock_error != null {
        values.free();
        ret clock_error;
    }

    // Formatted output is selected from each argument's compile-time type.
    io::println("values = ", values);
    io::println("array type = ", type(values));

    finished, clock_error = time::now_ns();
    if clock_error != null {
        values.free();
        ret clock_error;
    }
    io::println("elapsed = ", finished - started, " ns");

    values.free();
    // Flush is normally automatic at process exit; it can also be checked here.
    var bytes_written: i64;
    bytes_written, clock_error = io::flush();
    if clock_error != null {
        ret clock_error;
    }
    ret null;
}
