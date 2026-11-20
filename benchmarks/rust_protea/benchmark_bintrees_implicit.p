use std::array;
use std::io;
use std::time;

// Binary-trees with an implicit level-order layout: the complete tree of depth
// 19 lives in one flat buffer and the children of node `i` are the computed
// indices `2*i+1` and `2*i+2`, so no links are stored at all. The traversal
// reads one value per node without chasing a dependent pointer load, and the
// buffer base travels in a register instead of being reloaded from a global.
// This bounds what the linked layouts in benchmark_bintrees.p can reach on the
// same machine; it has no Rust counterpart and is not a language comparison.

@unused var value: i64[>..<];

@unsafe
@inline(always)
fn build(base: *i64, depth: i64, index: i64) {
    base[index] = 1;
    if depth == 0 {
        ret;
    }
    build(base, depth - 1, 2 * index + 1);
    build(base, depth - 1, 2 * index + 2);
}

@unsafe
@inline(always)
fn check(base: *i64, depth: i64, index: i64) -> i64 {
    if depth == 0 {
        ret base[index];
    }
    ret base[index] + check(base, depth - 1, 2 * index + 1) + check(base, depth - 1, 2 * index + 2);
}

@unsafe
fn main() {
    value = array::new<i64>(1048575);
    var base: *i64 = value.as_ptr();

    var started: i64;
    var finished: i64;
    var err: error?;
    started, err = time::thread_ns();
    if err != null { ret; }

    var checksum: i64 = 0;
    var tree: i64 = 0;
    while tree < 16 {
        build(base, 19, 0);
        checksum += check(base, 19, 0);
        tree += 1;
    }

    finished, err = time::thread_ns();
    if err != null { ret; }
    io::println(finished - started);
    io::println(checksum);
    if checksum != 16777200 {
        io::println("checksum mismatch");
    }
}
