use std::sync::mpsc::sync_channel;
use std::thread;
use std::time::Instant;

fn main() {
    let (sender, receiver) = sync_channel::<i64>(64);
    let first_sender = sender.clone();
    let first = thread::spawn(move || {
        for i in 0_i64..100_000_i64 {
            first_sender.send((i * 17) ^ 91).unwrap();
        }
    });
    let second_sender = sender.clone();
    let second = thread::spawn(move || {
        for i in 0_i64..100_000_i64 {
            second_sender.send((i * 17) ^ 91).unwrap();
        }
    });
    drop(sender);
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
