// Hash-table string sets for Protea.
//
// Import with `use std::hashset;`. Unlike `std::set`, which keeps its members
// in a JSON object, a `HashSet` owns a compact open-addressing table:
//
//   * `add`, `has`, and `remove` are O(1) expected time;
//   * building n members is O(n) expected time;
//   * `union` and `intersection` are O(n + m) expected time;
//   * `with_capacity` and `reserve` pre-size the table and avoid rehashing.
//
// Keys are copied into an arena owned by the set. `values_json` and `to_json`
// produce JSON on demand, and `from_json`/`parse` accept any JSON object, so a
// hash set can still cross the `std::json` boundary. Iteration order is the
// table's slot order, not insertion order; use `std::set` when insertion order
// and a JSON object as the live representation matter.
//
// A `HashSet` owns raw memory and must be released with `free`. The handle is
// an ordinary value (raw pointers and counters), so it can be returned, stored,
// and passed by reference.

use std::{arena, display, json, map, set, string};

// Layout of `storage`:
//   slots:   capacity i64 values (0 empty, 1 tombstone, otherwise a 29-bit
//            hash, a 3-bit length tag, and 32 bits of data)
//   entries: capacity i64 values (long-key length; unused for short keys)
//   keys:    key_capacity bytes
// The entries region starts at capacity * 8 bytes, so key bytes start at capacity * 16.
pub type HashSet {
    arena: *u8,
    storage: *u8,
    capacity: i64,
    count: i64,
    used: i64,
    key_bytes: i64,
    key_capacity: i64,
}

fn empty_set() -> HashSet {
    ret HashSet {
        arena: null,
        storage: null,
        capacity: 0,
        count: 0,
        used: 0,
        key_bytes: 0,
        key_capacity: 0,
    };
}

@unsafe
fn zero_slots(storage: *u8, capacity: i64) {
    let slots: *i64 = storage as *i64;
    var slot: i64 = 0;
    while slot < capacity {
        slots[slot] = 0;
        slot += 1;
    }
}

@unsafe
fn zero_control(storage: *u8, capacity: i64, key_capacity: i64) {
    let base: i64 = capacity * 16 + key_capacity;
    var slot: i64 = 0;
    while slot < capacity {
        storage[base + slot] = 0;
        slot += 1;
    }
}

// Empty set with at least `capacity` slots (rounded up to a power of two).
pub fn new_capacity(capacity: i64) -> HashSet {
    var actual: i64 = 8;
    while actual < capacity {
        actual *= 2;
    }
    var key_capacity: i64 = actual * 16;
    if key_capacity < 4096 {
        key_capacity = 4096
    }
    let {total: i64 = actual * 16 + key_capacity + actual, arena_pointer: *u8 = arena::new(total)};
    if arena_pointer == null {
        ret empty_set()
    }
    let storage: *u8 = arena::alloc(arena_pointer, total, 8);
    if storage == null {
        arena::free(arena_pointer);
        ret empty_set();
    }
    zero_slots(storage, actual);
    zero_control(storage, actual, key_capacity);
    ret HashSet {
        arena: arena_pointer,
        storage: storage,
        capacity: actual,
        count: 0,
        used: 0,
        key_bytes: 0,
        key_capacity: key_capacity,
    };
}

// Empty set with room for a few members before the first growth.
pub fn new() -> HashSet {
    new_capacity(128)
}

// Empty set with room for at least `capacity` members before the next growth.
pub fn with_capacity(capacity: i64) -> HashSet {
    if capacity <= 0 {
        ret new()
    }
    let slots: i64 = capacity + capacity / 7 + 1;
    new_capacity(slots)
}

pub fn free(target: &mut HashSet) {
    if target.arena != null {
        arena::free(target.arena);
    }
    target.arena = null;
    target.storage = null;
    target.capacity = 0;
    target.count = 0;
    target.used = 0;
    target.key_bytes = 0;
    target.key_capacity = 0;
}

// Remove every member, keeping the current allocation.
@unsafe
pub fn clear(target: &mut HashSet) {
    if target.storage == null {
        ret
    }
    zero_slots(target.storage, target.capacity);
    zero_control(target.storage, target.capacity, target.key_capacity);
    target.count = 0;
    target.used = 0;
    target.key_bytes = 0;
}

pub fn len(target: &HashSet) -> i64 {
    target.count
}

// Number of slots currently allocated.
pub fn slot_count(target: &HashSet) -> i64 {
    target.capacity
}

@unsafe
inline fn hash_bytes(source: *u8, length: i64) -> i64 {
    var {hash: i64 = -3750763034362895579, position: i64 = 0};
    while position + 8 <= length {
        let {word_ptr: *u8 = &raw source[position], word: i64 = (word_ptr as *i64)[0]};
        hash = (hash ^ word) * 1099511628211;
        position += 8;
    }
    while position < length {
        hash = (hash ^ source[position] as i64) * 1099511628211;
        position += 1;
    }
    hash
}

fn hash_string(value: &str) -> i64 {
    hash_bytes(value.as_ptr() as *u8, value.byte_len())
}

@unsafe
inline fn hash_packed(data: i64, length: i64) -> i64 {
    var {hash: i64 = -3750763034362895579, value: i64 = data, position: i64 = 0};
    while position < length {
        let byte: i64 = value & 255;
        hash = (hash ^ byte) * 1099511628211;
        value >>= 8;
        position += 1;
    }
    hash
}

