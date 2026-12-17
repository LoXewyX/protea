use std::io;

fn fib(pos: i64) -> i64 {
    var {a: i64 = 0, b: i64 = 1};

    for i = 0;
    i < pos;
    i++{
        let next: i64 = a + b;
        a = b;
        b = next;
    };

    a
}

fn main() {
    io::println(fib(6));
}
