use std::{array, io};
fn main(args: &str[]) -> error? {
    var values: i64[] = array::new<i64>(2);
    if values == null { ret error("array allocation failed") }

    if !values.push(10) { ret error("push failed") }
    if !values.push(20) { ret error("push failed") }
    if !values.insert(1, 15) { ret error("insert failed") }

    io::{
        print("values = ");
        println(values);
    }
    // [10, 15, 20]
    io::{
        println(values.len());
        println(type(values));
    }
    // i64[]

    io::{
        print("argv = ");
        println(args);
    }
    // [&str[] printer selected from the argument type]

    var duplicate: i64[] = values.clone();
    duplicate[0] = 99;
    io::{
        print("original = ");
        println(values);
        print("clone = ");
        println(duplicate);
    }

    duplicate.free();
    values.free();
}
