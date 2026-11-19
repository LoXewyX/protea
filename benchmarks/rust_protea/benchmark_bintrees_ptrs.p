use std::array;
use std::io;
use std::time;

// Same bintrees shape as benchmark_bintrees.p, but the pool's stable
// addresses are stored directly as child links. Traversal then needs no base
// array, no index scaling, and no separate index bookkeeping. Nodes are 16
// bytes (two pointers) instead of 8 (two i32 indices).

type Node {
    left: *Node,
    right: *Node,
}

@unused var pool: Node[>..<];

@unsafe
@inline(always)
fn build(depth: i64) -> *Node {
    var node: *Node = &raw *pool.push_uninit();
    if depth == 0 {
        node.left = null;
        node.right = null;
        ret node;
    }
    node.left = build(depth - 1);
    node.right = build(depth - 1);
    node
}

// The -O3 tail-recursive-accumulator pass rewrites this right recursion into
// an iterative right spine, halving recursive calls.
@unsafe
@inline(always)
fn check(node: *Node) -> i64 {
    if node == null {
        ret 0;
    }
    ret 1 + check(node.left) + check(node.right);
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
    var tree: i64 = 0;
    while tree < 16 {
        pool.clear();
        var root: *Node = build(19);
        checksum += check(root);
        tree += 1;
    }

    finished, err = time::thread_ns();
    if err != null { ret; }
    io::println(finished - started);
    io::println(checksum);
}
