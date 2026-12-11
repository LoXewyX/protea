// Rust side of the container comparison in this directory.
//
// Three containers, all holding N owned string keys ("k0".."kN-1") mapped to
// i64:
//
//   * `HashMap<String, i64>` with the default SipHash-1-3 hasher;
//   * `HashMap<String, i64>` with FNV-1a, the hash `std::hashmap` uses;
//   * `BTreeMap<String, i64>`, the ordered map, the closest standard library
//     container to `std::map` (a sorted map, not a JSON document);
//   * `TextMap`, the same canonical-JSON representation as `std::map` and the
//     C text map -- one buffer and a linear member scan, without validation.
//
// Each phase formats the key into a reused buffer, so key formatting is
// included in every row exactly as it is in the C and Protea versions.
//
// Build and run:
//   rustc -O -o /tmp/containers_rs benchmarks/containers/benchmark.rs
//   taskset -c 0 /tmp/containers_rs

use std::collections::{BTreeMap, HashMap};
use std::hash::{BuildHasherDefault, Hasher};
use std::time::Instant;

fn key_at(buffer: &mut String, value: usize) {
    buffer.clear();
    buffer.push('k');
    let mut digits = [0u8; 20];
    let mut count = 0;
    let mut remaining = value;
    if remaining == 0 {
        digits[0] = b'0';
        count = 1;
    }
    while remaining > 0 {
        digits[count] = b'0' + (remaining % 10) as u8;
        count += 1;
        remaining /= 10;
    }
    for index in (0..count).rev() {
        buffer.push(digits[index] as char);
    }
}

#[derive(Clone, Copy)]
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
        for byte in bytes {
            self.0 ^= *byte as u64;
            self.0 = self.0.wrapping_mul(1099511628211);
        }
    }
}

type FnvMap = HashMap<String, i64, BuildHasherDefault<Fnv>>;

fn hashmap_phases<M, F>(label: &str, members: usize, rounds: usize, new_map: F)
where
    M: MapOps,
    F: Fn(usize) -> M,
{
    let mut key = String::with_capacity(24);
    let mut insert_ns = 0u128;
    let mut lookup_ns = 0u128;
    let mut update_ns = 0u128;
    let mut remove_ns = 0u128;
    let mut checksum: i64 = 0;
    for _ in 0..rounds {
        let mut map = new_map(members);

        let started = Instant::now();
        for index in 0..members {
            key_at(&mut key, index);
            map.insert_value(&key, index as i64);
        }
        insert_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for index in 0..members {
            key_at(&mut key, index);
            checksum += map.lookup(&key);
        }
        lookup_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for index in 0..members {
            key_at(&mut key, index);
            map.update(&key, index as i64 + 1);
        }
        update_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for index in 0..members {
            key_at(&mut key, index);
            checksum += map.remove_key(&key) as i64;
        }
        remove_ns += started.elapsed().as_nanos();

        drop(map);
    }
    let operations = (members * rounds) as u128;
    println!(
        "{label} {members}: insert {} ns, lookup {} ns, update {} ns, remove {} ns/op",
        insert_ns / operations,
        lookup_ns / operations,
        update_ns / operations,
        remove_ns / operations
    );
    println!("{label} checksum {checksum}");
}

trait MapOps {
    fn insert_value(&mut self, key: &str, value: i64);
    fn lookup(&self, key: &str) -> i64;
    fn update(&mut self, key: &str, value: i64);
    fn remove_key(&mut self, key: &str) -> bool;
}

impl MapOps for FnvMap {
    fn insert_value(&mut self, key: &str, value: i64) {
        self.insert(key.to_string(), value);
    }

    fn lookup(&self, key: &str) -> i64 {
        *self.get(key).unwrap_or(&-1)
    }

    fn update(&mut self, key: &str, value: i64) {
        if let Some(slot) = self.get_mut(key) {
            *slot = value;
        }
    }

    fn remove_key(&mut self, key: &str) -> bool {
        self.remove(key).is_some()
    }
}

impl MapOps for HashMap<String, i64> {
    fn insert_value(&mut self, key: &str, value: i64) {
        self.insert(key.to_string(), value);
    }

    fn lookup(&self, key: &str) -> i64 {
        *self.get(key).unwrap_or(&-1)
    }

    fn update(&mut self, key: &str, value: i64) {
        if let Some(slot) = self.get_mut(key) {
            *slot = value;
        }
    }

    fn remove_key(&mut self, key: &str) -> bool {
        self.remove(key).is_some()
    }
}

impl MapOps for BTreeMap<String, i64> {
    fn insert_value(&mut self, key: &str, value: i64) {
        self.insert(key.to_string(), value);
    }

