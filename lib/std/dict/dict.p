// String-to-string hash maps for Protea.
//
// Import with `use std::dict;`. A `Dict` is an open-addressing table of string
// keys to string values:
//
//   * `set`, `get_into`, `get_or`, `has` and `remove` are O(1) expected time;
//   * building n members is O(n) expected time, and an insertion touches one
//     slot instead of rewriting the container;
//   * keys and values are copied into arenas owned by the dict, so no member
//     needs its own allocation on insert;
//   * `with_capacity` pre-sizes the table and avoids rehashing while building.
//
// The live representation is the table, not a document. `std::map` is the JSON
// container: its live representation is a JSON object, every operation
// validates and copies that text, and `std::json` reads it directly. Use
// `std::map` when the map itself has to be a JSON document (insertion order,
// nested JSON, `json::*` access); use `std::dict` when the map is a data
// structure queried in a loop. `to_json` serializes a dict on demand, and
// `std::json` reads the result; `from_json` is not implemented yet, so a
// document is loaded member by member.
//
// A `Dict` owns raw memory and must be released with `free`. The handle is an
// ordinary value (raw pointers and counters), so it can be returned, stored
// and passed by reference. Iteration order is the table's slot order, not
// insertion order.
//
// `remove` leaves the removed bytes in the arena until the next growth, `clear`
// or `free`; the arena is a bump allocator and a dict does not repack on
// removal. Long-running maps that churn many distinct keys should be rebuilt
// periodically, as with any bump-allocated container.

use std::arena;
use std::json;
use std::string;

// One arena block holds six regions. Slot-indexed word regions come first, then
// the two byte regions:
//
//   hashes:      capacity words  (FULL hash; 0 empty, -1 tombstone)
//   value_meta:  capacity words  (value offset << 32 | value length)
//   key_starts:  capacity words  (byte offset of the key in `keys`)
//   key_lengths: capacity words  (key length in bytes)
//   keys:        key_capacity bytes
//   values:      value_capacity bytes
//
// Keys and values are stored flat, so a member never allocates on insert and a
// growth copies each one once.
pub type Dict {
    arena: *u8,
    storage: *u8,
    capacity: i64,
    count: i64,
    used: i64,
    key_bytes: i64,
    key_capacity: i64,
    value_bytes: i64,
    value_capacity: i64,
}

fn empty_dict() -> Dict {
    ret Dict {
        arena: null,
        storage: null,
        capacity: 0,
        count: 0,
        used: 0,
        key_bytes: 0,
        key_capacity: 0,
        value_bytes: 0,
        value_capacity: 0,
    };
}

inline fn slot_hash(hash: i64) -> i64 {
    // 0 marks an empty slot and -1 a tombstone; neither may be a live hash.
    if hash == 0 || hash == -1 {
        ret -2;
    }
    ret hash;
}

// FNV-1a, with the byte zero-extended instead of sign-corrected per byte.
@nonnull
fn hash_string(value: &str) -> i64 {
    let source: *i8 = value.as_ptr();
    let length: i64 = value.byte_len();
    var hash: i64 = -3750763034362895579;
    var position: i64 = 0;
    while position < length {
        let byte: i64 = (source[position] as u8) as i64;
        hash = (hash ^ byte) * 1099511628211;
        position += 1;
    }
    ret hash;
}

inline fn pack_value(offset: i64, length: i64) -> i64 {
    ret (offset << 32) | length;
}

inline fn value_offset(meta: i64) -> i64 {
    ret (meta >> 32) & 4294967295;
}

inline fn meta_length(meta: i64) -> i64 {
    ret meta & 4294967295;
}

@unsafe
fn hash_region(target: &Dict) -> *i64 {
    ret target.storage as *i64;
}

@unsafe
fn value_meta_region(target: &Dict) -> *i64 {
    let base: *i64 = target.storage as *i64;
    ret &raw base[target.capacity];
}

@unsafe
fn key_start_region(target: &Dict) -> *i64 {
    let base: *i64 = target.storage as *i64;
    ret &raw base[target.capacity * 2];
}

@unsafe
fn key_length_region(target: &Dict) -> *i64 {
    let base: *i64 = target.storage as *i64;
    ret &raw base[target.capacity * 3];
}

