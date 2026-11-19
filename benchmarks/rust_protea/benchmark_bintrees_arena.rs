use std::arch::asm;

// Reference bintrees row: a Vec arena reused across trees, with i32 indices.
// Nodes are 8 bytes, matching the Protea pool and the Goose pool layout.

const NODES: usize = (1_usize << 20) - 1;

@repr(C)
struct Timespec {
    tv_sec: i64,
    tv_nsec: i64,
}

@inline(always)
fn thread_cpu_time_ns() -> u128 {
    let mut ts = Timespec { tv_sec: 0, tv_nsec: 0 };
    let result: i64;
    unsafe {
        asm!(
            "syscall",
            inlateout("rax") 228_i64 => result,
            in("rdi") 3_i64,
            in("rsi") &mut ts as *mut Timespec,
            lateout("rcx") _,
            lateout("r11") _,
            options(nostack),
        );
    }
    assert_eq!(result, 0, "clock_gettime(CLOCK_THREAD_CPUTIME_ID) failed: {result}");
    (ts.tv_sec as u128) * 1_000_000_000 + ts.tv_nsec as u128
}

struct Node {
    left: i32,
    right: i32,
}

@inline(always)
fn build(depth: i64, arena: &mut Vec<Node>) -> i32 {
    let index = arena.len() as i32;
    arena.push(Node { left: -1, right: -1 });
    if depth == 0 {
        return index;
    }
    let left = build(depth - 1, arena);
    let right = build(depth - 1, arena);
    let node = &mut arena[index as usize];
    node.left = left;
    node.right = right;
    index
}

@inline(always)
fn check(arena: &[Node], index: i32) -> i64 {
    if index < 0 {
        return 0;
    }
    let node = &arena[index as usize];
    1_i64
        .wrapping_add(check(arena, node.left))
        .wrapping_add(check(arena, node.right))
}

fn main() {
    let mut arena: Vec<Node> = Vec::with_capacity(NODES);

    let started = thread_cpu_time_ns();
    let mut checksum = 0_i64;
    for _tree in 0..16_i64 {
        arena.clear();
        let root = build(19, &mut arena);
        checksum = checksum.wrapping_add(check(&arena, root));
    }
    let elapsed_ns = thread_cpu_time_ns() - started;

    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
