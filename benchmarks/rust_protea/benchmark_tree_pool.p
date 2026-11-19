use std::array;
use std::io;
use std::time;

type Node {
    value: i64,
    left: *Node,
    right: *Node,
}

@unused var pool: Node[>..<];

@unsafe
@inline(always)
fn build(depth: i64, seed: i64) -> *Node {
    var node: *Node = &raw *pool.push_uninit();
    node.value = seed + depth;
    if depth == 0 {
        node.left = null;
        node.right = null;
        ret node;
    }
    node.left = build(depth - 1, seed * 3 + 1);
    node.right = build(depth - 1, seed * 5 + 7);
    node
}

@unsafe
@inline(always)
fn sum(node: *Node) -> i64 {
    if node == null {
        ret 0;
    }
    node.value + sum(node.left) + sum(node.right)
}

@unsafe
fn main() {
    pool = [];

    var started: i64;
    var finished: i64;
    var err: error?;
    started, err = time::thread_ns();
    if err != null { ret; }

    var checksum: i64 = 0;
    var root: *Node = null;
    var round: i64 = 0;
    while round < 800 {
        pool.clear();
        root = build(15, round);
        checksum += sum(root);
        round += 1;
    }

    finished, err = time::thread_ns();
    if err != null { ret; }
    io::println(finished - started);
    io::println(checksum);
}
