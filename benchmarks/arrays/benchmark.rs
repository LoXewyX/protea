// Rust side of the fixed-array, dynamic-array and hash-set comparison in this
// directory.
//
// Same phases as `benchmark.p` and `benchmark.c`, on the same values (0..N-1)
// and the same decimal keys. The fixed array is a stack `[i64; 10000]`, the
// dynamic one is a `Vec<i64>` reserved with `with_capacity`, and the set is
// the standard `HashSet` with the FNV hasher the other sides use.
//
// Keys are formatted into a reused `String` inside the timed region, like the
// other two sides, but each insertion still clones a `String`: the C table and
// `std::hashset` copy the bytes into their own storage instead.
//
// Array rows are printed in picoseconds per element; hash-set rows are
// nanoseconds per operation.
//
// Build and run:
//   rustc -O -o /tmp/arrays_rs benchmarks/arrays/benchmark.rs
//   taskset -c 0 /tmp/arrays_rs

use std::collections::HashSet;
use std::hash::{BuildHasherDefault, Hasher};
use std::time::Instant;

#[derive(Default)]
struct Fnv(u64);

impl Hasher for Fnv {
    fn finish(&self) -> u64 {
        self.0
    }

    fn write(&mut self, bytes: &[u8]) {
        let mut hash = if self.0 == 0 {
            14695981039346656037
        } else {
            self.0
        };
        for byte in bytes {
            hash ^= *byte as u64;
            hash = hash.wrapping_mul(1099511628211);
        }
        self.0 = hash;
    }
}

fn clock_bias_ns() -> u128 {
    let mut total: u128 = 0;
    for _ in 0..20000 {
        let started = Instant::now();
        total += started.elapsed().as_nanos();
    }
    total / 20000
}

fn elapsed(started: Instant, bias: u128) -> u128 {
    started.elapsed().as_nanos().saturating_sub(bias)
}

fn format_key(buffer: &mut String, value: i64) {
    buffer.clear();
    if value == 0 {
        buffer.push('0');
        return;
    }
    let mut digits = [0u8; 24];
    let mut count = 0;
    let mut rest = value;
    while rest > 0 {
        digits[count] = b'0' + (rest % 10) as u8;
        rest /= 10;
        count += 1;
    }
    for index in (0..count).rev() {
        buffer.push(digits[index] as char);
    }
}

// Cost of building the decimal keys alone.
fn key_phase(n: i64, rounds: i64, bias: u128) {
    let mut key = String::with_capacity(16);
    let mut total_ns: u128 = 0;
    let mut sink: i64 = 0;
    for _ in 0..rounds {
        let started = Instant::now();
        for index in 0..n {
            format_key(&mut key, index);
            sink += key.len() as i64;
        }
        total_ns += elapsed(started, bias);
    }
    println!(
        "keys {}: format {} ns/op, sink {}",
        n,
        total_ns / ((rounds * n) as u128),
        sink
    );
}

// The loop bounds are literals, like the Protea and C sides: a compile-time
// trip count is what lets each compiler keep the counter in a register and
// hoist what it can out of the loop.
macro_rules! fixed_phases {
    ($name:ident, $n:expr) => {
        fn $name(rounds: i64, bias: u128) {
            let mut fill_ns: u128 = 0;
            let mut sum_ns: u128 = 0;
            let mut stride_ns: u128 = 0;
            let mut write_ns: u128 = 0;
            let mut checksum: i64 = 0;

            for _ in 0..rounds {
                let mut values = [0i64; 10000];

                let started = Instant::now();
                for index in 0..$n {
                    values[index as usize] = index;
                }
                fill_ns += elapsed(started, bias);

                let mut total: i64 = 0;
                let started = Instant::now();
                for index in 0..$n {
                    total += values[index as usize];
                }
                sum_ns += elapsed(started, bias);
                checksum += total;

                let mut strided: i64 = 0;
                let started = Instant::now();
                let mut index = 0;
                while index < $n {
                    strided += values[index as usize];
                    index += 7;
                }
                stride_ns += elapsed(started, bias);
                checksum += strided;

                let started = Instant::now();
                for index in 0..$n {
                    values[index as usize] = index + 1;
                }
                write_ns += elapsed(started, bias);

                for value in values.iter().take($n as usize) {
                    checksum += *value;
                }
            }

            let operations = (rounds * $n) as u128;
            println!(
                "fixed {}: fill {} ps/op, sum {} ps/op, stride {} ps/op, write {} ps/op",
                $n,
                fill_ns * 1000 / operations,
                sum_ns * 1000 / operations,
                stride_ns * 1000 / operations,
                write_ns * 1000 / operations
            );
            println!("fixed checksum {}", checksum);
        }
    };
}

