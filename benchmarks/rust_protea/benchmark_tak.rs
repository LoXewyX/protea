use std::arch::asm;
use std::hint::black_box;

const X: i64 = 30;
const Y: i64 = 22;
const Z: i64 = 11;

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

// Three recursive calls per node followed by a tail call. The arguments are
// opaque so LLVM cannot specialize the recursion away.
@inline(never)
fn tak(x: i64, y: i64, z: i64) -> i64 {
    if y >= x {
        return z;
    }
    tak(
        tak(x - 1, y, z),
        tak(y - 1, z, x),
        tak(z - 1, x, y),
    )
}

fn main() {
    let x = black_box(X);
    let y = black_box(Y);
    let z = black_box(Z);
    let started = thread_cpu_time_ns();
    let checksum = tak(x, y, z);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
