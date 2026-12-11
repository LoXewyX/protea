// JSON-object maps for Protea.
//
// Import with `use std::map;`. A `Map` is its own type, so a binding, a
// parameter or a return value says "map" instead of the very general
// `String`. Its text is a canonical JSON object kept in a buffer the map owns,
// so `Map::as_str` is directly readable by `std::json`: `json::has_key`,
// `json::raw_value`, `json::i64_value`, `json::has_path` and the `*_at`
// accessors all work on the same text. Nested objects and arrays are stored as
// raw JSON with `set_raw` and reached with the `*_at` path accessors.
//
// Keys are always text (`&str`). A map does not accept integers, floats,
// chars, structs or function pointers as keys: every key is one unambiguous
// spelling, and numeric keys would need a formatting rule that can drift
// (`1`, `1.0`, `"1"`). Convert the value yourself (for example with
// `to_string`) and pass the text.
//
// A map owns its text and index arena blocks; copies of the handle alias the
// same state, so release it once with `map::free`. The type is a plain handle
// (arena and byte pointers plus counters), so it can be returned, stored and
// passed by reference.
//
// Two storage modes mirror fixed and dynamic arrays:
//
//   * `new()` returns a dynamic map. The `set_*` functions grow it as needed.
//   * `new_static(capacity)` returns a pre-sized map. The `try_set_*`
//     functions never reallocate it; an insertion that would exceed its
//     capacity reports an error instead.
//
// New keys append in place and replacements shift the text around the value,
// so keys keep insertion order. Removal is lazy: it unlinks the member from
// the index and overwrites the member (and its separator comma) with zero
// bytes instead of moving the tail. A raw NUL cannot occur in valid JSON, so
// the next read that needs the document compacts the holes in one pass and
// the output is compact again (`{"a":1,"b":2}`). A persistent
// open-addressing index over the top-level members makes lookup and insertion
// O(1) expected; replacements still move the text tail (O(n) bytes) but do not
// rescan or revalidate the document, and the index follows the shifted
// offsets. The bulk
// `merge_nulls`/`retain_nulls` helpers build a temporary index and run in
// O(n + m) expected time. Keys may
// contain dots and other characters because map operations address top-level
// keys literally. The `*_at` functions use dotted paths: `\.` and `\\` read a
// literal dot or backslash, and `escape_path_segment` escapes a segment built
// from untrusted text.

use std::arena;
use std::array;
use std::display;
use std::json;
use std::raw;
use std::string;

// A JSON object as a live value. The text lives in `bytes[0..length]`; the
// buffer is an arena block owned by this handle and grows by reallocating.
//
// `index` is a persistent open-addressing table over the top-level members.
// Each bucket is two i64 words: hash and entry index + 1 (0 means empty,
// hash -1 a tombstone). `entries` is a compact insertion-ordered array of six
// i64 words per member: member start, key length, value delta, value length,
// previous live entry, next live entry. Offsets after a replacement are
// adjusted through that contiguous array, not the sparse hash table. The
// index is an accelerator only: when `index_ready` is 0 every read falls back
// to the linear JSON scan, and the next mutation rebuilds it. `holes` counts
// the zeroed bytes left by lazy removals; any read that needs canonical text
// compacts them first.
pub type Map {
    arena: *u8,
    bytes: *u8,
    length: i64,
    capacity: i64,
    index_arena: *u8,
    index: *i64,
    index_capacity: i64,
    index_length: i64,
    entries_arena: *u8,
    entries: *i64,
    entry_capacity: i64,
    entry_count: i64,
    live_head: i64,
    live_tail: i64,
    index_delta: i64,
    index_ready: i64,
    holes: i64,
}

fn empty_map() -> Map {
    ret Map {
        arena: null,
        bytes: null,
        length: 0,
        capacity: 0,
        index_arena: null,
        index: null,
        index_capacity: 0,
        index_length: 0,
        entries_arena: null,
        entries: null,
        entry_capacity: 0,
        entry_count: 0,
        live_head: -1,
        live_tail: -1,
        index_delta: 0,
        index_ready: 0,
        holes: 0,
    };
}

// A map with room for `capacity` bytes, still empty.
fn map_with_capacity(capacity: i64) -> Map {
    var map: Map = empty_map();
    var want: i64 = capacity;
    if want < 8 {
        want = 8;
    }
    let block: *u8 = arena::new(want + 64);
    if block == null {
        ret map;
    }
    let storage: *u8 = arena::alloc(block, want, 8);
    if storage == null {
        arena::free(block);
        ret map;
    }
    map.arena = block;
    map.bytes = storage;
    map.capacity = want;
    ret map;
}

// Remove the zero bytes left by lazy removals. A raw NUL cannot occur in
// valid JSON text, so every zero in the buffer is a hole. Compaction resets
// the index: the next index operation rebuilds it from the compacted text.
@unsafe
fn compact_holes_pointer(map: *Map) {
    let bytes: *u8 = (*map).bytes;
    let length: i64 = (*map).length;
    // Copy into a fresh block instead of moving bytes in place: a borrowed
    // `&str` view may still point into the old text, and arena release keeps
    // the old block alive. This is what makes compaction safe under `&Map`.
    let block: *u8 = arena::new(length + 64);
    var storage: *u8 = null;
    if block != null {
        storage = arena::alloc(block, length, 8);
    }
    var read: i64 = 0;
    var write: i64 = 0;
    if storage != null {
        while read < length {
            let byte: u8 = bytes[read];
            if byte != 0 {
                storage[write] = byte;
                write += 1;
            }
            read += 1;
        }
        (*map).arena = block;
        (*map).bytes = storage;
        (*map).capacity = length;
        (*map).length = write;
    } else {
        // Allocation failure is the only case that compacts in place; the
        // text stays correct even if an outstanding view would be invalid.
        while read < length {
            let fallback_byte: u8 = bytes[read];
            if fallback_byte != 0 {
                bytes[write] = fallback_byte;
                write += 1;
            }
            read += 1;
        }
        (*map).length = write;
    }
    (*map).holes = 0;
    (*map).index_ready = 0;
    (*map).index_delta = 0;
}

@unsafe
fn compact_holes(map: &Map) {
    if map.holes == 0 || map.bytes == null {
        ret;
    }
    let pointer: *Map = raw::transmute_pointer<u8, Map>(raw::bytes_of<Map>(map));
    compact_holes_pointer(pointer);
}

// Borrowed text without compacting. Hot indexed paths use this so a removal
// phase does not turn into one compaction per removal; the holes are valid
// only to the index, never to a JSON parser or `as_str`.
fn raw_text(map: &Map) -> &str {
    if map.bytes == null || map.length == 0 {
        ret "";
    }
    ret string::from_parts(map.bytes as *i8, map.length);
}

// Borrowed canonical text of the map, or "" for a released handle.
fn text(map: &Map) -> &str {
    compact_holes(map);
    ret raw_text(map);
}

// --- Persistent member index ------------------------------------------------
//
// Hash buckets are two words (hash, entry + 1); entries are four words (key
// start, key end, value start, value end) in insertion order. A deleted entry
// keeps its position but has value_start = -1, so offsets never need to be
// renumbered. Offsets after an edit are shifted by walking the compact entry
// array. `0` hashes are empty buckets and `-1` tombstones.

@unsafe
inline fn bucket_word(map: &Map, bucket: i64, word: i64) -> i64 {
    ret map.index[bucket * 2 + word];
}

@unsafe
inline fn bucket_set_word(map: &Map, bucket: i64, word: i64, value: i64) {
    map.index[bucket * 2 + word] = value;
}

@unsafe
inline fn entry_word(map: &Map, entry: i64, word: i64) -> i64 {
    ret map.entries[entry * 6 + word];
}

@unsafe
inline fn entry_set_word(map: &Map, entry: i64, word: i64, value: i64) {
    map.entries[entry * 6 + word] = value;
}

// Entry layout: member start (the key's opening quote), key body length,
// value delta from the member start, value length. Only the member start has
// to move when an edit shifts the text tail.
@unsafe
inline fn entry_member_start(map: &Map, entry: i64) -> i64 {
    ret entry_word(map, entry, 0) + map.index_delta;
}

@unsafe
inline fn entry_key_start(map: &Map, entry: i64) -> i64 {
    ret entry_member_start(map, entry) + 1;
}

@unsafe
inline fn entry_key_end(map: &Map, entry: i64) -> i64 {
    ret entry_member_start(map, entry) + 1 + entry_word(map, entry, 1);
}

@unsafe
inline fn entry_value_start(map: &Map, entry: i64) -> i64 {
    ret entry_member_start(map, entry) + entry_word(map, entry, 2);
}

@unsafe
inline fn entry_value_stop(map: &Map, entry: i64) -> i64 {
    ret entry_member_start(map, entry) + entry_word(map, entry, 2) + entry_word(map, entry, 3);
}

@unsafe
inline fn entry_deleted(map: &Map, entry: i64) -> bool {
    ret entry_word(map, entry, 3) < 0;
}