// Slots store a 29-bit hash, a 3-bit length tag, and 32 bits of data.
// Short keys (length <= 4) keep their packed bytes in the slot and use no
// entry word. Long keys use tag 7, keep their arena offset in the slot, and
// store their length in the entry word.
inline fn slot_hash(hash: i64) -> i64 {
    var value: i64 = hash & 536870911;
    if value == 0 {
        value = 1
    }
    value
}

inline fn short_slot(hash: i64, data: i64, length: i64) -> i64 {
    (hash << 32) + (length << 61) + data
}

inline fn long_slot(hash: i64, offset: i64) -> i64 {
    (7 << 61) + (hash << 32) + offset
}

inline fn slot_length(slot_value: i64) -> i64 {
    slot_value >> 61 & 7
}

inline fn slot_hash_value(slot_value: i64) -> i64 {
    slot_value >> 32 & 536870911
}

inline fn slot_data(slot_value: i64) -> i64 {
    slot_value & 4294967295
}

@unsafe
inline fn key_matches_bytes(target: &HashSet, offset: i64, source: *u8, length: i64) -> bool {
    var position: i64 = 0;
    if length <= 4 {
        var packed: i64 = 0;
        if length >= 1 {
            packed += source[0] as i64
        }
        if length >= 2 {
            packed += (source[1] as i64) << 8
        }
        if length >= 3 {
            packed += (source[2] as i64) << 16
        }
        if length >= 4 {
            packed += (source[3] as i64) << 24
        }
        ret offset == packed;
    }
    let keys_base: i64 = target.capacity * 16;
    while position + 8 <= length {
        let {
            target_ptr: *u8 = &raw target.storage[keys_base + offset + position],
            source_ptr: *u8 = &raw source[position]
        };
        if ((target_ptr as *i64)[0] != (source_ptr as *i64)[0]) {
            ret false
        }
        position += 8;
    }
    while position < length {
        if target.storage[keys_base + offset + position] != source[position] {
            ret false
        }
        position += 1;
    }
    true
}

@unsafe
fn key_matches(target: &HashSet, offset: i64, length: i64, key: &str) -> bool {
    key_matches_bytes(target, offset, key.as_ptr() as *u8, length)
}

@unsafe
fn key_copy(target: &HashSet, offset: i64, length: i64) -> String {
    var {output: String = string::new(length), position: i64 = 0};
    if length <= 4 {
        while position < length {
            let byte: i64 = offset >> position * 8 & 255;
            output.push(byte as i8);
            position += 1;
        }
    } else {
        let keys_base: i64 = target.capacity * 16;
        while position + 8 <= length {
            output.{
                push(target.storage[keys_base + offset + position] as i8);
                push(target.storage[keys_base + offset + position + 1] as i8);
                push(target.storage[keys_base + offset + position + 2] as i8);
                push(target.storage[keys_base + offset + position + 3] as i8);
                push(target.storage[keys_base + offset + position + 4] as i8);
                push(target.storage[keys_base + offset + position + 5] as i8);
                push(target.storage[keys_base + offset + position + 6] as i8);
                push(target.storage[keys_base + offset + position + 7] as i8);
            }
            position += 8;
        }
        while position < length {
            output.push(target.storage[keys_base + offset + position] as i8);
            position += 1;
        }
    }
    output
}

// Rehash into a buffer with twice the slots and key space. Tombstones are
// dropped. The old buffer is released only after the new one is ready.
@unsafe
fn grow(target: &mut HashSet, extra_key: i64) -> error? {
    var new_capacity: i64 = target.capacity * 2;
    if target.capacity < 1024 {
        new_capacity = target.capacity * 4
    }
    var new_key_capacity: i64 = target.key_capacity;
    if new_key_capacity < target.key_bytes + extra_key {
        new_key_capacity = target.key_capacity * 2;
        if new_key_capacity < target.key_bytes + extra_key {
            new_key_capacity = target.key_bytes + extra_key + 4096
        }
    }
    let {
        total: i64 = new_capacity * 16 + new_key_capacity + new_capacity,
        new_arena: *u8 = arena::new(total)
    };
    if new_arena == null {
        ret error("hashset: allocation failed")
    }
    let new_storage: *u8 = arena::alloc(new_arena, total, 8);
    if new_storage == null {
        arena::free(new_arena);
        ret error("hashset: allocation failed");
    }
    zero_slots(new_storage, new_capacity);
    zero_control(new_storage, new_capacity, new_key_capacity);

    let {
        old_keys_base: i64 = target.capacity * 16,
        new_keys_base: i64 = new_capacity * 16,
        old_words: *i64 = target.storage as *i64,
        new_words: *i64 = new_storage as *i64,
        old_start: i64 = old_keys_base / 8,
        new_start: i64 = new_keys_base / 8
    };
    var position: i64 = 0;
    while position + 8 <= target.key_bytes {
        new_words[new_start + position / 8] = old_words[old_start + position / 8];
        position += 8;
    }
    while position < target.key_bytes {
        new_storage[new_keys_base + position] = target.storage[old_keys_base + position];
        position += 1;
    }

    let {old_slots: *i64 = target.storage as *i64, new_slots: *i64 = new_storage as *i64};
    var {slot: i64 = 0, used: i64 = 0};
    while slot < target.capacity {
        if target.storage[target.capacity * 16 + target.key_capacity + slot] as i64 >= 128 {
            let {slot_value: i64 = old_slots[slot], hash: i64 = slot_hash_value(slot_value)};
            var new_slot: i64 = hash & new_capacity - 1;
            while new_slots[new_slot] != 0 {
                new_slot = new_slot + 1 & new_capacity - 1;
            }
            new_storage[new_capacity * 16 + new_key_capacity + new_slot] = (128 + (slot_hash_value(slot_value) & 127)) as u8;
            new_slots[new_slot] = slot_value;
            if slot_length(slot_value) == 7 {
                new_slots[new_capacity + new_slot] = old_slots[target.capacity + slot]
            }
            used += 1;
        }
        slot += 1;
    }

    arena::free(target.arena);
    target.arena = new_arena;
    target.storage = new_storage;
    target.capacity = new_capacity;
    target.key_capacity = new_key_capacity;
    target.used = used;
}

