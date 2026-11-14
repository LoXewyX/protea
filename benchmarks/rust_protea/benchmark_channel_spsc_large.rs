use std::sync::mpsc::sync_channel;
use std::thread;
use std::time::Instant;

const VALUES: i64 = 20_000_000;

fn main() {
    let (sender, receiver) = sync_channel::<i64>(64);
    let producer = thread::spawn(move || {
        for i in 0_i64..VALUES {
            sender.send((i * 17) ^ 91).unwrap();
        }
    });
    let started = Instant::now();
    let mut total = 0_i64;
    for _ in 0..VALUES {
        total += receiver.recv().unwrap();
    }
    producer.join().unwrap();
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", total);
}
