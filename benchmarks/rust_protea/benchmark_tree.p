use std::io;
use std::time;

@unused var left_ptr: *i64;
@unused var right_ptr: *i64;
@unused var value_ptr: *i64;

@unsafe
@inline(always)
fn build(depth: i64, seed: i64, next: *i64) -> i64 {
    var index: i64 = *next;
    *next = index + 1;
    value_ptr[index] = seed + depth;
    if depth == 0 {
        left_ptr[index] = -1;
        right_ptr[index] = -1;
        ret index;
    }
    var left_index: i64 = build(depth - 1, seed * 3 + 1, next);
    var right_index: i64 = build(depth - 1, seed * 5 + 7, next);
    left_ptr[index] = left_index;
    right_ptr[index] = right_index;
    index
}

@unsafe
@inline(always)
fn sum(index: i64) -> i64 {
    if index < 0 {
        ret 0;
    }
    ret value_ptr[index] + sum(left_ptr[index]) + sum(right_ptr[index]);
}

@unsafe
fn main() {
    @uninit var left: i64[65535];
    @uninit var right: i64[65535];
    @uninit var value: i64[65535];
    left_ptr = &raw left[0];
    right_ptr = &raw right[0];
    value_ptr = &raw value[0];

    var started: i64;
    var finished: i64;
    var err: error?;
    started, err = time::thread_ns();
    if err != null { ret; }

    var checksum: i64 = 0;
    var next: i64 = 0;
    var root: i64 = 0;
    var round: i64 = 0;
    while round < 800 {
        next = 0;
        root = build(15, round, &raw next);
        checksum += sum(root);
        round += 1;
    }

    finished, err = time::thread_ns();
    if err != null { ret; }
    io::println(finished - started);
    io::println(checksum);
}