// Ensure room for `additional` more members before the next growth.
@unsafe
pub fn reserve(target: &mut HashSet, additional: i64) -> error? {
    if target.storage == null {
        ret error("hashset: invalid set")
    }
    if additional <= 0 {
        ret null
    }
    if target.used > 9223372036854775807 - additional {
        ret error("hashset: capacity overflow")
    }
    let needed: i64 = target.used + additional;
    while needed > target.capacity - target.capacity / 8 {
        let grown: error? = grow(target, 0);
        if grown != null {
            ret grown
        }
    }
}

// Add a member. Adding an existing member is a no-op.
@unsafe
pub fn add(target: &mut HashSet, key: &str) -> error? {
    let {source: *u8 = key.as_ptr() as *u8, length: i64 = key.byte_len()};
    if length <= 4 {
        var {data: i64 = 0, hash: i64 = -3750763034362895579};
        if length >= 1 {
            let byte0: i64 = source[0] as i64;
            data += byte0;
            hash = (hash ^ byte0) * 1099511628211;
        }
        if length >= 2 {
            let byte1: i64 = source[1] as i64;
            data += byte1 << 8;
            hash = (hash ^ byte1) * 1099511628211;
        }
        if length >= 3 {
            let byte2: i64 = source[2] as i64;
            data += byte2 << 16;
            hash = (hash ^ byte2) * 1099511628211;
        }
        if length >= 4 {
            let byte3: i64 = source[3] as i64;
            data += byte3 << 24;
            hash = (hash ^ byte3) * 1099511628211;
        }
        let {
            short_hash: i64 = slot_hash(hash),
            slot_value: i64 = short_slot(short_hash, data, length)
        };
        if target.storage == null {
            ret error("hashset: invalid set")
        }
        if target.used * 8 + 8 > target.capacity * 7 {
            let grown: error? = grow(target, 0);
            if grown != null {
                ret grown
            }
        }
        let {
            slots: *i64 = target.storage as *i64,
            capacity: i64 = target.capacity,
            mask: i64 = capacity - 1
        };
        var slot: i64 = short_hash & mask;
        let {
            ctrl_base: i64 = capacity * 16 + target.key_capacity,
            needle_ctrl: i64 = 128 + (short_hash & 127),
            needle_word: i64 = needle_ctrl * 72340172838076673
        };
        var {
            zero_words: i64[4] = [0, 0, 0, 0],
            needle_words: i64[4] = [needle_word, needle_word, needle_word, needle_word]
        };
        let {
            zero_ptr: *u8 = (&raw zero_words[0]) as *u8,
            needle_ptr: *u8 = (&raw needle_words[0]) as *u8
        };
        var {tombstone: i64 = -1, done: bool = false};
        while done == false {
            if slot + 32 <= capacity {
                let {
                    ctrl_ptr: *u8 = &raw target.storage[ctrl_base + slot],
                    empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, zero_ptr)
                };
                var first_empty: i64 = 32;
                if empty_mask != 0 {
                    first_empty = trailing_zeros(empty_mask)
                }
                var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, needle_ptr);
                while candidates != 0 {
                    let bit: i64 = trailing_zeros(candidates);
                    candidates &= candidates - 1;
                    if slots[slot + bit] == slot_value {
                        ret null
                    }
                }
                if tombstone < 0 {
                    var tm: i64 = 0;
                    while tm < first_empty {
                        if target.storage[ctrl_base + slot + tm] as i64 == 1 {
                            tombstone = slot + tm;
                            break;
                        }
                        tm += 1;
                    }
                }
                if empty_mask != 0 {
                    if tombstone >= 0 {
                        slot = tombstone
                    } else {
                        slot += first_empty;
                        target.used += 1;
                    }
                    done = true;
                } else {
                    slot = slot + 32 & mask
                }
            } else {
                var current: i64 = slots[slot];
                if current == 0 {
                    if tombstone >= 0 {
                        slot = tombstone
                    } else {
                        target.used += 1
                    }
                    done = true;
                } else if current == 1 {
                    if tombstone < 0 {
                        tombstone = slot
                    }
                    slot = slot + 1 & mask;
                } else if current == slot_value {
                    ret null
                } else {
                    slot = slot + 1 & mask
                }
            }
        }
        target.storage[target.capacity * 16 + target.key_capacity + slot] = (128 + (slot_hash_value(slot_value) & 127)) as u8;
        slots[slot] = slot_value;
        target.count += 1;
        ret null;
    }
    add_bytes(target, source, length)
}