@unsafe
fn index_allocate(map: &mut Map, capacity: i64) -> bool {
    var want: i64 = capacity;
    if want < 8 {
        want = 8;
    }
    let bytes: i64 = want * 16;
    let block: *u8 = arena::new(bytes + 32);
    if block == null {
        ret false;
    }
    let storage: *u8 = arena::alloc(block, bytes, 8);
    if storage == null {
        arena::free(block);
        ret false;
    }
    let slots: *i64 = raw::transmute_pointer<u8, i64>(storage);
    var position: i64 = 0;
    while position < want * 2 {
        slots[position] = 0;
        position += 1;
    }
    if map.index_arena != null {
        arena::free(map.index_arena);
    }
    map.index_arena = block;
    map.index = slots;
    map.index_capacity = want;
    map.index_length = 0;
    ret true;
}

@unsafe
fn entries_allocate(map: &mut Map, capacity: i64) -> bool {
    var want: i64 = capacity;
    if want < 8 {
        want = 8;
    }
    let bytes: i64 = want * 48;
    let block: *u8 = arena::new(bytes + 32);
    if block == null {
        ret false;
    }
    let storage: *u8 = arena::alloc(block, bytes, 8);
    if storage == null {
        arena::free(block);
        ret false;
    }
    let rows: *i64 = raw::transmute_pointer<u8, i64>(storage);
    if map.entries_arena != null && map.entries != null {
        var copy: i64 = 0;
        while copy < map.entry_count * 6 {
            rows[copy] = map.entries[copy];
            copy += 1;
        }
        arena::free(map.entries_arena);
    }
    map.entries_arena = block;
    map.entries = rows;
    map.entry_capacity = want;
    ret true;
}

@unsafe
fn index_init_empty(map: &mut Map) {
    map.index_delta = 0;
    map.live_head = -1;
    map.live_tail = -1;
    map.entries_arena = null;
    map.entries = null;
    map.entry_capacity = 0;
    map.entry_count = 0;
    if index_allocate(map, 8) {
        map.index_ready = 1;
    } else {
        map.index_ready = 0;
    }
}

inline fn map_key_hash(key: &str) -> i64 {
    let hash: i64 = hash_string(key);
    if hash == 0 {
        ret 1;
    }
    ret hash;
}

// Build the member index of a lazy map through a shared reference. `Map` is a
// plain handle, so a copied handle is safe to mutate and store back; only the
// index and entries pointers change unless compaction runs.
@unsafe
fn index_ensure_shared(map: &Map) {
    // `Map` is a plain handle: build the index on a local copy and write the
    // counters back. The text itself is not moved (compaction allocates a new
    // block and leaves the old one alive), so views borrowed from it stay
    // valid, and the first lookup of a lazy map pays the build once.
    let pointer: *Map = raw::transmute_pointer<u8, Map>(raw::bytes_of<Map>(map));
    var copy: Map = pointer[0];
    index_ensure(&mut copy);
    pointer[0] = copy;
}

// Bucket of `key`, -1 when absent, -2 when the index is unavailable and -3
// when the stored spelling uses escapes (caller falls back to the scan).
@unsafe
fn index_find(map: &Map, key: &str) -> i64 {
    if map.index_ready == 0 {
        index_ensure_shared(map);
    }
    if map.index_ready == 0 || map.index == null || map.index_capacity == 0 {
        ret -2;
    }
    let capacity: i64 = map.index_capacity;
    let mask: i64 = capacity - 1;
    let hash: i64 = map_key_hash(key);
    let slots: *i64 = map.index;
    let rows: *i64 = map.entries;
    let source: *i8 = map.bytes as *i8;
    let length: i64 = map.length;
    let delta: i64 = map.index_delta;
    let wanted: i64 = key.byte_len();
    let wanted_source: *i8 = key.as_ptr();
    var bucket: i64 = hash & mask;
    var probes: i64 = 0;
    while probes < capacity {
        let stored: i64 = slots[bucket * 2];
        if stored == 0 {
            ret -1;
        }
        if stored != -1 && stored == hash {
            let entry: i64 = slots[bucket * 2 + 1] - 1;
            let member: i64 = rows[entry * 6] + delta;
            let key_start: i64 = member + 1;
            let key_end: i64 = key_start + rows[entry * 6 + 1];
            if key_end - key_start == wanted {
                // Compare the stored spelling with the wanted key directly:
                // one bounds check for the whole span instead of two calls to
                // `byte_at` per byte.
                if key_start < 0 || key_end > length {
                    ret -1;
                }
                var matches: bool = true;
                var position: i64 = 0;
                while position < wanted {
                    if source[key_start + position] != wanted_source[position]
                    {
                        matches = false;
                        position = wanted;
                    } else {
                        position += 1;
                    }
                }
                if matches {
                    ret bucket;
                }
            }
            var cursor: i64 = key_start;
            var escaped: bool = false;
            while cursor < key_end {
                if byte_at(source, length, cursor) == 92 {
                    escaped = true;
                    cursor = key_end;
                } else {
                    cursor += 1;
                }
            }
            if escaped {
                ret -3;
            }
        }
        bucket = (bucket + 1) & mask;
        probes += 1;
    }
    ret -1;
}

@unsafe
inline fn index_bucket_of(map: &Map, bucket: i64) -> i64 {
    ret bucket_word(map, bucket, 1) - 1;
}

// Append an entry row and return its index. Grows the compact array by
// doubling; the old block is abandoned like every arena allocation.
@unsafe
fn index_append_entry(
    map: &mut Map, member_start: i64, key_length: i64,
    value_delta: i64, value_length: i64
) -> i64 {
    if map.entry_count >= map.entry_capacity {
        if entries_allocate(map, map.entry_capacity * 2) == false {
            map.index_ready = 0;
            ret -1;
        }
    }
    let entry: i64 = map.entry_count;
    entry_set_word(map, entry, 0, member_start - map.index_delta);
    entry_set_word(map, entry, 1, key_length);
    entry_set_word(map, entry, 2, value_delta);
    entry_set_word(map, entry, 3, value_length);
    entry_set_word(map, entry, 4, map.live_tail);
    entry_set_word(map, entry, 5, -1);
    if map.live_tail >= 0 {
        entry_set_word(map, map.live_tail, 5, entry);
    } else {
        map.live_head = entry;
    }
    map.live_tail = entry;
    map.entry_count += 1;
    ret entry;
}

@unsafe
fn bucket_place(map: &mut Map, hash: i64, entry: i64) {
    let capacity: i64 = map.index_capacity;
    let mask: i64 = capacity - 1;
    var bucket: i64 = hash & mask;
    var tombstone: i64 = -1;
    var probes: i64 = 0;
    while probes < capacity {
        let stored: i64 = bucket_word(map, bucket, 0);
        if stored == 0 {
            break;
        }
        if stored == -1 && tombstone < 0 {
            tombstone = bucket;
        }
        bucket = (bucket + 1) & mask;
        probes += 1;
    }
    if bucket_word(map, bucket, 0) == 0 && tombstone >= 0 {
        bucket = tombstone;
    }
    bucket_set_word(map, bucket, 0, hash);
    bucket_set_word(map, bucket, 1, entry + 1);
}

