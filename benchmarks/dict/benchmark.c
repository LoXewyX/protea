// C side of the string-map comparison in this directory.
//
// Same phases as `benchmark.p` and `benchmark.rs`, on the same keys
// ("k0".."kN-1") and values ("v<i>", replaced by "value-<i>"):
//
//   * `Table`: open addressing, linear probing, FNV-1a, a 3/4 load factor and
//     owned key/value copies -- the design of `std::dict`;
//   * `TextMap`: a canonical JSON object in one growable buffer, where a member
//     is found by scanning the text -- the design of `std::map` without the
//     validation pass, so it shows what the representation costs alone.
//
// Build and run:
//   cc -O2 -o /tmp/dict_c benchmarks/dict/benchmark.c
//   taskset -c 0 /tmp/dict_c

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

static size_t key_at(char *buffer, long value) {
    char digits[24];
    int count = 0;
    if (value == 0) {
        digits[count++] = '0';
    }
    while (value > 0) {
        digits[count++] = (char)('0' + value % 10);
        value /= 10;
    }
    buffer[0] = 'k';
    for (int index = 0; index < count; index++) {
        buffer[1 + index] = digits[count - 1 - index];
    }
    return (size_t)count + 1;
}

static size_t value_at(char *buffer, long value, const char *prefix) {
    size_t length = strlen(prefix);
    memcpy(buffer, prefix, length);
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
        buffer[length + (size_t)index] = digits[count - 1 - index];
    }
    return length + (size_t)count;
}

// --- Open addressing table (std::dict in C) ---------------------------------

static const uint64_t TOMBSTONE = ~(uint64_t)0;

typedef struct {
    uint64_t hash;
    char *key;
    size_t key_length;
    char *value;
    size_t value_length;
} DictSlot;

typedef struct {
    DictSlot *slots;
    size_t capacity;
    size_t count;
    size_t used;
} Dict;

static uint64_t dict_hash(const char *key, size_t length) {
    uint64_t hash = 1469598103934665603ULL;
    for (size_t index = 0; index < length; index++) {
        hash ^= (unsigned char)key[index];
        hash *= 1099511628211ULL;
    }
    if (hash == 0) {
        return 1;
    }
    if (hash == TOMBSTONE) {
        return TOMBSTONE - 1;
    }
    return hash;
}

static size_t dict_capacity_for(size_t count) {
    size_t slots = 8;
    while (slots * 3 < count * 4) {
        slots *= 2;
    }
    return slots;
}

static void dict_init(Dict *dict, size_t members) {
    dict->capacity = dict_capacity_for(members);
    dict->count = 0;
    dict->used = 0;
    dict->slots = calloc(dict->capacity, sizeof(DictSlot));
    if (dict->slots == NULL) {
        abort();
    }
}

static void dict_free(Dict *dict) {
    for (size_t index = 0; index < dict->capacity; index++) {
        free(dict->slots[index].key);
        free(dict->slots[index].value);
    }
    free(dict->slots);
    memset(dict, 0, sizeof *dict);
}

static size_t dict_probe(DictSlot *slots, size_t capacity, uint64_t hash, const char *key, size_t length) {
    size_t mask = capacity - 1;
    size_t index = (size_t)hash & mask;
    size_t free_slot = capacity;
    for (;;) {
        DictSlot *slot = &slots[index];
        if (slot->hash == 0) {
            return free_slot == capacity ? index : free_slot;
        }
        if (slot->hash == TOMBSTONE) {
            if (free_slot == capacity) {
                free_slot = index;
            }
        } else if (slot->hash == hash && slot->key_length == length && memcmp(slot->key, key, length) == 0) {
            return index;
        }
        index = (index + 1) & mask;
    }
}

static void dict_grow(Dict *dict) {
    size_t capacity = dict->capacity * 2;
    DictSlot *slots = calloc(capacity, sizeof(DictSlot));
    if (slots == NULL) {
        abort();
    }
    for (size_t index = 0; index < dict->capacity; index++) {
        DictSlot *old = &dict->slots[index];
        if (old->hash == 0 || old->hash == TOMBSTONE) {
            continue;
        }
        size_t target = dict_probe(slots, capacity, old->hash, old->key, old->key_length);
        slots[target] = *old;
    }
    free(dict->slots);
    dict->slots = slots;
    dict->capacity = capacity;
    dict->used = dict->count;
}

