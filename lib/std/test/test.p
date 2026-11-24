// Lightweight assertion helpers.
//
// Import with `use std::test;`. Failed assertions print a message and
// terminate the process with status 1.

use std::io;
use std::os;

@unsafe
pub fn assert_true(condition: bool, message: &str) -> void {
    if !condition {
        io::println(message);
        os::exit(1);
    }
}

@unsafe
pub fn assert_false(condition: bool, message: &str) -> void {
    if condition {
        io::println(message);
        os::exit(1);
    }
}

@unsafe
pub fn assert_eq<T>(actual: T, expected: T, message: &str) -> void {
    if actual != expected {
        io::println(message);
        os::exit(1);
    }
}

@unsafe
pub fn assert_ne<T>(actual: T, expected: T, message: &str) -> void {
    if actual == expected {
        io::println(message);
        os::exit(1);
    }
}
