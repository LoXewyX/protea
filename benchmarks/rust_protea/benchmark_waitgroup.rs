use std::sync::{Arc, Barrier};
use std::thread;
use std::time::Instant;

fn main() {
    let started = Instant::now();
    let mut completed = 0_i64;
    for _ in 0..128 {
        let barrier = Arc::new(Barrier::new(5));
        let mut workers = Vec::with_capacity(4);
        for _ in 0..4 {
            let worker_barrier = Arc::clone(&barrier);
            workers.push(thread::spawn(move || { worker_barrier.wait(); }));
        }
        barrier.wait();
        for worker in workers {
            worker.join().unwrap();
            completed += 1;
        }
    }
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", completed);
}
