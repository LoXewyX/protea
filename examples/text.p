use std::io;
fn identity(text: &str) -> &str {
    text
}

fn main() {
    let {greeting: &str = "Hello, ", target: &str = identity("Protea!")};

    io::{
        print(greeting);
        print(target);
        print(" ");
        print("λ");
        println();
    }

    io::{
        print('λ');
        print(' ');
        print('✓');
        print(' ');
        print('\U0001F600');
        println();
    }

    let letters: char[3] = ['P', 'E', 'B'];
    io::{
        print(letters[0]);
        print(letters[1]);
        print(letters[2]);
        println();
    }

    io::println(123456789);
}
