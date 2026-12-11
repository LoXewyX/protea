// Rust side of the string-map comparison in this directory.
//
// Same phases as `benchmark.p` and `benchmark.c`, on the same keys
// ("k0".."kN-1") and values ("v<i>", replaced by "value-<i>"). Keys are built
// once outside the timed region, exactly like the reused buffer on the other
// two sides; each insertion still clones the key and formats its value, so the
// rows include one or two allocations per member, which `std::dict` avoids by
// copying into its arena.
//
// Two hashers, because the default one is not the table's fault:
//   * `siphash`, the standard `HashMap` hasher;
//   * `fnv`, the hash `std::dict` and the C table use.
//
// Build and run:
//   rustc -O -o /tmp/dict_rs benchmarks/dict/benchmark.rs
//   taskset -c 0 /tmp/dict_rs

use std::collections::HashMap;
use std::hash::{BuildHasher, BuildHasherDefault, Hasher};
use std::time::Instant;

struct Fnv(u64);

impl Default for Fnv {
    fn default() -> Self {
        Fnv(1469598103934665603)
    }
}

impl Hasher for Fnv {
    fn finish(&self) -> u64 {
        self.0
    }

    fn write(&mut self, bytes: &[u8]) {
        let mut hash = self.0;
        for byte in bytes {
            hash ^= *byte as u64;
            hash = hash.wrapping_mul(1099511628211);
        }
        self.0 = hash;
    }
}

fn phases<H: BuildHasher + Default>(label: &str, members: usize, rounds: usize) {
    let keys: Vec<String> = (0..members).map(|index| format!("k{}", index)).collect();
    let misses: Vec<String> = (0..members).map(|index| format!("m{}", index)).collect();
    let mut insert_ns: u128 = 0;
    let mut lookup_ns: u128 = 0;
    let mut update_ns: u128 = 0;
    let mut has_ns: u128 = 0;
    let mut miss_ns: u128 = 0;
    let mut checksum: i64 = 0;

    for _ in 0..rounds {
        let mut map: HashMap<String, String, H> =
            HashMap::with_capacity_and_hasher(members, H::default());

        let started = Instant::now();
        for (index, key) in keys.iter().enumerate() {
            map.insert(key.clone(), format!("v{}", index));
        }
        insert_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for key in keys.iter() {
            if let Some(value) = map.get(key) {
                checksum += value.len() as i64;
            }
        }
        lookup_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for (index, key) in keys.iter().enumerate() {
            map.insert(key.clone(), format!("value-{}", index));
        }
        update_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for key in keys.iter() {
            if map.contains_key(key) {
                checksum += 1;
            }
        }
        has_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for key in misses.iter() {
            if map.get(key).is_some() {
                checksum += 1;
            }
        }
        miss_ns += started.elapsed().as_nanos();
    }

    let operations = (members * rounds) as u128;
    println!(
        "rust dict {} {}: insert {} ns, lookup {} ns, update {} ns, has {} ns, miss {} ns/op",
        label,
        members,
        insert_ns / operations,
        lookup_ns / operations,
        update_ns / operations,
        has_ns / operations,
        miss_ns / operations
    );
    println!("rust dict {} checksum {}", label, checksum);
}

fn main() {
    let sizes = [(1000usize, 2000usize), (10000, 500), (50000, 100)];
    for &(members, rounds) in sizes.iter() {
        phases::<std::collections::hash_map::RandomState>("siphash", members, rounds);
    }
    for &(members, rounds) in sizes.iter() {
        phases::<BuildHasherDefault<Fnv>>("fnv", members, rounds);
    }
}