// Rebuild buckets and entries from the current text. Used after a wholesale
// assignment and when the load factor would exceed 0.7.
@unsafe
fn index_rebuild(map: &mut Map) -> bool {
    map.index_ready = 0;
    let count: i64 = count_members_text(text(map));
    if index_allocate(map, index_capacity(count + 1)) == false {
        ret false;
    }
    if entries_allocate(map, count + 8) == false {
        ret false;
    }
    map.entry_count = 0;
    map.live_head = -1;
    map.live_tail = -1;
    map.index_delta = 0;
    let source: *i8 = map.bytes as *i8;
    let length: i64 = map.length;
    var cursor: i64 = skip_ws(source, length, 0);
    if cursor >= length || byte_at(source, length, cursor) != 123 {
        ret false;
    }
    cursor = skip_ws(source, length, cursor + 1);
    while cursor < length && byte_at(source, length, cursor) != 125 {
        let key_start: i64 = cursor + 1;
        let key_end: i64 = scan_string(source, length, key_start);
        if key_end < 0 {
            ret false;
        }
        let body_end: i64 = key_end - 1;
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_stop: i64 = value_end(source, length, value_start);
        if value_stop < 0 {
            ret false;
        }
        var hash: i64 = hash_decoded_key(source, length, key_start, body_end);
        if hash == 0 {
            hash = 1;
        }
        let entry: i64 = index_append_entry(
            map, cursor, body_end - key_start,
            value_start - cursor, value_stop - value_start
        );
        if entry < 0 {
            ret false;
        }
        bucket_place(map, hash, entry);
        cursor = skip_ws(source, length, value_stop);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    map.index_length = map.entry_count;
    map.index_ready = 1;
    ret true;
}

@unsafe
fn index_ensure(map: &mut Map) {
    if map.index_ready == 0 {
        if map.holes != 0 {
            compact_holes(map);
        }
        index_rebuild(map);
    }
}

// Apply a tail shift of `delta` bytes to every live entry whose member starts
// at or after `threshold`. The live entries form a doubly linked list in text
// order, so an edit at the front or the back is O(1): advance the global base
// to move the whole suffix at once, or leave it alone when nothing follows the
// edit. Only a middle edit walks the cheaper live side.
@unsafe
fn index_shift_offsets(map: &mut Map, threshold: i64, delta: i64) {
    if map.index_ready == 0 || map.entries == null || delta == 0 {
        ret;
    }
    if map.live_head < 0 {
        ret;
    }
    if entry_member_start(map, map.live_head) >= threshold {
        map.index_delta += delta;
        ret;
    }
    if entry_member_start(map, map.live_tail) < threshold {
        ret;
    }
    var node: i64 = map.live_head;
    var before: i64 = 0;
    let half: i64 = map.index_length / 2;
    while node >= 0 && before <= half && entry_member_start(map, node) < threshold {
        before += 1;
        node = entry_word(map, node, 5);
    }
    if node < 0 || before > half {
        var tail_node: i64 = map.live_tail;
        while tail_node >= 0 && entry_member_start(map, tail_node) >= threshold {
            map.entries[tail_node * 6] += delta;
            tail_node = entry_word(map, tail_node, 4);
        }
    } else {
        map.index_delta += delta;
        var walk: i64 = map.live_head;
        var count: i64 = 0;
        while count < before {
            map.entries[walk * 6] -= delta;
            walk = entry_word(map, walk, 5);
            count += 1;
        }
    }
}

@unsafe
fn index_set_value_end(map: &mut Map, entry: i64, value_start: i64, value_stop: i64) {
    if map.index_ready == 0 || map.entries == null || entry < 0 {
        ret;
    }
    let member: i64 = entry_member_start(map, entry);
    entry_set_word(map, entry, 2, value_start - member);
    entry_set_word(map, entry, 3, value_stop - value_start);
}

@unsafe
fn index_delete(map: &mut Map, bucket: i64) {
    if map.index_ready == 0 || map.index == null || bucket < 0 {
        ret;
    }
    if bucket_word(map, bucket, 0) == 0 || bucket_word(map, bucket, 0) == -1 {
        ret;
    }
    let entry: i64 = index_bucket_of(map, bucket);
    if entry >= 0 && entry < map.entry_count {
        let previous: i64 = entry_word(map, entry, 4);
        let following: i64 = entry_word(map, entry, 5);
        if previous >= 0 {
            entry_set_word(map, previous, 5, following);
        } else {
            map.live_head = following;
        }
        if following >= 0 {
            entry_set_word(map, following, 4, previous);
        } else {
            map.live_tail = previous;
        }
        entry_set_word(map, entry, 3, -1);
    }
    map.index_length -= 1;
    // Backward-shift deletion: refill the hole with the next member of the
    // probe chain, so no tombstone is left behind and lookups stay short as
    // members are removed one after another.
    let capacity: i64 = map.index_capacity;
    let mask: i64 = capacity - 1;
    var hole: i64 = bucket;
    var scan: i64 = (hole + 1) & mask;
    while true {
        let stored: i64 = bucket_word(map, scan, 0);
        if stored == 0 {
            bucket_set_word(map, hole, 0, 0);
            bucket_set_word(map, hole, 1, 0);
            ret;
        }
        let home: i64 = stored & mask;
        var movable: bool = false;
        if scan > hole {
            if home <= hole || home > scan {
                movable = true;
            }
        } else if home <= hole && home > scan {
            movable = true;
        }
        if movable {
            bucket_set_word(map, hole, 0, stored);
            bucket_set_word(map, hole, 1, bucket_word(map, scan, 1));
            hole = scan;
        }
        scan = (scan + 1) & mask;
    }
}

// Read an integer from a value span that the index already located.
fn parse_i64_span(document: &str, start: i64, end: i64) -> (i64, error?) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var cursor: i64 = start;
    if cursor >= end {
        ret 0, error("json: invalid number");
    }
    var negative: bool = false;
    if byte_at(source, length, cursor) == 45 {
        negative = true;
        cursor += 1;
        if cursor >= end {
            ret 0, error("json: invalid number");
        }
    }
    var value: i64 = 0;
    var digits: i64 = 0;
    var overflow: bool = false;
    while cursor < end {
        let byte: i64 = byte_at(source, length, cursor);
        if byte < 48 || byte > 57 {
            ret 0, error("json: expected an integer");
        }
        let digit: i64 = byte - 48;
        let limit: i64 = 922337203685477580;
        if value > limit || (value == limit && digit > 7) {
            overflow = true;
        } else {
            value = value * 10 + digit;
        }
        digits += 1;
        cursor += 1;
    }
    if digits == 0 {
        ret 0, error("json: invalid number");
    }
    if overflow {
        ret 0, error("json: integer out of range");
    }
    if negative {
        ret -value, null;
    }
    ret value, null;
}

@unsafe
fn reserve(map: &mut Map, needed: i64) -> bool {
    if needed <= map.capacity {
        ret true;
    }
    var want: i64 = map.capacity * 2;
    if want < needed {
        want = needed;
    }
    if want < 8 {
        want = 8;
    }
    let block: *u8 = arena::new(want + 64);
    if block == null {
        ret false;
    }
    let storage: *u8 = arena::alloc(block, want, 8);
    if storage == null {
        arena::free(block);
        ret false;
    }
    var index: i64 = 0;
    while index < map.length {
        storage[index] = map.bytes[index];
        index += 1;
    }
    if map.arena != null {
        arena::free(map.arena);
    }
    map.arena = block;
    map.bytes = storage;
    map.capacity = want;
    ret true;
}

fn buffer_assign(map: &mut Map, value: &str) {
    let length: i64 = value.byte_len();
    if reserve(map, length) == false {
        ret;
    }
    let source: *i8 = value.as_ptr();
    var index: i64 = 0;
    while index < length {
        map.bytes[index] = source[index] as u8;
        index += 1;
    }
    map.length = length;
    map.index_ready = 0;
    map.holes = 0;
}

fn buffer_truncate(map: &mut Map, length: i64) {
    if length < 0 {
        map.length = 0;
    } else if length < map.length {
        map.length = length;
    }
}

fn buffer_push(map: &mut Map, byte: i8) {
    if reserve(map, map.length + 1) == false {
        ret;
    }
    map.bytes[map.length] = byte as u8;
    map.length += 1;
}

fn buffer_append(map: &mut Map, value: &str) {
    buffer_append_range(map, value, 0, value.byte_len());
}

fn buffer_append_range(map: &mut Map, value: &str, start: i64, end: i64) {
    let source: *i8 = value.as_ptr();
    let length: i64 = value.byte_len();
    var first: i64 = start;
    var last: i64 = end;
    if first < 0 {
        first = 0;
    }
    if last > length {
        last = length;
    }
    if last <= first {
        ret;
    }
    if reserve(map, map.length + (last - first)) == false {
        ret;
    }
    var index: i64 = first;
    while index < last {
        map.bytes[map.length] = source[index] as u8;
        map.length += 1;
        index += 1;
    }
}

inline fn byte_at(source: *i8, length: i64, index: i64) -> i64 {
    if index < 0 || index >= length {
        ret -1;
    }
    var byte: i64 = source[index] as i64;
    if byte < 0 {
        byte += 256;
    }
    ret byte;
}

inline fn hex_value(byte: i64) -> i64 {
    if byte >= 48 && byte <= 57 {
        ret byte - 48;
    }
    if byte >= 65 && byte <= 70 {
        ret byte - 55;
    }
    if byte >= 97 && byte <= 102 {
        ret byte - 87;
    }
    ret -1;
}

inline fn skip_ws(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = index;
    while cursor < length {
        let byte: i64 = byte_at(source, length, cursor);
        if byte != 32 && byte != 9 && byte != 10 && byte != 13 {
            ret cursor;
        }
        cursor += 1;
    }
    ret cursor;
}

// Index after a JSON string's closing quote; `index` points after the opening
// quote. Returns -1 for a malformed string.
fn scan_string(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = index;
    while cursor < length {
        let byte: i64 = byte_at(source, length, cursor);
        if byte == 34 {
            ret cursor + 1;
        }
        if byte == 92 {
            cursor += 1;
            if cursor >= length {
                ret -1;
            }
            let escaped: i64 = byte_at(source, length, cursor);
            if escaped == 117 {
                var count: i64 = 0;
                while count < 4 {
                    cursor += 1;
                    if cursor >= length {
                        ret -1;
                    }
                    if hex_value(byte_at(source, length, cursor)) < 0 {
                        ret -1;
                    }
                    count += 1;
                }
            } else if escaped != 34 && escaped != 92 && escaped != 47
                && escaped != 98 && escaped != 102 && escaped != 110
                && escaped != 114 && escaped != 116
            {
                ret -1;
            }
        } else if byte < 32 {
            ret -1;
        }
        cursor += 1;
    }
    ret -1;
}

