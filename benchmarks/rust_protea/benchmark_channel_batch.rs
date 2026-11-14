use std::sync::mpsc::sync_channel;
use std::thread;
use std::time::Instant;

const BATCH: usize = 64;
const VALUES: usize = 200_000;

fn main() {
    let (sender, receiver) = sync_channel::<[i64; BATCH]>(1);
    let producer = thread::spawn(move || {
        let mut base = 0_usize;
        while base < VALUES {
            let mut batch = [0_i64; BATCH];
            for (offset, value) in batch.iter_mut().enumerate() {
                let index = (base + offset) as i64;
                *value = (index * 17) ^ 91;
            }
            sender.send(batch).unwrap();
            base += BATCH;
        }
    });

    let started = Instant::now();
    let mut total = 0_i64;
    for batch in receiver {
        for value in batch {
            total += value;
        }
    }
    producer.join().unwrap();
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", total);
}
