// C side of the string-set comparison in this directory.
//
// Same phases as `benchmark.p` and `benchmark.rs`, on the same keys
// ("k0".."kN-1") and the same misses ("m0".."mN-1").
//
// The table is the design `std::hashset` uses, written in C: one arena of
// `slots` (8 bytes each) followed by `entries` (8 bytes each), then the key
// bytes, then one control byte per slot. Keys of up to four bytes are packed
// into their slot (29-bit hash, 3-bit length, 32 bits of data); longer keys
// live in the arena and keep their offset in the slot and their length in the
// entry word. A slot is found by scanning 32 control bytes at a time with
// AVX2 for an empty slot or a matching H2 byte, then checking the packed slot.
//
// Build and run:
//   cc -O2 -mavx2 -o /tmp/hashset_c benchmarks/hashset/benchmark.c
//   taskset -c 0 /tmp/hashset_c

#define _POSIX_C_SOURCE 199309L

#include <immintrin.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static long long now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000000000LL + (long long)ts.tv_nsec;
}

static size_t key_at(char *buffer, char prefix, long value) {
    char digits[24];
    int count = 0;
    if (value == 0) {
        digits[count++] = '0';
    }
    while (value > 0) {
        digits[count++] = (char)('0' + value % 10);
        value /= 10;
    }
    buffer[0] = prefix;
    for (int index = 0; index < count; index++) {
        buffer[1 + index] = digits[count - 1 - index];
    }
    return (size_t)count + 1;
}

// --- Set (the std::hashset design in C) -------------------------------------

typedef struct {
    uint8_t *storage;
    size_t capacity;
    size_t count;
    size_t used;
    size_t key_bytes;
    size_t key_capacity;
} Set;

static uint64_t *set_slots(Set *set) {
    return (uint64_t *)set->storage;
}

static uint64_t *set_entries(Set *set) {
    return (uint64_t *)set->storage + set->capacity;
}

static char *set_keys(Set *set) {
    return (char *)set->storage + set->capacity * 16;
}

static uint8_t *set_ctrl(Set *set) {
    return set->storage + set->capacity * 16 + set->key_capacity;
}

static uint64_t set_hash(const char *key, size_t length) {
    uint64_t hash = 14695981039346656037ULL;
    for (size_t position = 0; position < length; position++) {
        hash ^= (unsigned char)key[position];
        hash *= 1099511628211ULL;
    }
    return hash;
}

static uint64_t set_slot_hash(uint64_t hash) {
    uint64_t value = hash & 536870911ULL;
    return value == 0 ? 1 : value;
}

static uint64_t short_slot(uint64_t hash, uint64_t data, uint64_t length) {
    return (hash << 32) + (length << 61) + data;
}

static uint64_t long_slot(uint64_t hash, uint64_t offset) {
    return (7ULL << 61) + (hash << 32) + offset;
}

static uint64_t slot_length(uint64_t value) {
    return (value >> 61) & 7;
}

static uint64_t slot_hash_value(uint64_t value) {
    return (value >> 32) & 536870911ULL;
}

static uint64_t slot_data(uint64_t value) {
    return value & 4294967295ULL;
}

static uint64_t packed_key(const char *key, size_t length) {
    uint64_t data = 0;
    for (size_t position = 0; position < length; position++) {
        data += (uint64_t)(unsigned char)key[position] << (position * 8);
    }
    return data;
}

static int slot_matches(Set *set, size_t index, const char *key, size_t length,
                        uint64_t hash) {
    uint64_t value = set_slots(set)[index];
    if (value <= 1) {
        return 0;
    }
    if (length <= 4) {
        return value == short_slot(hash, packed_key(key, length), length);
    }
    if (slot_length(value) != 7 || slot_hash_value(value) != hash) {
        return 0;
    }
    size_t stored_length = set_entries(set)[index];
    return stored_length == length &&
           memcmp(set_keys(set) + slot_data(value), key, length) == 0;
}

static Set set_alloc(size_t capacity) {
    Set set;
    memset(&set, 0, sizeof set);
    size_t actual = 8;
    while (actual < capacity) {
        actual *= 2;
    }
    size_t key_capacity = actual * 16;
    if (key_capacity < 4096) {
        key_capacity = 4096;
    }
    set.capacity = actual;
    set.key_capacity = key_capacity;
    set.storage = calloc(actual * 16 + key_capacity + actual, 1);
    if (set.storage == NULL) {
        abort();
    }
    return set;
}

