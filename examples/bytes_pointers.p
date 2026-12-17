use std::io;

@unsafe
fn main() {
    var {bytes: u8[3] = [65, 66, 67], byte_ptr: *u8 = &raw bytes[1]};
    *byte_ptr = 90;
    io::println(bytes[1]);

    var {letter: char = 'A', letter_ptr: *char = &raw letter};
    *letter_ptr = '\u03bb';
    io::{
        print(letter);
        println();
    }
}