@unsafe
fn add_bytes(target: &mut HashSet, source: *u8, length: i64) -> error? {
    if target.storage == null {
        ret error("hashset: invalid set")
    }
    var extra_key: i64 = 0;
    if length > 4 {
        extra_key = length
    }
    if target.used * 8 + 8 > target.capacity * 7 || target.key_bytes + extra_key > target.key_capacity {
        let grown: error? = grow(target, extra_key);
        if grown != null {
            ret grown
        }
    }

    let {
        hash: i64 = slot_hash(hash_bytes(source, length)),
        slots: *i64 = target.storage as *i64,
        capacity: i64 = target.capacity,
        mask: i64 = capacity - 1,
        ctrl_base: i64 = capacity * 16 + target.key_capacity,
        needle_ctrl: i64 = 128 + (hash & 127),
        needle_word: i64 = needle_ctrl * 72340172838076673
    };
    var {
        zero_words: i64[4] = [0, 0, 0, 0],
        needle_words: i64[4] = [needle_word, needle_word, needle_word, needle_word]
    };
    let {
        zero_ptr: *u8 = (&raw zero_words[0]) as *u8,
        needle_ptr: *u8 = (&raw needle_words[0]) as *u8
    };
    var {slot: i64 = hash & mask, tombstone: i64 = -1, done: bool = false};
    while done == false {
        if slot + 32 <= capacity {
            let {
                ctrl_ptr: *u8 = &raw target.storage[ctrl_base + slot],
                empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, zero_ptr)
            };
            var first_empty: i64 = 32;
            if empty_mask != 0 {
                first_empty = trailing_zeros(empty_mask)
            }
            var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, needle_ptr);
            while candidates != 0 {
                let bit: i64 = trailing_zeros(candidates);
                candidates &= candidates - 1;
                let {l: i64 = slot + bit, existing: i64 = slots[l]};
                if existing != 1 && slot_length(existing) == 7 && slot_hash_value(existing) == hash {
                    let {
                        stored_len: i64 = slots[capacity + l],
                        stored_ptr: i64 = slot_data(existing)
                    };
                    if stored_len == length && key_matches_bytes(target,
                        stored_ptr,
                        source,
                        length) {
                        ret null;
                    }
                }
            }
            if tombstone < 0 {
                var tm: i64 = 0;
                while tm < first_empty {
                    if target.storage[ctrl_base + slot + tm] as i64 == 1 {
                        tombstone = slot + tm;
                        break;
                    }
                    tm += 1;
                }
            }
            if empty_mask != 0 {
                if tombstone >= 0 {
                    slot = tombstone
                } else {
                    slot += first_empty;
                    target.used += 1;
                }
                done = true;
            } else {
                slot = slot + 32 & mask
            }
        } else {
            var current: i64 = slots[slot];
            while current != 0 {
                if current == 1 {
                    if tombstone < 0 {
                        tombstone = slot
                    }
                } else if slot_length(current) == 7 && slot_hash_value(current) == hash {
                    let {
                        stored_length: i64 = slots[capacity + slot],
                        stored_data: i64 = slot_data(current)
                    };
                    if stored_length == length && key_matches_bytes(target,
                        stored_data,
                        source,
                        length) {
                        ret null;
                    }
                }
                slot = slot + 1 & mask;
                current = slots[slot];
            }
            if tombstone >= 0 {
                slot = tombstone
            } else {
                target.used += 1
            }
            done = true;
        }
    }

    var {data: i64 = 0, position: i64 = 0};
    if length <= 4 {
        while position < length {
            data += (source[position] as i64) << position * 8;
            position += 1;
        }
        target.storage[target.capacity * 16 + target.key_capacity + slot] = (128 + (hash & 127)) as u8;
        slots[slot] = short_slot(hash, data, length);
    } else {
        data = target.key_bytes;
        let keys_base: i64 = capacity * 16;
        while position + 8 <= length {
            let {
                source_word: *u8 = &raw source[position],
                target_word: *u8 = &raw target.storage[keys_base + target.key_bytes + position]
            };
            (target_word as *i64)[0] = (source_word as *i64)[0];
            position += 8;
        }
        while position < length {
            target.storage[keys_base + target.key_bytes + position] = source[position];
            position += 1;
        }
        target.key_bytes += length;
        target.storage[target.capacity * 16 + target.key_capacity + slot] = (128 + (hash & 127)) as u8;
        slots[slot] = long_slot(hash, data);
        slots[capacity + slot] = length;
    }
    target.count += 1;
}

