use std::arch::asm;
use std::hint::black_box;

const M: i64 = 3;
const N: i64 = 10;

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

@inline(never)
fn ackermann(m: i64, n: i64) -> i64 {
    if m == 0 {
        return n + 1;
    }
    if n == 0 {
        return ackermann(m - 1, 1);
    }
    ackermann(m - 1, ackermann(m, n - 1))
}

fn main() {
    let m = black_box(M);
    let n = black_box(N);
    let started = thread_cpu_time_ns();
    let checksum = ackermann(m, n);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
