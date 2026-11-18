use std::display;
use std::io;
use std::string;

fn main() -> error? {
    let signed: i64 = -42;
    let unsigned: u64 = 0 as u64 - 1;
    let float_value: f64 = 1.5;
    let negative_float: f64 = -2.25;
    let tiny: f64 = 0.0001;
    let large: f64 = 1.0e20;
    let flag: bool = true;
    let letter: char = 'A';
    let owned: String = string::from_str("Protea");

    let signed_text: String = signed.to_string();
    let unsigned_text: String = unsigned.to_string();
    let float_text: String = float_value.to_string();
    let negative_text: String = negative_float.to_string();
    let tiny_text: String = tiny.to_string();
    let large_text: String = large.to_string();
    let flag_text: String = flag.to_string();
    let letter_text: String = letter.to_string();
    let error_text: String = error("boom").to_string();
    let owned_text: String = owned.to_string();
    let borrowed_text: String = "view".to_string();

    io::println(signed_text.as_str());
    io::println(unsigned_text.as_str());
    io::println(float_text.as_str());
    io::println(negative_text.as_str());
    io::println(tiny_text.as_str());
    io::println(large_text.as_str());
    io::println(flag_text.as_str());
    io::println(letter_text.as_str());
    io::println(error_text.as_str());
    io::println(owned_text.as_str());
    io::println(borrowed_text.as_str());
}
