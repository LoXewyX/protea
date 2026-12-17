use std::io;
fn is_positive(value: i64) -> bool {
    value > 0
}

fn main() {
    let {a: i64 = 1, b: i64 = 2, c: i64 = 3, d: i64 = 4, e: i64 = 5, selector: i64 = 0};

    // The nested right-hand expression creates enough live temporaries to
    // spill the match scrutinee. A false guard calls a function, then the
    // dispatcher must reload the scrutinee before testing the next arm.
    let result: i64 = a + (b + (c + (d + (e + match selector { value if is_positive(value) => value, 0 => 7, _ => 0, }))));

    io::println(result);
}
