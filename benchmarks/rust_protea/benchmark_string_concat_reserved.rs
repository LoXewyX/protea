use std::arch::asm;

const APPENDS: usize = 200_000;
const CAPACITY: usize = APPENDS * 8;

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

fn main() {
    let mut value = String::with_capacity(CAPACITY);
    let started = thread_cpu_time_ns();
    for _ in 0..APPENDS {
        value.push_str("Protea!!");
    }
    let elapsed_ns = thread_cpu_time_ns() - started;
    let checksum = (value.len() as i64) * 17
        + i64::from(value.as_bytes()[0])
        + i64::from(value.as_bytes()[value.len() - 1]);
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
