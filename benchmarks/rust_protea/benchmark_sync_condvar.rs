use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Instant;

fn main() {
    let turns = 20_000_i64;
    let gate = Arc::new((Mutex::new(false), Condvar::new()));
    let worker_gate = Arc::clone(&gate);
    let worker = thread::spawn(move || {
        let (lock, bell) = &*worker_gate;
        let mut completed = 0_i64;
        for _ in 0..turns {
            let mut ready = lock.lock().unwrap();
            while !*ready {
                ready = bell.wait(ready).unwrap();
            }
            *ready = false;
            completed += 1;
            bell.notify_one();
        }
        completed
    });

    let (lock, bell) = &*gate;
    let mut completed = 0_i64;
    let started = Instant::now();
    for _ in 0..turns {
        let mut ready = lock.lock().unwrap();
        *ready = true;
        bell.notify_one();
        while *ready {
            ready = bell.wait(ready).unwrap();
        }
        completed += 1;
    }
    let checksum = completed + worker.join().unwrap();

    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", checksum);
}
