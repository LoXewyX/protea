#include <stdint.h>
#include <stdio.h>
#include <time.h>

#define ROUNDS 20000000

__attribute__((noinline)) static int64_t dispatch_switch(int64_t x) {
    switch (x) {
        case 0: return 11;
        case 1: return 13;
        case 2: return 15;
        case 3: return 17;
        case 4: return 19;
        case 5: return 21;
        case 6: return 23;
        case 7: return 25;
        default: return 97;
    }
}

__attribute__((noinline)) static int64_t dispatch_if(int64_t x) {
    if (x == 0) return 11;
    if (x == 1) return 13;
    if (x == 2) return 15;
    if (x == 3) return 17;
    if (x == 4) return 19;
    if (x == 5) return 21;
    if (x == 6) return 23;
    if (x == 7) return 25;
    return 97;
}

__attribute__((noinline)) static int64_t compute_switch(int64_t x, int64_t y) {
    switch (x) {
        case 0: return y * 11 + 0;
        case 1: return y * 13 + 1;
        case 2: return y * 15 + 2;
        case 3: return y * 17 + 3;
        case 4: return y * 19 + 4;
        case 5: return y * 21 + 5;
        case 6: return y * 23 + 6;
        case 7: return y * 25 + 7;
        default: return y * 97 + 9;
    }
}

__attribute__((noinline)) static int64_t compute_if(int64_t x, int64_t y) {
    if (x == 0) return y * 11 + 0;
    if (x == 1) return y * 13 + 1;
    if (x == 2) return y * 15 + 2;
    if (x == 3) return y * 17 + 3;
    if (x == 4) return y * 19 + 4;
    if (x == 5) return y * 21 + 5;
    if (x == 6) return y * 23 + 6;
    if (x == 7) return y * 25 + 7;
    return y * 97 + 9;
}

__attribute__((noinline)) static int64_t wide_switch(int64_t x) {
    switch (x) {
        case 0: return 11;
        case 1: return 13;
        case 2: return 15;
        case 3: return 17;
        case 4: return 19;
        case 5: return 21;
        case 6: return 23;
        case 7: return 25;
        case 8: return 27;
        case 9: return 29;
        case 10: return 31;
        case 11: return 33;
        case 12: return 35;
        case 13: return 37;
        case 14: return 39;
        case 15: return 41;
        case 16: return 43;
        case 17: return 45;
        case 18: return 47;
        case 19: return 49;
        case 20: return 51;
        case 21: return 53;
        case 22: return 55;
        case 23: return 57;
        case 24: return 59;
        case 25: return 61;
        case 26: return 63;
        case 27: return 65;
        case 28: return 67;
        case 29: return 69;
        case 30: return 71;
        case 31: return 73;
        default: return 97;
    }
}

__attribute__((noinline)) static int64_t wide_if(int64_t x) {
    if (x == 0) return 11;
    if (x == 1) return 13;
    if (x == 2) return 15;
    if (x == 3) return 17;
    if (x == 4) return 19;
    if (x == 5) return 21;
    if (x == 6) return 23;
    if (x == 7) return 25;
    if (x == 8) return 27;
    if (x == 9) return 29;
    if (x == 10) return 31;
    if (x == 11) return 33;
    if (x == 12) return 35;
    if (x == 13) return 37;
    if (x == 14) return 39;
    if (x == 15) return 41;
    if (x == 16) return 43;
    if (x == 17) return 45;
    if (x == 18) return 47;
    if (x == 19) return 49;
    if (x == 20) return 51;
    if (x == 21) return 53;
    if (x == 22) return 55;
    if (x == 23) return 57;
    if (x == 24) return 59;
    if (x == 25) return 61;
    if (x == 26) return 63;
    if (x == 27) return 65;
    if (x == 28) return 67;
    if (x == 29) return 69;
    if (x == 30) return 71;
    if (x == 31) return 73;
    return 97;
}



static int64_t now_ns(void);

static inline uint64_t mix_light(uint64_t y, uint64_t k) {
    return (y + k) * (y + k + 7);
}

static inline uint64_t mix_heavy(uint64_t y, uint64_t k) {
    uint64_t a = (y + k) * 0x9e3779b97f4a7c15ULL;
    uint64_t b = (a ^ (a >> 29)) * 0xc2b2ae3d27d4eb4fULL;
    return b ^ (b >> 32);
}