inline fn key_base(target: &Dict) -> i64 {
    ret target.capacity * 32;
}

inline fn value_base(target: &Dict) -> i64 {
    ret target.capacity * 32 + target.key_capacity;
}

// Smallest power-of-two capacity that keeps `count` members under a 3/4 load.
fn capacity_for(count: i64) -> i64 {
    var slots: i64 = 8;
    while slots * 3 < count * 4 {
        slots *= 2;
    }
    ret slots;
}

@unsafe
fn allocate(slot_count: i64, key_capacity: i64, value_capacity: i64) -> Dict {
    let total: i64 = slot_count * 32 + key_capacity + value_capacity;
    let arena_pointer: *u8 = arena::new(total);
    if arena_pointer == null {
        ret empty_dict();
    }
    let storage: *u8 = arena::alloc(arena_pointer, total, 8);
    if storage == null {
        arena::free(arena_pointer);
        ret empty_dict();
    }
    var position: i64 = 0;
    while position < total {
        storage[position] = 0;
        position += 1;
    }
    ret Dict {
        arena: arena_pointer,
        storage: storage,
        capacity: slot_count,
        count: 0,
        used: 0,
        key_bytes: 0,
        key_capacity: key_capacity,
        value_bytes: 0,
        value_capacity: value_capacity,
    };
}

// Empty dict with `minimum` slots (rounded up to a power of two, at least 8).
pub fn new_capacity(minimum: i64) -> Dict {
    let actual: i64 = capacity_for(minimum);
    ret allocate(actual, actual * 16, actual * 32);
}

pub fn new() -> Dict {
    ret new_capacity(8);
}

// Empty dict with room for `members` entries before the next growth.
pub fn with_capacity(members: i64) -> Dict {
    if members <= 0 {
        ret new();
    }
    ret new_capacity(members);
}

pub fn free(target: &mut Dict) {
    if target.arena != null {
        arena::free(target.arena);
    }
    (*target) = empty_dict();
}

// Remove every member, keeping the current allocation.
@unsafe
pub fn clear(target: &mut Dict) {
    if target.storage == null {
        ret;
    }
    let hashes: *i64 = hash_region(target);
    var slot: i64 = 0;
    while slot < target.capacity {
        hashes[slot] = 0;
        slot += 1;
    }
    target.count = 0;
    target.used = 0;
    target.key_bytes = 0;
    target.value_bytes = 0;
}

pub fn len(target: &Dict) -> i64 {
    ret target.count;
}

// Number of slots currently allocated.
pub fn capacity(target: &Dict) -> i64 {
    ret target.capacity;
}

@unsafe
@nonnull
fn key_equals(target: &Dict, slot: i64, key: &str) -> bool {
    // Three region helpers used to be three calls per probe; the hot path
    // reads the words straight out of the handle instead.
    let words: *i64 = target.storage as *i64;
    let length: i64 = words[target.capacity * 3 + slot];
    if length != key.byte_len() {
        ret false;
    }
    let start: i64 = words[target.capacity * 2 + slot];
    let base: i64 = target.capacity * 32;
    let source: *i8 = key.as_ptr();
    // Compare four bytes per trip while they fit: a 32-bit load at a key
    // offset is one instruction and never reads past `length`.
    let stored_start: *u8 = (target.storage as i64 + base + start) as *u8;
    let wanted_start: *u8 = source as *u8;
    let stored_words: *u32 = stored_start as *u32;
    let wanted_words: *u32 = wanted_start as *u32;
    var index: i64 = 0;
    var word_index: i64 = 0;
    var remaining: i64 = length;
    while remaining >= 4 {
        if stored_words[word_index] != wanted_words[word_index] {
            ret false;
        }
        word_index += 1;
        index += 4;
        remaining -= 4;
    }
    while index < length {
        if stored_start[index] != wanted_start[index] {
            ret false;
        }
        index += 1;
    }
    ret true;
}

