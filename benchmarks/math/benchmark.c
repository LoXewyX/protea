// Cost of each std::math function against the same workload in libm.
//
// Mirror of `benchmark.p`: the same sample, the same order, the same warmup,
// and one line per function with the checksum and the nanoseconds spent in the
// loop. `run_benchmarks.py` builds both and prints the comparison table.
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

static int64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static double sample(int64_t index) {
    double t = (double)(index % 1000);
    return (t / 100.0) - 4.0;
}

#define BENCH(name, call)                    \
    static double name(int64_t rounds) {     \
        double sum = 0.0;                    \
        for (int64_t i = 0; i < rounds; i++) { \
            sum += call;                     \
        }                                    \
        return sum;                          \
    }

BENCH(bench_base, sample(i) * 0.5)
BENCH(bench_ln, log(sample(i) + 8.0))
BENCH(bench_exp, exp(sample(i) * 0.1))
BENCH(bench_sqrt, sqrt(sample(i) + 8.0))
BENCH(bench_sin, sin(sample(i) * 0.7))
BENCH(bench_cos, cos(sample(i) * 0.7))
BENCH(bench_tan, tan(sample(i) * 0.3))
BENCH(bench_atan, atan(sample(i) * 0.3))
BENCH(bench_asin, asin(sample(i) * 0.15))
BENCH(bench_acos, acos(sample(i) * 0.15))
BENCH(bench_cbrt, cbrt(sample(i) + 8.0))
BENCH(bench_floor, floor(sample(i) * 3.3))
BENCH(bench_pow, pow(sample(i) + 4.5, 2.5))
BENCH(bench_sinh, sinh(sample(i) * 0.5))
BENCH(bench_cosh, cosh(sample(i) * 0.5))
BENCH(bench_tanh, tanh(sample(i) * 0.5))

static void report(const char *name, double checksum, int64_t started, int64_t finished) {
    printf("%s %ld %lld\n", name, (long)checksum, (long long)(finished - started));
}

static double timed(double (*bench)(int64_t), const char *name, int64_t rounds, int64_t *clock_ns) {
    int64_t started = now_ns();
    double sum = bench(rounds);
    int64_t finished = now_ns();
    report(name, sum, started, finished);
    *clock_ns = finished;
    return sum;
}

int main(void) {
    int64_t rounds = 200000;
    // Warm the code paths first, exactly as the Protea side does.
    int64_t warmup = rounds / 50;
    double keep = 0.0;
    keep += bench_base(warmup);
    keep += bench_ln(warmup);
    keep += bench_exp(warmup);
    keep += bench_sqrt(warmup);
    keep += bench_sin(warmup);
    keep += bench_cos(warmup);
    keep += bench_tan(warmup);
    keep += bench_atan(warmup);
    keep += bench_asin(warmup);
    keep += bench_acos(warmup);
    keep += bench_cbrt(warmup);
    keep += bench_floor(warmup);
    keep += bench_pow(warmup);
    keep += bench_sinh(warmup);
    keep += bench_cosh(warmup);
    keep += bench_tanh(warmup);

    int64_t clock_ns = 0;
    timed(bench_base, "base", rounds, &clock_ns);
    timed(bench_ln, "ln", rounds, &clock_ns);
    timed(bench_exp, "exp", rounds, &clock_ns);
    timed(bench_sqrt, "sqrt", rounds, &clock_ns);
    timed(bench_sin, "sin", rounds, &clock_ns);
    timed(bench_cos, "cos", rounds, &clock_ns);
    timed(bench_tan, "tan", rounds, &clock_ns);
    timed(bench_atan, "atan", rounds, &clock_ns);
    timed(bench_asin, "asin", rounds, &clock_ns);
    timed(bench_acos, "acos", rounds, &clock_ns);
    timed(bench_cbrt, "cbrt", rounds, &clock_ns);
    timed(bench_floor, "floor", rounds, &clock_ns);
    timed(bench_pow, "pow", rounds, &clock_ns);
    timed(bench_sinh, "sinh", rounds, &clock_ns);
    timed(bench_cosh, "cosh", rounds, &clock_ns);
    timed(bench_tanh, "tanh", rounds, &clock_ns);
    printf("warm %ld\n", (long)keep);
    return 0;
}
