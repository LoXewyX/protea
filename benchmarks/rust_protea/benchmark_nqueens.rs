use std::arch::asm;
use std::hint::black_box;

const N: i64 = 14;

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
fn solve(n: i64, row: i64, cols: i64, diag1: i64, diag2: i64) -> i64 {
    if row == n {
        return 1;
    }
    let mask = (1_i64 << n) - 1;
    let mut available = mask ^ ((cols | diag1 | diag2) & mask);
    let mut count = 0_i64;
    while available != 0 {
        let bit = available & (0 - available);
        available ^= bit;
        count = count.wrapping_add(solve(
            n,
            row + 1,
            cols | bit,
            (diag1 | bit) << 1,
            (diag2 | bit) >> 1,
        ));
    }
    count
}

fn main() {
    let n = black_box(N);
    let started = thread_cpu_time_ns();
    let checksum = solve(n, 0, 0, 0, 0);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
