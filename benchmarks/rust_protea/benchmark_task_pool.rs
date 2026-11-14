use std::collections::VecDeque;
use std::sync::{Arc, Condvar, Mutex};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::Instant;

fn main() {
    const TASKS: usize = 1024;
    let workers = 4;
    let shared = Arc::new((Mutex::new((VecDeque::<usize>::new(), false)), Condvar::new()));
    let completed = Arc::new(AtomicUsize::new(0));
    let mut handles = Vec::with_capacity(workers);

    for _ in 0..workers {
        let state = Arc::clone(&shared);
        let done = Arc::clone(&completed);
        handles.push(thread::spawn(move || loop {
            let (lock, wake) = &*state;
            let mut guard = lock.lock().unwrap();
            while guard.0.is_empty() && !guard.1 {
                guard = wake.wait(guard).unwrap();
            }
            if guard.0.is_empty() && guard.1 { break; }
            let _task = guard.0.pop_front().unwrap();
            drop(guard);
            std::hint::black_box(_task);
            done.fetch_add(1, Ordering::Relaxed);
        }));
    }

    let started = Instant::now();
    {
        let (lock, wake) = &*shared;
        let mut guard = lock.lock().unwrap();
        for task in 0..TASKS { guard.0.push_back(task); }
        guard.1 = true;
        wake.notify_all();
    }
    for handle in handles { handle.join().unwrap(); }
    let elapsed = started.elapsed().as_nanos();
    println!("elapsed_ns={}", elapsed);
    println!("checksum={}", completed.load(Ordering::Relaxed));
}
