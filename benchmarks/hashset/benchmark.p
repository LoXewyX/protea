// std::hashset: the same five phases as the C and Rust sides of this directory.
//
// A `HashSet` is an open-addressing table with one control byte per slot, keys
// of up to four bytes packed into the slot itself and longer keys copied into
// an arena. This benchmark measures the four operations that walk the table:
//
//   1. insert  -- add k0..kN-1;
//   2. has     -- test every member for presence (all hits);
//   3. miss    -- test m0..mN-1, none of which is a member;
//   4. readd   -- add every present member again (a no-op per member);
//   5. remove  -- remove every member.
//
// Keys are formatted into a reused buffer, as in `benchmarks/dict`, so the
// formatting cost is identical in every row and in the C and Rust programs.
//
// Build:
//   ./proteac.py benchmarks/hashset/benchmark.p -O2 -o /tmp/hashset_bench
// Run:
//   taskset -c 0 /tmp/hashset_bench

use std::hashset;
use std::io;
use std::string;
use std::time;

fn set_key(buffer: &mut String, prefix: &str, value: i64) {
    (*buffer).clear();
    (*buffer).append_str(prefix);
    (*buffer).append_i64(value);
}

// Cost of building the keys alone, so it can be discounted from every row.
fn key_phase(members: i64, rounds: i64) {
    var key: String = string::new(16);
    var total_ns: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            i += 1;
        }
        finished, e = time::now_ns();
        total_ns += finished - started;
        r += 1;
    }
    io::println(
        "protea keys ", members, ": format ", total_ns / (rounds * members), " ns/op"
    );
    key.free();
}

fn hashset_phase(members: i64, rounds: i64) -> i64 {
    var key: String = string::new(16);
    var miss: String = string::new(16);
    var insert_ns: i64 = 0;
    var has_ns: i64 = 0;
    var miss_ns: i64 = 0;
    var readd_ns: i64 = 0;
    var remove_ns: i64 = 0;
    var checksum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var s: HashSet = hashset::with_capacity(members);

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            let added: error? = hashset::add(&mut s, key.as_str());
            if added == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        insert_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            if hashset::has(&s, key.as_str()) {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        has_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut miss, "m", i);
            if hashset::has(&s, miss.as_str()) {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        miss_ns += finished - started;

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            let again: error? = hashset::add(&mut s, key.as_str());
            if again == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        readd_ns += finished - started;
        // Duplicates must not change the membership.
        checksum += hashset::len(&s);

        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            let removed: error? = hashset::remove(&mut s, key.as_str());
            if removed == null {
                checksum += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        remove_ns += finished - started;
        // Every member was removed exactly once.
        checksum += hashset::len(&s);

        hashset::free(&mut s);
        r += 1;
    }
    let ops: i64 = rounds * members;
    io::println(
        "protea hashset ",
        members,
        ": insert ",
        insert_ns / ops,
        " ns, has ",
        has_ns / ops,
        " ns, miss ",
        miss_ns / ops,
        " ns, readd ",
        readd_ns / ops,
        " ns, remove ",
        remove_ns / ops,
        " ns/op"
    );
    io::println("protea hashset ", members, " checksum ", checksum);
    key.free();
    miss.free();
    ret checksum;
}

// FNV and the 29-bit slot hash, with the same code shape `has` uses: the four
// unrolled bytes of the short-key path, and the eight-bytes-at-a-time loop of
// `hash_bytes` for longer keys.
@unsafe
fn hash_key(value: &str) -> i64 {
    let source: *u8 = value.as_ptr() as *u8;
    let length: i64 = value.byte_len();
    var hash: i64 = -3750763034362895579;
    var position: i64 = 0;
    while position + 8 <= length {
        let word_ptr: *u8 = &raw source[position];
        let word: i64 = (word_ptr as *i64)[0];
        hash = (hash ^ word) * 1099511628211;
        position += 8;
    }
    if position < length {
        if position == 0 && length <= 4 {
            if length >= 1 {
                let byte0: i64 = source[0] as i64;
                hash = (hash ^ byte0) * 1099511628211;
            }
            if length >= 2 {
                let byte1: i64 = source[1] as i64;
                hash = (hash ^ byte1) * 1099511628211;
            }
            if length >= 3 {
                let byte2: i64 = source[2] as i64;
                hash = (hash ^ byte2) * 1099511628211;
            }
            if length >= 4 {
                let byte3: i64 = source[3] as i64;
                hash = (hash ^ byte3) * 1099511628211;
            }
        } else {
            while position < length {
                hash = (hash ^ source[position] as i64) * 1099511628211;
                position += 1;
            }
        }
    }
    var value29: i64 = hash & 536870911;
    if value29 == 0 {
        value29 = 1;
    }
    ret value29;
}

// Hashing cost per key, with formatting included so the `keys` rows discount
// it like the other phases.
fn hash_phase(members: i64, rounds: i64) {
    var key: String = string::new(16);
    var total_ns: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var sink: i64 = 0;
    var i: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        started, e = time::now_ns();
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            sink += hash_key(key.as_str());
            i += 1;
        }
        finished, e = time::now_ns();
        total_ns += finished - started;
        r += 1;
    }
    io::println(
        "protea hash ",
        members,
        ": fnv ",
        total_ns / (rounds * members),
        " ns/op, sink ",
        sink & 1023
    );
    key.free();
}

