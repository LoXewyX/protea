use std::thread;
use std::time::Instant;

fn main() {
    let started = Instant::now();
    let mut completed = 0_i64;
    for round in 0_i64..256_i64 {
        let first = thread::spawn(move || { std::hint::black_box(round); });
        let second = thread::spawn(move || { std::hint::black_box(round + 1); });
        let third = thread::spawn(move || { std::hint::black_box(round + 2); });
        let fourth = thread::spawn(move || { std::hint::black_box(round + 3); });
        first.join().unwrap(); completed += 1;
        second.join().unwrap(); completed += 1;
        third.join().unwrap(); completed += 1;
        fourth.join().unwrap(); completed += 1;
    }
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", completed);
}
