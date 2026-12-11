// Hash maps for Protea, in the style of Go's builtin maps.
//
// Import with `use std::hashmap;`. A `HashMap` is an open-addressing table of
// string keys to `i64` values:
//
//   * `set`, `get`, `has` and `remove` are O(1) expected time;
//   * building n members is O(n) expected time, with no per-member
//     allocation: key bytes are packed into the map's own arena;
//   * `with_capacity` and `reserve` pre-size the table and avoid rehashing.
//
// The live representation is the table itself, not a JSON document, so an
// insertion never rewrites the whole container. `std::map` still owns the
// canonical-JSON case: use it when the map has to be readable by `std::json`
// as a live JSON object, or when values are arbitrary JSON (nested objects,
// arrays, strings, numbers, booleans). Use `HashMap` when the map is an
// in-memory index of numbers.
//
// A `HashMap` owns one arena and must be released with `free`. The handle is
// an ordinary value (raw pointers and counters), so it can be returned, stored
// and passed by reference.
//
// Iteration order is the table's slot order, not insertion order. There is no
// slot iterator yet: read a member back with `get` after `set`, or keep the
// keys yourself.

use std::arena;
use std::string;

// Each slot is self-contained in 32 bytes, so a probe loads one cache line and
// gets everything the comparison needs:
//
//   [0]  FULL hash (0 empty, -1 tombstone)
//   [1]  value
//   [2]  key length
//   [3]  key bytes when the key is at most 8 bytes long, otherwise the
//        address of the key in the long-key area
//
// Keys longer than eight bytes live in a bump area after the slots. Earlier
// versions kept hashes, values, key starts, key lengths and key words in five
// separate arrays, so one probe touched five cache lines; that cost more than
// the comparison itself once the table outgrew the cache.
const SLOT_WORDS: i64 = 4;
const SLOT_BYTES: i64 = 32;
const INLINE_BYTES: i64 = 8;

pub type HashMap {
    arena: *u8,
    storage: *u8,
    capacity: i64,
    count: i64,
    used: i64,
    key_bytes: i64,
    key_capacity: i64,
}

fn empty_map() -> HashMap {
    ret HashMap {
        arena: null,
        storage: null,
        capacity: 0,
        count: 0,
        used: 0,
        key_bytes: 0,
        key_capacity: 0,
    };
}

inline fn slot_hash(hash: i64) -> i64 {
    // 0 marks an empty slot and -1 a tombstone; neither may be a live hash.
    if hash == 0 || hash == -1 {
        ret -2;
    }
    ret hash;
}

@nonnull
fn hash_string(value: &str) -> i64 {
    // An unsigned view makes every byte a 0..255 value on its own: the sign
    // fixup the signed view needed added a branch (or a cmov) per byte to
    // the innermost loop of every lookup.
    let source: *u8 = value.as_ptr() as *u8;
    let length: i64 = value.byte_len();
    var hash: i64 = -3750763034362895579;
    var position: i64 = 0;
    while position < length {
        hash = (hash ^ source[position] as i64) * 1099511628211;
        position += 1;
    }
    ret hash;
}

@unsafe
fn slot_region(target: &HashMap) -> *i64 {
    ret target.storage as *i64;
}

@unsafe
fn key_region(target: &HashMap) -> *u8 {
    let base: *u8 = target.storage;
    ret &raw base[target.capacity * SLOT_BYTES];
}

// Smallest power-of-two capacity that keeps `count` members under a 3/4 load.
fn capacity_for(count: i64) -> i64 {
    var slots: i64 = 8;
    while slots * 3 < count * 4 {
        slots *= 2;
    }
    ret slots;
}

fn allocate(slot_count: i64, key_capacity: i64) -> HashMap {
    let total: i64 = slot_count * SLOT_BYTES + key_capacity;
    let arena_pointer: *u8 = arena::new(total);
    if arena_pointer == null {
        ret empty_map();
    }
    let storage: *u8 = arena::alloc(arena_pointer, total, 8);
    if storage == null {
        arena::free(arena_pointer);
        ret empty_map();
    }
    var position: i64 = 0;
    while position < total {
        storage[position] = 0;
        position += 1;
    }
    ret HashMap {
        arena: arena_pointer,
        storage: storage,
        capacity: slot_count,
        count: 0,
        used: 0,
        key_bytes: 0,
        key_capacity: key_capacity,
    };
}

// Empty map with `capacity` slots (rounded up to a power of two, at least 8).
pub fn new_capacity(minimum: i64) -> HashMap {
    var actual: i64 = capacity_for(minimum);
    ret allocate(actual, actual * 8);
}

pub fn new() -> HashMap {
    ret new_capacity(8);
}

// Empty map with room for `capacity` members before the next growth.
pub fn with_capacity(members: i64) -> HashMap {
    if members <= 0 {
        ret new();
    }
    ret new_capacity(members);
}

pub fn free(target: &mut HashMap) {
    if target.arena != null {
        arena::free(target.arena);
    }
    (*target) = empty_map();
}