// Cost of one `has` that ends at the first group: an empty table, so the first
// control byte is already empty. This is the per-call overhead (prologue,
// argument spilling, hashing and one mask), with no cluster walk in it.
fn empty_lookup_phase(rounds: i64, iterations: i64) {
    var table: HashSet = hashset::with_capacity(1000);
    var key: String = string::new(16);
    var total_ns: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var sink: i64 = 0;
    var i: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        started, e = time::now_ns();
        i = 0;
        while i < iterations {
            set_key(&mut key, "k", i);
            if hashset::has(&table, key.as_str()) {
                sink += 1;
            }
            i += 1;
        }
        finished, e = time::now_ns();
        total_ns += finished - started;
        r += 1;
    }
    io::println(
        "protea empty 1000: has ",
        total_ns / (rounds * iterations),
        " ns/op, sink ",
        sink & 1023
    );
    key.free();
    hashset::free(&mut table);
}

// Union and intersection with a second set of the same size. `b` is built once
// and `a` is cleared before each round (`clear` keeps the allocation), so only
// the operation itself is timed. The union is disjoint (2N members at the end)
// and the intersection of two identical sets keeps all N.
fn union_phase(members: i64, rounds: i64) -> i64 {
    var a: HashSet = hashset::with_capacity(members * 2);
    var b: HashSet = hashset::with_capacity(members);
    var key: String = string::new(16);
    var errors: i64 = 0;
    var added: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    while i < members {
        set_key(&mut key, "m", i);
        added = hashset::add(&mut b, key.as_str());
        if added != null {
            errors += 1;
        }
        i += 1;
    }
    var total_ns: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var checksum: i64 = 0;
    while r < rounds {
        hashset::clear(&mut a);
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            added = hashset::add(&mut a, key.as_str());
            if added != null {
                errors += 1;
            }
            i += 1;
        }
        started, e = time::now_ns();
        added = hashset::union(&mut a, &b);
        finished, e = time::now_ns();
        if added != null {
            errors += 1;
        }
        total_ns += finished - started;
        checksum += hashset::len(&a);
        r += 1;
    }
    io::println(
        "protea union ",
        members,
        ": ",
        total_ns / (rounds * members),
        " ns/op, checksum ",
        checksum,
        " errors ",
        errors
    );
    key.free();
    hashset::free(&mut a);
    hashset::free(&mut b);
    ret checksum;
}

// `common` members of `b` are also in `a`; the rest are misses, so the result
// keeps `common` of `members`.
fn intersection_phase(members: i64, common: i64, rounds: i64, label: &str) -> i64 {
    var a: HashSet = hashset::with_capacity(members);
    var b: HashSet = hashset::with_capacity(members);
    var key: String = string::new(16);
    var errors: i64 = 0;
    var added: error?;
    var i: i64 = 0;
    var r: i64 = 0;
    while i < members {
        if i < common {
            set_key(&mut key, "k", i);
        } else {
            set_key(&mut key, "m", i);
        }
        added = hashset::add(&mut b, key.as_str());
        if added != null {
            errors += 1;
        }
        i += 1;
    }
    var total_ns: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var checksum: i64 = 0;
    while r < rounds {
        hashset::clear(&mut a);
        i = 0;
        while i < members {
            set_key(&mut key, "k", i);
            added = hashset::add(&mut a, key.as_str());
            if added != null {
                errors += 1;
            }
            i += 1;
        }
        started, e = time::now_ns();
        added = hashset::intersection(&mut a, &b);
        finished, e = time::now_ns();
        if added != null {
            errors += 1;
        }
        total_ns += finished - started;
        checksum += hashset::len(&a);
        r += 1;
    }
    io::println(
        "protea intersection",
        label,
        " ",
        members,
        ": ",
        total_ns / (rounds * members),
        " ns/op, checksum ",
        checksum,
        " errors ",
        errors
    );
    key.free();
    hashset::free(&mut a);
    hashset::free(&mut b);
    ret checksum;
}

