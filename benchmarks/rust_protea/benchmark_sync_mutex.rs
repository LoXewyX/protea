use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Instant;

fn main() {
    let counter = Arc::new(Mutex::new(0_i64));
    let rounds = 50_000_i64;
    let mut handles = Vec::new();
    for _ in 0..4 {
        let counter = Arc::clone(&counter);
        handles.push(thread::spawn(move || {
            for _ in 0..rounds {
                let mut value = counter.lock().unwrap();
                *value += 1;
            }
        }));
    }

    let started = Instant::now();
    for _ in 0..rounds {
        let mut value = counter.lock().unwrap();
        *value += 1;
    }
    for handle in handles {
        handle.join().unwrap();
    }
    let checksum = *counter.lock().unwrap();

    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", checksum);
}
