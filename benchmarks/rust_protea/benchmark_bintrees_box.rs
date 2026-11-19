use std::arch::asm;

// Reference bintrees row: one Box allocation and one recursive free per node.
// This is the idiomatic owning-pointer implementation, not an arena.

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
    left: Option<Box<Node>>,
    right: Option<Box<Node>>,
}

@inline(always)
fn build(depth: i64) -> Box<Node> {
    if depth == 0 {
        Box::new(Node { left: None, right: None })
    } else {
        Box::new(Node {
            left: Some(build(depth - 1)),
            right: Some(build(depth - 1)),
        })
    }
}

@inline(always)
fn check(node: &Node) -> i64 {
    let mut total = 1_i64;
    if let Some(left) = &node.left {
        total = total.wrapping_add(check(left));
    }
    if let Some(right) = &node.right {
        total = total.wrapping_add(check(right));
    }
    total
}

fn main() {
    let started = thread_cpu_time_ns();
    let mut checksum = 0_i64;
    for _tree in 0..16_i64 {
        let root = build(19);
        checksum = checksum.wrapping_add(check(&root));
        drop(root);
    }
    let elapsed_ns = thread_cpu_time_ns() - started;

    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