fixed_phases!(fixed_1000, 1000);
fixed_phases!(fixed_10000, 10000);

macro_rules! dynamic_phases {
    ($name:ident, $n:expr) => {
        fn $name(rounds: i64, bias: u128) {
            let mut push_ns: u128 = 0;
            let mut sum_ns: u128 = 0;
            let mut stride_ns: u128 = 0;
            let mut write_ns: u128 = 0;
            let mut pop_ns: u128 = 0;
            let mut checksum: i64 = 0;

            // Allocate once and clear between rounds, like the other two
            // sides, so every round reuses resident pages.
            let mut values: Vec<i64> = Vec::with_capacity($n as usize);
            for _ in 0..rounds {
                values.clear();

                let started = Instant::now();
                for index in 0..$n {
                    values.push(index);
                }
                push_ns += elapsed(started, bias);

                let mut total: i64 = 0;
                let started = Instant::now();
                for value in values.iter() {
                    total += *value;
                }
                sum_ns += elapsed(started, bias);
                checksum += total;

                let mut strided: i64 = 0;
                let started = Instant::now();
                let mut index = 0;
                while index < $n {
                    strided += values[index as usize];
                    index += 7;
                }
                stride_ns += elapsed(started, bias);
                checksum += strided;

                let started = Instant::now();
                for index in 0..$n {
                    values[index as usize] = index + 1;
                }
                write_ns += elapsed(started, bias);

                let started = Instant::now();
                while let Some(value) = values.pop() {
                    checksum += value;
                }
                pop_ns += elapsed(started, bias);
            }

            let operations = (rounds * $n) as u128;
            println!(
                "dynamic {}: push {} ps/op, sum {} ps/op, stride {} ps/op, write {} ps/op, pop {} ps/op",
                $n,
                push_ns * 1000 / operations,
                sum_ns * 1000 / operations,
                stride_ns * 1000 / operations,
                write_ns * 1000 / operations,
                pop_ns * 1000 / operations
            );
            println!("dynamic checksum {}", checksum);
        }
    };
}

dynamic_phases!(dynamic_1000, 1000);
dynamic_phases!(dynamic_10000, 10000);

fn hashset_phases(n: i64, rounds: i64, bias: u128) {
    let mut insert_ns: u128 = 0;
    let mut hit_ns: u128 = 0;
    let mut miss_ns: u128 = 0;
    let mut remove_ns: u128 = 0;
    let mut checksum: i64 = 0;

    for _ in 0..rounds {
        let mut set: HashSet<String, BuildHasherDefault<Fnv>> =
            HashSet::with_capacity_and_hasher(n as usize, BuildHasherDefault::default());
        let mut key = String::with_capacity(16);

        let started = Instant::now();
        for index in 0..n {
            format_key(&mut key, index);
            checksum += set.insert(key.clone()) as i64;
        }
        insert_ns += elapsed(started, bias);

        let mut hits: i64 = 0;
        let started = Instant::now();
        for index in 0..n {
            format_key(&mut key, index);
            hits += set.contains(key.as_str()) as i64;
        }
        hit_ns += elapsed(started, bias);
        checksum += hits;

        let mut absent: i64 = 0;
        let started = Instant::now();
        for index in 0..n {
            format_key(&mut key, index + 10000);
            absent += set.contains(key.as_str()) as i64;
        }
        miss_ns += elapsed(started, bias);
        checksum += absent;

        let started = Instant::now();
        for index in 0..n {
            format_key(&mut key, index);
            checksum += set.remove(key.as_str()) as i64;
        }
        remove_ns += elapsed(started, bias);
    }

    let operations = (rounds * n) as u128;
    println!(
        "hashset {}: insert {} ns/op, has {} ns/op, miss {} ns/op, remove {} ns/op",
        n,
        insert_ns / operations,
        hit_ns / operations,
        miss_ns / operations,
        remove_ns / operations
    );
    println!("hashset checksum {}", checksum);
}

fn main() {
    let bias = clock_bias_ns();
    key_phase(1000, 200, bias);
    key_phase(10000, 50, bias);
    fixed_1000(200, bias);
    fixed_10000(50, bias);
    dynamic_1000(200, bias);
    dynamic_10000(50, bias);
    hashset_phases(1000, 200, bias);
    hashset_phases(10000, 50, bias);
}
