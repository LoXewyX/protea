// Demonstrates implicit returns and imports that declare their assembly API.
use std::io;
fn fib(pos: i64) {
    var a: i64 = 0;
    var b: i64 = 1;
    var i: i64 = 0;

    while (i < pos) {
        let next: i64 = a + b;
        a = b;
        b = next;
        i = i + 1;
    }

    // The final expression is returned automatically.
    a
}

fn main() {
    io::println(fib(6));
    0
}
