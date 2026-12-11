// Rust side of the string-set comparison in this directory.
//
// Same phases as `benchmark.p` and `benchmark.c`, on the same keys
// ("k0".."kN-1") and the same misses ("m0".."mN-1"). Keys are built once
// outside the timed region, exactly like the reused buffer on the other two
// sides, but each insertion still clones a `String`: `std::hashset` and the C
// table copy the bytes into preallocated storage instead.
//
// Two hashers, because the default one is not the table's fault:
//   * `siphash`, the standard `HashSet` hasher;
//   * `fnv`, the hash `std::hashset` and the C table use.
//
// Build and run:
//   rustc -O -o /tmp/hashset_rs benchmarks/hashset/benchmark.rs
//   taskset -c 0 /tmp/hashset_rs

use std::collections::HashSet;
use std::hash::{BuildHasher, BuildHasherDefault, Hasher};
use std::time::Instant;

struct Fnv(u64);

impl Default for Fnv {
    fn default() -> Self {
        Fnv(14695981039346656037)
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
    let mut has_ns: u128 = 0;
    let mut miss_ns: u128 = 0;
    let mut readd_ns: u128 = 0;
    let mut remove_ns: u128 = 0;
    let mut checksum: i64 = 0;

    for _ in 0..rounds {
        let mut set: HashSet<String, H> =
            HashSet::with_capacity_and_hasher(members, H::default());

        let started = Instant::now();
        for key in keys.iter() {
            set.insert(key.clone());
            checksum += 1;
        }
        insert_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for key in keys.iter() {
            if set.contains(key) {
                checksum += 1;
            }
        }
        has_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for key in misses.iter() {
            if set.contains(key) {
                checksum += 1;
            }
        }
        miss_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for key in keys.iter() {
            set.insert(key.clone());
            checksum += 1;
        }
        readd_ns += started.elapsed().as_nanos();
        checksum += set.len() as i64;

        let started = Instant::now();
        for key in keys.iter() {
            if set.remove(key) {
                checksum += 1;
            }
        }
        remove_ns += started.elapsed().as_nanos();
        checksum += set.len() as i64;
    }

    let operations = (members * rounds) as u128;
    println!(
        "rust hashset {} {}: insert {} ns, has {} ns, miss {} ns, readd {} ns, remove {} ns/op",
        label,
        members,
        insert_ns / operations,
        has_ns / operations,
        miss_ns / operations,
        readd_ns / operations,
        remove_ns / operations
    );
    println!("rust hashset {} {} checksum {}", label, members, checksum);
}

// Union of a disjoint set of the same size, and intersection where `shared`
// members are present in both sets and the rest are misses. The sets are
// rebuilt outside the timed region every round. `suffix` is "" for the full
// intersection and "-half" when only half the members are shared.
fn set_operations<H: BuildHasher + Default>(
    label: &str,
    members: usize,
    shared: usize,
    suffix: &str,
    rounds: usize,
) {
    let keys: Vec<String> = (0..members).map(|index| format!("k{}", index)).collect();
    let others: Vec<String> = (0..members).map(|index| format!("m{}", index)).collect();
    let mut union_ns: u128 = 0;
    let mut intersection_ns: u128 = 0;
    let mut union_checksum: i64 = 0;
    let mut intersection_checksum: i64 = 0;

    for _ in 0..rounds {
        let mut a: HashSet<String, H> =
            HashSet::with_capacity_and_hasher(members * 2, H::default());
        let mut b: HashSet<String, H> =
            HashSet::with_capacity_and_hasher(members, H::default());
        for key in keys.iter() {
            a.insert(key.clone());
        }
        for key in others.iter() {
            b.insert(key.clone());
        }

        if shared == members {
            let started = Instant::now();
            a.extend(b.iter().cloned());
            union_ns += started.elapsed().as_nanos();
            union_checksum += a.len() as i64;
        }

        let mut left: HashSet<String, H> =
            HashSet::with_capacity_and_hasher(members, H::default());
        let mut right: HashSet<String, H> =
            HashSet::with_capacity_and_hasher(members, H::default());
        for key in keys.iter() {
            left.insert(key.clone());
        }
        for index in 0..members {
            if index < shared {
                right.insert(keys[index].clone());
            } else {
                right.insert(others[index].clone());
            }
        }

        let started = Instant::now();
        left.retain(|key| right.contains(key));
        intersection_ns += started.elapsed().as_nanos();
        intersection_checksum += left.len() as i64;
    }

    let operations = (members * rounds) as u128;
    if shared == members {
        println!(
            "rust union {} {}: {} ns/op, checksum {}",
            label,
            members,
            union_ns / operations,
            union_checksum
        );
    }
    println!(
        "rust intersection{} {} {}: {} ns/op, checksum {}",
        suffix,
        label,
        members,
        intersection_ns / operations,
        intersection_checksum
    );
}

fn main() {
    let sizes = [(1000usize, 20usize), (10000, 10), (50000, 5)];
    for &(members, rounds) in sizes.iter() {
        phases::<std::collections::hash_map::RandomState>("siphash", members, rounds);
    }
    for &(members, rounds) in sizes.iter() {
        phases::<BuildHasherDefault<Fnv>>("fnv", members, rounds);
    }
    let operation_sizes = [(1000usize, 10usize), (10000, 5), (50000, 2)];
    for &(members, rounds) in operation_sizes.iter() {
        set_operations::<std::collections::hash_map::RandomState>(
            "siphash", members, members, "", rounds,
        );
        set_operations::<std::collections::hash_map::RandomState>(
            "siphash", members, members / 2, "-half", rounds,
        );
    }
    for &(members, rounds) in operation_sizes.iter() {
        set_operations::<BuildHasherDefault<Fnv>>("fnv", members, members, "", rounds);
        set_operations::<BuildHasherDefault<Fnv>>(
            "fnv", members, members / 2, "-half", rounds,
        );
    }
}
