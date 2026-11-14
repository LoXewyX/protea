use std::arch::asm;

const SPAN: i64 = 10_000_000;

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
fn combine(a: i64, b: i64) -> i64 {
    a.wrapping_mul(17)
        .wrapping_add(b.wrapping_mul(31))
        .wrapping_add(11)
}

#[inline(never)]
fn workload(span: i64) -> i64 {
    let mut total = 0_i64;
    let mut i = 0_i64;
    while i < span {
        total = total.wrapping_add(combine(i, i.wrapping_mul(3).wrapping_add(7)));
        i += 1;
    }
    total
}

fn main() {
    let started = thread_cpu_time_ns();
    let checksum = workload(std::hint::black_box(SPAN));
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