static void set_free(Set *set) {
    free(set->storage);
    memset(set, 0, sizeof *set);
}

// Rehash into twice the slots and key space; tombstones are dropped.
static void set_grow(Set *set) {
    Set next = set_alloc(set->capacity * 2);
    uint64_t *old_slots = set_slots(set);
    uint64_t *old_entries = set_entries(set);
    char *old_keys = set_keys(set);
    uint64_t *slots = set_slots(&next);
    uint64_t *entries = set_entries(&next);
    uint8_t *ctrl = set_ctrl(&next);
    size_t mask = next.capacity - 1;

    for (size_t index = 0; index < set->capacity; index++) {
        uint64_t value = old_slots[index];
        if (value <= 1) {
            continue;
        }
        uint64_t hash = slot_hash_value(value);
        size_t length = slot_length(value);
        uint64_t data;
        if (length == 7) {
            data = next.key_bytes;
            size_t stored_length = (size_t)old_entries[index];
            memcpy(set_keys(&next) + data, old_keys + slot_data(value), stored_length);
            next.key_bytes += stored_length;
            value = long_slot(hash, data);
            length = stored_length;
        } else {
            data = slot_data(value);
            value = short_slot(hash, data, length);
        }
        size_t slot = hash & mask;
        while (ctrl[slot] != 0) {
            slot = (slot + 1) & mask;
        }
        ctrl[slot] = (uint8_t)(128 + (hash & 127));
        slots[slot] = value;
        if (length > 4) {
            entries[slot] = length;
        }
        next.used++;
        next.count++;
    }

    set_free(set);
    *set = next;
}

// Index of the member, or the slot where it would be inserted.
typedef struct {
    size_t index;
    int found;
} Probe;

static Probe set_probe(Set *set, const char *key, size_t length, int inserting) {
    uint64_t hash = set_slot_hash(set_hash(key, length));
    uint8_t needle = (uint8_t)(128 + (hash & 127));
    uint64_t *slots = set_slots(set);
    uint8_t *ctrl = set_ctrl(set);
    size_t mask = set->capacity - 1;
    size_t slot = hash & mask;
    size_t tombstone = (size_t)-1;
    const __m256i zero = _mm256_setzero_si256();
    const __m256i needle_vector = _mm256_set1_epi8((char)needle);
    const __m256i tombstone_vector = _mm256_set1_epi8(1);

    for (;;) {
        if (slot + 32 <= set->capacity) {
            __m256i group = _mm256_loadu_si256((const __m256i *)(ctrl + slot));
            uint32_t empty_mask =
                (uint32_t)_mm256_movemask_epi8(_mm256_cmpeq_epi8(group, zero));
            uint32_t match_mask =
                (uint32_t)_mm256_movemask_epi8(_mm256_cmpeq_epi8(group, needle_vector));
            size_t first_empty =
                empty_mask != 0 ? (size_t)__builtin_ctz(empty_mask) : 32;
            uint32_t before = first_empty == 32 ? 0xFFFFFFFFU
                                                : (1U << first_empty) - 1U;

            uint32_t candidates = match_mask & before;
            while (candidates != 0) {
                int bit = __builtin_ctz(candidates);
                candidates &= candidates - 1;
                if (slot_matches(set, slot + (size_t)bit, key, length, hash)) {
                    Probe probe = {slot + (size_t)bit, 1};
                    return probe;
                }
            }

            if (inserting && tombstone == (size_t)-1) {
                uint32_t tombstone_mask =
                    (uint32_t)_mm256_movemask_epi8(
                        _mm256_cmpeq_epi8(group, tombstone_vector)) &
                    before;
                if (tombstone_mask != 0) {
                    tombstone = slot + (size_t)__builtin_ctz(tombstone_mask);
                }
            }

            if (empty_mask != 0) {
                Probe probe;
                probe.found = 0;
                if (!inserting) {
                    probe.index = slot + first_empty;
                } else if (tombstone != (size_t)-1) {
                    probe.index = tombstone;
                } else {
                    probe.index = slot + first_empty;
                    set->used++;
                }
                return probe;
            }
            slot = (slot + 32) & mask;
        } else {
            uint64_t current = slots[slot];
            while (current != 0) {
                if (!inserting) {
                    if (slot_matches(set, slot, key, length, hash)) {
                        Probe probe = {slot, 1};
                        return probe;
                    }
                } else if (current == 1) {
                    if (tombstone == (size_t)-1) {
                        tombstone = slot;
                    }
                } else if (slot_matches(set, slot, key, length, hash)) {
                    Probe probe = {slot, 1};
                    return probe;
                }
                slot = (slot + 1) & mask;
                current = slots[slot];
            }
            if (inserting && tombstone == (size_t)-1) {
                set->used++;
            }
            Probe probe;
            probe.found = 0;
            probe.index = inserting && tombstone != (size_t)-1 ? tombstone : slot;
            return probe;
        }
    }
}

