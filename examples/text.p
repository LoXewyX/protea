use std::io;
fn identity(text: &str) -> &str {
    text
}

fn main() {
    let greeting: &str = "Hello, ";
    let target: &str = identity("Protea!");

    io::print(greeting);
    io::print(target);
    io::print(" ");
    io::print("λ");
    io::println();

    io::print('λ');
    io::print(' ');
    io::print('✓');
    io::print(' ');
    io::print('\U0001F600');
    io::println();

    let letters: char[3] = ['P', 'E', 'B'];
    io::print(letters[0]);
    io::print(letters[1]);
    io::print(letters[2]);
    io::println();

    io::println(123456789);
    0
}
