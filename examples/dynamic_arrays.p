use std::{array, io};
fn main() -> error? {
    // A dynamic array grows automatically when capacity is exhausted.
    var numbers: i64[] = array::new<i64>(1);
    if numbers == null {
        ret error("array allocation failed")
    }

    if !numbers.push(10) { ret error("array push failed") }
    if !numbers.push(20) { ret error("array push failed") }
    if !numbers.insert(1, 15) { ret error("array insert failed") }

    // Indexed mutation requires a mutable `var` binding.
    numbers[0] = 5;
    var set_error: error? = numbers.set(2, 25);
    if set_error != null { ret set_error }

    io::println("values:");
    for value in numbers {
        io::println(value);
    }
    io::{
        print("length = ");
        println(numbers.len());
        print("capacity = ");
        println(numbers.capacity());
        print("element type = ");
        println(type(numbers));
        println(numbers.contains(25));
    }

    var {second: i64 = 0, get_error: error? = null};
    second, get_error = numbers.get(1);
    if get_error != null { ret get_error }
    io::{
        print("index 1 = ");
        println(second);
    }

    var {removed: i64 = 0, remove_error: error? = null};
    removed, remove_error = numbers.remove(1);
    if remove_error != null { ret remove_error }
    io::{
        print("removed = ");
        println(removed);
    }

    var {last: i64 = 0, pop_error: error? = null};
    last, pop_error = numbers.pop();
    if pop_error != null { ret pop_error }
    io::{
        print("popped = ");
        println(last);
    }

    // Cloning creates independent storage rather than a second alias.
    var duplicate: i64[] = numbers.clone();
    duplicate[0] = 99;
    io::{
        print("original after clone = ");
        println(numbers[0]);
        print("mutable copy = ");
        println(duplicate[0]);
    }
    duplicate.free();

    // `let` makes the array binding immutable.
    let snapshot: i64[] = numbers.clone();
    io::{
        print("snapshot type = ");
        println(type(snapshot));
        print("snapshot length = ");
        println(snapshot.len());
    }
    snapshot.free();
    // release the independent read-only allocation

    numbers.clear();
    io::println(numbers.len());
    numbers.free();
}