// Index after a JSON value. The document has already been validated by
// `json::valid`, so this only has to skip balanced containers and strings.
fn value_end(source: *i8, length: i64, index: i64) -> i64 {
    var cursor: i64 = skip_ws(source, length, index);
    if cursor >= length {
        ret -1;
    }
    let byte: i64 = byte_at(source, length, cursor);
    if byte == 34 {
        ret scan_string(source, length, cursor + 1);
    }
    if byte == 123 || byte == 91 {
        var depth: i64 = 0;
        var in_string: bool = false;
        while cursor < length {
            let current: i64 = byte_at(source, length, cursor);
            if in_string {
                if current == 92 {
                    cursor += 2;
                    skip;
                }
                if current == 34 {
                    in_string = false;
                }
            } else {
                if current == 34 {
                    in_string = true;
                } else if current == 123 || current == 91 {
                    depth += 1;
                } else if current == 125 || current == 93 {
                    depth -= 1;
                    if depth == 0 {
                        ret cursor + 1;
                    }
                }
            }
            cursor += 1;
        }
        ret -1;
    }
    while cursor < length {
        let scalar_byte: i64 = byte_at(source, length, cursor);
        if scalar_byte == 44 || scalar_byte == 125 || scalar_byte == 93
            || scalar_byte == 32 || scalar_byte == 9 || scalar_byte == 10
            || scalar_byte == 13
        {
            ret cursor;
        }
        cursor += 1;
    }
    ret cursor;
}

// Length of `map` without its closing brace and surrounding whitespace.
fn trimmed_length(map: &str) -> i64 {
    let source: *i8 = map.as_ptr();
    let length: i64 = map.byte_len();
    var cursor: i64 = length;
    while cursor > 0 {
        let byte: i64 = byte_at(source, length, cursor - 1);
        if byte == 32 || byte == 9 || byte == 10 || byte == 13 {
            cursor -= 1;
        } else {
            break;
        }
    }
    if cursor > 0 && byte_at(source, length, cursor - 1) == 125 {
        cursor -= 1;
    }
    while cursor > 0 {
        let last_byte: i64 = byte_at(source, length, cursor - 1);
        if last_byte == 32 || last_byte == 9 || last_byte == 10 || last_byte == 13 {
            cursor -= 1;
        } else {
            break;
        }
    }
    ret cursor;
}

// Exact byte length after appending an absent member in place.
fn member_append_length(map: &str, key: &str, raw: &str) -> i64 {
    let length: i64 = trimmed_length(map);
    var total: i64 = length + key.byte_len() + raw.byte_len() + 4;
    if length > 1 {
        total += 1;
    }
    ret total;
}

inline fn hex_digit(value: i64) -> i8 {
    if value < 10 {
        ret (48 + value) as i8;
    }
    ret (87 + value) as i8;
}

// Append `value` as a quoted, escaped JSON string directly into the map, so an
// insertion allocates no temporary key String.
fn buffer_push_string(map: &mut Map, value: &str) {
    let source: *i8 = value.as_ptr();
    let length: i64 = value.byte_len();
    buffer_push(map, 34 as i8);
    var cursor: i64 = 0;
    while cursor < length {
        var byte: i64 = source[cursor] as i64;
        if byte < 0 {
            byte += 256;
        }
        if byte == 34 || byte == 92 {
            buffer_push(map, 92 as i8);
            buffer_push(map, byte as i8);
        } else if byte == 8 {
            buffer_push(map, 92 as i8);
            buffer_push(map, 98 as i8);
        } else if byte == 12 {
            buffer_push(map, 92 as i8);
            buffer_push(map, 102 as i8);
        } else if byte == 10 {
            buffer_push(map, 92 as i8);
            buffer_push(map, 110 as i8);
        } else if byte == 13 {
            buffer_push(map, 92 as i8);
            buffer_push(map, 114 as i8);
        } else if byte == 9 {
            buffer_push(map, 92 as i8);
            buffer_push(map, 116 as i8);
        } else if byte < 32 {
            buffer_push(map, 92 as i8);
            buffer_push(map, 117 as i8);
            buffer_push(map, hex_digit(byte / 4096));
            buffer_push(map, hex_digit((byte / 256) % 16));
            buffer_push(map, hex_digit((byte / 16) % 16));
            buffer_push(map, hex_digit(byte % 16));
        } else {
            buffer_push(map, byte as i8);
        }
        cursor += 1;
    }
    buffer_push(map, 34 as i8);
}

// Append an absent member without rebuilding the object.
fn append_member(map: &mut Map, key: &str, raw: &str) {
    let indexed: i64 = map.index_ready;
    let length: i64 = trimmed_length(text(map));
    buffer_truncate(map, length);
    if length > 1 {
        buffer_push(map, 44 as i8);
    }
    let quote_start: i64 = map.length;
    buffer_push_string(map, key);
    let key_end: i64 = map.length - 1;
    buffer_push(map, 58 as i8);
    let value_start: i64 = map.length;
    buffer_append(map, raw);
    let value_stop: i64 = map.length;
    buffer_push(map, 125 as i8);
    if indexed != 0 && map.index_ready != 0 {
        if map.index_length * 10 + 10 > map.index_capacity * 7 {
            index_rebuild(map);
        } else {
            let entry: i64 = index_append_entry(
                map, quote_start, key_end - (quote_start + 1),
                value_start - quote_start, value_stop - value_start
            );
            if entry < 0 {
                map.index_ready = 0;
            } else {
                let source: *i8 = map.bytes as *i8;
                var hash: i64 = hash_decoded_key(
                    source, map.length, quote_start + 1, key_end
                );
                if hash == 0 {
                    hash = 1;
                }
                bucket_place(map, hash, entry);
                map.index_length += 1;
            }
        }
    }
}

// Append `source`'s member token with a null value, without re-quoting it.
fn append_raw_member(map: &mut Map, source: &str, key_start: i64, key_end: i64) {
    let length: i64 = trimmed_length(text(map));
    buffer_truncate(map, length);
    if length > 1 {
        buffer_push(map, 44 as i8);
    }
    buffer_append_range(map, source, key_start, key_end);
    buffer_push(map, 58 as i8);
    buffer_append(map, "null");
    buffer_push(map, 125 as i8);
    map.index_ready = 0;
}

inline fn is_whitespace_byte(byte: i64) -> bool {
    if byte == 32 || byte == 9 || byte == 10 || byte == 13 {
        ret true;
    }
    ret false;
}

// Replace [start, stop) with `raw` inside the map's own buffer. Everything
// outside the value keeps its bytes, so replacing a member never re-encodes
// its key or re-serializes the other members. Doing this in place keeps one
// update from allocating a second copy of the whole document: the shared
// array pool never reclaims freed storage, so a per-update copy would exhaust
// it after a few thousand operations.
@unsafe
fn buffer_replace_range(
    map: &mut Map, start: i64, stop: i64, raw: &str, entry: i64
) {
    let old_length: i64 = map.length;
    let raw_length: i64 = raw.byte_len();
    let new_length: i64 = old_length - (stop - start) + raw_length;
    if reserve(map, new_length) == false {
        ret;
    }
    if raw_length < stop - start {
        string::bytes_move(
            &raw map.bytes[start + raw_length],
            &raw map.bytes[stop],
            old_length - stop
        );
    } else if raw_length > stop - start {
        var large_cursor: i64 = old_length;
        var large_target: i64 = new_length;
        while large_cursor > stop {
            large_cursor -= 1;
            large_target -= 1;
            map.bytes[large_target] = map.bytes[large_cursor];
        }
    }
    let source: *i8 = raw.as_ptr();
    var index: i64 = 0;
    while index < raw_length {
        map.bytes[start + index] = source[index] as u8;
        index += 1;
    }
    map.length = new_length;
    if map.index_ready != 0 {
        index_shift_offsets(map, stop, new_length - old_length);
        index_set_value_end(map, entry, start, start + raw_length);
    }
}

// Start index of the key token that owns the value starting at `value_start`.
// The object has already been validated, so the bytes before the value are
// `"key" :` possibly with whitespace.
fn key_token_start(source: *i8, length: i64, value_start: i64) -> i64 {
    var cursor: i64 = value_start - 1;
    while cursor >= 0 && is_whitespace_byte(byte_at(source, length, cursor)) {
        cursor -= 1;
    }
    if cursor < 0 || byte_at(source, length, cursor) != 58 {
        ret -1;
    }
    cursor -= 1;
    while cursor >= 0 && is_whitespace_byte(byte_at(source, length, cursor)) {
        cursor -= 1;
    }
    if cursor < 0 || byte_at(source, length, cursor) != 34 {
        ret -1;
    }
    cursor -= 1;
    while cursor >= 0 {
        if byte_at(source, length, cursor) == 34 {
            var slashes: i64 = 0;
            var before: i64 = cursor - 1;
            while before >= 0 && byte_at(source, length, before) == 92 {
                slashes += 1;
                before -= 1;
            }
            if slashes % 2 == 0 {
                ret cursor;
            }
        }
        cursor -= 1;
    }
    ret -1;
}