    fn lookup(&self, key: &str) -> i64 {
        *self.get(key).unwrap_or(&-1)
    }

    fn update(&mut self, key: &str, value: i64) {
        if let Some(slot) = self.get_mut(key) {
            *slot = value;
        }
    }

    fn remove_key(&mut self, key: &str) -> bool {
        self.remove(key).is_some()
    }
}

// The representation of `std::map`, without the validation pass: a canonical
// JSON object in one growable buffer, found by scanning the text.
struct TextMap {
    data: Vec<u8>,
}

fn value_end(data: &[u8], start: usize) -> usize {
    let mut end = start;
    if end < data.len() && data[end] == b'-' {
        end += 1;
    }
    while end < data.len() && data[end].is_ascii_digit() {
        end += 1;
    }
    end
}

impl TextMap {
    fn new() -> Self {
        TextMap { data: b"{}".to_vec() }
    }

    // (opening quote, value start, value end) of a top-level member.
    fn find(&self, key: &str) -> Option<(usize, usize, usize)> {
        let mut cursor = 0usize;
        while cursor < self.data.len() {
            if self.data[cursor] != b'"' {
                cursor += 1;
                continue;
            }
            let name_start = cursor + 1;
            let mut name_length = 0usize;
            while name_start + name_length < self.data.len()
                && self.data[name_start + name_length] != b'"'
            {
                name_length += 1;
            }
            if name_start + name_length >= self.data.len() {
                return None;
            }
            let after = name_start + name_length + 1;
            if name_length == key.len()
                && &self.data[name_start..name_start + name_length] == key.as_bytes()
            {
                let mut colon = after;
                while colon < self.data.len() && self.data[colon] != b':' {
                    colon += 1;
                }
                let value_start = colon + 1;
                return Some((cursor, value_start, value_end(&self.data, value_start)));
            }
            cursor = after;
        }
        None
    }
}

impl MapOps for TextMap {
    fn insert_value(&mut self, key: &str, value: i64) {
        let digits = value.to_string().into_bytes();
        if let Some((_opening, start, end)) = self.find(key) {
            self.data.splice(start..end, digits);
            return;
        }
        let close = self.data.len() - 1;
        let mut tail = Vec::with_capacity(key.len() + digits.len() + 4);
        if self.data.len() > 2 {
            tail.push(b',');
        }
        tail.push(b'"');
        tail.extend_from_slice(key.as_bytes());
        tail.extend_from_slice(b"\":");
        tail.extend_from_slice(&digits);
        tail.push(b'}');
        self.data.splice(close..close, tail);
    }

    fn lookup(&self, key: &str) -> i64 {
        match self.find(key) {
            Some((_opening, start, end)) => std::str::from_utf8(&self.data[start..end])
                .ok()
                .and_then(|text| text.parse().ok())
                .unwrap_or(-1),
            None => -1,
        }
    }

    fn update(&mut self, key: &str, value: i64) {
        self.insert_value(key, value);
    }

    fn remove_key(&mut self, key: &str) -> bool {
        match self.find(key) {
            Some((opening, _start, end)) => {
                let mut first = opening;
                let mut last = end;
                if last < self.data.len() && self.data[last] == b',' {
                    last += 1;
                } else if first > 1 {
                    first -= 1;
                }
                self.data.drain(first..last);
                true
            }
            None => false,
        }
    }
}

// Formatting only: the baseline every row above includes.
fn keys_phases(members: usize, rounds: usize) {
    let mut key = String::with_capacity(24);
    let mut total_ns = 0u128;
    let mut checksum: i64 = 0;
    for _ in 0..rounds {
        let started = Instant::now();
        for index in 0..members {
            key_at(&mut key, index);
            checksum += key.len() as i64;
        }
        total_ns += started.elapsed().as_nanos();
    }
    let operations = (members * rounds) as u128;
    println!(
        "rust keys {members}: format {} ns/op, checksum {checksum}",
        total_ns / operations
    );
}

fn main() {
    for (members, rounds) in [(1000usize, 2000usize), (10000, 500), (50000, 100)] {
        keys_phases(members, rounds);
        hashmap_phases("rust hashmap siphash", members, rounds, |m| HashMap::with_capacity(m));
        hashmap_phases("rust hashmap fnv", members, rounds, |m| {
            FnvMap::with_capacity_and_hasher(m, BuildHasherDefault::default())
        });
        hashmap_phases("rust btreemap", members, rounds, |_| BTreeMap::new());
    }
    hashmap_phases("rust json text map", 1000, 20, |_| TextMap::new());
    hashmap_phases("rust json text map", 5000, 2, |_| TextMap::new());
}
