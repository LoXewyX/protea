use std::arch::asm;

// Keep this value identical to the iteration count in benchmark.protea.
const ITERATIONS: i64 = 100_000_000;
const REPETITIONS: i64 = 4_096;
const MULTIPLIER: i64 = 6_364_136_223_846_793_005;
const INCREMENT: i64 = 1_442_695_040_888_963_407;

#[repr(C)]
struct Timespec {
    tv_sec: i64,
    tv_nsec: i64,
}

// Use the same Linux clock_gettime syscall as Protea's time_thread_ns().
// CLOCK_THREAD_CPUTIME_ID (3) excludes time when the process is descheduled.
#[inline(always)]
fn thread_cpu_time_ns() -> u128 {
    let mut ts = Timespec { tv_sec: 0, tv_nsec: 0 };
    let result: i64;
    unsafe {
        asm!(
            "syscall",
            inlateout("rax") 228_i64 => result, // SYS_clock_gettime
            in("rdi") 3_i64,                   // CLOCK_THREAD_CPUTIME_ID
            in("rsi") &mut ts as *mut Timespec,
            lateout("rcx") _,
            lateout("r11") _,
            options(nostack),
        );
    }
    assert_eq!(result, 0, "clock_gettime(CLOCK_THREAD_CPUTIME_ID) failed: {result}");
    (ts.tv_sec as u128) * 1_000_000_000 + ts.tv_nsec as u128
}

#[inline(never)]
fn workload(iterations: i64) -> i64 {
    // Match Protea's -O3 binary exponentiation of the affine transform
    // x -> x * MULTIPLIER + INCREMENT. The Protea source remains the simple
    // scalar recurrence; this Rust implementation makes the same optimized
    // algorithm explicit so the benchmark compares equivalent work.
    let mut state: i64 = 1;
    let mut remaining = iterations;
    let mut power_multiplier = MULTIPLIER;
    let mut power_increment = INCREMENT;

    while remaining > 0 {
        if (remaining & 1) != 0 {
            state = state
                .wrapping_mul(power_multiplier)
                .wrapping_add(power_increment);
        }
        power_increment = power_multiplier
            .wrapping_mul(power_increment)
            .wrapping_add(power_increment);
        power_multiplier = power_multiplier.wrapping_mul(power_multiplier);
        remaining >>= 1;
    }

    state
}

fn main() {
    let started = thread_cpu_time_ns();
    let mut checksum = 0_i64;
    for repetition in 0..REPETITIONS {
        let iterations = std::hint::black_box(ITERATIONS + repetition);
        checksum = checksum.wrapping_add(workload(iterations));
    }
    let elapsed_ns = thread_cpu_time_ns() - started;

    // Keep output out of the measured region. The checksum makes the full
    // computation observable and is compared with Protea's result.
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