static void dict_set(Dict *dict, const char *key, size_t key_length, const char *value, size_t value_length) {
    uint64_t hash = dict_hash(key, key_length);
    if ((dict->used + 1) * 4 > dict->capacity * 3) {
        dict_grow(dict);
    }
    size_t index = dict_probe(dict->slots, dict->capacity, hash, key, key_length);
    DictSlot *slot = &dict->slots[index];
    if (slot->hash == 0 || slot->hash == TOMBSTONE) {
        slot->key = malloc(key_length);
        if (slot->key == NULL) {
            abort();
        }
        memcpy(slot->key, key, key_length);
        slot->key_length = key_length;
        slot->hash = hash;
        slot->value = NULL;
        slot->value_length = 0;
        dict->count++;
        dict->used++;
    }
    free(slot->value);
    slot->value = malloc(value_length);
    if (slot->value == NULL) {
        abort();
    }
    memcpy(slot->value, value, value_length);
    slot->value_length = value_length;
}

static int dict_get(Dict *dict, const char *key, size_t key_length, const char **value, size_t *value_length) {
    uint64_t hash = dict_hash(key, key_length);
    size_t index = dict_probe(dict->slots, dict->capacity, hash, key, key_length);
    DictSlot *slot = &dict->slots[index];
    if (slot->hash == 0 || slot->hash == TOMBSTONE) {
        return 0;
    }
    *value = slot->value;
    *value_length = slot->value_length;
    return 1;
}

// --- Canonical JSON text map (std::map in C, without validation) ------------

typedef struct {
    char *data;
    size_t length;
    size_t capacity;
} TextMap;

static void text_init(TextMap *map) {
    map->capacity = 64;
    map->length = 2;
    map->data = malloc(map->capacity);
    if (map->data == NULL) {
        abort();
    }
    map->data[0] = '{';
    map->data[1] = '}';
    map->data[2] = '\0';
}

static void text_reserve(TextMap *map, size_t extra) {
    while (map->length + extra + 1 > map->capacity) {
        map->capacity *= 2;
    }
    map->data = realloc(map->data, map->capacity);
    if (map->data == NULL) {
        abort();
    }
}

// Start of the member's value string (inside the quotes), or NULL.
static char *text_find(TextMap *map, const char *key, size_t length) {
    char *cursor = map->data;
    char *limit = map->data + map->length;
    while (cursor < limit) {
        if (*cursor != '"') {
            cursor++;
            continue;
        }
        char *name = cursor + 1;
        size_t name_length = 0;
        while (name + name_length < limit && name[name_length] != '"') {
            name_length++;
        }
        if (name + name_length >= limit) {
            return NULL;
        }
        char *after = name + name_length + 1;
        if (name_length == length && memcmp(name, key, length) == 0) {
            while (after < limit && *after != ':') {
                after++;
            }
            return after + 1;
        }
        cursor = after;
    }
    return NULL;
}

static size_t text_value_end(const char *value) {
    // Values in this benchmark are plain quoted strings without escapes.
    size_t length = 1;
    while (value[length] != '"') {
        length++;
    }
    return length + 1;
}

static void text_set(TextMap *map, const char *key, size_t key_length, const char *value, size_t value_length) {
    char *existing = text_find(map, key, key_length);
    if (existing != NULL) {
        size_t old = text_value_end(existing);
        size_t wanted = value_length + 2;
        char *tail = existing + old;
        size_t tail_bytes = (size_t)(map->data + map->length + 1 - tail);
        memmove(existing + wanted, tail, tail_bytes);
        existing[0] = '"';
        memcpy(existing + 1, value, value_length);
        existing[1 + value_length] = '"';
        map->length = map->length - old + wanted;
        return;
    }
    text_reserve(map, key_length + value_length + 8);
    char *at = map->data + map->length - 1;
    if (map->length > 2) {
        *at++ = ',';
    }
    *at++ = '"';
    memcpy(at, key, key_length);
    at += key_length;
    *at++ = '"';
    *at++ = ':';
    *at++ = '"';
    memcpy(at, value, value_length);
    at += value_length;
    *at++ = '"';
    *at++ = '}';
    *at = '\0';
    map->length = (size_t)(at - map->data);
}

