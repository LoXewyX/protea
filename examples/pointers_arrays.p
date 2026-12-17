use std::io;
fn add(a: i64, b: i64) -> i64 {
    a + b
}

// Raw pointers are a deliberate escape hatch: dereferencing one or reading
// through a raw index requires the enclosing function to be @unsafe.
@unsafe
fn main() {
    var {score: i64 = 10, score_ptr: *i64 = &raw score};
    *score_ptr = 25;

    var values: i64[3] = [3, 4, 5];
    values[1] = add(values[0], *score_ptr);

    io::{
        println(values[0]);
        println(values[1]);
        println(values[2]);
    }
}
