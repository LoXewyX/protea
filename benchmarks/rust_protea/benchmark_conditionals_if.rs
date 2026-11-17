use std::arch::asm;

const SPAN: i64 = 20_000_000;
const SEED: i64 = 88_172_645_463_325_252;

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
    assert_eq!(result, 0);
    (ts.tv_sec as u128) * 1_000_000_000 + ts.tv_nsec as u128
}

#[inline(never)]
fn workload(span: i64, seed: i64) -> i64 {
    let mut state = seed;
    let mut total = 0_i64;
    let mut i = 0_i64;
    while i < span {
        state ^= state << 13;
        state ^= ((state as u64) >> 7) as i64;
        state ^= state << 17;
        let pick = state & 7;
        let delta = if pick == 0 {
            3
        } else if pick == 1 {
            -5
        } else if pick == 2 {
            state >> 3
        } else if pick == 3 {
            -(state & 1023)
        } else if pick == 4 {
            state << 1
        } else if pick == 5 {
            11
        } else if pick == 6 {
            -13
        } else {
            7
        };
        total = total.wrapping_mul(3).wrapping_add(delta ^ (total >> 29));
        i += 1;
    }
    total
}

fn main() {
    let started = thread_cpu_time_ns();
    let checksum = workload(std::hint::black_box(SPAN), std::hint::black_box(SEED));
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
