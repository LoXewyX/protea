use std::hint::spin_loop;
use std::sync::mpsc::{sync_channel, TryRecvError, TrySendError};
use std::thread;
use std::time::Instant;

const COUNT: i64 = 200_000;

fn main() {
    let (sender, receiver) = sync_channel::<i64>(64);
    let producer = thread::spawn(move || {
        for i in 0_i64..COUNT {
            let mut value = (i * 17) ^ 91;
            loop {
                match sender.try_send(value) {
                    Ok(()) => break,
                    Err(TrySendError::Full(returned)) => {
                        value = returned;
                        spin_loop();
                    }
                    Err(TrySendError::Disconnected(_)) => return,
                }
            }
        }
    });

    let started = Instant::now();
    let mut total = 0_i64;
    for _ in 0..COUNT {
        loop {
            match receiver.try_recv() {
                Ok(value) => {
                    total += value;
                    break;
                }
                Err(TryRecvError::Empty) => spin_loop(),
                Err(TryRecvError::Disconnected) => return,
            }
        }
    }
    producer.join().unwrap();
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", total);
}