// Turn [start, stop) into a lazy hole. A raw NUL cannot occur in valid JSON,
// so zeroing the member (and the separator comma chosen by `remove`) keeps
// every other offset valid and costs only the removed span, not the tail.
// `text` strips the holes before the text is parsed or exposed.
@unsafe
fn buffer_blank_range(map: &mut Map, start: i64, stop: i64) {
    if start < 0 || stop < start || stop > map.length {
        ret;
    }
    var cursor: i64 = start;
    while cursor < stop {
        map.bytes[cursor] = 0;
        cursor += 1;
    }
    map.holes += stop - start;
}

// True when `text` is a valid JSON object.
pub fn is_map(document: &str) -> bool {
    if json::valid(document) == false {
        ret false;
    }
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    let start: i64 = skip_ws(source, length, 0);
    if start >= length {
        ret false;
    }
    ret byte_at(source, length, start) == 123;
}

// Empty dynamic map.
pub fn new() -> Map {
    var map: Map = map_with_capacity(16);
    buffer_assign(&mut map, "{}");
    ret map;
}

// Empty map with `capacity` bytes reserved. Combined with `try_set_*` this is
// the static mode: the map never reallocates and reports an error when full.
pub fn new_static(capacity: i64) -> Map {
    var map: Map = map_with_capacity(capacity);
    buffer_assign(&mut map, "{}");
    ret map;
}

// Owned map from object text the compiler produced for a `{...}` literal.
//
// A literal whose values are all constants is rendered to one compact JSON
// object at compile time, so this copies that text into owned storage and does
// not validate or index it: the text is known to be a valid object, and the
// index is built on the first lookup or mutation that needs it. Use `from_json`
// for text that comes from anywhere else.
pub fn from_literal(value: &str) -> Map {
    var map: Map = map_with_capacity(value.byte_len());
    buffer_assign(&mut map, value);
    ret map;
}

// Replace `output` with a validated JSON object. Reports an error instead of
// returning an empty map. Duplicate keys are rejected in every object, at any
// depth: this reader is first-wins, while other JSON parsers are last-wins, so
// an ambiguous document would let the two sides disagree about a member.
pub fn from_json(output: &mut Map, document: &str) -> error? {
    if is_map(document) == false {
        ret error("map: expected a JSON object");
    }
    if has_duplicate_keys(document) {
        ret error("map: duplicate key");
    }
    buffer_assign(output, document);
    index_rebuild(output);
    ret null;
}

// Count key separators outside strings in a document already validated.
fn key_count(document: &str) -> i64 {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var cursor: i64 = 0;
    var in_string: bool = false;
    var count: i64 = 0;
    while cursor < length {
        let byte: i64 = byte_at(source, length, cursor);
        if in_string {
            if byte == 92 {
                cursor += 2;
                skip;
            }
            if byte == 34 {
                in_string = false;
            }
        } else if byte == 34 {
            in_string = true;
        } else if byte == 58 {
            count += 1;
        }
        cursor += 1;
    }
    ret count;
}

inline fn hash_byte(hash: i64, byte: i64) -> i64 {
    ret (hash ^ byte) * 1099511628211;
}

inline fn hash_code_point(hash: i64, code: i64) -> i64 {
    var point: i64 = code;
    if point < 0 || point > 1114111 {
        point = 65533;
    }
    if point <= 127 {
        ret hash_byte(hash, point);
    }
    if point <= 2047 {
        var result: i64 = hash_byte(hash, 192 + point / 64);
        ret hash_byte(result, 128 + point % 64);
    }
    if point <= 65535 {
        var three: i64 = hash_byte(hash, 224 + point / 4096);
        three = hash_byte(three, 128 + (point / 64) % 64);
        ret hash_byte(three, 128 + point % 64);
    }
    var four: i64 = hash_byte(hash, 240 + point / 262144);
    four = hash_byte(four, 128 + (point / 4096) % 64);
    four = hash_byte(four, 128 + (point / 64) % 64);
    ret hash_byte(four, 128 + point % 64);
}

// FNV-1a over the key's decoded UTF-8 bytes, so `"a"` and `"\u0061"` hash
// equally. Escaped keys are decoded on the fly; no string is allocated.
fn hash_decoded_key(source: *i8, length: i64, start: i64, end: i64) -> i64 {
    var hash: i64 = -3750763034362895579;
    var cursor: i64 = start;
    while cursor < end {
        var byte: i64 = byte_at(source, length, cursor);
        if byte == 92 && cursor + 1 < end {
            let escaped: i64 = byte_at(source, length, cursor + 1);
            if escaped == 117 && cursor + 5 < end {
                var code: i64 = 0;
                var digit_index: i64 = 0;
                var code_valid: bool = true;
                while digit_index < 4 {
                    let digit: i64 = hex_value(
                        byte_at(source, length, cursor + 2 + digit_index)
                    );
                    if digit < 0 {
                        code_valid = false;
                        digit_index = 4;
                    } else {
                        code = code * 16 + digit;
                        digit_index += 1;
                    }
                }
                var next: i64 = cursor + 6;
                if code_valid && code >= 55296 && code <= 56319
                    && next + 6 <= end
                {
                    if byte_at(source, length, next) == 92
                        && byte_at(source, length, next + 1) == 117
                    {
                        var low: i64 = 0;
                        var low_index: i64 = 0;
                        var low_valid: bool = true;
                        while low_index < 4 {
                            let low_digit: i64 = hex_value(
                                byte_at(source, length, next + 2 + low_index)
                            );
                            if low_digit < 0 {
                                low_valid = false;
                                low_index = 4;
                            } else {
                                low = low * 16 + low_digit;
                                low_index += 1;
                            }
                        }
                        if low_valid && low >= 56320 && low <= 57343 {
                            code = 65536 + (code - 55296) * 1024
                                + (low - 56320);
                            next += 6;
                        }
                    }
                }
                if !code_valid || (code >= 55296 && code <= 57343) {
                    code = 65533;
                }
                hash = hash_code_point(hash, code);
                cursor = next;
                skip;
            }
            var decoded: i64 = escaped;
            if escaped == 98 {
                decoded = 8;
            } else if escaped == 102 {
                decoded = 12;
            } else if escaped == 110 {
                decoded = 10;
            } else if escaped == 114 {
                decoded = 13;
            } else if escaped == 116 {
                decoded = 9;
            }
            hash = hash_byte(hash, decoded);
            cursor += 2;
            skip;
        }
        hash = hash_byte(hash, byte);
        cursor += 1;
    }
    ret hash;
}

// Compare two key bodies by their decoded text. Only hash collisions reach
// this path, so the two temporary strings are rare.
fn same_decoded_key(
    document: &str,
    first_start: i64,
    first_end: i64,
    second_start: i64,
    second_end: i64
) -> bool {
    let first: String = json::string_span(
        document, first_start - 1, first_end + 1
    );
    let second: String = json::string_span(
        document, second_start - 1, second_end + 1
    );
    let equal: bool = first.as_str() == second.as_str();
    first.free();
    second.free();
    ret equal;
}

