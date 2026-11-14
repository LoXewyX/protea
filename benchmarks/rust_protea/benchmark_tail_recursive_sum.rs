use std::arch::asm;
use std::hint::black_box;

const LIMIT: i64 = 50_000_000;
const REPETITIONS: i64 = 1_000_000;

#[repr(C)]
struct Timespec { tv_sec: i64, tv_nsec: i64 }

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
            lateout("rcx") _, lateout("r11") _, options(nostack),
        );
    }
    assert_eq!(result, 0);
    (ts.tv_sec as u128) * 1_000_000_000 + ts.tv_nsec as u128
}

#[inline(never)]
fn accumulate(n: i64, total: i64) -> i64 {
    if n <= 0 { total } else { accumulate(n - 1, total.wrapping_add(n)) }
}

fn main() {
    let started = thread_cpu_time_ns();
    let mut checksum = 0_i64;
    for repetition in 0..REPETITIONS {
        let n = black_box(LIMIT + repetition);
        checksum = checksum.wrapping_add(accumulate(n, 0));
    }
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