__attribute__((noinline)) static uint64_t work_light(int64_t x, uint64_t y) {
    switch (x) {
    case 0: return mix_light(y, 1);
    case 1: return mix_light(y, 2);
    case 2: return mix_light(y, 3);
    case 3: return mix_light(y, 4);
    case 4: return mix_light(y, 5);
    case 5: return mix_light(y, 6);
    case 6: return mix_light(y, 7);
    case 7: return mix_light(y, 8);
    default: return mix_light(y, 99);
    }
}

__attribute__((noinline)) static uint64_t work_heavy(int64_t x, uint64_t y) {
    switch (x) {
    case 0: return mix_heavy(y, 1);
    case 1: return mix_heavy(y, 2);
    case 2: return mix_heavy(y, 3);
    case 3: return mix_heavy(y, 4);
    case 4: return mix_heavy(y, 5);
    case 5: return mix_heavy(y, 6);
    case 6: return mix_heavy(y, 7);
    case 7: return mix_heavy(y, 8);
    default: return mix_heavy(y, 99);
    }
}

__attribute__((noinline)) static uint64_t work_if_light(int64_t x, uint64_t y) {
    if (x == 0) return mix_light(y, 1);
    else if (x == 1) return mix_light(y, 2);
    else if (x == 2) return mix_light(y, 3);
    else if (x == 3) return mix_light(y, 4);
    else if (x == 4) return mix_light(y, 5);
    else if (x == 5) return mix_light(y, 6);
    else if (x == 6) return mix_light(y, 7);
    else if (x == 7) return mix_light(y, 8);
    else return mix_light(y, 99);
}

__attribute__((noinline)) static uint64_t work_if_heavy(int64_t x, uint64_t y) {
    if (x == 0) return mix_heavy(y, 1);
    else if (x == 1) return mix_heavy(y, 2);
    else if (x == 2) return mix_heavy(y, 3);
    else if (x == 3) return mix_heavy(y, 4);
    else if (x == 4) return mix_heavy(y, 5);
    else if (x == 5) return mix_heavy(y, 6);
    else if (x == 6) return mix_heavy(y, 7);
    else if (x == 7) return mix_heavy(y, 8);
    else return mix_heavy(y, 99);
}

static void run_work(const char *label, uint64_t (*fn)(int64_t, uint64_t)) {
    uint64_t state = 88172645463325252ULL;
    uint64_t sum = 0;
    int64_t started = now_ns();
    for (int64_t i = 0; i < ROUNDS; i++) {
        state = state * 6364136223846793005ULL + 1442695040888963407ULL;
        int64_t selector = (int64_t)((state >> 60) & 15);
        sum += fn(selector, 0x0123456789abcdefULL);
    }
    int64_t finished = now_ns();
    printf("%s ns/op %ld sum %llu\n", label, (finished - started) / ROUNDS, (unsigned long long)sum);
}

static int64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

typedef int64_t (*dispatch_fn)(int64_t);

static void run_range(const char *label, dispatch_fn fn, int shift) {
    uint64_t state = 88172645463325252ULL;
    int64_t sum = 0;
    int64_t started = now_ns();
    for (int64_t i = 0; i < ROUNDS; i++) {
        state = state * 6364136223846793005ULL + 1442695040888963407ULL;
        int64_t selector = (int64_t)((state >> shift) & 15);
        if (shift == 59) selector = (int64_t)((state >> 59) & 63);
        sum += fn(selector);
    }
    int64_t finished = now_ns();
    printf("%s ns/op %ld sum %lld\n", label, (finished - started) / ROUNDS, (long long)sum);
}

static void run(const char *label, dispatch_fn fn) { run_range(label, fn, 60); }
static void run_wide(const char *label, dispatch_fn fn) { run_range(label, fn, 59); }

static int64_t compute_dispatch_switch(int64_t x) { return compute_switch(x, 3); }
static int64_t compute_dispatch_if(int64_t x) { return compute_if(x, 3); }
static int64_t wide_dispatch_switch(int64_t x) { return wide_switch(x); }
static int64_t wide_dispatch_if(int64_t x) { return wide_if(x); }

int main(void) {
    run("switch8", dispatch_switch);
    run("if8", dispatch_if);
    run("cswitch8", compute_dispatch_switch);
    run("cif8", compute_dispatch_if);
    run_wide("switch32", wide_dispatch_switch);
    run_wide("if32", wide_dispatch_if);
    run_work("cwork_light", work_light);
    run_work("cwork_heavy", work_heavy);
    run_work("cwork_if_light", work_if_light);
    run_work("cwork_if_heavy", work_if_heavy);
    return 0;
}