@unsafe
pub fn has(target: &HashSet, key: &str) -> bool {
    let {source: *u8 = key.as_ptr() as *u8, length: i64 = key.byte_len()};
    if length <= 4 {
        var {data: i64 = 0, hash: i64 = -3750763034362895579};
        if length >= 1 {
            let byte0: i64 = source[0] as i64;
            data += byte0;
            hash = (hash ^ byte0) * 1099511628211;
        }
        if length >= 2 {
            let byte1: i64 = source[1] as i64;
            data += byte1 << 8;
            hash = (hash ^ byte1) * 1099511628211;
        }
        if length >= 3 {
            let byte2: i64 = source[2] as i64;
            data += byte2 << 16;
            hash = (hash ^ byte2) * 1099511628211;
        }
        if length >= 4 {
            let byte3: i64 = source[3] as i64;
            data += byte3 << 24;
            hash = (hash ^ byte3) * 1099511628211;
        }
        let {
            short_hash: i64 = slot_hash(hash),
            slot_value: i64 = short_slot(short_hash, data, length)
        };
        if target.storage == null {
            ret false
        }
        let {
            slots: *i64 = target.storage as *i64,
            capacity: i64 = target.capacity,
            mask: i64 = capacity - 1,
            ctrl_base: i64 = capacity * 16 + target.key_capacity,
            needle_ctrl: i64 = 128 + (short_hash & 127)
        };
        var slot: i64 = short_hash & mask;
        let needle_word: i64 = needle_ctrl * 72340172838076673;
        var {
            zero_words: i64[4] = [0, 0, 0, 0],
            needle_words: i64[4] = [needle_word, needle_word, needle_word, needle_word]
        };
        let {
            zero_ptr: *u8 = (&raw zero_words[0]) as *u8,
            needle_ptr: *u8 = (&raw needle_words[0]) as *u8
        };
        while true {
            if slot + 32 <= capacity {
                let ctrl_ptr: *u8 = &raw target.storage[ctrl_base + slot];
                // A packed slot equal to ours is the key itself, so a hit
                // needs only the H2 mask; the empty mask is for stopping.
                var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, needle_ptr);
                while candidates != 0 {
                    let bit: i64 = trailing_zeros(candidates);
                    candidates &= candidates - 1;
                    if slots[slot + bit] == slot_value {
                        ret true
                    }
                }
                let empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, zero_ptr);
                if empty_mask != 0 {
                    ret false
                }
                slot = slot + 32 & mask;
            } else {
                var current: i64 = slots[slot];
                while current != 0 {
                    if current == slot_value {
                        ret true
                    }
                    slot = slot + 1 & mask;
                    current = slots[slot];
                }
                ret false;
            }
        }
    }
    has_bytes(target, source, length)
}

@unsafe
fn has_bytes(target: &HashSet, source: *u8, length: i64) -> bool {
    if target.storage == null {
        ret false
    }
    let {
        hash: i64 = slot_hash(hash_bytes(source, length)),
        slots: *i64 = target.storage as *i64,
        capacity: i64 = target.capacity,
        mask: i64 = capacity - 1,
        ctrl_base: i64 = capacity * 16 + target.key_capacity,
        needle_ctrl: i64 = 128 + (hash & 127),
        needle_word: i64 = needle_ctrl * 72340172838076673
    };
    var {
        zero_words: i64[4] = [0, 0, 0, 0],
        needle_words: i64[4] = [needle_word, needle_word, needle_word, needle_word]
    };
    let {
        zero_ptr: *u8 = (&raw zero_words[0]) as *u8,
        needle_ptr: *u8 = (&raw needle_words[0]) as *u8
    };
    var slot: i64 = hash & mask;
    while true {
        if slot + 32 <= capacity {
            let ctrl_ptr: *u8 = &raw target.storage[ctrl_base + slot];
            var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, needle_ptr);
            while candidates != 0 {
                let bit: i64 = trailing_zeros(candidates);
                candidates &= candidates - 1;
                let {l: i64 = slot + bit, existing: i64 = slots[l]};
                if existing != 1 && slot_length(existing) == 7 && slot_hash_value(existing) == hash {
                    let {
                        stored_len: i64 = slots[capacity + l],
                        stored_ptr: i64 = slot_data(existing)
                    };
                    if stored_len == length && key_matches_bytes(target,
                        stored_ptr,
                        source,
                        length) {
                        ret true;
                    }
                }
            }
            let empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, zero_ptr);
            if empty_mask != 0 {
                ret false
            }
            slot = slot + 32 & mask;
        } else {
            var current: i64 = slots[slot];
            while current != 0 {
                if current != 1 && slot_length(current) == 7 && slot_hash_value(current) == hash {
                    let {
                        stored_length: i64 = slots[capacity + slot],
                        stored_data: i64 = slot_data(current)
                    };
                    if stored_length == length && key_matches_bytes(target,
                        stored_data,
                        source,
                        length) {
                        ret true;
                    }
                }
                slot = slot + 1 & mask;
                current = slots[slot];
            }
            ret false;
        }
    }
}