// Slot of `key`, or -1 when absent.
@unsafe
fn find(target: &Dict, key: &str) -> i64 {
    if target.capacity == 0 {
        ret -1;
    }
    var hash: i64 = hash_string(key);
    if hash == 0 || hash == -1 {
        hash = -2;
    }
    let hashes: *i64 = target.storage as *i64;
    let mask: i64 = target.capacity - 1;
    var slot: i64 = hash & mask;
    var probes: i64 = 0;
    while probes <= mask {
        let stored: i64 = hashes[slot];
        if stored == 0 {
            ret -1;
        }
        if stored == hash && key_equals(target, slot, key) {
            ret slot;
        }
        slot = (slot + 1) & mask;
        probes += 1;
    }
    ret -1;
}

@unsafe
fn write_value(target: &Dict, offset: i64, value: &str, length: i64) {
    let source: *i8 = value.as_ptr();
    let base: i64 = value_base(target);
    var index: i64 = 0;
    while index < length {
        target.storage[base + offset + index] = (source[index] as u8);
        index += 1;
    }
}

// Append `value` to the value region and return its packed offset/length.
@unsafe
fn append_value(target: &mut Dict, value: &str, length: i64) -> i64 {
    let offset: i64 = target.value_bytes;
    write_value(target, offset, value, length);
    target.value_bytes = offset + length;
    ret pack_value(offset, length);
}

// Pack `key` at the end of the key region and return its start offset.
@unsafe
fn store_key(target: &mut Dict, key: &str) -> i64 {
    let source: *i8 = key.as_ptr();
    let length: i64 = key.byte_len();
    let start: i64 = target.key_bytes;
    let base: i64 = key_base(target);
    let storage: *u8 = target.storage;
    var index: i64 = 0;
    while index < length {
        storage[base + start + index] = (source[index] as u8);
        index += 1;
    }
    target.key_bytes = start + length;
    ret start;
}

@unsafe
fn append_value_into(target: &Dict, offset: i64, length: i64, output: &mut String) {
    let base: i64 = value_base(target);
    let storage: *u8 = target.storage;
    var index: i64 = 0;
    while index < length {
        (*output).push(storage[base + offset + index] as i8);
        index += 1;
    }
}

@unsafe
fn copy_value(target: &Dict, offset: i64, length: i64) -> String {
    var output: String = string::new(length);
    append_value_into(target, offset, length, &mut output);
    ret output;
}

// Rebuild the table with more slots and bigger key/value regions, compacting
// both byte regions. The old block is released after the new table is filled.
@unsafe
fn grow(target: &mut Dict, extra_members: i64, extra_keys: i64, extra_values: i64) {
    var next_capacity: i64 = target.capacity * 2;
    if next_capacity < 8 {
        next_capacity = 8;
    }
    while next_capacity * 3 < (target.count + extra_members) * 4 {
        next_capacity *= 2;
    }
    var next_key_capacity: i64 = target.key_capacity * 2;
    if next_key_capacity < 128 {
        next_key_capacity = 128;
    }
    while next_key_capacity < target.key_bytes + extra_keys {
        next_key_capacity *= 2;
    }
    var next_value_capacity: i64 = target.value_capacity * 2;
    if next_value_capacity < 256 {
        next_value_capacity = 256;
    }
    while next_value_capacity < target.value_bytes + extra_values {
        next_value_capacity *= 2;
    }

    var next: Dict = allocate(next_capacity, next_key_capacity, next_value_capacity);
    if next.storage == null {
        ret;
    }
    let mask: i64 = next_capacity - 1;
    let next_storage: *u8 = next.storage;
    let next_hashes: *i64 = hash_region(&next);
    let next_metas: *i64 = value_meta_region(&next);
    let next_starts: *i64 = key_start_region(&next);
    let next_lengths: *i64 = key_length_region(&next);
    let next_keys: i64 = key_base(&next);
    let next_values: i64 = value_base(&next);
    var key_cursor: i64 = 0;
    var value_cursor: i64 = 0;

    // A dict that never allocated (empty_dict) has no old block to copy from.
    if target.capacity > 0 {
        let hashes: *i64 = hash_region(target);
        let metas: *i64 = value_meta_region(target);
        let starts: *i64 = key_start_region(target);
        let lengths: *i64 = key_length_region(target);
        let old_keys: i64 = key_base(target);
        let old_values: i64 = value_base(target);
        let storage: *u8 = target.storage;
        var slot: i64 = 0;
        while slot < target.capacity {
            let hash: i64 = hashes[slot];
            if hash != 0 && hash != -1 {
                let key_length: i64 = lengths[slot];
                let old_start: i64 = starts[slot];
                let meta: i64 = metas[slot];
                let old_value: i64 = value_offset(meta);
                let value_length: i64 = meta_length(meta);
                var index: i64 = 0;
                while index < key_length {
                    next_storage[next_keys + key_cursor + index] = storage[old_keys + old_start + index];
                    index += 1;
                }
                var value_index: i64 = 0;
                while value_index < value_length {
                    next_storage[next_values + value_cursor + value_index] = storage[old_values + old_value + value_index];
                    value_index += 1;
                }
                var placed: i64 = hash & mask;
                while next_hashes[placed] != 0 {
                    placed = (placed + 1) & mask;
                }
                next_hashes[placed] = hash;
                next_metas[placed] = pack_value(value_cursor, value_length);
                next_starts[placed] = key_cursor;
                next_lengths[placed] = key_length;
                key_cursor += key_length;
                value_cursor += value_length;
            }
            slot += 1;
        }
    }
    next.count = target.count;
    next.used = target.count;
    next.key_bytes = key_cursor;
    next.value_bytes = value_cursor;

    if target.arena != null {
        arena::free(target.arena);
    }
    (*target) = next;
}

