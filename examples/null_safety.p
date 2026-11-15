use std::io;

#[unsafe]
fn main() {
    var value: i64 = 42;
    var maybe: *i64 = null;

    if maybe == null {
        io::println(0);
    }

    maybe = &raw value;
    if maybe != null {
        *maybe = 99;
        io::println(*maybe);
    }

    assert(value == 99);
    0
}
