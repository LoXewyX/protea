use std::sync::mpsc::sync_channel;
use std::thread;
use std::time::Instant;

extern "C" {
    fn sched_setaffinity(pid: i32, cpusetsize: usize, mask: *const u64) -> i32;
}

fn pin_cpu(cpu: usize) {
    let mut mask = [0_u64; 16];
    mask[cpu / 64] |= 1_u64 << (cpu % 64);
    // pid=0 pins only the calling Linux thread. Ignore failure so the benchmark
    // remains runnable without taskset; controlled runs must include these CPUs.
    unsafe {
        let _ = sched_setaffinity(0, std::mem::size_of_val(&mask), mask.as_ptr());
    }
}

fn main() {
    let (sender, receiver) = sync_channel::<i64>(64);
    let first_sender = sender.clone();
    let first = thread::spawn(move || {
        pin_cpu(0);
        for i in 0_i64..100_000_i64 {
            first_sender.send((i * 17) ^ 91).unwrap();
        }
    });
    let second_sender = sender.clone();
    let second = thread::spawn(move || {
        pin_cpu(2);
        for i in 0_i64..100_000_i64 {
            second_sender.send((i * 17) ^ 91).unwrap();
        }
    });
    drop(sender);
    pin_cpu(1);
    let started = Instant::now();
    let mut total = 0_i64;
    for _ in 0..200_000 {
        total += receiver.recv().unwrap();
    }
    first.join().unwrap();
    second.join().unwrap();
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={total}");
}