// True when any object in the document repeats a decoded key, at any depth.
// The document has already been validated and nesting is capped at 64 by
// `json::valid`, so a fixed object stack is enough. One hash table is shared by
// every object: each entry carries its object's start, so equal keys in two
// different objects are not duplicates. Flat documents take one pass, the same
// as the old top-level check; escaping is hashed in decoded form so `"a"` and
// `"\u0061"` collide.
fn has_duplicate_keys(document: &str) -> bool {
    let count: i64 = key_count(document);
    if count < 2 {
        ret false;
    }
    let capacity: i64 = index_capacity(count);
    let mask: i64 = capacity - 1;
    var slots: i64[] = array::new<i64>(capacity * 3);
    var position: i64 = 0;
    while position < capacity * 3 {
        slots.push(0);
        position += 1;
    }
    var stack: i64[] = array::new<i64>(64);
    position = 0;
    while position < 64 {
        stack.push(0);
        position += 1;
    }

    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var cursor: i64 = 0;
    var depth: i64 = 0;
    var kinds: i64 = 0;
    var state: i64 = 0;
    var object_depth: i64 = 0;
    var duplicate: bool = false;
    while duplicate == false {
        if state == 0 {
            cursor = skip_ws(source, length, cursor);
            if cursor >= length {
                break;
            }
            let byte: i64 = byte_at(source, length, cursor);
            if byte == 34 {
                cursor = scan_string(source, length, cursor + 1);
                state = 1;
            } else if byte == 123 {
                stack[object_depth] = cursor;
                object_depth += 1;
                depth += 1;
                kinds = (kinds << 1) | 1;
                cursor += 1;
                state = 2;
            } else if byte == 91 {
                depth += 1;
                kinds = kinds << 1;
                cursor += 1;
                state = 4;
            } else {
                cursor = value_end(source, length, cursor);
                state = 1;
            }
            if cursor < 0 {
                break;
            }
        } else if state == 1 {
            if depth == 0 {
                break;
            }
            cursor = skip_ws(source, length, cursor);
            if cursor >= length {
                break;
            }
            let separator: i64 = byte_at(source, length, cursor);
            let object_top: bool = (kinds & 1) != 0;
            if separator == 44 {
                cursor += 1;
                if object_top {
                    state = 3;
                } else {
                    state = 0;
                }
            } else if separator == 125 {
                depth -= 1;
                kinds = kinds >> 1;
                object_depth -= 1;
                cursor += 1;
                state = 1;
            } else if separator == 93 {
                depth -= 1;
                kinds = kinds >> 1;
                cursor += 1;
                state = 1;
            } else {
                break;
            }
        } else if state == 2 {
            cursor = skip_ws(source, length, cursor);
            if cursor >= length {
                break;
            }
            if byte_at(source, length, cursor) == 125 {
                depth -= 1;
                kinds = kinds >> 1;
                object_depth -= 1;
                cursor += 1;
                state = 1;
            } else {
                state = 3;
            }
        } else if state == 3 {
            if byte_at(source, length, cursor) != 34 {
                break;
            }
            let key_start: i64 = cursor + 1;
            let key_end: i64 = scan_string(source, length, key_start);
            if key_end < 0 {
                break;
            }
            let object_start: i64 = stack[object_depth - 1];
            let key_hash: i64 = hash_decoded_key(
                source, length, key_start, key_end - 1
            );
            var slot: i64 = key_hash & mask;
            while slots[slot * 3] != 0 {
                if slots[slot * 3] == object_start + 1 {
                    let candidate_start: i64 = slots[slot * 3 + 1];
                    let candidate_end: i64 = slots[slot * 3 + 2];
                    if same_decoded_key(
                        document,
                        candidate_start,
                        candidate_end,
                        key_start,
                        key_end - 1
                    ) {
                        duplicate = true;
                        break;
                    }
                }
                slot = (slot + 1) & mask;
            }
            if duplicate {
                break;
            }
            slots[slot * 3] = object_start + 1;
            slots[slot * 3 + 1] = key_start;
            slots[slot * 3 + 2] = key_end - 1;

            cursor = skip_ws(source, length, key_end);
            if cursor >= length || byte_at(source, length, cursor) != 58 {
                break;
            }
            cursor = skip_ws(source, length, cursor + 1);
            state = 0;
        } else {
            cursor = skip_ws(source, length, cursor);
            if cursor >= length {
                break;
            }
            if byte_at(source, length, cursor) == 93 {
                depth -= 1;
                kinds = kinds >> 1;
                cursor += 1;
                state = 1;
            } else {
                state = 0;
            }
        }
    }
    stack.free();
    slots.free();
    ret duplicate;
}

// Duplicate check for a value about to be stored. Scalars skip the scan:
// only an object or array can carry a duplicate member.
fn raw_has_duplicate_keys(raw: &str) -> bool {
    let source: *i8 = raw.as_ptr();
    let length: i64 = raw.byte_len();
    let start: i64 = skip_ws(source, length, 0);
    if start >= length {
        ret false;
    }
    let byte: i64 = byte_at(source, length, start);
    if byte != 123 && byte != 91 {
        ret false;
    }
    ret has_duplicate_keys(raw);
}

// The map text; it is already a JSON document.
pub fn to_json(map: &Map) -> &str {
    ret text(map);
}

// Borrowed raw JSON text of a top-level member, or `""` when absent or when
// the text is not a JSON object. This is the backing operation for `map[key]`:
// it returns a view into `map` and allocates nothing.
pub fn at(map: &str, key: &str) -> &str {
    var start: i64 = 0;
    var stop: i64 = 0;
    let found: i64 = json::field_bounds(map, key, &raw start, &raw stop);
    if found != 0 {
        ret "";
    }
    ret map.slice_span(start, stop);
}

// Span of element `index` in a JSON array, or (-1, -1) when it does not exist.
fn array_element_span(document: &str, index: i64) -> (i64, i64) {
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var cursor: i64 = skip_ws(source, length, 0);
    if cursor >= length || byte_at(source, length, cursor) != 91 {
        ret -1, -1;
    }
    cursor = skip_ws(source, length, cursor + 1);
    var position: i64 = 0;
    while cursor < length {
        if byte_at(source, length, cursor) == 93 {
            ret -1, -1;
        }
        let stop: i64 = value_end(source, length, cursor);
        if stop < 0 {
            ret -1, -1;
        }
        if position == index {
            ret cursor, stop;
        }
        position += 1;
        cursor = skip_ws(source, length, stop);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            ret -1, -1;
        }
    }
    ret -1, -1;
}

// Borrowed raw JSON text of `array[index]`, or `""` when absent or when the
// text is not a JSON array. This backs `m["items"][0]` without allocating.
pub fn at_index(array: &str, index: i64) -> &str {
    if index < 0 {
        ret "";
    }
    let start, stop = array_element_span(array, index);
    if start < 0 {
        ret "";
    }
    ret array.slice_span(start, stop);
}

// Number of top-level members.
pub fn len(map: &Map) -> i64 {
    if map.index_ready != 0 {
        ret map.index_length;
    }
    ret len_text(text(map));
}

fn len_text(map: &str) -> i64 {
    if is_map(map) == false {
        ret 0;
    }
    ret count_members_text(map);
}

// Count top-level members of text already known to be a valid object. Unlike
// `len_text`, this does not validate the document, so `index_rebuild` can size
// its tables without a second full JSON pass.
fn count_members_text(map: &str) -> i64 {
    let source: *i8 = map.as_ptr();
    let length: i64 = map.byte_len();
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    var count: i64 = 0;
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_end: i64 = scan_string(source, length, cursor + 1);
        if key_end < 0 {
            ret count;
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            ret count;
        }
        count += 1;
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    ret count;
}

// True when the top-level object contains `key`.
pub fn has(map: &Map, key: &str) -> bool {
    let slot: i64 = index_find(map, key);
    if slot >= 0 {
        ret true;
    }
    if slot == -1 {
        ret false;
    }
    ret json::has_key(text(map), key);
}

// True when a dotted path resolves inside the map.
pub fn has_path(map: &Map, path: &str) -> bool {
    ret json::has_path(text(map), path);
}

// Escape one path segment so a dot or backslash inside a key is read as data:
// `escape_path_segment("a.b")` is `a\.b`. Build paths from untrusted segments
// with this instead of concatenating them raw.
pub fn escape_path_segment(segment: &str) -> String {
    ret json::escape_path_segment(segment);
}

// Top-level keys as a JSON array of strings, in insertion order.
pub fn keys_json(map: &Map) -> String {
    ret keys_json_text(text(map));
}

fn keys_json_text(map: &str) -> String {
    var output: String = string::new(0);
    output.push(91 as i8);
    if is_map(map) {
        let source: *i8 = map.as_ptr();
        let length: i64 = map.byte_len();
        var cursor: i64 = skip_ws(source, length, 0);
        cursor = skip_ws(source, length, cursor + 1);
        var count: i64 = 0;
        while cursor < length {
            if byte_at(source, length, cursor) == 125 {
                break;
            }
            let key_start: i64 = cursor;
            let key_end: i64 = scan_string(source, length, key_start + 1);
            if key_end < 0 {
                break;
            }
            if count > 0 {
                output.push(44 as i8);
            }
            output.append_range(map, key_start, key_end);
            count += 1;

            let colon: i64 = skip_ws(source, length, key_end);
            let value_start: i64 = skip_ws(source, length, colon + 1);
            let value_end_index: i64 = value_end(source, length, value_start);
            if value_end_index < 0 {
                break;
            }
            cursor = skip_ws(source, length, value_end_index);
            if cursor < length && byte_at(source, length, cursor) == 44 {
                cursor = skip_ws(source, length, cursor + 1);
            } else {
                break;
            }
        }
    }
    output.push(93 as i8);
    ret output;
}

// Short aliases for ergonomic call sites.
pub fn rm(map: &mut Map, key: &str) -> error? {
    ret remove(map, key);
}

// Raw JSON text of a top-level member, or an empty string when absent.
pub fn get_raw(map: &Map, key: &str) -> String {
    ret json::raw_value(text(map), key);
}

// Raw JSON text at a dotted path, or an empty string when absent.
pub fn get_raw_at(map: &Map, path: &str) -> String {
    ret json::raw_at(text(map), path);
}

// Decoded string member, or an empty string when absent or not a string.
pub fn get_str(map: &Map, key: &str) -> String {
    ret json::string_value(text(map), key);
}