// One probe group, the shape `has` finds: `occupied` control bytes carrying an
// H2 that does not match the needle, then empties. Compares the two AVX2 masks
// the current probe computes with walking the same bytes one at a time.
@unsafe
fn group_phase(iterations: i64, occupied: i64) {
    var ctrl_a: u8[32] = [0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0];
    let needle: i64 = 128 + 42;
    let other: u8 = (128 + 7) as u8;
    var index: i64 = 0;
    while index < occupied {
        ctrl_a[index] = other;
        index += 1;
    }
    var zero_words: i64[4] = [0, 0, 0, 0];
    var needle_words: i64[4] = [0, 0, 0, 0];
    let needle_word: i64 = needle * 72340172838076673;
    needle_words[0] = needle_word;
    needle_words[1] = needle_word;
    needle_words[2] = needle_word;
    needle_words[3] = needle_word;
    let ctrl_a_ptr: *u8 = &raw ctrl_a[0];
    let zero_ptr: *u8 = (&raw zero_words[0]) as *u8;
    let needle_ptr: *u8 = (&raw needle_words[0]) as *u8;
    var started: i64 = 0;
    var finished: i64 = 0;
    var e: error?;
    var sink: i64 = 0;
    var i: i64 = 0;

    started, e = time::now_ns();
    i = 0;
    while i < iterations {
        let empty_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_a_ptr, zero_ptr);
        var first_empty: i64 = 32;
        if empty_mask != 0 {
            first_empty = trailing_zeros(empty_mask);
        }
        sink += first_empty;
        i += 1;
    }
    finished, e = time::now_ns();
    let empty_ns: i64 = finished - started;

    started, e = time::now_ns();
    i = 0;
    while i < iterations {
        let match_mask: i64 = avx2_cmpeq_mask_u8x32(ctrl_a_ptr, needle_ptr);
        var first_match: i64 = 32;
        if match_mask != 0 {
            first_match = trailing_zeros(match_mask);
        }
        sink += first_match;
        i += 1;
    }
    finished, e = time::now_ns();
    let match_ns: i64 = finished - started;

    started, e = time::now_ns();
    i = 0;
    while i < iterations {
        var l: i64 = 0;
        while l < occupied {
            if ctrl_a_ptr[l] as i64 == needle {
                sink += l;
                break;
            }
            l += 1;
        }
        i += 1;
    }
    finished, e = time::now_ns();
    let scalar_ns: i64 = finished - started;

    io::println(
        "protea group ",
        occupied,
        ": empties ",
        empty_ns * 1000 / iterations,
        " ps, match ",
        match_ns * 1000 / iterations,
        " ps, scalar ",
        scalar_ns * 1000 / iterations,
        " ps, sink ",
        sink & 1023
    );
}

fn main() -> error? {
    var checksum: i64 = 0;
    // Rounds are small on purpose: `std::arena` hands out a 64 MB pool that is
    // never returned before exit, and every round keeps its table alive until
    // `free`, so 2 000 rounds at 1 000 members alone would exhaust it.
    key_phase(1000, 20);
    key_phase(10000, 10);
    key_phase(50000, 5);
    checksum += hashset_phase(1000, 20);
    checksum += hashset_phase(10000, 10);
    checksum += hashset_phase(50000, 5);
    hash_phase(1000, 20);
    hash_phase(10000, 10);
    hash_phase(50000, 5);
    group_phase(5000000, 32);
    group_phase(5000000, 3);
    empty_lookup_phase(20, 50000);
    union_phase(1000, 10);
    union_phase(10000, 5);
    union_phase(50000, 2);
    intersection_phase(1000, 1000, 10, "");
    intersection_phase(10000, 10000, 5, "");
    intersection_phase(50000, 50000, 2, "");
    intersection_phase(1000, 500, 10, "-half");
    intersection_phase(10000, 5000, 5, "-half");
    intersection_phase(50000, 25000, 2, "-half");
    io::println("checksum ", checksum);
    ret null;
}
