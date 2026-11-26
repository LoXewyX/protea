use std::arch::asm;

const DEPTH: i64 = 7;
const COUNT: i64 = 8;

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
    assert_eq!(result, 0);
    (ts.tv_sec as u128) * 1_000_000_000 + ts.tv_nsec as u128
}

@inline(never)
fn walk(depth: i64, seed: i64) -> i64 {
    let mut a = seed;
    let mut b = seed ^ 23_130;
    let mut c = seed + 3;
    let mut d = seed * 7;
    let mut index = 0_i64;
    while index < COUNT {
        a = a.wrapping_mul(3).wrapping_add(index ^ (a >> 29));
        b ^= a.wrapping_add(index);
        c = c.wrapping_add(b >> 7);
        d = d.wrapping_mul(5).wrapping_add(c);
        if depth > 0 {
            d = d.wrapping_add(walk(depth - 1, a ^ b));
        }
        index += 1;
    }
    a.wrapping_add(b).wrapping_add(c).wrapping_add(d)
}

fn main() {
    let started = thread_cpu_time_ns();
    let checksum = walk(DEPTH, 1);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