// Decoded string at a dotted path.
pub fn get_str_at(map: &Map, path: &str) -> String {
    ret json::string_at(text(map), path);
}

pub fn get_i64(map: &Map, key: &str) -> (i64, error?) {
    let slot: i64 = index_find(map, key);
    if slot >= 0 {
        let entry: i64 = index_bucket_of(map, slot);
        let start: i64 = entry_value_start(map, entry);
        let stop: i64 = entry_value_stop(map, entry);
        ret parse_i64_span(raw_text(map), start, stop);
    }
    ret json::i64_value(text(map), key);
}

pub fn get_i64_at(map: &Map, path: &str) -> (i64, error?) {
    ret json::i64_at(text(map), path);
}

pub fn get_f64(map: &Map, key: &str) -> (f64, error?) {
    ret json::f64_value(text(map), key);
}

pub fn get_f64_at(map: &Map, path: &str) -> (f64, error?) {
    ret json::f64_at(text(map), path);
}

pub fn get_bool(map: &Map, key: &str) -> (bool, error?) {
    ret json::bool_value(text(map), key);
}

pub fn get_bool_at(map: &Map, path: &str) -> (bool, error?) {
    ret json::bool_at(text(map), path);
}

// Insert or replace a member with JSON text. The value must be a complete,
// valid JSON value (object, array, string, number, boolean, or null) and an
// object or array value must not repeat a key at any depth. `check_duplicates`
// is false only for `set<T>`, whose ToJson writers can produce scalars alone,
// so the common generic path keeps its cost.
fn set_raw_inner(
    map: &mut Map, key: &str, raw: &str, check_duplicates: bool
) -> error? {
    if map.holes != 0 {
        compact_holes(map);
    }
    index_ensure(map);
    if json::valid(raw) == false {
        ret error("map: invalid JSON value");
    }
    if check_duplicates && raw_has_duplicate_keys(raw) {
        ret error("map: duplicate key");
    }
    let slot: i64 = index_find(map, key);
    if slot >= 0 {
        let entry: i64 = index_bucket_of(map, slot);
        let indexed_start: i64 = entry_value_start(map, entry);
        let indexed_stop: i64 = entry_value_stop(map, entry);
        buffer_replace_range(map, indexed_start, indexed_stop, raw, entry);
        ret null;
    }
    if slot == -1 {
        append_member(map, key, raw);
        ret null;
    }
    // Escaped key or unavailable index: use the validating linear scan.
    var value_start: i64 = 0;
    var value_stop: i64 = 0;
    let status: i64 = json::field_bounds(
        text(map), key, &raw value_start, &raw value_stop
    );
    if status == -2 {
        ret error("map: expected a JSON object");
    }
    if status == -1 {
        append_member(map, key, raw);
        ret null;
    }
    map.index_ready = 0;
    buffer_replace_range(map, value_start, value_stop, raw, -1);
    ret null;
}

pub fn set_raw(map: &mut Map, key: &str, raw: &str) -> error? {
    ret set_raw_inner(map, key, raw, true);
}

// Static-mode insertion: never grows the map buffer. Reports an error when the
// new document would not fit in the current capacity.
fn try_set_raw_inner(
    map: &mut Map, key: &str, raw: &str, check_duplicates: bool
) -> error? {
    if map.holes != 0 {
        compact_holes(map);
    }
    index_ensure(map);
    if json::valid(raw) == false {
        ret error("map: invalid JSON value");
    }
    if check_duplicates && raw_has_duplicate_keys(raw) {
        ret error("map: duplicate key");
    }
    let slot: i64 = index_find(map, key);
    if slot >= 0 {
        let entry: i64 = index_bucket_of(map, slot);
        let indexed_start: i64 = entry_value_start(map, entry);
        let indexed_stop: i64 = entry_value_stop(map, entry);
        let replaced: i64 = map.length - (indexed_stop - indexed_start) + raw.byte_len();
        if replaced > map.capacity {
            ret error("map: capacity exceeded");
        }
        buffer_replace_range(map, indexed_start, indexed_stop, raw, entry);
        ret null;
    }
    if slot == -1 {
        if member_append_length(text(map), key, raw) > map.capacity {
            ret error("map: capacity exceeded");
        }
        append_member(map, key, raw);
        ret null;
    }
    // Escaped key or unavailable index: use the validating linear scan.
    var value_start: i64 = 0;
    var value_stop: i64 = 0;
    let status: i64 = json::field_bounds(
        text(map), key, &raw value_start, &raw value_stop
    );
    if status == -2 {
        ret error("map: expected a JSON object");
    }
    if status == -1 {
        if member_append_length(text(map), key, raw) > map.capacity {
            ret error("map: capacity exceeded");
        }
        append_member(map, key, raw);
        ret null;
    }
    let linear_replaced: i64 = map.length - (value_stop - value_start) + raw.byte_len();
    if linear_replaced > map.capacity {
        ret error("map: capacity exceeded");
    }
    map.index_ready = 0;
    buffer_replace_range(map, value_start, value_stop, raw, -1);
    ret null;
}

pub fn try_set_raw(map: &mut Map, key: &str, raw: &str) -> error? {
    ret try_set_raw_inner(map, key, raw, true);
}

pub fn set_null(map: &mut Map, key: &str) -> error? {
    ret set_raw(map, key, "null");
}

// Add `key` with a null value in one scan. An existing member is left as-is.
pub fn add_null(map: &mut Map, key: &str) -> error? {
    let status: i64 = json::field_status(text(map), key);
    if status == -2 {
        ret error("map: expected a JSON object");
    }
    if status == 0 {
        ret null;
    }
    append_member(map, key, "null");
    ret null;
}

// Temporary open-addressing index for set operations. Layout:
// [capacity, count, slots..., key starts..., key ends...]. Keys are hashed in
// decoded form, so escaped spellings of the same key collide correctly.
fn index_capacity(count: i64) -> i64 {
    var capacity: i64 = 8;
    while capacity < count * 2 {
        capacity *= 2;
    }
    ret capacity;
}

fn index_new(capacity: i64) -> i64[] {
    var index: i64[] = array::new<i64>(2 + capacity * 3);
    index.push(capacity);
    index.push(0);
    var position: i64 = 0;
    while position < capacity * 3 {
        index.push(0);
        position += 1;
    }
    ret index;
}

fn hash_string(value: &str) -> i64 {
    // An unsigned view removes the per-byte sign fixup (a branch or cmov in
    // the innermost loop of every index lookup).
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

fn index_build(document: &str, capacity: i64) -> i64[] {
    var index: i64[] = index_new(capacity);
    let source: *i8 = document.as_ptr();
    let length: i64 = document.byte_len();
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            break;
        }
        let key: String = json::string_span(document, key_start, key_end);
        let table_capacity: i64 = index[0];
        let mask: i64 = table_capacity - 1;
        var slot: i64 = hash_string(key.as_str()) & mask;
        while index[2 + slot] != 0 {
            slot = (slot + 1) & mask;
        }
        index[2 + slot] = 1;
        index[2 + table_capacity + slot] = key_start;
        index[2 + table_capacity * 2 + slot] = key_end;
        index[1] += 1;
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            break;
        }
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    ret index;
}

// Add every member of `other` with a null value. A temporary hash index of the
// target's decoded keys makes the operation O(n + m) instead of O(n * m).
pub fn merge_nulls(target: &mut Map, other: &Map) -> error? {
    if is_map(text(target)) == false || is_map(text(other)) == false {
        ret error("map: expected a JSON object");
    }
    let target_count: i64 = len(target);
    let other_count: i64 = len(other);
    var index: i64[] = index_build(text(target), index_capacity(target_count + other_count));
    let source: *i8 = text(other).as_ptr();
    let length: i64 = text(other).byte_len();
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let key: String = json::string_span(text(other), key_start, key_end);
        let capacity: i64 = index[0];
        let mask: i64 = capacity - 1;
        var slot: i64 = hash_string(key.as_str()) & mask;
        var present: bool = false;
        while index[2 + slot] != 0 {
            let candidate_start: i64 = index[2 + capacity + slot];
            let candidate_end: i64 = index[2 + capacity * 2 + slot];
            let candidate: String = json::string_span(text(target), candidate_start, candidate_end);
            if candidate.as_str() == key.as_str() {
                present = true;
                break;
            }
            slot = (slot + 1) & mask;
        }
        if present == false {
            let before: i64 = trimmed_length(text(target));
            append_raw_member(target, text(other), key_start, key_end);
            var start: i64 = before;
            if before > 1 {
                start += 1;
            }
            var insert_slot: i64 = hash_string(key.as_str()) & mask;
            while index[2 + insert_slot] != 0 {
                insert_slot = (insert_slot + 1) & mask;
            }
            index[2 + insert_slot] = 1;
            index[2 + capacity + insert_slot] = start;
            index[2 + capacity * 2 + insert_slot] = start + key_end - key_start;
            index[1] += 1;
        }
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    index.free();
    index_rebuild(target);
    ret null;
}

