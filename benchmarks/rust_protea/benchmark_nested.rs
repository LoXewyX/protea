use std::arch::asm;

const OUTER: i64 = 3_000;
const INNER: i64 = 2_000;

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
fn workload(outer_bound: i64, inner_bound: i64) -> i64 {
    let mut total = 0_i64;
    let mut outer = 0_i64;
    while outer < outer_bound {
        let mut inner = 0_i64;
        while inner < inner_bound {
            total = total.wrapping_add(
                (outer.wrapping_mul(31).wrapping_add(inner.wrapping_mul(17)))
                    ^ (inner << 3),
            );
            inner += 1;
        }
        outer += 1;
    }
    total
}

fn main() {
    let low_iterations = std::env::args().nth(1).as_deref() == Some("--low");
    let (outer_bound, inner_bound) = if low_iterations {
        (100_i64, 100_i64)
    } else {
        (OUTER, INNER)
    };
    let started = thread_cpu_time_ns();
    let checksum = workload(outer_bound, inner_bound);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
