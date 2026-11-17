use std::array;
use std::string;

fn main() {
    let bytes: u8[] = array::new<u8>(8);
    let byte_ptr: *u8 = bytes.as_ptr();

    let numbers: i64[] = array::new<i64>(4);
    let number_ptr: *i64 = numbers.as_ptr();

    let owned: String = string::from_str("Protea");
    let owned_ptr: *i8 = owned.as_ptr();

    let borrowed: &str = "standard library";
    let borrowed_ptr: *i8 = borrowed.as_ptr();

    // The pointers are borrowed views; keep their owners alive while using them.
    bytes.free();
    numbers.free();
    owned.free();
}
