use std::arch::asm;
use std::hint::black_box;

const SPAN: i64 = 5_000_000;
const MULTIPLIER: i64 = 6_364_136_223_846_793_005;
const INCREMENT: i64 = 1_442_695_040_888_963_407;

#[repr(C)]
struct Timespec {
    tv_sec: i64,
    tv_nsec: i64,
}

#[inline(always)]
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

#[inline(never)]
fn workload(span: i64, multiplier: i64, increment: i64) -> i64 {
    let mut total = 0_i64;
    let mut state = 1_i64;
    let mut i = 0_i64;
    while i < span {
        let mixed_a = state.wrapping_mul(multiplier).wrapping_add(increment);
        let mixed_b = state.wrapping_mul(multiplier).wrapping_add(increment);
        let weighted = mixed_a.wrapping_mul(i.wrapping_add(1));
        total = total
            .wrapping_add(weighted)
            .wrapping_add(mixed_b ^ i.wrapping_add(2));
        state = state.wrapping_mul(7).wrapping_add(i).wrapping_add(3);
        i += 1;
    }
    total
}

fn main() {
    let (span, multiplier, increment) = black_box((SPAN, MULTIPLIER, INCREMENT));
    let started = thread_cpu_time_ns();
    let checksum = workload(span, multiplier, increment);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