// Remove every member, keeping the current allocation.
@unsafe
pub fn clear(target: &mut HashMap) {
    if target.storage == null {
        ret;
    }
    let slots: *i64 = slot_region(target);
    var slot: i64 = 0;
    while slot < target.capacity {
        slots[slot * SLOT_WORDS] = 0;
        slot += 1;
    }
    target.count = 0;
    target.used = 0;
    target.key_bytes = 0;
}

pub fn len(target: &HashMap) -> i64 {
    ret target.count;
}

// Number of slots currently allocated.
pub fn capacity(target: &HashMap) -> i64 {
    ret target.capacity;
}

// Compare the key stored in `slot` with `key`, reading only that slot.
@unsafe
@nonnull
fn key_equals(target: &HashMap, slot: i64, key: &str) -> bool {
    let slots: *i64 = target.storage as *i64;
    let base: i64 = slot * SLOT_WORDS;
    let length: i64 = slots[base + 2];
    if length != key.byte_len() {
        ret false;
    }
    let source: *u8 = key.as_ptr() as *u8;
    let payload: i64 = slots[base + 3];
    if length <= INLINE_BYTES {
        // The key shares the slot's cache line, so the comparison needs no
        // second load and no bounds check: the stored length bounds it. The
        // packed word is stored little-endian, so its bytes in memory are the
        // key bytes in order; comparing through a byte view avoids one
        // variable shift, a mask, and a materialized boolean per byte.
        let packed_bytes: *u8 = (slots as i64 + (base + 3) * 8) as *u8;
        if length == INLINE_BYTES {
            // A full word is one compare, and the load stays inside the key.
            ret (packed_bytes as *u64)[0] == (source as *u64)[0];
        }
        // Four bytes at a time while they fit: an unaligned 32-bit load is one
        // instruction on x86 and never reads past `length`, so a 5-7 byte key
        // pays one word compare plus a short tail instead of five loop trips.
        let packed_words: *u32 = packed_bytes as *u32;
        let source_words: *u32 = source as *u32;
        var position: i64 = 0;
        var remaining: i64 = length;
        var word_index: i64 = 0;
        while remaining >= 4 {
            if packed_words[word_index] != source_words[word_index] {
                ret false;
            }
            word_index += 1;
            position += 4;
            remaining -= 4;
        }
        while position < length {
            if packed_bytes[position] != source[position] {
                ret false;
            }
            position += 1;
        }
        ret true;
    }
    let stored: *u8 = payload as *u8;
    var offset: i64 = 0;
    while offset < length {
        if stored[offset] != source[offset] {
            ret false;
        }
        offset += 1;
    }
    ret true;
}

// Copy `key` into `slot`: inline when it fits, otherwise into the long-key
// area. Returns false when the key area is full.
@unsafe
fn store_key(target: &mut HashMap, slot: i64, key: &str) -> bool {
    let length: i64 = key.byte_len();
    let source: *u8 = key.as_ptr() as *u8;
    let slots: *i64 = target.storage as *i64;
    let base: i64 = slot * SLOT_WORDS;
    if length <= INLINE_BYTES {
        // Zero the word and write the key bytes into it in order; the slot is
        // little-endian, so no shift, mask, or constant per byte is needed.
        slots[base + 3] = 0;
        let packed_bytes: *u8 = (slots as i64 + (base + 3) * 8) as *u8;
        var position: i64 = 0;
        while position < length {
            packed_bytes[position] = source[position];
            position += 1;
        }
        ret true;
    }
    if target.key_bytes + length > target.key_capacity {
        ret false;
    }
    let area: *u8 = key_region(target);
    let start: i64 = target.key_bytes;
    var offset: i64 = 0;
    while offset < length {
        area[start + offset] = source[offset];
        offset += 1;
    }
    target.key_bytes = start + length;
    slots[base + 3] = (&raw area[start]) as i64;
    ret true;
}

// Rebuild the table with at least twice the slots, dropping tombstones and
// compacting long keys into the new block. The old block is released after
// the new table is filled.
@unsafe
fn grow(target: &mut HashMap, extra: i64) {
    var next_capacity: i64 = target.capacity * 2;
    if next_capacity < 8 {
        next_capacity = 8;
    }
    while next_capacity * 3 < (target.count + extra) * 4 {
        next_capacity *= 2;
    }
    var next_key_capacity: i64 = target.key_capacity * 2;
    if next_key_capacity < 64 {
        next_key_capacity = 64;
    }

    var next: HashMap = allocate(next_capacity, next_key_capacity);
    if next.storage == null {
        ret;
    }
    let mask: i64 = next_capacity - 1;
    let next_slots: *i64 = slot_region(&next);
    let next_area: *u8 = key_region(&next);
    var key_cursor: i64 = 0;

    // A map that never allocated (empty_map) has no old block to copy from.
    if target.capacity > 0 {
        let slots: *i64 = slot_region(target);
        var slot: i64 = 0;
        while slot < target.capacity {
            let hash: i64 = slots[slot * SLOT_WORDS];
            if hash != 0 && hash != -1 {
                let length: i64 = slots[slot * SLOT_WORDS + 2];
                let payload: i64 = slots[slot * SLOT_WORDS + 3];
                var placed: i64 = hash & mask;
                while next_slots[placed * SLOT_WORDS] != 0 {
                    placed = (placed + 1) & mask;
                }
                let next_base: i64 = placed * SLOT_WORDS;
                next_slots[next_base] = hash;
                next_slots[next_base + 1] = slots[slot * SLOT_WORDS + 1];
                next_slots[next_base + 2] = length;
                if length <= INLINE_BYTES {
                    next_slots[next_base + 3] = payload;
                } else {
                    let stored: *u8 = payload as *u8;
                    var position: i64 = 0;
                    while position < length {
                        next_area[key_cursor + position] = stored[position];
                        position += 1;
                    }
                    next_slots[next_base + 3] = (&raw next_area[key_cursor]) as i64;
                    key_cursor += length;
                }
            }
            slot += 1;
        }
    }
    next.count = target.count;
    next.used = target.count;
    next.key_bytes = key_cursor;

    if target.arena != null {
        arena::free(target.arena);
    }
    (*target) = next;
}