@unsafe
pub fn remove(target: &mut HashSet, key: &str) -> error? {
    if target.storage == null {
        ret error("hashset: invalid set")
    }
    let {source: *u8 = key.as_ptr() as *u8, length: i64 = key.byte_len()};
    var {hash: i64 = 0, short_value: i64 = 0};
    if length <= 4 {
        var {data: i64 = 0, fnv: i64 = -3750763034362895579};
        if length >= 1 {
            let byte0: i64 = source[0] as i64;
            data += byte0;
            fnv = (fnv ^ byte0) * 1099511628211;
        }
        if length >= 2 {
            let byte1: i64 = source[1] as i64;
            data += byte1 << 8;
            fnv = (fnv ^ byte1) * 1099511628211;
        }
        if length >= 3 {
            let byte2: i64 = source[2] as i64;
            data += byte2 << 16;
            fnv = (fnv ^ byte2) * 1099511628211;
        }
        if length >= 4 {
            let byte3: i64 = source[3] as i64;
            data += byte3 << 24;
            fnv = (fnv ^ byte3) * 1099511628211;
        }
        hash = slot_hash(fnv);
        short_value = short_slot(hash, data, length);
    } else {
        hash = slot_hash(hash_bytes(source, length))
    }
    let {
        slots: *i64 = target.storage as *i64,
        capacity: i64 = target.capacity,
        mask: i64 = capacity - 1
    };
    var slot: i64 = hash & mask;
    let {
        ctrl_base: i64 = capacity * 16 + target.key_capacity,
        needle_ctrl: i64 = 128 + (hash & 127),
        needle_word: i64 = needle_ctrl * 72340172838076673
    };
    var {
        zero_words: i64[4] = [0, 0, 0, 0],
        needle_words: i64[4] = [needle_word, needle_word, needle_word, needle_word]
    };
    let {
        zero_ptr: *u8 = (&raw zero_words[0]) as *u8,
        needle_ptr: *u8 = (&raw needle_words[0]) as *u8
    };
    if length <= 4 {
        var done: bool = false;
        while done == false {
            if slot + 32 <= capacity {
                let ctrl_ptr: *u8 = &raw target.storage[ctrl_base + slot];
                var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, needle_ptr);
                while candidates != 0 {
                    let bit: i64 = trailing_zeros(candidates);
                    candidates &= candidates - 1;
                    let l: i64 = slot + bit;
                    if slots[l] == short_value {
                        target.storage[ctrl_base + l] = 1 as u8;
                        slots[l] = 1;
                        target.count -= 1;
                        ret null;
                    }
                }
                let empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, zero_ptr);
                if empty_mask != 0 {
                    ret error("hashset: missing key")
                }
                slot = slot + 32 & mask;
            } else {
                var short_current: i64 = slots[slot];
                if short_current == 0 {
                    ret error("hashset: missing key")
                } else if short_current == short_value {
                    target.storage[target.capacity * 16 + target.key_capacity + slot] = 1 as u8;
                    slots[slot] = 1;
                    target.count -= 1;
                    ret null;
                }
                slot = slot + 1 & mask;
            }
        }
    } else {
        ret remove_bytes(target, source, length)
    }
}

@unsafe
fn remove_bytes(target: &mut HashSet, source: *u8, length: i64) -> error? {
    if target.storage == null {
        ret error("hashset: invalid set")
    }
    let {
        hash: i64 = slot_hash(hash_bytes(source, length)),
        slots: *i64 = target.storage as *i64,
        capacity: i64 = target.capacity,
        mask: i64 = capacity - 1,
        ctrl_base: i64 = capacity * 16 + target.key_capacity,
        needle_ctrl: i64 = 128 + (hash & 127),
        needle_word: i64 = needle_ctrl * 72340172838076673
    };
    var {
        zero_words: i64[4] = [0, 0, 0, 0],
        needle_words: i64[4] = [needle_word, needle_word, needle_word, needle_word]
    };
    let {
        zero_ptr: *u8 = (&raw zero_words[0]) as *u8,
        needle_ptr: *u8 = (&raw needle_words[0]) as *u8
    };
    var {slot: i64 = hash & mask, done: bool = false};
    while done == false {
        if slot + 32 <= capacity {
            let ctrl_ptr: *u8 = &raw target.storage[ctrl_base + slot];
            var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, needle_ptr);
            while candidates != 0 {
                let bit: i64 = trailing_zeros(candidates);
                candidates &= candidates - 1;
                let {l: i64 = slot + bit, current: i64 = slots[l]};
                if current != 1 && slot_length(current) == 7 && slot_hash_value(current) == hash {
                    let {
                        stored_len: i64 = slots[capacity + l],
                        stored_ptr: i64 = slot_data(current)
                    };
                    if stored_len == length && key_matches_bytes(target,
                        stored_ptr,
                        source,
                        length) {
                        target.storage[ctrl_base + l] = 1 as u8;
                        slots[l] = 1;
                        target.count -= 1;
                        ret null;
                    }
                }
            }
            let empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, zero_ptr);
            if empty_mask != 0 {
                ret error("hashset: missing key")
            }
            slot = slot + 32 & mask;
        } else {
            var tail_current: i64 = slots[slot];
            while tail_current != 0 {
                if tail_current != 1 {
                    if slot_length(tail_current) == 7 && slot_hash_value(tail_current) == hash {
                        let {
                            stored_length: i64 = slots[capacity + slot],
                            stored_data: i64 = slot_data(tail_current)
                        };
                        if stored_length == length && key_matches_bytes(target,
                            stored_data,
                            source,
                            length) {
                            target.storage[target.capacity * 16 + target.key_capacity + slot] = 1 as u8;
                            slots[slot] = 1;
                            target.count -= 1;
                            ret null;
                        }
                    }
                }
                slot = slot + 1 & mask;
                tail_current = slots[slot];
            }
            ret error("hashset: missing key");
        }
    }
}

// Members as a JSON array of strings, in table order.
@unsafe
pub fn values_json(target: &HashSet) -> String {
    var output: String = string::new(0);
    output.push(91 as i8);
    if target.storage != null {
        let {slots: *i64 = target.storage as *i64, capacity: i64 = target.capacity};
        var {slot: i64 = 0, count: i64 = 0};
        while slot < capacity {
            if target.storage[capacity * 16 + target.key_capacity + slot] as i64 >= 128 {
                let slot_value: i64 = slots[slot];
                if count > 0 {
                    output.push(44 as i8);
                }
                var length: i64 = slot_length(slot_value);
                let data: i64 = slot_data(slot_value);
                if length == 7 {
                    length = slots[capacity + slot]
                }
                let key: String = key_copy(target, data, length);
                json::push_string(&mut output, key.as_str());
                count += 1;
            }
            slot += 1;
        }
    }
    output.push(93 as i8);
    output
}

