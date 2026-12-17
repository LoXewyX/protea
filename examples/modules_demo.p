use std::io;

use "modules/json.p";
use "modules/math.p";

// A root-level parse can coexist with math::parse and json::parse.
fn parse(value: i64) -> i64 {
    value + 100
}

fn main() {
    io::{
        println("math::parse(5) = ", math::parse(5));
        println("json::parse(5) = ", json::parse(5));
        println("parse(5) = ", parse(5));
    }
}