// Keep only members whose key is also present in `other`, rebuilding once. A
// temporary hash index of `other` makes the operation O(n + m).
pub fn retain_nulls(target: &mut Map, other: &Map) -> error? {
    if is_map(text(target)) == false || is_map(text(other)) == false {
        ret error("map: expected a JSON object");
    }
    let other_count: i64 = len(other);
    var index: i64[] = index_build(text(other), index_capacity(other_count));
    let source: *i8 = text(target).as_ptr();
    let length: i64 = text(target).byte_len();
    var output: String = string::new(length);
    output.push(123 as i8);
    var cursor: i64 = skip_ws(source, length, 0);
    cursor = skip_ws(source, length, cursor + 1);
    var count: i64 = 0;
    while cursor < length {
        if byte_at(source, length, cursor) == 125 {
            break;
        }
        let key_start: i64 = cursor;
        let key_end: i64 = scan_string(source, length, key_start + 1);
        if key_end < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let colon: i64 = skip_ws(source, length, key_end);
        let value_start: i64 = skip_ws(source, length, colon + 1);
        let value_end_index: i64 = value_end(source, length, value_start);
        if value_end_index < 0 {
            index.free();
            ret error("map: expected a JSON object");
        }
        let key: String = json::string_span(text(target), key_start, key_end);
        let capacity: i64 = index[0];
        let mask: i64 = capacity - 1;
        var slot: i64 = hash_string(key.as_str()) & mask;
        var present: bool = false;
        while index[2 + slot] != 0 {
            let candidate_start: i64 = index[2 + capacity + slot];
            let candidate_end: i64 = index[2 + capacity * 2 + slot];
            let candidate: String = json::string_span(text(other), candidate_start, candidate_end);
            if candidate.as_str() == key.as_str() {
                present = true;
                break;
            }
            slot = (slot + 1) & mask;
        }
        if present {
            if count > 0 {
                output.push(44 as i8);
            }
            output.append_range(text(target), key_start, key_end);
            output.push(58 as i8);
            output.append_range(text(target), value_start, value_end_index);
            count += 1;
        }
        cursor = skip_ws(source, length, value_end_index);
        if cursor < length && byte_at(source, length, cursor) == 44 {
            cursor = skip_ws(source, length, cursor + 1);
        } else {
            break;
        }
    }
    output.push(125 as i8);
    index.free();
    buffer_assign(target, output.as_str());
    output.free();
    index_rebuild(target);
    ret null;
}

pub fn try_set_null(map: &mut Map, key: &str) -> error? {
    ret try_set_raw(map, key, "null");
}

// Static-mode `add_null`: one scan, no growth, error when full.
pub fn try_add_null(map: &mut Map, key: &str) -> error? {
    let status: i64 = json::field_status(text(map), key);
    if status == -2 {
        ret error("map: expected a JSON object");
    }
    if status == 0 {
        ret null;
    }
    if member_append_length(text(map), key, "null") > map.capacity {
        ret error("map: capacity exceeded");
    }
    append_member(map, key, "null");
    ret null;
}

// Remove a top-level member. Reports an error when the key is absent.
pub fn remove(map: &mut Map, key: &str) -> error? {
    index_ensure(map);
    let slot: i64 = index_find(map, key);
    var value_start: i64 = 0;
    var value_stop: i64 = 0;
    var key_start: i64 = 0;
    if slot >= 0 {
        let entry: i64 = index_bucket_of(map, slot);
        key_start = entry_member_start(map, entry);
        value_start = entry_value_start(map, entry);
        value_stop = entry_value_stop(map, entry);
        index_delete(map, slot);
    } else {
        let status: i64 = json::field_bounds(
            text(map), key, &raw value_start, &raw value_stop
        );
        if status == -2 {
            ret error("map: expected a JSON object");
        }
        if status == -1 {
            ret error("map: missing key");
        }
        key_start = key_token_start(
            text(map).as_ptr(), map.length, value_start
        );
        if key_start < 0 {
            ret error("map: expected a JSON object");
        }
        if slot == -3 {
            // The stored spelling uses escapes; the entry was not deleted, so
            // rebuild the index after the shift instead of guessing its slot.
            map.index_ready = 0;
        }
    }
    let source: *i8 = map.bytes as *i8;
    let length: i64 = map.length;
    var prefix_end: i64 = key_start;
    while prefix_end > 0 && is_whitespace_byte(byte_at(source, length, prefix_end - 1)) {
        prefix_end -= 1;
    }
    var cut_start: i64 = prefix_end;
    var suffix_start: i64 = value_stop;
    if prefix_end > 0 && byte_at(source, length, prefix_end - 1) == 44 {
        cut_start = prefix_end - 1;
    } else {
        suffix_start = skip_ws(source, length, suffix_start);
        if suffix_start < length && byte_at(source, length, suffix_start) == 44 {
            suffix_start = skip_ws(source, length, suffix_start + 1);
        }
    }
    buffer_blank_range(map, cut_start, suffix_start);
    ret null;
}

// Remove every member, keeping the current allocation.
pub fn clear(map: &mut Map) {
    buffer_assign(map, "{}");
    index_init_empty(map);
}

// --- Generic insertion -------------------------------------------------------
//
// `set`/`try_set` accept any value that can be turned into JSON via the
// `ToJson` trait, so callers no longer need to pick `set_string`, `set_i64`,
// etc. by hand. The concrete type is resolved at compile time.

pub iface ToJson {
    fn to_json_value(self: Self) -> String;
}

pub class i8: ToJson {
    pub fn to_json_value(self: i8) -> String {
        ret self.to_string();
    }
}

pub class i16: ToJson {
    pub fn to_json_value(self: i16) -> String {
        ret self.to_string();
    }
}

pub class i32: ToJson {
    pub fn to_json_value(self: i32) -> String {
        ret self.to_string();
    }
}

pub class i64: ToJson {
    pub fn to_json_value(self: i64) -> String {
        ret self.to_string();
    }
}

pub class u8: ToJson {
    pub fn to_json_value(self: u8) -> String {
        ret self.to_string();
    }
}

pub class u16: ToJson {
    pub fn to_json_value(self: u16) -> String {
        ret self.to_string();
    }
}

pub class u32: ToJson {
    pub fn to_json_value(self: u32) -> String {
        ret self.to_string();
    }
}

pub class u64: ToJson {
    pub fn to_json_value(self: u64) -> String {
        ret self.to_string();
    }
}

pub class f32: ToJson {
    pub fn to_json_value(self: f32) -> String {
        ret self.to_string();
    }
}

pub class f64: ToJson {
    pub fn to_json_value(self: f64) -> String {
        ret self.to_string();
    }
}

pub class bool: ToJson {
    pub fn to_json_value(self: bool) -> String {
        if self {
            ret string::from_str("true");
        }
        ret string::from_str("false");
    }
}

pub class char: ToJson {
    pub fn to_json_value(self: char) -> String {
        ret self.to_string();
    }
}

pub class &str: ToJson {
    pub fn to_json_value(self: &str) -> String {
        ret json::quote(self);
    }
}

pub fn set<T>(map: &mut Map, key: &str, value: T) -> error? {
    let raw: String = value.to_json_value();
    let status: error? = set_raw_inner(map, key, raw.as_str(), false);
    raw.free();
    ret status;
}

pub fn try_set<T>(map: &mut Map, key: &str, value: T) -> error? {
    let raw: String = value.to_json_value();
    let status: error? = try_set_raw_inner(map, key, raw.as_str(), false);
    raw.free();
    ret status;
}

// Borrowed text of the map. Useful when calling `std::json` directly.
pub fn as_str(map: &Map) -> &str {
    ret text(map);
}

// Release the map's arena block. A copy of the handle aliases the same text,
// so call this once per constructed map and do not use any copy afterwards.
pub fn free(map: &mut Map) {
    // Reverse allocation order: the arena only reclaims the top block, and
    // these three were allocated text, then buckets, then entries.
    if map.entries_arena != null {
        arena::free(map.entries_arena);
    }
    if map.index_arena != null {
        arena::free(map.index_arena);
    }
    if map.arena != null {
        arena::free(map.arena);
    }
    (*map) = empty_map();
}

pub class Map {
    pub fn as_str(self: &Map) -> &str {
        ret text(self);
    }

    // `m["key"]` is lowered to this method: a borrowed raw JSON view into the
    // member, allocating nothing.
    pub fn at(self: &Map, key: &str) -> &str {
        let slot: i64 = index_find(self, key);
        if slot >= 0 {
            let entry: i64 = index_bucket_of(self, slot);
            let start: i64 = entry_value_start(self, entry);
            let stop: i64 = entry_value_stop(self, entry);
            ret raw_text(self).slice_span(start, stop);
        }
        ret at(text(self), key);
    }
}

pub class Map: ToJson {
    // A map is already a JSON object, so it embeds without re-encoding.
    pub fn to_json_value(self: Map) -> String {
        ret string::from_str(self.as_str());
    }
}
