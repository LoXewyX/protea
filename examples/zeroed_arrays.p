use std::io;

type Buffer = i64[64];

fn main() {
    // A repeat literal evaluates its value once and fills every element.
    var values: Buffer = [0; 64];

    // A fixed array without an initializer is already zero-filled.
    var scratch: Buffer;

    values[0] = 7;
    values[63] = 64;
    scratch[32] = 32;

    io::{
        println(values[0]);
        println(values[32]);
        println(values[63]);
        println(scratch[0]);
        println(scratch[32]);
    }
}
