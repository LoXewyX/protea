// Rust side of the std::map, std::hashmap and std::btree comparison in this
// directory.
//
// Same four phases as `benchmark.p` and `benchmark.c`, on the same keys
// ("k0".."kN-1") and values (i, replaced by i+1): insert every key, read every
// key back, overwrite every key, remove every key. Keys are formatted into a
// reused buffer inside the timed region, so formatting is included in every
// row exactly as in the other two programs.
//
// Three containers:
//   * `TextMap`: a canonical JSON object in one `String`, found by scanning the
//     text and replaced by shifting the tail -- the representation of
//     `std::map` without the validation pass;
//   * `HashMap<String, i64, FnvHasher>`: the standard hash table with an
//     FNV-1a hasher (Rust's `Hash for str` also mixes a terminator byte);
//   * `BTreeMap<String, i64>`, the standard ordered map and the closest
//     standard-library container to `std::btree`.
//
// Build and run:
//   rustc -O -o /tmp/map_rs benchmarks/map/benchmark.rs
//   taskset -c 0 /tmp/map_rs

use std::collections::{BTreeMap, HashMap};
use std::hash::{BuildHasherDefault, Hasher};
use std::time::Instant;

struct FnvHasher(u64);

impl Default for FnvHasher {
    fn default() -> Self {
        FnvHasher(14695981039346656037)
    }
}

impl Hasher for FnvHasher {
    fn finish(&self) -> u64 {
        self.0
    }

    fn write(&mut self, bytes: &[u8]) {
        let mut hash = self.0;
        for byte in bytes {
            hash = (hash ^ (*byte as u64)) * 1099511628211;
        }
        self.0 = hash;
    }
}

type FnvHashMap<K, V> = HashMap<K, V, BuildHasherDefault<FnvHasher>>;

fn format_u64(buffer: &mut String, mut value: u64) {
    buffer.clear();
    let mut digits = [0u8; 24];
    let mut count = 0;
    if value == 0 {
        digits[0] = b'0';
        count = 1;
    }
    while value > 0 {
        digits[count] = b'0' + (value % 10) as u8;
        count += 1;
        value /= 10;
    }
    for index in (0..count).rev() {
        buffer.push(digits[index] as char);
    }
}

// `k<i>`, the key the hashmap and tree benchmark use.
fn format_key(buffer: &mut String, mut value: u64) {
    buffer.clear();
    buffer.push('k');
    let mut digits = [0u8; 24];
    let mut count = 0;
    if value == 0 {
        digits[0] = b'0';
        count = 1;
    }
    while value > 0 {
        digits[count] = b'0' + (value % 10) as u8;
        count += 1;
        value /= 10;
    }
    for index in (0..count).rev() {
        buffer.push(digits[index] as char);
    }
}

// `"k<i>":`, the exact text a member starts with in the canonical object.
fn format_member_key(buffer: &mut String, value: u64) {
    buffer.clear();
    buffer.push('"');
    buffer.push('k');
    let mut digits = [0u8; 24];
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
    buffer.push('"');
    buffer.push(':');
}

fn parse_i64(bytes: &[u8]) -> i64 {
    let mut value = 0i64;
    for byte in bytes {
        value = value * 10 + (byte - b'0') as i64;
    }
    value
}

struct TextMap {
    text: String,
    number: String,
}

impl TextMap {
    fn new() -> Self {
        TextMap {
            text: String::from("{}"),
            number: String::new(),
        }
    }

    // Returns the value span for `pattern` (`"k<i>":`), or None if absent.
    fn find(&self, pattern: &str) -> Option<(usize, usize)> {
        let start = self.text.find(pattern)?;
        let value_start = start + pattern.len();
        let bytes = self.text.as_bytes();
        let mut end = value_start;
        while end < bytes.len() && bytes[end] != b',' && bytes[end] != b'}' {
            end += 1;
        }
        Some((value_start, end))
    }

    fn set(&mut self, pattern: &str, value: i64) {
        format_u64(&mut self.number, value as u64);
        if let Some((start, end)) = self.find(pattern) {
            self.text.replace_range(start..end, &self.number);
            return;
        }

        // New members go before the closing brace.
        let mut position = self.text.len() - 1;
        if self.text.len() > 2 {
            self.text.insert(position, ',');
            position += 1;
        }
        self.text.insert_str(position, pattern);
        position += pattern.len();
        self.text.insert_str(position, &self.number);
    }

    fn remove(&mut self, pattern: &str) -> bool {
        let Some((start, end)) = self.find(pattern) else {
            return false;
        };
        let member_start = start - pattern.len();
        let bytes = self.text.as_bytes();
        let (begin, end) = if member_start == 1 {
            if end < bytes.len() && bytes[end] == b',' {
                (member_start, end + 1)
            } else {
                (member_start, end)
            }
        } else {
            (member_start - 1, end) // the separating comma
        };
        self.text.replace_range(begin..end, "");
        true
    }
}