// Make room for `additional` new members without rehashing.
pub fn reserve(target: &mut HashMap, additional: i64) {
    if additional <= 0 {
        ret;
    }
    if target.capacity == 0 || (target.used + additional) * 4 > target.capacity * 3 {
        grow(target, additional);
    }
}

// Slot of `key`, or -1 when absent.
@unsafe
fn find(target: &HashMap, key: &str) -> i64 {
    var hash: i64 = hash_string(key);
    // 0 marks an empty slot and -1 a tombstone, so neither may be a live hash.
    if hash == 0 || hash == -1 {
        hash = -2;
    }
    let slots: *i64 = target.storage as *i64;
    let mask: i64 = target.capacity - 1;
    var slot: i64 = hash & mask;
    var probes: i64 = 0;
    while probes <= mask {
        let stored: i64 = slots[slot * SLOT_WORDS];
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
pub fn set(target: &mut HashMap, key: &str, value: i64) -> error? {
    let length: i64 = key.byte_len();
    let needed: i64 = length;
    if target.capacity == 0
        || (target.used + 1) * 4 > target.capacity * 3
        || (length > INLINE_BYTES && target.key_bytes + needed > target.key_capacity)
    {
        grow(target, 1);
        // A failed grow leaves the table untouched; report instead of writing
        // past the key arena.
        if target.capacity == 0
            || (target.used + 1) * 4 > target.capacity * 3
            || (length > INLINE_BYTES && target.key_bytes + needed > target.key_capacity)
        {
            ret error("hashmap: out of memory");
        }
    }

    var hash: i64 = hash_string(key);
    if hash == 0 || hash == -1 {
        hash = -2;
    }
    let slots: *i64 = target.storage as *i64;
    let mask: i64 = target.capacity - 1;
    var slot: i64 = hash & mask;
    var tombstone: i64 = -1;
    while true {
        let stored: i64 = slots[slot * SLOT_WORDS];
        if stored == 0 {
            break;
        }
        if stored == -1 {
            if tombstone < 0 {
                tombstone = slot;
            }
        } else if stored == hash && key_equals(target, slot, key) {
            slots[slot * SLOT_WORDS + 1] = value;
            ret null;
        }
        slot = (slot + 1) & mask;
    }

    var reused: bool = false;
    if tombstone >= 0 {
        slot = tombstone;
        reused = true;
    }
    if store_key(target, slot, key) == false {
        // The long-key area filled between the check above and this write;
        // grow and retry once from the top so the insertion stays atomic.
        grow(target, 1);
        ret set(target, key, value);
    }
    slots[slot * SLOT_WORDS] = hash;
    slots[slot * SLOT_WORDS + 1] = value;
    slots[slot * SLOT_WORDS + 2] = length;
    target.count += 1;
    if reused == false {
        target.used += 1;
    }
    ret null;
}

pub fn has(target: &HashMap, key: &str) -> bool {
    if target.capacity == 0 {
        ret false;
    }
    ret find(target, key) >= 0;
}

@unsafe
pub fn get(target: &HashMap, key: &str) -> (i64, error?) {
    if target.capacity > 0 {
        let slot: i64 = find(target, key);
        if slot >= 0 {
            let slots: *i64 = target.storage as *i64;
            ret slots[slot * SLOT_WORDS + 1], null;
        }
    }
    ret 0, error("hashmap: missing key");
}

// Value of `key`, or `fallback` when the key is absent.
@unsafe
pub fn get_or(target: &HashMap, key: &str, fallback: i64) -> i64 {
    if target.capacity > 0 {
        let slot: i64 = find(target, key);
        if slot >= 0 {
            let slots: *i64 = target.storage as *i64;
            ret slots[slot * SLOT_WORDS + 1];
        }
    }
    ret fallback;
}

@unsafe
pub fn remove(target: &mut HashMap, key: &str) -> error? {
    if target.capacity > 0 {
        let slot: i64 = find(target, key);
        if slot >= 0 {
            let slots: *i64 = target.storage as *i64;
            slots[slot * SLOT_WORDS] = -1;
            target.count -= 1;
            ret null;
        }
    }
    ret error("hashmap: missing key");
}
