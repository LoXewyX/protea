// Regex literals compile once and match like JavaScript's /.../.
//
// Build:
//   ./proteac.py examples/regex_literals.p -o /tmp/regex_literals

use std::io;

fn main() {
    io::{
        println(regex::matches(/[0 - 9]+/, "2026"));
        println(regex::matches(/[0 - 9]+/, "20a6"));
    }

    let path: Regex = /[a - z]+/;
    io::println(regex::find(&path, "at /home"));

    // A `/` inside a class does not close the literal.
    let class: Regex = /[a - z/]+/;
    io::println(regex::matches(&class, "a/b"));

    // The handle is cached, so repeated evaluation parses nothing.
    var {checked: i64 = 0, i: i64 = 0};
    while i < 100 {
        let again: Regex = /[0 - 9]+/;
        if regex::matches(&again, "42") {
            checked += 1
        }
        i += 1;
    }
    io::println(checked);

    // Division is untouched.
    io::println(10 / 4);
}
