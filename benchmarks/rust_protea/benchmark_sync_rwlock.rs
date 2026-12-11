use std::sync::{Arc, RwLock};
use std::thread;
use std::time::Instant;

fn main() {
    let lock = Arc::new(RwLock::new(1_i64));
    let rounds = 100_000_i64;
    let mut handles = Vec::new();
    for _ in 0..3 {
        let lock = Arc::clone(&lock);
        handles.push(thread::spawn(move || {
            let mut total = 0_i64;
            for _ in 0..rounds {
                total += *lock.read().unwrap();
            }
            total
        }));
    }

    let started = Instant::now();
    let mut checksum = 0_i64;
    for _ in 0..rounds {
        checksum += *lock.read().unwrap();
    }
    for handle in handles {
        checksum += handle.join().unwrap();
    }

    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", checksum);
}
