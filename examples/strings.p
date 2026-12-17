use std::{io::println, string};

fn main() {
    var {name: &str = "Protea", message: i8[] = "hello {}, version {}".fmt(name, 1)};
    println(message);

    var builder: i8[] = string::new(0);
    builder.{
        append_str("built ");
        append_i64(42);
        append_char('!');
    }
    println(builder);

    // Direct formatting streams into io's output buffer without a temporary string.
    println("streamed {}".fmt(true));
}
