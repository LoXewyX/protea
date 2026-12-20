// Integer band dispatch in C: the same four variants as benchmark.p.
//
// C has no range patterns, so the `match` variant is written as the literal
// translation: a chain of bands that tests both bounds. The `if_lt`/`if_le`/
// `if_gt` variants are the ascending/descending chains that need one test per
// band, which is what the Protea `match` lowering now emits.
//
//   cc -O2 -o /tmp/range_match_c benchmarks/range_match/benchmark.c
//   taskset -c 0 /tmp/range_match_c

#include <stdint.h>
#include <stdio.h>
#include <time.h>

#define ROUNDS 20000000

__attribute__((noinline)) static int64_t match_ranges(int64_t x, int64_t y) {
    if (x >= -100 && x <= 49) return y * 3 + 1;
    if (x >= 50 && x <= 199) return y * 5 + 2;
    if (x >= 200 && x <= 349) return y * 7 + 3;
    if (x >= 350 && x <= 499) return y * 11 + 4;
    if (x >= 500 && x <= 649) return y * 13 + 5;
    if (x >= 650 && x <= 799) return y * 17 + 6;
    if (x >= 800 && x <= 949) return y * 19 + 7;
    if (x >= 950 && x <= 1099) return y * 23 + 8;
    return y * 29 + 9;
}

__attribute__((noinline)) static int64_t if_lt(int64_t x, int64_t y) {
    if (x < 50) return y * 3 + 1;
    if (x < 200) return y * 5 + 2;
    if (x < 350) return y * 7 + 3;
    if (x < 500) return y * 11 + 4;
    if (x < 650) return y * 13 + 5;
    if (x < 800) return y * 17 + 6;
    if (x < 950) return y * 19 + 7;
    if (x < 1100) return y * 23 + 8;
    return y * 29 + 9;
}

__attribute__((noinline)) static int64_t if_le(int64_t x, int64_t y) {
    if (x <= 49) return y * 3 + 1;
    if (x <= 199) return y * 5 + 2;
    if (x <= 349) return y * 7 + 3;
    if (x <= 499) return y * 11 + 4;
    if (x <= 649) return y * 13 + 5;
    if (x <= 799) return y * 17 + 6;
    if (x <= 949) return y * 19 + 7;
    if (x <= 1099) return y * 23 + 8;
    return y * 29 + 9;
}

__attribute__((noinline)) static int64_t if_gt(int64_t x, int64_t y) {
    if (x > 1099) return y * 29 + 9;
    if (x > 949) return y * 23 + 8;
    if (x > 799) return y * 19 + 7;
    if (x > 649) return y * 17 + 6;
    if (x > 499) return y * 13 + 5;
    if (x > 349) return y * 11 + 4;
    if (x > 199) return y * 7 + 3;
    if (x > 49) return y * 5 + 2;
    return y * 3 + 1;
}

__attribute__((noinline)) static int64_t loop_match_ranges(void) {
    uint64_t state = 88172645463325252ULL;
    int64_t sum = 0;
    for (int64_t i = 0; i < ROUNDS; i++) {
        state = state * 6364136223846793005ULL + 1442695040888963407ULL;
        // -100..1199, so the default band and both edges are exercised.
        int64_t x = (int64_t)((state >> 54) & 2047) - 100;
        int64_t y = (int64_t)((state >> 40) & 7);
        sum += match_ranges(x, y);
    }
    return sum;
}

__attribute__((noinline)) static int64_t loop_if_lt(void) {
    uint64_t state = 88172645463325252ULL;
    int64_t sum = 0;
    for (int64_t i = 0; i < ROUNDS; i++) {
        state = state * 6364136223846793005ULL + 1442695040888963407ULL;
        // -100..1199, so the default band and both edges are exercised.
        int64_t x = (int64_t)((state >> 54) & 2047) - 100;
        int64_t y = (int64_t)((state >> 40) & 7);
        sum += if_lt(x, y);
    }
    return sum;
}

__attribute__((noinline)) static int64_t loop_if_le(void) {
    uint64_t state = 88172645463325252ULL;
    int64_t sum = 0;
    for (int64_t i = 0; i < ROUNDS; i++) {
        state = state * 6364136223846793005ULL + 1442695040888963407ULL;
        // -100..1199, so the default band and both edges are exercised.
        int64_t x = (int64_t)((state >> 54) & 2047) - 100;
        int64_t y = (int64_t)((state >> 40) & 7);
        sum += if_le(x, y);
    }
    return sum;
}

__attribute__((noinline)) static int64_t loop_if_gt(void) {
    uint64_t state = 88172645463325252ULL;
    int64_t sum = 0;
    for (int64_t i = 0; i < ROUNDS; i++) {
        state = state * 6364136223846793005ULL + 1442695040888963407ULL;
        // -100..1199, so the default band and both edges are exercised.
        int64_t x = (int64_t)((state >> 54) & 2047) - 100;
        int64_t y = (int64_t)((state >> 40) & 7);
        sum += if_gt(x, y);
    }
    return sum;
}

static int64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static void report(const char *label, int64_t sum, int64_t started, int64_t finished) {
    printf("%s ns/op %lld sum %lld\n", label, (long long)((finished - started) / ROUNDS), (long long)sum);
}

int main(void) {
    int64_t started, finished;
    started = now_ns(); int64_t s0 = loop_match_ranges(); finished = now_ns(); report("match_ranges", s0, started, finished);
    started = now_ns(); int64_t s1 = loop_if_lt(); finished = now_ns(); report("if_lt", s1, started, finished);
    started = now_ns(); int64_t s2 = loop_if_le(); finished = now_ns(); report("if_le", s2, started, finished);
    started = now_ns(); int64_t s3 = loop_if_gt(); finished = now_ns(); report("if_gt", s3, started, finished);
    return 0;
}
