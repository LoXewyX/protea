use std::io::{println};
use "c_math.s" {
    extern "C" fn c_add_i32(left: i32, right: i32) -> i32;
}

#[unsafe]
fn main() {
    let result: i32 = c_math::c_add_i32(20, 22);
    println(result);
}
