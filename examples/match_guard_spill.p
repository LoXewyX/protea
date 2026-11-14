use std::io;
fn is_positive(value: i64) -> bool {
    value > 0
}

fn main() {
    let a: i64 = 1;
    let b: i64 = 2;
    let c: i64 = 3;
    let d: i64 = 4;
    let e: i64 = 5;
    let selector: i64 = 0;

    // The nested right-hand expression creates enough live temporaries to
    // spill the match scrutinee. A false guard calls a function, then the
    // dispatcher must reload the scrutinee before testing the next arm.
    let result: i64 = a + (b + (c + (d + (e + match selector {
        value if is_positive(value) => value,
        0 => 7,
        _ => 0,
    }))));

    io::println(result);
    0
}
