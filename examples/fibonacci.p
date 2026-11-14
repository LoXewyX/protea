use std::io;
fn fib(pos: i64) -> i64 {
    var a: i64 = 0;
    var b: i64 = 1;
    var i: i64 = 0;

    while (i < pos) {
        var next: i64 = a + b;
        a = b;
        b = next;
        i = i + 1;
    }

    ret a;
}

fn main() {
    io::println(fib(6));
    ret;
}
