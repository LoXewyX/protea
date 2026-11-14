use std::io;
fn add(a: i64, b: i64) -> i64 {
    ret a + b;
}

fn main() {
    var score: i64 = 10;
    var score_ptr: *i64 = &raw score;
    *score_ptr = 25;

    var values: i64[3] = [3, 4, 5];
    values[1] = add(values[0], *score_ptr);

    io::println(values[0]);
    io::println(values[1]);
    io::println(values[2]);
    ret;
}
