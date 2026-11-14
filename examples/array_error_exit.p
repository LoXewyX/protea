use std::array;
// This entry point is fallible. Returning a non-null error makes the process
// print `Error: ...` to stderr and exit with status 1.
use std::io;
fn main() -> error {
    var values: i64[] = array::new_i64(1);
    if values == null {
        ret error("array allocation failed");
    }
    if !values.push(42) {
        values.free();
        ret error("array push failed");
    }

    var value: i64 = 0;
    var err: error = null;
    value, err = values.get(7); // Deliberately out of bounds.
    values.free();
    if err != null {
        ret err;
    }
    io::println(value);
    ret null;
}