// Slot holding `key`, or the slot where it would be inserted. The second value
// reports whether the key was found. One probe answers both questions, which is
// what an insertion needs: it never scans the table twice.
@unsafe
fn locate(target: &Dict, key: &str, hash: i64) -> (i64, bool) {
    let hashes: *i64 = hash_region(target);
    let mask: i64 = target.capacity - 1;
    var slot: i64 = hash & mask;
    var tombstone: i64 = -1;
    var probes: i64 = 0;
    while probes <= mask {
        let stored: i64 = hashes[slot];
        if stored == 0 {
            if tombstone >= 0 {
                ret tombstone, false;
            }
            ret slot, false;
        }
        if stored == -1 {
            if tombstone < 0 {
                tombstone = slot;
            }
        } else if stored == hash && key_equals(target, slot, key) {
            ret slot, true;
        }
        slot = (slot + 1) & mask;
        probes += 1;
    }
    // Unreachable while the table keeps an empty slot; a miss is the safe answer.
    ret -1, false;
}

// Insert or replace the value of `key`.
@unsafe
pub fn set(target: &mut Dict, key: &str, value: &str) -> error? {
    let key_length: i64 = key.byte_len();
    let value_length: i64 = value.byte_len();
    if key_length > 2147483647 || value_length > 2147483647 {
        ret error("dict: member larger than 2 GiB");
    }
    if target.capacity == 0 {
        grow(target, 1, key_length, value_length);
        if target.capacity == 0 {
            ret error("dict: out of memory");
        }
    }

    let hash: i64 = slot_hash(hash_string(key));
    var slot: i64 = 0;
    var found: bool = false;
    slot, found = locate(target, key, hash);
    if found {
        let metas: *i64 = value_meta_region(target);
        let meta: i64 = metas[slot];
        let old_offset: i64 = value_offset(meta);
        let old_length: i64 = meta_length(meta);
        if value_length <= old_length {
            // The new value fits where the old one lives: no bytes are wasted.
            write_value(target, old_offset, value, value_length);
            metas[slot] = pack_value(old_offset, value_length);
            ret null;
        }
        if target.value_bytes + value_length > target.value_capacity {
            grow(target, 0, 0, value_length);
            if target.value_bytes + value_length > target.value_capacity {
                ret error("dict: out of memory");
            }
            // Growth rehashed the table, so the slot must be located again.
            slot, found = locate(target, key, hash);
        }
        let fresh_metas: *i64 = value_meta_region(target);
        fresh_metas[slot] = append_value(target, value, value_length);
        ret null;
    }

    let full: bool = (target.used + 1) * 4 > target.capacity * 3;
    let keys_short: bool = target.key_bytes + key_length > target.key_capacity;
    let values_short: bool = target.value_bytes + value_length > target.value_capacity;
    if full || keys_short || values_short {
        grow(target, 1, key_length, value_length);
        let still_full: bool = target.capacity == 0 || (target.used + 1) * 4 > target.capacity * 3;
        let still_short: bool = target.key_bytes + key_length > target.key_capacity
            || target.value_bytes + value_length > target.value_capacity;
        if still_full || still_short {
            ret error("dict: out of memory");
        }
        // The insertion point moved with the rehash.
        slot, found = locate(target, key, hash);
    }

    let hashes: *i64 = hash_region(target);
    let reused: bool = hashes[slot] == -1;
    let insert_metas: *i64 = value_meta_region(target);
    let insert_starts: *i64 = key_start_region(target);
    let insert_lengths: *i64 = key_length_region(target);
    insert_starts[slot] = store_key(target, key);
    insert_lengths[slot] = key_length;
    insert_metas[slot] = append_value(target, value, value_length);
    hashes[slot] = hash;
    target.count += 1;
    if reused == false {
        target.used += 1;
    }
    ret null;
}

