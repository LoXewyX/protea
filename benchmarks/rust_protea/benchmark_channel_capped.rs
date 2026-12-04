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
    // remains runnable without taskset.
    unsafe {
        let _ = sched_setaffinity(0, std::mem::size_of_val(&mask), mask.as_ptr());
    }
}

fn main() {
    let (sender, receiver) = sync_channel::<i64>(512);
    let producer = thread::spawn(move || {
        pin_cpu(2);
        for i in 0_i64..200_000_i64 {
            sender.send((i * 17) ^ 91).unwrap();
        }
    });
    pin_cpu(0);
    let started = Instant::now();
    let mut total = 0_i64;
    for _ in 0..200_000 {
        total += receiver.recv().unwrap();
    }
    producer.join().unwrap();
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", total);
}
