use std::arch::asm;

const COUNT: usize = 1024;
const REPEATS: i64 = 100_000;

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
fn workload(values: &[i64; COUNT], repeats: i64) -> i64 {
    let mut total = 0_i64;
    let mut repeat = 0_i64;
    while repeat < repeats {
        let mut index = 0usize;
        while index < COUNT {
            total = total
                .wrapping_mul(3)
                .wrapping_add(values[index] ^ (total >> 29));
            index += 1;
        }
        repeat += 1;
    }
    total
}

fn main() {
    let mut values = [0_i64; COUNT];
    for (index, value) in values.iter_mut().enumerate() {
        *value = index as i64 * 7 - 3;
    }
    let started = thread_cpu_time_ns();
    let checksum = workload(&values, std::hint::black_box(REPEATS));
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
