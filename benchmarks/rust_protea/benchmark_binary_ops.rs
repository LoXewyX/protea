use std::arch::asm;

const SPAN: i64 = 20_000_000;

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
fn workload(span: i64) -> i64 {
    let mut total = 0_i64;
    let mut i = 0_i64;
    while i < span {
        if (i % 2) == 0 {
            total = total.wrapping_add(i);
        } else {
            total = total.wrapping_sub(i);
        }
        total ^= (i & 0x5555_5555) | (i >> 3);
        total = total.wrapping_add((i ^ (i >> 1)) & 7);
        total = total.wrapping_add((i ^ 1) & 1);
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