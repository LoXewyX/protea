// C side of the fixed-array, dynamic-array and hash-set comparison in this
// directory.
//
// Same phases as `benchmark.p` and `benchmark.rs`, on the same values (0..N-1)
// and the same decimal keys. The fixed array is a static `long long[10000]`,
// the dynamic one is a pre-sized `malloc` buffer with an explicit length, and
// the set is an open-addressing table with FNV-1a, inline keys and 3/4 load.
// Keys are formatted into a reused buffer inside the timed region, exactly as
// the Protea side does.
//
// Array rows are printed in picoseconds per element because one store or load
// is under a nanosecond; hash-set rows are nanoseconds per operation.
//
// Build and run:
//   cc -O2 -o /tmp/arrays_c benchmarks/arrays/benchmark.c
//   taskset -c 0 /tmp/arrays_c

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

static long long clock_bias_ns(void) {
    long long total = 0;
    for (int round = 0; round < 20000; round++) {
        long long started = now_ns();
        total += now_ns() - started;
    }
    return total / 20000;
}

static long long elapsed(long long finished, long long started, long long bias) {
    long long delta = finished - started;
    return delta > bias ? delta - bias : 0;
}

static size_t format_key(char *buffer, long long value) {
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
    buffer[count] = '\0';
    return (size_t)count;
}

static long long fixed_values[10000];

typedef struct {
    uint64_t hash;
    char key[16];
} SetSlot;

typedef struct {
    SetSlot *slots;
    size_t capacity;
    size_t count;
} StringSet;

static uint64_t hash_string(const char *key) {
    uint64_t hash = 14695981039346656037ULL;
    while (*key != '\0') {
        hash = (hash ^ (unsigned char)*key) * 1099511628211ULL;
        key++;
    }
    return hash == 0 || hash == 1 ? 2 : hash;
}

static void set_init(StringSet *set, size_t members) {
    size_t capacity = 8;
    while (capacity * 3 < members * 4) {
        capacity *= 2;
    }
    set->capacity = capacity;
    set->count = 0;
    set->slots = calloc(capacity, sizeof(SetSlot));
    if (set->slots == NULL) {
        abort();
    }
}

static void set_free(StringSet *set) {
    free(set->slots);
    memset(set, 0, sizeof *set);
}

static int set_find(const StringSet *set, const char *key, uint64_t hash) {
    size_t slot = (size_t)hash & (set->capacity - 1);
    for (size_t probe = 0; probe < set->capacity; probe++) {
        uint64_t stored = set->slots[slot].hash;
        if (stored == 0) {
            return -1;
        }
        if (stored == hash && strcmp(set->slots[slot].key, key) == 0) {
            return (int)slot;
        }
        slot = (slot + 1) & (set->capacity - 1);
    }
    return -1;
}

// Returns 0 when the key was already present, 1 when it was inserted.
static int set_add(StringSet *set, const char *key) {
    uint64_t hash = hash_string(key);
    int found = set_find(set, key, hash);
    if (found >= 0) {
        return 0;
    }
    size_t slot = (size_t)hash & (set->capacity - 1);
    for (size_t probe = 0; probe < set->capacity; probe++) {
        uint64_t stored = set->slots[slot].hash;
        if (stored == 0 || stored == 1) {
            set->slots[slot].hash = hash;
            strcpy(set->slots[slot].key, key);
            set->count++;
            return 1;
        }
        slot = (slot + 1) & (set->capacity - 1);
    }
    return 0;
}

static int set_has(const StringSet *set, const char *key) {
    return set_find(set, key, hash_string(key)) >= 0;
}

static int set_remove(StringSet *set, const char *key) {
    int slot = set_find(set, key, hash_string(key));
    if (slot < 0) {
        return 0;
    }
    set->slots[slot].hash = 1;
    set->count--;
    return 1;
}

// Cost of building the decimal keys alone.
static void key_phase(long long n, int rounds, long long bias) {
    char key[16];
    long long total_ns = 0;
    long long sink = 0;
    for (int round = 0; round < rounds; round++) {
        long long started = now_ns();
        for (long long index = 0; index < n; index++) {
            sink += (long long)format_key(key, index);
        }
        total_ns += elapsed(now_ns(), started, bias);
    }
    printf("keys %lld: format %lld ns/op, sink %lld\n", n, total_ns / ((long long)rounds * n), sink);
}

// The loop bounds are literals, like the Protea and Rust sides: a compile-time
// trip count is what lets each compiler keep the counter in a register and
// hoist what it can out of the loop.
#define DEFINE_FIXED(NAME, N, bias)                                                \
static void fixed_##NAME(int rounds, long long bias) {                       \
    long long fill_ns = 0, sum_ns = 0, stride_ns = 0, write_ns = 0;          \
    long long checksum = 0;                                                  \
    for (int round = 0; round < rounds; round++) {                           \
        long long started = now_ns();                                        \
        for (long long index = 0; index < (N); index++) {                    \
            fixed_values[index] = index;                                     \
        }                                                                    \
        fill_ns += elapsed(now_ns(), started, bias);                                       \
                                                                             \
        long long total = 0;                                                 \
        started = now_ns();                                                  \
        for (long long index = 0; index < (N); index++) {                    \
            total += fixed_values[index];                                    \
        }                                                                    \
        sum_ns += elapsed(now_ns(), started, bias);                                        \
        checksum += total;                                                   \
                                                                             \
        long long strided = 0;                                               \
        started = now_ns();                                                  \
        for (long long index = 0; index < (N); index += 7) {                 \
            strided += fixed_values[index];                                  \
        }                                                                    \
        stride_ns += elapsed(now_ns(), started, bias);                                     \
        checksum += strided;                                                 \
                                                                             \
        started = now_ns();                                                  \
        for (long long index = 0; index < (N); index++) {                    \
            fixed_values[index] = index + 1;                                 \
        }                                                                    \
        write_ns += elapsed(now_ns(), started, bias);                                      \
                                                                             \
        for (long long index = 0; index < (N); index++) {                    \
            checksum += fixed_values[index];                                 \
        }                                                                    \
    }                                                                        \
                                                                             \
    long long operations = (long long)rounds * (N);                          \
    printf("fixed %d: fill %lld ps/op, sum %lld ps/op, stride %lld ps/op, "   \
           "write %lld ps/op\n",                                            \
           (N), fill_ns * 1000 / operations, sum_ns * 1000 / operations,     \
           stride_ns * 1000 / operations, write_ns * 1000 / operations);     \
    printf("fixed checksum %lld\n", checksum);                               \
}

