use std::io;
fn count_bits(value: i64) -> i64 {
    popcount(value)
}

fn count_leading_zeros(value: i64) -> i64 {
    leading_zeros(value)
}

fn count_trailing_zeros(value: i64) -> i64 {
    trailing_zeros(value)
}

fn shifted(value: i64, amount: i64) -> i64 {
    value << amount
}

fn divide_eight(value: i64) -> i64 {
    value / 8
}

fn remainder_eight(value: i64) -> i64 {
    value % 8
}

fn main() {
    var middle: i64 = 2;
    if 3 > middle > 1 {
        io::println(1);
    } else {
        io::println(0);
    }

    // These wrappers keep the input dynamic at higher optimization levels.
    io::{
        println(count_bits(-1));
        println(count_leading_zeros(1));
        println(count_trailing_zeros(8));
    }

    // BMI2 is used only if CPUID reports it; otherwise SHL is used.
    io::println(shifted(8, 3));

    // Signed division and remainder preserve truncation-toward-zero semantics.
    io::{
        println(divide_eight(-9));
        println(remainder_eight(-9));
    }
}
