use std::io as io;
use std::io::{println, print as write};

use "support/math.p"::{double as twice};

fn main() {
    let {
        wide: i64 = 257,
        narrow: i8 = wide as i8,
        unsigned: u8 = narrow as u8,
        ratio: f64 = wide as f64,
        rounded_back: i64 = ratio as i64,
        enabled: bool = rounded_back as bool,
        character: char = 65 as char
    };

    println("twice=", twice(21));
    write("narrow=", narrow as i64, " unsigned=", unsigned);
    io::println(" converted=", rounded_back, " enabled=", enabled, " char=", character);
}
