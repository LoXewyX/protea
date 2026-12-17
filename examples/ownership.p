use std::{array, io};

fn consume(values: i64[]) -> i64 {
    // `values` owns this handle and is released when the function returns.
    values.len()
}

fn inspect(values: &i64[]) -> i64 {
    len(*values)
}

fn append(values: &mut i64[]) {
    (*values).push(42);
}

fn main() {
    var values: i64[] = array::new<i64>(2);
    values.push(7);

    let before = inspect(&values);
    append(&mut values);

    let owned: i64[] = values;
    // Move; `values` is no longer usable.
    let copy: i64[] = owned.clone();
    // Explicit independent copy.
    let length = consume(owned);
    // Move ownership into consume().

    io::println("before=", before, " length=", length, " cloned=", copy.len());
    // `copy` is automatically freed at function exit.
}