// Members as a JSON object with `null` values, in table order.
@unsafe
pub fn to_json(target: &HashSet) -> String {
    var output: String = string::new(0);
    output.push(123 as i8);
    if target.storage != null {
        let {slots: *i64 = target.storage as *i64, capacity: i64 = target.capacity};
        var {slot: i64 = 0, count: i64 = 0};
        while slot < capacity {
            if target.storage[capacity * 16 + target.key_capacity + slot] as i64 >= 128 {
                let slot_value: i64 = slots[slot];
                if count > 0 {
                    output.push(44 as i8);
                }
                var length: i64 = slot_length(slot_value);
                let data: i64 = slot_data(slot_value);
                if length == 7 {
                    length = slots[capacity + slot]
                }
                let key: String = key_copy(target, data, length);
                json::push_string(&mut output, key.as_str());
                output.{
                    push(58 as i8);
                    append_str("null");
                }
                count += 1;
            }
            slot += 1;
        }
    }
    output.push(125 as i8);
    output
}

// Replace `output` with the members of a JSON object. Any object is accepted;
// its values are ignored.
pub fn from_json(output: &mut HashSet, text: &str) -> error? {
    if set::is_set(text) == false {
        ret error("hashset: expected a JSON object")
    }
    clear(output);
    var parsed: Map = map::from_literal(text);
    let values: String = map::keys_json(&parsed);
    map::free(&mut parsed);
    var {length: i64 = 0, length_error: error? = null};
    length, length_error = json::array_length(values.as_str(), "");
    if length_error != null {
        ret length_error
    }
    var index: i64 = 0;
    while index < length {
        let {
            path: String = index.to_string(),
            key: String = json::string_at(values.as_str(), path.as_str()),
            added: error? = add(output, key.as_str())
        };
        if added != null {
            ret added
        }
        index += 1;
    }
}

// A set parsed from a JSON object; empty when the input is invalid.
pub fn parse(text: &str) -> HashSet {
    var result: HashSet = new();
    let parsed: error? = from_json(&mut result, text);
    if parsed != null {
        clear(&mut result);
    }
    result
}

// Add every member of `other` to `target`.
@unsafe
pub fn union(target: &mut HashSet, other: &HashSet) -> error? {
    if other.storage == null {
        ret error("hashset: invalid set")
    }
    if target.storage == other.storage {
        ret null
    }
    let needed: i64 = target.used + other.count;
    while needed > target.capacity || target.key_bytes + other.key_bytes > target.key_capacity {
        let grown: error? = grow(target, other.key_bytes);
        if grown != null {
            ret grown
        }
    }
    let slots: *i64 = other.storage as *i64;
    var slot: i64 = 0;
    while slot < other.capacity {
        if other.storage[other.capacity * 16 + other.key_capacity + slot] as i64 >= 128 {
            let {
                slot_value: i64 = slots[slot],
                length: i64 = slot_length(slot_value),
                data: i64 = slot_data(slot_value)
            };
            var added: error? = null;
            if length == 7 {
                added = add_bytes(target,
                    &raw other.storage[other.capacity * 16 + data],
                    slots[other.capacity + slot]);
            } else {
                let {
                    union_hash: i64 = slot_hash_value(slot_value),
                    union_slot_value: i64 = short_slot(union_hash, data, length),
                    union_slots: *i64 = target.storage as *i64,
                    union_capacity: i64 = target.capacity,
                    union_mask: i64 = union_capacity - 1
                };
                var union_slot: i64 = union_hash & union_mask;
                let {
                    union_ctrl_base: i64 = union_capacity * 16 + target.key_capacity,
                    union_needle_ctrl: i64 = 128 + (union_hash & 127),
                    union_needle_word: i64 = union_needle_ctrl * 72340172838076673
                };
                var union_zero_words: i64[4] = [0, 0, 0, 0];
                var union_needle_words: i64[4] = [union_needle_word,
                    union_needle_word,
                    union_needle_word,
                    union_needle_word];
                let {
                    union_zero_ptr: *u8 = (&raw union_zero_words[0]) as *u8,
                    union_needle_ptr: *u8 = (&raw union_needle_words[0]) as *u8
                };
                var {
                    union_tombstone: i64 = -1,
                    union_found: bool = false,
                    union_done: bool = false
                };
                while union_done == false {
                    if union_slot + 32 <= union_capacity {
                        let {
                            ctrl_ptr: *u8 = &raw target.storage[union_ctrl_base + union_slot],
                            empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, union_zero_ptr)
                        };
                        var first_empty: i64 = 32;
                        if empty_mask != 0 {
                            first_empty = trailing_zeros(empty_mask)
                        }
                        var before: i64 = 4294967295;
                        if first_empty < 32 {
                            before = (1 << first_empty) - 1
                        }
                        var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr,
                            union_needle_ptr) & before;
                        var found_match: bool = false;
                        while candidates != 0 {
                            let bit: i64 = trailing_zeros(candidates);
                            candidates &= candidates - 1;
                            if union_slots[union_slot + bit] == union_slot_value {
                                found_match = true;
                                break;
                            }
                        }
                        if found_match {
                            union_found = true;
                            union_done = true;
                        } else {
                            if union_tombstone < 0 {
                                var tm: i64 = 0;
                                while tm < first_empty {
                                    if target.storage[union_ctrl_base + union_slot + tm] as i64 == 1 {
                                        union_tombstone = union_slot + tm;
                                        break;
                                    }
                                    tm += 1;
                                }
                            }
                            if empty_mask != 0 {
                                if union_tombstone >= 0 {
                                    union_slot = union_tombstone
                                } else {
                                    union_slot += first_empty;
                                    target.used += 1;
                                }
                                target.storage[target.capacity * 16 + target.key_capacity + union_slot] = (128 + (union_hash & 127)) as u8;
                                union_slots[union_slot] = union_slot_value;
                                target.count += 1;
                                union_found = true;
                                union_done = true;
                            } else {
                                union_slot = union_slot + 32 & union_mask
                            }
                        }
                    } else {
                        var union_current: i64 = union_slots[union_slot];
                        if union_current == 0 {
                            if union_tombstone >= 0 {
                                union_slot = union_tombstone
                            } else {
                                target.used += 1
                            }
                            target.storage[target.capacity * 16 + target.key_capacity + union_slot] = (128 + (union_hash & 127)) as u8;
                            union_slots[union_slot] = union_slot_value;
                            target.count += 1;
                            union_found = true;
                            union_done = true;
                        } else if union_current == 1 {
                            if union_tombstone < 0 {
                                union_tombstone = union_slot
                            }
                            union_slot = union_slot + 1 & union_mask;
                        } else if union_current == union_slot_value {
                            union_found = true;
                            union_done = true;
                        } else {
                            union_slot = union_slot + 1 & union_mask
                        }
                    }
                }
                if union_found == false {
                    if union_tombstone >= 0 {
                        union_slot = union_tombstone
                    } else {
                        target.used += 1
                    }
                    target.storage[target.capacity * 16 + target.key_capacity + union_slot] = (128 + (union_hash & 127)) as u8;
                    union_slots[union_slot] = union_slot_value;
                    target.count += 1;
                }
                added = null;
            }
            if added != null {
                ret added
            }
        }
        slot += 1;
    }
}