static int set_add(Set *set, const char *key, size_t length) {
    size_t extra_key = length > 4 ? length : 0;
    if ((set->used + 1) * 8 > set->capacity * 7 ||
        set->key_bytes + extra_key > set->key_capacity) {
        set_grow(set);
    }
    Probe probe = set_probe(set, key, length, 1);
    if (probe.found) {
        return 0;
    }
    uint64_t hash = set_slot_hash(set_hash(key, length));
    size_t index = probe.index;
    uint8_t *ctrl = set_ctrl(set);
    uint64_t *slots = set_slots(set);
    ctrl[index] = (uint8_t)(128 + (hash & 127));
    if (length <= 4) {
        slots[index] = short_slot(hash, packed_key(key, length), length);
    } else {
        char *keys = set_keys(set);
        memcpy(keys + set->key_bytes, key, length);
        slots[index] = long_slot(hash, set->key_bytes);
        set_entries(set)[index] = length;
        set->key_bytes += length;
    }
    set->count++;
    return 0;
}

static int set_has(Set *set, const char *key, size_t length) {
    Probe probe = set_probe(set, key, length, 0);
    return probe.found;
}

static int set_remove(Set *set, const char *key, size_t length) {
    Probe probe = set_probe(set, key, length, 0);
    if (!probe.found) {
        return 0;
    }
    set_ctrl(set)[probe.index] = 1;
    set_slots(set)[probe.index] = 1;
    set->count--;
    return 1;
}

// Short keys live in the slot; packing them into a buffer of at most four
// bytes lets the union and intersection phases reuse `set_add`/`set_has`.
static size_t unpack_short(uint64_t value, char *buffer) {
    size_t length = (size_t)slot_length(value);
    uint64_t data = slot_data(value);
    for (size_t index = 0; index < length; index++) {
        buffer[index] = (char)(data & 255);
        data >>= 8;
    }
    return length;
}

static void set_union(Set *set, Set *other) {
    uint64_t *slots = set_slots(other);
    uint8_t *ctrl = set_ctrl(other);
    uint64_t *entries = set_entries(other);
    char *keys = set_keys(other);
    char key[8];
    for (size_t slot = 0; slot < other->capacity; slot++) {
        if (ctrl[slot] < 128) {
            continue;
        }
        uint64_t value = slots[slot];
        if (slot_length(value) == 7) {
            set_add(set, keys + slot_data(value), (size_t)entries[slot]);
        } else {
            size_t length = unpack_short(value, key);
            set_add(set, key, length);
        }
    }
}

static void set_intersection(Set *set, Set *other) {
    uint64_t *slots = set_slots(set);
    uint8_t *ctrl = set_ctrl(set);
    uint64_t *entries = set_entries(set);
    char *keys = set_keys(set);
    char key[8];
    for (size_t slot = 0; slot < set->capacity; slot++) {
        if (ctrl[slot] < 128) {
            continue;
        }
        uint64_t value = slots[slot];
        int present;
        if (slot_length(value) == 7) {
            present = set_has(other, keys + slot_data(value), (size_t)entries[slot]);
        } else {
            size_t length = unpack_short(value, key);
            present = set_has(other, key, length);
        }
        if (!present) {
            ctrl[slot] = 1;
            slots[slot] = 1;
            set->count--;
        }
    }
}

// --- Phases -----------------------------------------------------------------

