use std::io;
fn add(left: i64, right: i64) -> i64 {
    left + right
}

fn main() {
    let a: i64 = 1;
    let b: i64 = 2;
    let c: i64 = 3;
    let d: i64 = 4;
    let e: i64 = 5;
    let f: i64 = 6;

    // Deep nesting spills beyond R12-R15.
    let nested: i64 = a + (b + (c + (d + (e + f))));
    io::println(nested);

    // The live left-hand temporary must survive a call to a function
    // that itself uses the temporary-register allocator.
    let through_call: i64 = 1 + add(20, 21);
    io::println(through_call);

    0
}
