use std::arch::asm;
use std::sync::mpsc::sync_channel;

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

fn main() {
    let (sender, receiver) = sync_channel::<i64>(1);
    let started = thread_cpu_time_ns();
    let mut total = 0_i64;
    for i in 0_i64..200_000_i64 {
        sender.send((i * 17) ^ 91).unwrap();
        total += receiver.recv().unwrap();
    }
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={total}");
}
