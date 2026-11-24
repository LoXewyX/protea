use std::arch::asm;
use std::collections::HashMap;

const ENTITIES: i64 = 512;
const ROUNDS: i64 = 20_000;

@repr(C)
struct Timespec { tv_sec: i64, tv_nsec: i64 }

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
            lateout("rcx") _, lateout("r11") _, options(nostack),
        );
    }
    assert_eq!(result, 0);
    (ts.tv_sec as u128) * 1_000_000_000 + ts.tv_nsec as u128
}

@inline(never)
fn workload(rounds: i64) -> i64 {
    let mut entities: HashMap<i64, i64> = HashMap::with_capacity(ENTITIES as usize);
    let mut total = 0_i64;

    for round in 0_i64..rounds {
        for i in 0_i64..ENTITIES {
            let value = ((i * 131 + round) % 65521) ^ 0x5f5f;
            entities.insert(i, value);
        }
        for i in 0_i64..ENTITIES {
            if let Some(value) = entities.get(&i) {
                total = total.wrapping_add(value ^ round);
            }
        }
        entities.clear();
    }
    total
}

fn main() {
    let started = thread_cpu_time_ns();
    let checksum = workload(ROUNDS);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
