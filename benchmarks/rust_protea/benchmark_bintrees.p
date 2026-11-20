use std::array;
use std::io;
use std::time;

// Benchmarks Game binary-trees shape: build a complete tree, count its
// nodes recursively, then discard it. Nodes hold only the two child links,
// so the pool element is 8 bytes, matching the Goose bintrees layout.

type Node {
    left: i32,
    right: i32,
}

@unused var pool: Node[>..<];
@unused var nodes_ptr: *Node;

@unsafe
@inline(always)
fn build(depth: i64) -> i32 {
    var node: &mut Node = pool.push_uninit();
    var index: i64 = pool.len() - 1;
    if depth == 0 {
        node.left = -1;
        node.right = -1;
        ret index as i32;
    }
    var left: i32 = build(depth - 1);
    var right: i32 = build(depth - 1);
    node.left = left;
    node.right = right;
    index as i32
}

// The -O3 tail-recursive-accumulator pass turns this right recursion into a
// spine loop, matching LLVM's transformation of the Rust reference version.
@unsafe
@nonnull
@inline(always)
fn check(index: i32, base: *Node) -> i64 {
    if index < 0 {
        ret 0;
    }
    var node: *Node = &raw base[index as i64];
    ret 1 + check(node.left, base) + check(node.right, base);
}

@unsafe
fn main() {
    pool = [];
    nodes_ptr = pool.as_ptr();

    var started: i64;
    var finished: i64;
    var err: error?;
    started, err = time::thread_ns();
    if err != null { ret; }

    var checksum: i64 = 0;
    var tree: i64 = 0;
    while tree < 16 {
        pool.clear();
        var root: i32 = build(19);
        checksum += check(root, nodes_ptr);
        tree += 1;
    }

    finished, err = time::thread_ns();
    if err != null { ret; }
    io::println(finished - started);
    io::println(checksum);
}
