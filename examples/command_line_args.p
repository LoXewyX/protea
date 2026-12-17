// The argv slice includes the executable path at index 0, like Go and Rust.
use std::io;
fn main(args: &str[]) {
    io::{
        println("argument slice type:");
        println(type(args));
        println("argument count:");
        println(len(args));
    }

    io::println("arguments:");
    for argument in args {
        io::println(argument);
    }

    if len(args) > 1 {
        io::{
            println("first user argument:");
            println(args[1]);
        }
    }
}
