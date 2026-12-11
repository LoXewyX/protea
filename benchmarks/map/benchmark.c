// C side of the std::map, std::hashmap and std::btree comparison in this
// directory.
//
// Same four phases as `benchmark.p` and `benchmark.rs`, on the same keys
// ("k0".."kN-1") and values (i, replaced by i+1): insert every key, read every
// key back, overwrite every key, remove every key.
//
// `TextMap` is a canonical JSON object in one growable buffer. A member is
// found by scanning the text and a replacement shifts the tail, so it is the
// representation of `std::map` without the validating pass or the member
// index: it shows what the document layout costs by itself.
//
// `HashMap` is an open-addressing string-to-i64 table with the same FNV-1a
// hash, 2048 slots and 3/4 load rule as `std::hashmap`. Keys and values are
// formatted into reused buffers inside the timed region, exactly as the Protea
// program does. There is no C btree row: C has no standard ordered map, so the
// ordered comparison is Protea `std::btree` against Rust `BTreeMap`.
//
// Build and run:
//   cc -O2 -o /tmp/map_c benchmarks/map/benchmark.c
//   taskset -c 0 /tmp/map_c

#define _POSIX_C_SOURCE 199309L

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

static size_t format_u64(char *buffer, long long value) {
    char digits[24];
    int count = 0;
    if (value == 0) {
        digits[count++] = '0';
    }
    while (value > 0) {
        digits[count++] = (char)('0' + value % 10);
        value /= 10;
    }
    for (int index = 0; index < count; index++) {
        buffer[index] = digits[count - 1 - index];
    }
    return (size_t)count;
}

// `k<i>`, the key the hashmap and tree benchmark use.
static size_t format_key(char *buffer, long long value) {
    buffer[0] = 'k';
    size_t length = 1 + format_u64(buffer + 1, value);
    buffer[length] = '\0';
    return length;
}

// `"k<i>":`, the exact text a member starts with in the canonical object.
// The trailing NUL lets `strstr` search for the whole member prefix.
static size_t format_member_key(char *buffer, long long value) {
    buffer[0] = '"';
    buffer[1] = 'k';
    size_t length = 2 + format_u64(buffer + 2, value);
    buffer[length++] = '"';
    buffer[length++] = ':';
    buffer[length] = '\0';
    return length;
}

static long long parse_i64(const char *text, size_t length) {
    long long value = 0;
    for (size_t index = 0; index < length; index++) {
        value = value * 10 + (text[index] - '0');
    }
    return value;
}

typedef struct {
    uint64_t hash;
    long long value;
    char key[32];
} HashSlot;

typedef struct {
    HashSlot *slots;
    size_t capacity;
    size_t count;
} HashMap;

static uint64_t hash_string(const char *key) {
    uint64_t hash = 14695981039346656037ULL;
    while (*key != '\0') {
        hash = (hash ^ (unsigned char)*key) * 1099511628211ULL;
        key++;
    }
    return hash == 0 || hash == 1 ? 2 : hash;
}

static void hash_init(HashMap *map, size_t capacity) {
    map->capacity = capacity;
    map->count = 0;
    map->slots = calloc(capacity, sizeof(HashSlot));
    if (map->slots == NULL) {
        abort();
    }
}

static void hash_free(HashMap *map) {
    free(map->slots);
    memset(map, 0, sizeof *map);
}

static int hash_find(const HashMap *map, const char *key, uint64_t hash) {
    size_t slot = (size_t)hash & (map->capacity - 1);
    for (size_t probe = 0; probe < map->capacity; probe++) {
        uint64_t stored = map->slots[slot].hash;
        if (stored == 0) {
            return -1;
        }
        if (stored == hash && strcmp(map->slots[slot].key, key) == 0) {
            return (int)slot;
        }
        slot = (slot + 1) & (map->capacity - 1);
    }
    return -1;
}

