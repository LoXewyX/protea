// Cost of each std::math function against the same workload in libm.
//
// Both this program and `benchmark.c` sum a mixed sample of results so nothing
// is dead code, and report the checksum plus the nanoseconds spent in the loop.
// `run_benchmarks.py` builds both and prints the comparison table.
use std::io;
use std::math;
use std::time;

fn sample(index: i64) -> f64 {
    // A spread of magnitudes, both signs, and values either side of 1.0.
    let t: f64 = (index % 1000) as f64;
    ret (t / 100.0) - 4.0;
}

fn bench_base(rounds: i64) -> f64 {
    // Loop and sample overhead only, subtracted by the runner.
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += sample(i) * 0.5;
        i += 1;
    }
    ret sum;
}

fn bench_exp(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::exp(sample(i) * 0.1);
        i += 1;
    }
    ret sum;
}

fn bench_ln(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::ln(sample(i) + 8.0);
        i += 1;
    }
    ret sum;
}

fn bench_sqrt(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::sqrt(sample(i) + 8.0);
        i += 1;
    }
    ret sum;
}

fn bench_sin(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::sin(sample(i) * 0.7);
        i += 1;
    }
    ret sum;
}

fn bench_cos(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::cos(sample(i) * 0.7);
        i += 1;
    }
    ret sum;
}

fn bench_tan(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::tan(sample(i) * 0.3);
        i += 1;
    }
    ret sum;
}

fn bench_atan(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::atan(sample(i) * 0.3);
        i += 1;
    }
    ret sum;
}

fn bench_asin(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::asin(sample(i) * 0.15);
        i += 1;
    }
    ret sum;
}

fn bench_acos(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::acos(sample(i) * 0.15);
        i += 1;
    }
    ret sum;
}

fn bench_cbrt(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::cbrt(sample(i) + 8.0);
        i += 1;
    }
    ret sum;
}

fn bench_floor(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::floor(sample(i) * 3.3);
        i += 1;
    }
    ret sum;
}

fn bench_pow(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::pow_f64(sample(i) + 4.5, 2.5);
        i += 1;
    }
    ret sum;
}

fn bench_sinh(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::sinh(sample(i) * 0.5);
        i += 1;
    }
    ret sum;
}

fn bench_cosh(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::cosh(sample(i) * 0.5);
        i += 1;
    }
    ret sum;
}

fn bench_tanh(rounds: i64) -> f64 {
    var sum: f64 = 0.0;
    var i: i64 = 0;
    while i < rounds {
        sum += math::tanh(sample(i) * 0.5);
        i += 1;
    }
    ret sum;
}

fn report(name: &str, checksum: f64, started: i64, finished: i64) -> error? {
    io::print(name);
    io::print(" ");
    io::print(checksum as i64);
    io::print(" ");
    io::println(finished - started);
    ret null;
}

fn main() -> error? {
    let rounds: i64 = 200000;
    var started: i64;
    var finished: i64;
    var err: error?;
    var sum: f64 = 0.0;

    // Warm the code paths first: the first function measured would otherwise
    // pay for the cold instruction and data caches of every helper it pulls in.
    var keep: f64 = 0.0;
    let warmup: i64 = rounds / 50;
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

    started, err = time::now_ns();
    if err != null { ret err; }
    sum = bench_base(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("base", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_ln(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("ln", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_exp(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("exp", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_sqrt(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("sqrt", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_sin(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("sin", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_cos(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("cos", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_tan(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("tan", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_atan(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("atan", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_asin(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("asin", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_acos(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("acos", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_cbrt(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("cbrt", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_floor(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("floor", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_pow(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("pow", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_sinh(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("sinh", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_cosh(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("cosh", sum, started, finished);
    if err != null { ret err; }

    started = finished;
    sum = bench_tanh(rounds);
    finished, err = time::now_ns();
    if err != null { ret err; }
    err = report("tanh", sum, started, finished);
    if err != null { ret err; }
    io::print("warm ");
    io::println(keep as i64);
    ret null;
}