fn text_map_phases(members: usize, rounds: usize) {
    let mut insert_ns: u128 = 0;
    let mut lookup_ns: u128 = 0;
    let mut update_ns: u128 = 0;
    let mut remove_ns: u128 = 0;
    let mut checksum: i64 = 0;
    let mut key = String::new();

    for _ in 0..rounds {
        let mut map = TextMap::new();

        let started = Instant::now();
        for index in 0..members {
            format_member_key(&mut key, index as u64);
            map.set(&key, index as i64);
        }
        insert_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        let mut total = 0i64;
        for index in 0..members {
            format_member_key(&mut key, index as u64);
            if let Some((start, end)) = map.find(&key) {
                total += parse_i64(&map.text.as_bytes()[start..end]);
            }
        }
        lookup_ns += started.elapsed().as_nanos();
        checksum += total;

        let started = Instant::now();
        for index in 0..members {
            format_member_key(&mut key, index as u64);
            map.set(&key, index as i64 + 1);
        }
        update_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for index in 0..members {
            format_member_key(&mut key, index as u64);
            map.remove(&key);
        }
        remove_ns += started.elapsed().as_nanos();

        // The map must really be empty now.
        format_member_key(&mut key, 0);
        if map.find(&key).is_none() {
            checksum += 1;
        }
    }

    let operations = (members * rounds) as u128;
    println!("rust json insert {} ns/op", insert_ns / operations);
    println!("rust json lookup {} ns/op", lookup_ns / operations);
    println!("rust json update {} ns/op", update_ns / operations);
    println!("rust json remove {} ns/op", remove_ns / operations);
    println!("rust json checksum {}", checksum);
}

fn btree_phases(members: usize, rounds: usize) {
    let mut insert_ns: u128 = 0;
    let mut lookup_ns: u128 = 0;
    let mut update_ns: u128 = 0;
    let mut remove_ns: u128 = 0;
    let mut checksum: i64 = 0;
    let mut key = String::new();

    for _ in 0..rounds {
        let mut map: BTreeMap<String, i64> = BTreeMap::new();

        let started = Instant::now();
        for index in 0..members {
            format_u64(&mut key, index as u64);
            map.insert(key.clone(), index as i64);
        }
        insert_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        let mut total = 0i64;
        for index in 0..members {
            format_u64(&mut key, index as u64);
            if let Some(value) = map.get(key.as_str()) {
                total += *value;
            }
        }
        lookup_ns += started.elapsed().as_nanos();
        checksum += total;

        let started = Instant::now();
        for index in 0..members {
            format_u64(&mut key, index as u64);
            map.insert(key.clone(), index as i64 + 1);
        }
        update_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for index in 0..members {
            format_u64(&mut key, index as u64);
            map.remove(key.as_str());
        }
        remove_ns += started.elapsed().as_nanos();

        // The map must really be empty now.
        format_u64(&mut key, 0);
        if map.get(key.as_str()).is_none() {
            checksum += 1;
        }
    }

    let operations = (members * rounds) as u128;
    println!("rust btree insert {} ns/op", insert_ns / operations);
    println!("rust btree lookup {} ns/op", lookup_ns / operations);
    println!("rust btree update {} ns/op", update_ns / operations);
    println!("rust btree remove {} ns/op", remove_ns / operations);
    println!("rust btree checksum {}", checksum);
}

fn hashmap_phases(members: usize, rounds: usize) {
    let mut insert_ns: u128 = 0;
    let mut lookup_ns: u128 = 0;
    let mut update_ns: u128 = 0;
    let mut remove_ns: u128 = 0;
    let mut checksum: i64 = 0;
    let mut key = String::new();

    for _ in 0..rounds {
        let mut map: FnvHashMap<String, i64> =
            FnvHashMap::with_capacity_and_hasher(members, BuildHasherDefault::default());

        let started = Instant::now();
        for index in 0..members {
            format_key(&mut key, index as u64);
            map.insert(key.clone(), index as i64);
        }
        insert_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        let mut total = 0i64;
        for index in 0..members {
            format_key(&mut key, index as u64);
            if let Some(value) = map.get(key.as_str()) {
                total += *value;
            }
        }
        lookup_ns += started.elapsed().as_nanos();
        checksum += total;

        let started = Instant::now();
        for index in 0..members {
            format_key(&mut key, index as u64);
            map.insert(key.clone(), index as i64 + 1);
        }
        update_ns += started.elapsed().as_nanos();

        let started = Instant::now();
        for index in 0..members {
            format_key(&mut key, index as u64);
            map.remove(key.as_str());
        }
        remove_ns += started.elapsed().as_nanos();

        // The map must really be empty now.
        format_key(&mut key, 0);
        if map.get(key.as_str()).is_none() {
            checksum += 1;
        }
    }

    let operations = (members * rounds) as u128;
    println!("rust hashmap insert {} ns/op", insert_ns / operations);
    println!("rust hashmap lookup {} ns/op", lookup_ns / operations);
    println!("rust hashmap update {} ns/op", update_ns / operations);
    println!("rust hashmap remove {} ns/op", remove_ns / operations);
    println!("rust hashmap checksum {}", checksum);
}

fn main() {
    let members = 1000;
    let rounds = 20;
    text_map_phases(members, rounds);
    hashmap_phases(members, rounds);
    btree_phases(members, rounds);
}