// Cost of building the keys alone, so it can be discounted from every row.
static void key_phase(size_t members, int rounds) {
    char key[24];
    long long total_ns = 0;
    for (int round = 0; round < rounds; round++) {
        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            key_at(key, 'k', (long)index);
        }
        total_ns += now_ns() - started;
    }
    printf(
        "c keys %zu: format %lld ns/op\n",
        members,
        total_ns / (long long)(members * rounds)
    );
}

static int64_t set_phases(size_t members, int rounds) {
    char key[24];
    char miss[24];
    long long insert_ns = 0, has_ns = 0, miss_ns = 0, readd_ns = 0, remove_ns = 0;
    int64_t checksum = 0;

    for (int round = 0; round < rounds; round++) {
        // Same pre-sizing as `hashset::with_capacity`, so no round grows.
        Set set = set_alloc(members + members / 7 + 1);

        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, 'k', (long)index);
            if (set_add(&set, key, length) == 0) {
                checksum++;
            }
        }
        insert_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, 'k', (long)index);
            if (set_has(&set, key, length)) {
                checksum++;
            }
        }
        has_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(miss, 'm', (long)index);
            if (set_has(&set, miss, length)) {
                checksum++;
            }
        }
        miss_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, 'k', (long)index);
            if (set_add(&set, key, length) == 0) {
                checksum++;
            }
        }
        readd_ns += now_ns() - started;
        checksum += (int64_t)set.count;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, 'k', (long)index);
            if (set_remove(&set, key, length)) {
                checksum++;
            }
        }
        remove_ns += now_ns() - started;
        checksum += (int64_t)set.count;

        set_free(&set);
    }

    long long operations = (long long)members * rounds;
    printf(
        "c hashset %zu: insert %lld ns, has %lld ns, miss %lld ns, readd %lld ns, remove %lld ns/op\n",
        members,
        insert_ns / operations,
        has_ns / operations,
        miss_ns / operations,
        readd_ns / operations,
        remove_ns / operations
    );
    printf("c hashset %zu checksum %lld\n", members, (long long)checksum);
    return checksum;
}

// Hashing cost per key, with formatting included so the `keys` rows discount
// it like the other phases.
static void hash_phase(size_t members, int rounds) {
    char key[24];
    long long total_ns = 0;
    uint64_t sink = 0;
    for (int round = 0; round < rounds; round++) {
        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, 'k', (long)index);
            sink += set_slot_hash(set_hash(key, length));
        }
        total_ns += now_ns() - started;
    }
    printf(
        "c hash %zu: fnv %lld ns/op, sink %llu\n",
        members,
        total_ns / (long long)(members * rounds),
        (unsigned long long)(sink & 1023)
    );
}

// One `has` that ends at the first group: an empty table, so the first control
// byte is already empty. Per-call overhead with no cluster walk in it.
static void empty_lookup_phase(int rounds, long iterations) {
    Set set = set_alloc(1000 + 1000 / 7 + 1);
    char key[24];
    long long total_ns = 0;
    int64_t sink = 0;
    for (int round = 0; round < rounds; round++) {
        long long started = now_ns();
        for (long index = 0; index < iterations; index++) {
            size_t length = key_at(key, 'k', (long)index);
            if (set_has(&set, key, length)) {
                sink++;
            }
        }
        total_ns += now_ns() - started;
    }
    printf(
        "c empty 1000: has %lld ns/op, sink %lld\n",
        total_ns / (long long)iterations / rounds,
        (long long)(sink & 1023)
    );
    set_free(&set);
}

