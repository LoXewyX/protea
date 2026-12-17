use std::io;

fn sum(values: Range < i64>) -> i64 {
    var total: i64 = 0;
    for value in values {
        total += value;
    }
    total
}

fn main() {
    let selected: Range < i64> = 2..=4;
    io::{
        println("type: ", type(selected));
        println("stored range: ", selected.start, "..=", selected.end);
        println("stored sum: ", sum(selected));
    }

    // Range literals can also be passed directly to Protea functions.
    io::println("literal sum: ", sum(1..=5));

    // Range values are mutable when bound with `var`.
    var adjustable: Range < i64> = 10..13;
    adjustable.end = 12;
    adjustable.inclusive = true;
    io::{
        println("adjusted range: ", adjustable.start, "..=", adjustable.end);
        println("adjusted sum: ", sum(adjustable));
    }

    io::println("iteration:");
    for value in selected {
        io::println(value);
    }
}
