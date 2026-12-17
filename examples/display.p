use std::{display, io, string};

fn main() -> error? {
    let {
        signed: i64 = -42,
        unsigned: u64 = 0 as u64 - 1,
        float_value: f64 = 1.5,
        negative_float: f64 = -2.25,
        tiny: f64 = 0.0001,
        large: f64 = 1.0e20,
        flag: bool = true,
        letter: char = 'A',
        owned: String = string::from_str("Protea")
    };

    let {
        signed_text: String = signed.to_string(),
        unsigned_text: String = unsigned.to_string(),
        float_text: String = float_value.to_string(),
        negative_text: String = negative_float.to_string(),
        tiny_text: String = tiny.to_string(),
        large_text: String = large.to_string(),
        flag_text: String = flag.to_string(),
        letter_text: String = letter.to_string(),
        error_text: String = error("boom").to_string(),
        owned_text: String = owned.to_string(),
        borrowed_text: String = "view".to_string()
    };

    io::{
        println(signed_text.as_str());
        println(unsigned_text.as_str());
        println(float_text.as_str());
        println(negative_text.as_str());
        println(tiny_text.as_str());
        println(large_text.as_str());
        println(flag_text.as_str());
        println(letter_text.as_str());
        println(error_text.as_str());
        println(owned_text.as_str());
        println(borrowed_text.as_str());
    }
}
