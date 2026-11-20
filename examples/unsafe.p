// std::raw: validate at the boundary, then run the kernel unchecked.
//
// This is the shape Polars uses internally: the public function proves the
// invariant once (here, a range inside the array), and the hot loop reads
// through a raw pointer instead of paying a length check per element.
//
// Build and run:
//   ./proteac.py examples/unsafe.p -O2 -o /tmp/unsafe_example
//   /tmp/unsafe_example

use std::array;
use std::io;
use std::raw as raw;
use std::raw::{UninitBuffer};

// The kernel trusts `start` and `end`: the caller must have checked them.
// `as_ptr()` is hoisted so the loop is a plain load and add; calling a helper
// per element costs more than the bounds check it removes (see
// benchmarks/unsafe/RESULTS.md).
@unsafe
fn sum_range_unchecked(values: &i64[], start: i64, end: i64) -> i64 {
    let pointer: *i64 = values.as_ptr();
    var total: i64 = 0;
    var index: i64 = start;
    while index < end {
        total += pointer[index];
        index += 1;
    }
    ret total;
}

// The safe boundary: validate once, then hand the range to the kernel.
fn sum_range(values: &i64[], start: i64, end: i64) -> (i64, error?) {
    if start < 0 || end < start || end > values.len() {
        ret 0, error("range out of bounds");
    }
    ret sum_range_unchecked(values, start, end), null;
}

// A buffer with no zero-initialization pass: every byte is written here before
// it is read, which is the contract `uninit_buffer_new` requires.
fn fill_and_sum(bytes: i64) -> i64 {
    let buffer: UninitBuffer = raw::uninit_buffer_new(bytes);
    if !raw::uninit_buffer_valid(&buffer) {
        ret -1;
    }
    var index: i64 = 0;
    while index < raw::uninit_buffer_len(&buffer) {
        raw::uninit_buffer_write(&buffer, index, (65 + index) as u8);
        index += 1;
    }
    var total: i64 = 0;
    index = 0;
    while index < raw::uninit_buffer_len(&buffer) {
        total += raw::uninit_buffer_read(&buffer, index) as i64;
        index += 1;
    }
    raw::uninit_buffer_free(buffer);
    ret total;
}

fn main() -> error? {
    var values: i64[] = array::new<i64>(6);
    values.push(4);
    values.push(8);
    values.push(15);
    values.push(16);
    values.push(23);
    values.push(42);

    var sum: i64;
    var err: error?;
    sum, err = sum_range(&values, 2, 5);
    if err != null {
        ret err;
    }
    io::println("sum 2..5: ", sum);

    // The same kernel, now with a range the wrapper refuses. The unchecked
    // reads never run: the boundary check is what makes them sound.
    sum, err = sum_range(&values, 3, 99);
    io::println("out of range rejected: ", err != null);
    io::println("out of range result: ", sum);

    io::println("uninit bytes 5: ", fill_and_sum(5));
    values.free();
    ret null;
}