DEFINE_FIXED(1000, 1000, bias)
DEFINE_FIXED(10000, 10000, bias)

#define DEFINE_DYNAMIC(NAME, N, bias)                                              \
static void dynamic_##NAME(int rounds, long long bias) {                     \
    long long push_ns = 0, sum_ns = 0, stride_ns = 0, write_ns = 0, pop_ns = 0; \
    long long checksum = 0;                                                  \
    /* Allocate once and clear between rounds, like the Protea side, so */   \
    /* every round reuses resident pages. */                                 \
    long long *values = malloc((size_t)(N) * sizeof *values);                \
    if (values == NULL) {                                                    \
        abort();                                                             \
    }                                                                        \
    for (int round = 0; round < rounds; round++) {                           \
        long long length = 0;                                                \
                                                                             \
        long long started = now_ns();                                        \
        for (long long index = 0; index < (N); index++) {                    \
            values[length++] = index;                                        \
        }                                                                    \
        push_ns += elapsed(now_ns(), started, bias);                                       \
                                                                             \
        long long total = 0;                                                 \
        started = now_ns();                                                  \
        for (long long index = 0; index < (N); index++) {                    \
            total += values[index];                                          \
        }                                                                    \
        sum_ns += elapsed(now_ns(), started, bias);                                        \
        checksum += total;                                                   \
                                                                             \
        long long strided = 0;                                               \
        started = now_ns();                                                  \
        for (long long index = 0; index < (N); index += 7) {                 \
            strided += values[index];                                        \
        }                                                                    \
        stride_ns += elapsed(now_ns(), started, bias);                                     \
        checksum += strided;                                                 \
                                                                             \
        started = now_ns();                                                  \
        for (long long index = 0; index < (N); index++) {                    \
            values[index] = index + 1;                                       \
        }                                                                    \
        write_ns += elapsed(now_ns(), started, bias);                                      \
                                                                             \
        started = now_ns();                                                  \
        for (long long index = 0; index < (N); index++) {                    \
            checksum += values[--length];                                    \
        }                                                                    \
        pop_ns += elapsed(now_ns(), started, bias);                                        \
    }                                                                        \
    free(values);                                                            \
                                                                             \
    long long operations = (long long)rounds * (N);                          \
    printf("dynamic %d: push %lld ps/op, sum %lld ps/op, stride %lld ps/op, " \
           "write %lld ps/op, pop %lld ps/op\n",                            \
           (N), push_ns * 1000 / operations, sum_ns * 1000 / operations,     \
           stride_ns * 1000 / operations, write_ns * 1000 / operations,      \
           pop_ns * 1000 / operations);                                      \
    printf("dynamic checksum %lld\n", checksum);                             \
}

DEFINE_DYNAMIC(1000, 1000, bias)
DEFINE_DYNAMIC(10000, 10000, bias)

static void hashset_phases(long long n, int rounds, long long bias) {
    long long insert_ns = 0, hit_ns = 0, miss_ns = 0, remove_ns = 0;
    long long checksum = 0;
    char key[16];

    for (int round = 0; round < rounds; round++) {
        StringSet set;
        set_init(&set, (size_t)n);

        long long started = now_ns();
        for (long long index = 0; index < n; index++) {
            format_key(key, index);
            checksum += set_add(&set, key);
        }
        insert_ns += elapsed(now_ns(), started, bias);

        long long hits = 0;
        started = now_ns();
        for (long long index = 0; index < n; index++) {
            format_key(key, index);
            hits += set_has(&set, key);
        }
        hit_ns += elapsed(now_ns(), started, bias);
        checksum += hits;

        long long absent = 0;
        started = now_ns();
        for (long long index = 0; index < n; index++) {
            format_key(key, index + 10000);
            absent += set_has(&set, key);
        }
        miss_ns += elapsed(now_ns(), started, bias);
        checksum += absent;

        started = now_ns();
        for (long long index = 0; index < n; index++) {
            format_key(key, index);
            checksum += set_remove(&set, key);
        }
        remove_ns += elapsed(now_ns(), started, bias);

        set_free(&set);
    }

    long long operations = (long long)rounds * n;
    printf("hashset %lld: insert %lld ns/op, has %lld ns/op, miss %lld ns/op, remove %lld ns/op\n",
           n, insert_ns / operations, hit_ns / operations,
           miss_ns / operations, remove_ns / operations);
    printf("hashset checksum %lld\n", checksum);
}

int main(void) {
    long long bias = clock_bias_ns();
    key_phase(1000, 200, bias);
    key_phase(10000, 50, bias);
    fixed_1000(200, bias);
    fixed_10000(50, bias);
    dynamic_1000(200, bias);
    dynamic_10000(50, bias);
    hashset_phases(1000, 200, bias);
    hashset_phases(10000, 50, bias);
    return 0;
}