static int text_get(TextMap *map, const char *key, size_t key_length, const char **value, size_t *value_length) {
    char *found = text_find(map, key, key_length);
    if (found == NULL) {
        return 0;
    }
    *value = found + 1;
    *value_length = text_value_end(found) - 2;
    return 1;
}

// --- Phases -----------------------------------------------------------------

static void keys_phases(size_t members, int rounds) {
    char key[24];
    char value[24];
    long long total_ns = 0;
    int64_t checksum = 0;
    for (int round = 0; round < rounds; round++) {
        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            key_at(key, (long)index);
            checksum += (int64_t)value_at(value, (long)index, "v");
        }
        total_ns += now_ns() - started;
    }
    printf(
        "c keys %zu: format %lld ns/op, checksum %lld\n",
        members,
        total_ns / (long long)(members * rounds),
        (long long)checksum
    );
}

static void dict_phases(size_t members, int rounds) {
    char key[24];
    char value[24];
    char miss[24];
    long long insert_ns = 0, lookup_ns = 0, update_ns = 0, has_ns = 0, miss_ns = 0;
    int64_t checksum = 0;
    Dict dict;
    dict_init(&dict, members);

    for (int round = 0; round < rounds; round++) {
        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t key_length = key_at(key, (long)index);
            size_t value_length = value_at(value, (long)index, "v");
            dict_set(&dict, key, key_length, value, value_length);
        }
        insert_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t key_length = key_at(key, (long)index);
            const char *found = NULL;
            size_t found_length = 0;
            if (dict_get(&dict, key, key_length, &found, &found_length)) {
                checksum += (int64_t)found_length;
            }
        }
        lookup_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t key_length = key_at(key, (long)index);
            size_t value_length = value_at(value, (long)index, "value-");
            dict_set(&dict, key, key_length, value, value_length);
        }
        update_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t key_length = key_at(key, (long)index);
            const char *found = NULL;
            size_t found_length = 0;
            if (dict_get(&dict, key, key_length, &found, &found_length)) {
                checksum += 1;
            }
        }
        has_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            miss[0] = 'm';
            size_t digits = key_at(key, (long)index);
            memcpy(miss + 1, key + 1, digits - 1);
            size_t miss_length = digits;
            const char *found = NULL;
            size_t found_length = 0;
            if (dict_get(&dict, miss, miss_length, &found, &found_length)) {
                checksum += 1;
            }
        }
        miss_ns += now_ns() - started;
    }

    long long operations = (long long)members * rounds;
    printf(
        "c dict %zu: insert %lld ns, lookup %lld ns, update %lld ns, has %lld ns, miss %lld ns/op\n",
        members,
        insert_ns / operations,
        lookup_ns / operations,
        update_ns / operations,
        has_ns / operations,
        miss_ns / operations
    );
    printf("c dict checksum %lld\n", (long long)checksum);
    dict_free(&dict);
}

static void text_phases(size_t members, int rounds) {
    char key[24];
    char value[24];
    long long insert_ns = 0, lookup_ns = 0;
    int64_t checksum = 0;
    for (int round = 0; round < rounds; round++) {
        TextMap map;
        text_init(&map);

        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t key_length = key_at(key, (long)index);
            size_t value_length = value_at(value, (long)index, "v");
            text_set(&map, key, key_length, value, value_length);
        }
        insert_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t key_length = key_at(key, (long)index);
            const char *found = NULL;
            size_t found_length = 0;
            if (text_get(&map, key, key_length, &found, &found_length)) {
                checksum += (int64_t)found_length;
            }
        }
        lookup_ns += now_ns() - started;

        free(map.data);
    }
    long long operations = (long long)members * rounds;
    printf(
        "c json text map %zu: insert %lld ns, lookup %lld ns/op\n",
        members,
        insert_ns / operations,
        lookup_ns / operations
    );
    printf("c json text map checksum %lld\n", (long long)checksum);
}

int main(void) {
    keys_phases(1000, 2000);
    keys_phases(10000, 500);
    keys_phases(50000, 100);
    dict_phases(1000, 2000);
    dict_phases(10000, 500);
    dict_phases(50000, 100);
    text_phases(1000, 5);
    return 0;
}