static int hash_set(HashMap *map, const char *key, long long value) {
    uint64_t hash = hash_string(key);
    int found = hash_find(map, key, hash);
    if (found >= 0) {
        map->slots[found].value = value;
        return 1;
    }
    size_t slot = (size_t)hash & (map->capacity - 1);
    for (size_t probe = 0; probe < map->capacity; probe++) {
        uint64_t stored = map->slots[slot].hash;
        if (stored == 0 || stored == 1) {
            map->slots[slot].hash = hash;
            map->slots[slot].value = value;
            strcpy(map->slots[slot].key, key);
            map->count++;
            return 1;
        }
        slot = (slot + 1) & (map->capacity - 1);
    }
    return 0;
}

static long long hash_get(const HashMap *map, const char *key) {
    int slot = hash_find(map, key, hash_string(key));
    return slot >= 0 ? map->slots[slot].value : -1;
}

static int hash_remove(HashMap *map, const char *key) {
    int slot = hash_find(map, key, hash_string(key));
    if (slot < 0) {
        return 0;
    }
    map->slots[slot].hash = 1;
    map->count--;
    return 1;
}

typedef struct {
    char *data;
    size_t length;
    size_t capacity;
} TextMap;

static void map_init(TextMap *map) {
    map->capacity = 64;
    map->length = 2;
    map->data = malloc(map->capacity);
    if (map->data == NULL) {
        abort();
    }
    memcpy(map->data, "{}", 3);
}

static void map_free(TextMap *map) {
    free(map->data);
    memset(map, 0, sizeof *map);
}

static void map_reserve(TextMap *map, size_t extra) {
    if (map->length + extra + 1 <= map->capacity) {
        return;
    }
    size_t capacity = map->capacity;
    while (capacity < map->length + extra + 1) {
        capacity *= 2;
    }
    char *data = realloc(map->data, capacity);
    if (data == NULL) {
        abort();
    }
    map->data = data;
    map->capacity = capacity;
}

// Returns the value span for `pattern` (`"k<i>":`), or 0 if absent.
static int map_find(const TextMap *map, const char *pattern, size_t pattern_length, size_t *value_start, size_t *value_length) {
    const char *member = strstr(map->data, pattern);
    if (member == NULL) {
        return 0;
    }
    size_t start = (size_t)(member - map->data) + pattern_length;
    size_t end = start;
    while (end < map->length && map->data[end] != ',' && map->data[end] != '}') {
        end++;
    }
    *value_start = start;
    *value_length = end - start;
    return 1;
}

static void map_set(TextMap *map, const char *pattern, size_t pattern_length, long long value) {
    char number[24];
    size_t number_length = format_u64(number, value);
    size_t start;
    size_t length;
    if (map_find(map, pattern, pattern_length, &start, &length)) {
        if (length == number_length) {
            memcpy(map->data + start, number, number_length);
            return;
        }
        map_reserve(map, number_length > length ? number_length - length : 0);
        memmove(map->data + start + number_length, map->data + start + length, map->length - (start + length) + 1);
        memcpy(map->data + start, number, number_length);
        map->length += number_length - length;
        return;
    }

    // New members go before the closing brace.
    size_t comma = map->length > 2 ? 1 : 0;
    map_reserve(map, comma + pattern_length + number_length);
    size_t position = map->length - 1;
    if (comma) {
        map->data[position++] = ',';
    }
    memcpy(map->data + position, pattern, pattern_length);
    position += pattern_length;
    memcpy(map->data + position, number, number_length);
    position += number_length;
    map->data[position++] = '}';
    map->data[position] = '\0';
    map->length = position;
}

static int map_remove(TextMap *map, const char *pattern, size_t pattern_length) {
    size_t start;
    size_t length;
    if (!map_find(map, pattern, pattern_length, &start, &length)) {
        return 0;
    }
    size_t member_start = start - pattern_length;
    size_t begin;
    size_t end = start + length;
    if (member_start == 1) {
        begin = member_start;
        if (end < map->length && map->data[end] == ',') {
            end++;
        }
    } else {
        begin = member_start - 1; // the separating comma
    }
    memmove(map->data + begin, map->data + end, map->length - end + 1);
    map->length -= end - begin;
    return 1;
}