// One probe group: `occupied` control bytes carrying an H2 that does not match
// the needle, then empties. Compares the two AVX2 masks with walking the same
// bytes one at a time.
static void group_phase(long iterations, int occupied) {
    uint8_t ctrl_a[32];
    uint8_t ctrl_b[32];
    for (int index = 0; index < 32; index++) {
        ctrl_a[index] = (uint8_t)(index < occupied ? 128 + 7 : 0);
        ctrl_b[index] = ctrl_a[index];
    }
    const __m256i zero = _mm256_setzero_si256();
    const __m256i needle_vector = _mm256_set1_epi8((char)(128 + 42));
    long long sink = 0;

    // The empty asm with a memory clobber emits no instruction; it only stops
    // the compiler from hoisting the invariant group out of the loop, which is
    // what the .p codegen does anyway.
    long long started = now_ns();
    for (long index = 0; index < iterations; index++) {
        __asm__ __volatile__("" ::: "memory");
        __m256i group = _mm256_loadu_si256((const __m256i *)ctrl_a);
        uint32_t mask = (uint32_t)_mm256_movemask_epi8(
            _mm256_cmpeq_epi8(group, zero));
        sink += mask != 0 ? __builtin_ctz(mask) : 32;
    }
    long long empty_ns = now_ns() - started;

    started = now_ns();
    for (long index = 0; index < iterations; index++) {
        __asm__ __volatile__("" ::: "memory");
        __m256i group = _mm256_loadu_si256((const __m256i *)ctrl_a);
        uint32_t mask = (uint32_t)_mm256_movemask_epi8(
            _mm256_cmpeq_epi8(group, needle_vector));
        sink += mask != 0 ? __builtin_ctz(mask) : 32;
    }
    long long match_ns = now_ns() - started;

    started = now_ns();
    for (long index = 0; index < iterations; index++) {
        __asm__ __volatile__("" ::: "memory");
        for (int slot = 0; slot < occupied; slot++) {
            if (ctrl_a[slot] == 128 + 42) {
                sink += slot;
                break;
            }
        }
    }
    long long scalar_ns = now_ns() - started;

    printf(
        "c group %d: empties %lld ps, match %lld ps, scalar %lld ps, sink %lld\n",
        occupied,
        empty_ns * 1000 / iterations,
        match_ns * 1000 / iterations,
        scalar_ns * 1000 / iterations,
        sink & 1023
    );
}

static void set_clear(Set *set) {
    memset(set->storage, 0, set->capacity * 16 + set->key_capacity + set->capacity);
    set->count = 0;
    set->used = 0;
    set->key_bytes = 0;
}

// Union of a disjoint set of the same size, and intersection of two identical
// sets; `a` is rebuilt with `set_clear` so only the operation is timed.
static void union_phase(size_t members, int rounds) {
    Set a = set_alloc(members * 2 + members * 2 / 7 + 1);
    Set b = set_alloc(members + members / 7 + 1);
    char key[24];
    for (size_t index = 0; index < members; index++) {
        size_t length = key_at(key, 'm', (long)index);
        set_add(&b, key, length);
    }
    long long total_ns = 0;
    int64_t checksum = 0;
    for (int round = 0; round < rounds; round++) {
        set_clear(&a);
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, 'k', (long)index);
            set_add(&a, key, length);
        }
        long long started = now_ns();
        set_union(&a, &b);
        total_ns += now_ns() - started;
        checksum += (int64_t)a.count;
    }
    printf(
        "c union %zu: %lld ns/op, checksum %lld\n",
        members,
        total_ns / (long long)(members * rounds),
        (long long)checksum
    );
    set_free(&a);
    set_free(&b);
}

// `common` members of `b` are also in `a`; the rest are misses.
static void intersection_phase(size_t members, size_t common, int rounds, const char *label) {
    Set a = set_alloc(members + members / 7 + 1);
    Set b = set_alloc(members + members / 7 + 1);
    char key[24];
    for (size_t index = 0; index < members; index++) {
        size_t length = index < common ? key_at(key, 'k', (long)index)
                                       : key_at(key, 'm', (long)index);
        set_add(&b, key, length);
    }
    long long total_ns = 0;
    int64_t checksum = 0;
    for (int round = 0; round < rounds; round++) {
        set_clear(&a);
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, 'k', (long)index);
            set_add(&a, key, length);
        }
        long long started = now_ns();
        set_intersection(&a, &b);
        total_ns += now_ns() - started;
        checksum += (int64_t)a.count;
    }
    printf(
        "c intersection%s %zu: %lld ns/op, checksum %lld\n",
        label,
        members,
        total_ns / (long long)(members * rounds),
        (long long)checksum
    );
    set_free(&a);
    set_free(&b);
}

int main(void) {
    int64_t checksum = 0;
    key_phase(1000, 20);
    key_phase(10000, 10);
    key_phase(50000, 5);
    checksum += set_phases(1000, 20);
    checksum += set_phases(10000, 10);
    checksum += set_phases(50000, 5);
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
    printf("checksum %lld\n", (long long)checksum);
    return 0;
}
