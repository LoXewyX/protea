// C side of the container comparison in this directory.
//
// Two containers, both holding N string keys ("k0".."kN-1") mapped to i64:
//
//   * `Table`: open addressing, linear probing, FNV-1a, a 3/4 load factor and
//     owned key copies -- the same design as `std::hashmap`.
//   * `TextMap`: a canonical JSON object held in one growable buffer, where a
//     member is found by scanning the text. This is the design of `std::map`,
//     without the validation pass that `std::map` runs on every operation, so
//     it shows what the representation costs before correctness checking.
//
// Build and run:
//   cc -O2 -o /tmp/containers_c benchmarks/containers/benchmark.c
//   taskset -c 0 /tmp/containers_c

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

// --- Open addressing table (std::hashmap in C) ------------------------------

static const uint64_t TOMBSTONE = ~(uint64_t)0;

typedef struct {
    uint64_t hash;
    int64_t value;
    char *key;
    size_t length;
} Slot;

typedef struct {
    Slot *slots;
    size_t capacity;
    size_t count;
    size_t used;
} Table;

static uint64_t hash_string(const char *key, size_t length) {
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

static size_t table_capacity_for(size_t count) {
    size_t slots = 8;
    while (slots * 3 < count * 4) {
        slots *= 2;
    }
    return slots;
}

static void table_init(Table *table, size_t members) {
    table->capacity = table_capacity_for(members);
    table->count = 0;
    table->used = 0;
    table->slots = calloc(table->capacity, sizeof(Slot));
}

static void table_free(Table *table) {
    for (size_t index = 0; index < table->capacity; index++) {
        free(table->slots[index].key);
    }
    free(table->slots);
    table->slots = NULL;
    table->capacity = 0;
    table->count = 0;
    table->used = 0;
}

// Slot holding `hash`/`key`, or the first insertion point for it.
static size_t table_probe(Slot *slots, size_t capacity, uint64_t hash, const char *key, size_t length) {
    size_t mask = capacity - 1;
    size_t index = (size_t)hash & mask;
    size_t free_slot = capacity;
    for (;;) {
        Slot *slot = &slots[index];
        if (slot->hash == 0) {
            return free_slot == capacity ? index : free_slot;
        }
        if (slot->hash == TOMBSTONE) {
            if (free_slot == capacity) {
                free_slot = index;
            }
        } else if (slot->hash == hash && slot->length == length && memcmp(slot->key, key, length) == 0) {
            return index;
        }
        index = (index + 1) & mask;
    }
}

static void table_grow(Table *table) {
    size_t capacity = table->capacity * 2;
    Slot *slots = calloc(capacity, sizeof(Slot));
    for (size_t index = 0; index < table->capacity; index++) {
        Slot *old = &table->slots[index];
        if (old->hash == 0 || old->hash == TOMBSTONE) {
            continue;
        }
        size_t target = table_probe(slots, capacity, old->hash, old->key, old->length);
        slots[target] = *old;
    }
    free(table->slots);
    table->slots = slots;
    table->capacity = capacity;
    table->used = table->count;
}

static void table_set(Table *table, const char *key, size_t length, int64_t value) {
    uint64_t hash = hash_string(key, length);
    if ((table->used + 1) * 4 > table->capacity * 3) {
        table_grow(table);
    }
    size_t index = table_probe(table->slots, table->capacity, hash, key, length);
    Slot *slot = &table->slots[index];
    if (slot->hash == 0 || slot->hash == TOMBSTONE) {
        slot->hash = hash;
        slot->length = length;
        slot->key = malloc(length);
        if (slot->key == NULL) {
            abort();
        }
        memcpy(slot->key, key, length);
        table->count++;
        table->used++;
    }
    slot->value = value;
}

static int table_get(Table *table, const char *key, size_t length, int64_t *out) {
    if (table->capacity == 0) {
        return 0;
    }
    uint64_t hash = hash_string(key, length);
    size_t index = table_probe(table->slots, table->capacity, hash, key, length);
    Slot *slot = &table->slots[index];
    if (slot->hash == 0 || slot->hash == TOMBSTONE) {
        return 0;
    }
    *out = slot->value;
    return 1;
}

static int table_remove(Table *table, const char *key, size_t length) {
    if (table->capacity == 0) {
        return 0;
    }
    uint64_t hash = hash_string(key, length);
    size_t index = table_probe(table->slots, table->capacity, hash, key, length);
    Slot *slot = &table->slots[index];
    if (slot->hash == 0 || slot->hash == TOMBSTONE) {
        return 0;
    }
    free(slot->key);
    slot->key = NULL;
    slot->hash = TOMBSTONE;
    slot->length = 0;
    table->count--;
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

static void text_free(TextMap *map) {
    free(map->data);
    map->data = NULL;
    map->length = 0;
    map->capacity = 0;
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

// Pointer to the first byte of the member's value, or NULL when absent.
// `*name_out`, when not NULL, receives the member's opening quote.
static char *text_find(TextMap *map, const char *key, size_t length, char **name_out) {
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
            if (name_out != NULL) {
                *name_out = cursor;
            }
            return after + 1;
        }
        cursor = after;
    }
    return NULL;
}

static size_t value_end(const char *value) {
    size_t length = 0;
    if (value[length] == '-') {
        length++;
    }
    while (value[length] >= '0' && value[length] <= '9') {
        length++;
    }
    return length;
}

static void text_set(TextMap *map, const char *key, size_t length, int64_t value) {
    char digits[24];
    int count = snprintf(digits, sizeof digits, "%lld", (long long)value);
    char *existing = text_find(map, key, length, NULL);
    if (existing != NULL) {
        size_t old = value_end(existing);
        char *tail = existing + old;
        size_t tail_bytes = (size_t)(map->data + map->length + 1 - tail);
        memmove(existing + count, tail, tail_bytes);
        memcpy(existing, digits, (size_t)count);
        map->length = map->length - old + (size_t)count;
        return;
    }
    size_t extra = length + (size_t)count + 4;
    text_reserve(map, extra + 1);
    char *at = map->data + map->length - 1; // the closing brace
    if (map->length > 2) {
        *at = ',';
        at++;
    }
    *at++ = '"';
    memcpy(at, key, length);
    at += length;
    *at++ = '"';
    *at++ = ':';
    memcpy(at, digits, (size_t)count);
    at += count;
    *at++ = '}';
    *at = '\0';
    map->length = (size_t)(at - map->data);
}

static int text_get(TextMap *map, const char *key, size_t length, int64_t *out) {
    char *value = text_find(map, key, length, NULL);
    if (value == NULL) {
        return 0;
    }
    int negative = *value == '-';
    int64_t result = 0;
    for (const char *digit = value + negative; *digit >= '0' && *digit <= '9'; digit++) {
        result = result * 10 + (*digit - '0');
    }
    *out = negative ? -result : result;
    return 1;
}

static int text_remove(TextMap *map, const char *key, size_t length) {
    char *opening = NULL;
    char *value = text_find(map, key, length, &opening);
    if (value == NULL) {
        return 0;
    }
    char *start = opening;
    char *end = value + value_end(value);
    if (end < map->data + map->length && *end == ',') {
        end++; // the separating comma after the member
    } else if (start > map->data + 1) {
        start--; // the separating comma before the last member
    }
    memmove(start, end, (size_t)(map->data + map->length + 1 - end));
    map->length -= (size_t)(end - start);
    return 1;
}

// --- Phases -----------------------------------------------------------------

// Formatting only: the baseline every row above includes.
static void keys_phases(size_t members, int rounds) {
    char key[24];
    long long total_ns = 0;
    int64_t checksum = 0;
    for (int round = 0; round < rounds; round++) {
        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            checksum += (int64_t)key_at(key, (long)index);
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

static void hashmap_phases(size_t members, int rounds) {
    char key[24];
    long long insert_ns = 0, lookup_ns = 0, update_ns = 0, remove_ns = 0;
    int64_t checksum = 0;
    for (int round = 0; round < rounds; round++) {
        Table table;
        table_init(&table, members);

        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            table_set(&table, key, length, (int64_t)index);
        }
        insert_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            int64_t value = -1;
            if (table_get(&table, key, length, &value)) {
                checksum += value;
            }
        }
        lookup_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            table_set(&table, key, length, (int64_t)index + 1);
        }
        update_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            checksum += table_remove(&table, key, length);
        }
        remove_ns += now_ns() - started;

        table_free(&table);
    }
    long long operations = (long long)members * rounds;
    printf(
        "c hashmap %zu: insert %lld ns, lookup %lld ns, update %lld ns, remove %lld ns/op\n",
        members,
        insert_ns / operations,
        lookup_ns / operations,
        update_ns / operations,
        remove_ns / operations
    );
    printf("c hashmap checksum %lld\n", (long long)checksum);
}