int main(void) {
    const long long members = 1000;
    const int rounds = 20;
    long long insert_ns = 0;
    long long lookup_ns = 0;
    long long update_ns = 0;
    long long remove_ns = 0;
    long long checksum = 0;

    for (int round = 0; round < rounds; round++) {
        TextMap map;
        map_init(&map);

        char pattern[32];
        size_t pattern_length;
        long long started = now_ns();
        for (long long index = 0; index < members; index++) {
            pattern_length = format_member_key(pattern, index);
            map_set(&map, pattern, pattern_length, index);
        }
        insert_ns += now_ns() - started;

        long long total = 0;
        started = now_ns();
        for (long long index = 0; index < members; index++) {
            size_t value_start;
            size_t value_length;
            pattern_length = format_member_key(pattern, index);
            if (map_find(&map, pattern, pattern_length, &value_start, &value_length)) {
                total += parse_i64(map.data + value_start, value_length);
            }
        }
        lookup_ns += now_ns() - started;
        checksum += total;

        started = now_ns();
        for (long long index = 0; index < members; index++) {
            pattern_length = format_member_key(pattern, index);
            map_set(&map, pattern, pattern_length, index + 1);
        }
        update_ns += now_ns() - started;

        started = now_ns();
        for (long long index = 0; index < members; index++) {
            pattern_length = format_member_key(pattern, index);
            map_remove(&map, pattern, pattern_length);
        }
        remove_ns += now_ns() - started;

        // The map must really be empty now.
        size_t value_start;
        size_t value_length;
        pattern_length = format_member_key(pattern, 0);
        if (!map_find(&map, pattern, pattern_length, &value_start, &value_length)) {
            checksum += 1;
        }

        map_free(&map);
    }

    long long operations = members * rounds;
    printf("json insert %lld ns/op\n", insert_ns / operations);
    printf("json lookup %lld ns/op\n", lookup_ns / operations);
    printf("json update %lld ns/op\n", update_ns / operations);
    printf("json remove %lld ns/op\n", remove_ns / operations);
    printf("json checksum %lld\n", checksum);

    long long hash_insert_ns = 0;
    long long hash_lookup_ns = 0;
    long long hash_update_ns = 0;
    long long hash_remove_ns = 0;
    long long hash_checksum = 0;

    for (int round = 0; round < rounds; round++) {
        HashMap map;
        hash_init(&map, 2048);
        char key[32];

        long long started = now_ns();
        for (long long index = 0; index < members; index++) {
            format_key(key, index);
            if (!hash_set(&map, key, index)) {
                hash_checksum += 1;
            }
        }
        hash_insert_ns += now_ns() - started;

        started = now_ns();
        long long total = 0;
        for (long long index = 0; index < members; index++) {
            format_key(key, index);
            total += hash_get(&map, key);
        }
        hash_lookup_ns += now_ns() - started;
        hash_checksum += total;

        started = now_ns();
        for (long long index = 0; index < members; index++) {
            format_key(key, index);
            if (!hash_set(&map, key, index + 1)) {
                hash_checksum += 1;
            }
        }
        hash_update_ns += now_ns() - started;

        started = now_ns();
        for (long long index = 0; index < members; index++) {
            format_key(key, index);
            if (!hash_remove(&map, key)) {
                hash_checksum += 1;
            }
        }
        hash_remove_ns += now_ns() - started;

        format_key(key, 0);
        if (hash_get(&map, key) < 0) {
            hash_checksum += 1;
        }
        hash_free(&map);
    }

    printf("hashmap insert %lld ns/op\n", hash_insert_ns / operations);
    printf("hashmap lookup %lld ns/op\n", hash_lookup_ns / operations);
    printf("hashmap update %lld ns/op\n", hash_update_ns / operations);
    printf("hashmap remove %lld ns/op\n", hash_remove_ns / operations);
    printf("hashmap checksum %lld\n", hash_checksum);
    return 0;
}
