use std::sync::mpsc::sync_channel;
use std::thread;
use std::time::Instant;

fn main() {
    let (sender, receiver) = sync_channel::<i64>(4096);
    let producer = thread::spawn(move || {
        for i in 0_i64..200_000_i64 {
            sender.send((i * 17) ^ 91).unwrap();
        }
    });
    let started = Instant::now();
    let mut total = 0_i64;
    for _ in 0..200_000 {
        total += receiver.recv().unwrap();
    }
    producer.join().unwrap();
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", total);
}
