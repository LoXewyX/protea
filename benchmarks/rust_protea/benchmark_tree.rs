use std::arch::asm;
use std::ptr;

const NODES: usize = 65_535;
static mut LEFT: *mut i64 = ptr::null_mut();
static mut RIGHT: *mut i64 = ptr::null_mut();
static mut VALUE: *mut i64 = ptr::null_mut();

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

#[inline(always)]
unsafe fn build(depth: i64, seed: i64, next: *mut i64) -> i64 {
    let index = *next;
    *next = index + 1;
    *VALUE.add(index as usize) = seed.wrapping_add(depth);
    if depth == 0 {
        *LEFT.add(index as usize) = -1;
        *RIGHT.add(index as usize) = -1;
        return index;
    }
    let left_index = build(depth - 1, seed.wrapping_mul(3).wrapping_add(1), next);
    let right_index = build(depth - 1, seed.wrapping_mul(5).wrapping_add(7), next);
    *LEFT.add(index as usize) = left_index;
    *RIGHT.add(index as usize) = right_index;
    index
}

#[inline(always)]
unsafe fn sum(index: i64) -> i64 {
    if index < 0 {
        return 0;
    }
    let at = index as usize;
    (*VALUE.add(at))
        .wrapping_add(sum(*LEFT.add(at)))
        .wrapping_add(sum(*RIGHT.add(at)))
}

fn main() {
    let mut left = [0_i64; NODES];
    let mut right = [0_i64; NODES];
    let mut value = [0_i64; NODES];
    unsafe {
        LEFT = left.as_mut_ptr();
        RIGHT = right.as_mut_ptr();
        VALUE = value.as_mut_ptr();
    }

    let started = thread_cpu_time_ns();
    let mut checksum = 0_i64;
    for round in 0..800_i64 {
        let mut next = 0_i64;
        let root = unsafe { build(15, round, &mut next) };
        checksum = checksum.wrapping_add(unsafe { sum(root) });
    }
    let elapsed_ns = thread_cpu_time_ns() - started;

    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