// Keep only members that are also present in `other`.
@unsafe
pub fn intersection(target: &mut HashSet, other: &HashSet) -> error? {
    if other.storage == null {
        ret error("hashset: invalid set")
    }
    let slots: *i64 = target.storage as *i64;
    var slot: i64 = 0;
    while slot < target.capacity {
        if target.storage[target.capacity * 16 + target.key_capacity + slot] as i64 >= 128 {
            let {
                slot_value: i64 = slots[slot],
                length: i64 = slot_length(slot_value),
                data: i64 = slot_data(slot_value)
            };
            var present: bool = false;
            if length == 7 {
                present = has_bytes(other,
                    &raw target.storage[target.capacity * 16 + data],
                    slots[target.capacity + slot]);
            } else {
                let {
                    inter_hash: i64 = slot_hash_value(slot_value),
                    inter_slot_value: i64 = short_slot(inter_hash, data, length),
                    inter_slots: *i64 = other.storage as *i64,
                    inter_capacity: i64 = other.capacity,
                    inter_mask: i64 = inter_capacity - 1
                };
                var inter_slot: i64 = inter_hash & inter_mask;
                let {
                    inter_ctrl_base: i64 = inter_capacity * 16 + other.key_capacity,
                    inter_needle_ctrl: i64 = 128 + (inter_hash & 127),
                    inter_needle_word: i64 = inter_needle_ctrl * 72340172838076673
                };
                var inter_zero_words: i64[4] = [0, 0, 0, 0];
                var inter_needle_words: i64[4] = [inter_needle_word,
                    inter_needle_word,
                    inter_needle_word,
                    inter_needle_word];
                let {
                    inter_zero_ptr: *u8 = (&raw inter_zero_words[0]) as *u8,
                    inter_needle_ptr: *u8 = (&raw inter_needle_words[0]) as *u8
                };
                present = false;
                var inter_done: bool = false;
                while inter_done == false {
                    if inter_slot + 32 <= inter_capacity {
                        let {
                            ctrl_ptr: *u8 = &raw other.storage[inter_ctrl_base + inter_slot],
                            empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr, inter_zero_ptr)
                        };
                        var first_empty: i64 = 32;
                        if empty_mask != 0 {
                            first_empty = trailing_zeros(empty_mask)
                        }
                        var before: i64 = 4294967295;
                        if first_empty < 32 {
                            before = (1 << first_empty) - 1
                        }
                        var candidates: i64 = avx2_cmpeq_mask_u8x32(ctrl_ptr,
                            inter_needle_ptr) & before;
                        var found_match: bool = false;
                        while candidates != 0 {
                            let bit: i64 = trailing_zeros(candidates);
                            candidates &= candidates - 1;
                            if inter_slots[inter_slot + bit] == inter_slot_value {
                                found_match = true;
                                break;
                            }
                        }
                        if found_match {
                            present = true;
                            inter_done = true;
                        } else if empty_mask != 0 {
                            inter_done = true
                        } else {
                            inter_slot = inter_slot + 32 & inter_mask
                        }
                    } else {
                        var inter_current: i64 = inter_slots[inter_slot];
                        if inter_current == 0 {
                            inter_done = true
                        } else if inter_current == inter_slot_value {
                            present = true;
                            inter_done = true;
                        } else {
                            inter_slot = inter_slot + 1 & inter_mask
                        }
                    }
                }
            }
            if present == false {
                target.storage[target.capacity * 16 + target.key_capacity + slot] = 1 as u8;
                slots[slot] = 1;
                target.count -= 1;
            }
        }
        slot += 1;
    }
}