pub fn has(target: &Dict, key: &str) -> bool {
    if target.capacity == 0 {
        ret false;
    }
    ret find(target, key) >= 0;
}

// Copy the value of `key` into `output`, reusing its storage. This is the
// lookup for loops: no allocation per read. `output` is cleared first, so a
// missing key leaves it empty and reports the error.
@unsafe
pub fn get_into(target: &Dict, key: &str, output: &mut String) -> error? {
    (*output).clear();
    if target.capacity > 0 {
        let slot: i64 = find(target, key);
        if slot >= 0 {
            let metas: *i64 = value_meta_region(target);
            let meta: i64 = metas[slot];
            append_value_into(target, value_offset(meta), meta_length(meta), output);
            ret null;
        }
    }
    ret error("dict: missing key");
}

// Value of `key`, or `fallback` when the key is absent.
pub fn get_or(target: &Dict, key: &str, fallback: &str) -> String {
    if target.capacity > 0 {
        let slot: i64 = find(target, key);
        if slot >= 0 {
            let metas: *i64 = value_meta_region(target);
            let meta: i64 = metas[slot];
            ret copy_value(target, value_offset(meta), meta_length(meta));
        }
    }
    ret string::from_str(fallback);
}

@unsafe
pub fn remove(target: &mut Dict, key: &str) -> error? {
    if target.capacity > 0 {
        let slot: i64 = find(target, key);
        if slot >= 0 {
            let hashes: *i64 = hash_region(target);
            hashes[slot] = -1;
            target.count -= 1;
            ret null;
        }
    }
    ret error("dict: missing key");
}

// The members as a JSON object of strings, in table order.
@unsafe
pub fn to_json(target: &Dict) -> String {
    var output: String = string::new(target.key_bytes + target.value_bytes + 8);
    output.push(123 as i8);
    if target.storage != null {
        let hashes: *i64 = hash_region(target);
        let metas: *i64 = value_meta_region(target);
        let starts: *i64 = key_start_region(target);
        let lengths: *i64 = key_length_region(target);
        var slot: i64 = 0;
        var written: i64 = 0;
        while slot < target.capacity {
            if hashes[slot] != 0 && hashes[slot] != -1 {
                if written > 0 {
                    output.push(44 as i8);
                }
                let key: String = copy_key(target, starts[slot], lengths[slot]);
                json::push_string(&mut output, key.as_str());
                output.push(58 as i8);
                let meta: i64 = metas[slot];
                let value: String = copy_value(target, value_offset(meta), meta_length(meta));
                json::push_string(&mut output, value.as_str());
                written += 1;
            }
            slot += 1;
        }
    }
    output.push(125 as i8);
    ret output;
}

@unsafe
fn copy_key(target: &Dict, offset: i64, length: i64) -> String {
    var output: String = string::new(length);
    let base: i64 = key_base(target);
    let storage: *u8 = target.storage;
    var index: i64 = 0;
    while index < length {
        output.push(storage[base + offset + index] as i8);
        index += 1;
    }
    ret output;
}
