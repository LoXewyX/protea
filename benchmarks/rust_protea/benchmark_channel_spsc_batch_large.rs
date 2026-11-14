use std::sync::mpsc::sync_channel;
use std::thread;
use std::time::Instant;

const BATCHES: usize = 312_500;
const BATCH: [i64; 64] = [
    91, 74, 121, 104, 31, 14, 61, 44, 211, 194, 241, 224, 151, 134, 181, 164,
    331, 378, 361, 280, 271, 318, 301, 476, 451, 498, 481, 400, 391, 438, 421, 596,
    635, 618, 537, 520, 575, 558, 733, 716, 755, 738, 657, 640, 695, 678, 853, 836,
    875, 794, 777, 824, 815, 990, 973, 1020, 995, 914, 897, 944, 935, 1110, 1093, 1140,
];

fn main() {
    // Four batches buffered, i.e. 256 values: the same capacity as the Protea
    // ring (spsc_new(256)) so neither side is throttled by a one-batch buffer.
    let (sender, receiver) = sync_channel::<[i64; 64]>(4);
    let producer = thread::spawn(move || {
        for _ in 0..BATCHES {
            sender.send(BATCH).unwrap();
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
