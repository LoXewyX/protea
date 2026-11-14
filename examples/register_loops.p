use std::io;
fn increment(value: i64) -> i64 {
    value + 1
}

fn main() {
    var total: i64 = 0;
    var i: i64 = 0;

    while i < 5 {
        total = increment(total);
        i++;
    }

    io::println(total);
    ret;
}
