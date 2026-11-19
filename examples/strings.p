use std::io::{println};
use std::string;

fn main() {
    var name: &str = "Protea";
    var message: i8[] = "hello {}, version {}".fmt(name, 1);
    println(message);

    var builder: i8[] = string::new(0);
    builder.append_str("built ");
    builder.append_i64(42);
    builder.append_char('!');
    println(builder);

    // Direct formatting streams into io's output buffer without a temporary string.
    println("streamed {}".fmt(true));
}
