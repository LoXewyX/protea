use std::io as io;
use std::io::{println, print as write};
use "support/math.p"::{double as twice};

fn main() {
    let wide: i64 = 257;
    let narrow: i8 = wide as i8;
    let unsigned: u8 = narrow as u8;
    let ratio: f64 = wide as f64;
    let rounded_back: i64 = ratio as i64;
    let enabled: bool = rounded_back as bool;
    let character: char = 65 as char;

    println("twice=", twice(21));
    write("narrow=", narrow as i64, " unsigned=", unsigned);
    io::println(" converted=", rounded_back, " enabled=", enabled, " char=", character);
}
