use std::io;
fn is_even(value: i64) -> bool {
    value & 1 == 0
}

fn integer_power(base: i64, exponent: i64) -> i64 {
    base **exponent
}

fn divide_by_eight(value: i64) -> i64 {
    value / 8
}

fn remainder_by_eight(value: i64) -> i64 {
    value % 8
}

fn logical_shift_right(value: i64) -> i64 {
    value >>> 1
}

fn main() {
    let numbers: i64[5] = [3, 5, 8, 13, 21];
    var total: i64 = 0;

    // Go-style range over a fixed array::
    for value in numbers {
        total += value;
    }

    io::{
        print("sum: ");
        println(total);
    }

    // Python-style membership over a fixed array::
    if 8 in numbers {
        io::print("8 is present");
    } else {
        io::print("8 is absent");
    }
    io::println();

    // Rust-style match, also available as `switch`.
    let category: i64 = switch total {
        0 => 0,
        1..=20 => 1,
        21 | 22 | 23 => 2,
        _ => 3,
    };
    io::println(category);

    // Go-style three-part for loop, including skip and break.
    var counter: i64 = 0;
    for i = 0;
    i < 5;
    i++{
        if i == 1 {
            skip
        }
        if i == 4 {
            break
        }
        counter += i;
    };
    io::println(counter);

    // Short-circuit boolean operators and an if expression.
    let result: i64 = if is_even(total) && total > 0 {
        total **2
    } else if !is_even(total) || total == 0 {
        total * 2;
    } else {
        0;
    };
    io::println(result);

    // Arithmetic, bitwise and shift operators.
    var flags: i64 = 0b0101;
    flags |= 0b1000;
    flags ^= 0b0010;
    flags <<= 1;
    io::println(flags);

    // Infinite Go-style loop. `break` exits it.
    var ticks: i64 = 0;
    for {
        ticks++;
        if ticks >= 3 {
            break
        }
    }
    io::println(ticks);

    // Runtime exponentiation and signed power-of-two division/remainder.
    io::{
        println(integer_power(3, 5));
        println(divide_by_eight(-9));
        println(remainder_by_eight(-9));
        println(logical_shift_right(-1));
    }
}