static void text_phases(size_t members, int rounds) {
    char key[24];
    long long insert_ns = 0, lookup_ns = 0, update_ns = 0, remove_ns = 0;
    int64_t checksum = 0;
    for (int round = 0; round < rounds; round++) {
        TextMap map;
        text_init(&map);

        long long started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            text_set(&map, key, length, (int64_t)index);
        }
        insert_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            int64_t value = -1;
            if (text_get(&map, key, length, &value)) {
                checksum += value;
            }
        }
        lookup_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            text_set(&map, key, length, (int64_t)index + 1);
        }
        update_ns += now_ns() - started;

        started = now_ns();
        for (size_t index = 0; index < members; index++) {
            size_t length = key_at(key, (long)index);
            checksum += text_remove(&map, key, length);
        }
        remove_ns += now_ns() - started;

        if (map.length != 2) {
            fprintf(stderr, "text map did not empty: %zu bytes\n", map.length);
            exit(1);
        }
        text_free(&map);
    }
    long long operations = (long long)members * rounds;
    printf(
        "c json text map %zu: insert %lld ns, lookup %lld ns, update %lld ns, remove %lld ns/op\n",
        members,
        insert_ns / operations,
        lookup_ns / operations,
        update_ns / operations,
        remove_ns / operations
    );
    printf("c json text map checksum %lld\n", (long long)checksum);
}

int main(void) {
    keys_phases(1000, 2000);
    keys_phases(10000, 500);
    keys_phases(50000, 100);
    hashmap_phases(1000, 2000);
    hashmap_phases(10000, 500);
    hashmap_phases(50000, 100);
    text_phases(1000, 20);
    text_phases(5000, 2);
    return 0;
}
