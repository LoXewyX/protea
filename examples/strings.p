use std::io::{println};
use std::fmt;
use std::string;

fn main() {
    var name: &str = "Protea";
    var message: i8[] = string::format("hello {}, version {}", name, 1);
    println(message);

    var builder: i8[] = string::new(0);
    builder.append_str("built ");
    builder.append_i64(42);
    builder.append_char('!');
    println(builder);

    // Direct formatting streams into io's output buffer without a temporary string.
    println(fmt::format("streamed {}", true));
}
