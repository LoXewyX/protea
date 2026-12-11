// Call-site cost for functions with 0 to 6 arguments.
//
// Every callee is `noinline` and does one add per parameter. Each argument is
// the result of another `noinline` call, which is what makes the caller stage
// it: a plain scalar in RDI/RSI/R8/R9 would use the direct-register fast path,
// but a value that has to survive later argument evaluations goes through the
// preserved-register staging or the stack. `mix` has a fixed cost of its own,
// identical in every row, so the growth from arity to arity is the placement
// work: the direct destination of the last argument, plus one staged word per
// earlier argument.
//
// Each timed loop is its own `noinline` function. Nine loops in one `main`
// couple their code layout: the same program assembled with the arguments
// staged on the stack measured 5.8 ns for arity 5 and 2.4 ns for arity 6,
// while that loop alone measures 2.15 ns in its own binary. Isolating the
// loops keeps a row from moving because a different row changed size.
//
// Build:
//   ./proteac.py benchmarks/calls/benchmark.p -O2 -o /tmp/calls_bench
// Run:
//   taskset -c 0 /tmp/calls_bench

use std::io;
use std::string;
use std::time;

noinline fn mix(value: i64) -> i64 {
    ret value + 3;
}

noinline fn arity0() -> i64 {
    ret 7;
}

noinline fn arity1(a: i64) -> i64 {
    ret a + 7;
}

noinline fn arity2(a: i64, b: i64) -> i64 {
    ret a + b + 7;
}

noinline fn arity3(a: i64, b: i64, c: i64) -> i64 {
    ret a + b + c + 7;
}

noinline fn arity4(a: i64, b: i64, c: i64, d: i64) -> i64 {
    ret a + b + c + d + 7;
}

noinline fn arity5(a: i64, b: i64, c: i64, d: i64, e: i64) -> i64 {
    ret a + b + c + d + e + 7;
}

noinline fn arity6(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64) -> i64 {
    ret a + b + c + d + e + f + 7;
}

// The `&str` pair occupies the first two argument slots; the scalar after it
// is the last argument and goes straight to its register. Both `&str` bodies
// read the length, which is a call, so their rows carry that floor on top of
// the argument placement and are not comparable with the scalar arities.
noinline fn str_then_word(text: &str, k: i64) -> i64 {
    ret text.byte_len() + k + 7;
}

// The scalar is staged while the pair is the last argument, which is written
// to its two slots directly from the value registers.
noinline fn word_then_str(k: i64, text: &str) -> i64 {
    ret k + text.byte_len() + 7;
}

noinline fn run_arity0(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += arity0();
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_arity1(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += arity1(mix(i));
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_arity2(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += arity2(mix(i), mix(i + 1));
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_arity3(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += arity3(mix(i), mix(i + 1), mix(i + 2));
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_arity4(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += arity4(mix(i), mix(i + 1), mix(i + 2), mix(i + 3));
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_arity5(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += arity5(mix(i), mix(i + 1), mix(i + 2), mix(i + 3), mix(i + 4));
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_arity6(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += arity6(mix(i), mix(i + 1), mix(i + 2), mix(i + 3), mix(i + 4), mix(i + 5));
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_str_first(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += str_then_word("abcdefgh", i);
            i += 1;
        }
        r += 1;
    }
    ret total;
}

noinline fn run_word_first(span: i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var r: i64 = 0;
    while r < rounds {
        var i: i64 = 0;
        while i < span {
            total += word_then_str(i, "abcdefgh");
            i += 1;
        }
        r += 1;
    }
    ret total;
}

fn main() {
    let span: i64 = 4000000;
    let rounds: i64 = 5;
    let calls: i64 = span * rounds;

    var checksum: i64 = 0;
    var started: i64;
    var finished: i64;
    var err: error?;
    var ps: i64;

    started, err = time::now_ns();
    checksum += run_arity0(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("arity 0 (call floor):           ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_arity1(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("arity 1 (last argument):        ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_arity2(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("arity 2 (one intermediate):     ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_arity3(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("arity 3 (two intermediates):    ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_arity4(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("arity 4 (three intermediates):  ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_arity5(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("arity 5 (four intermediates):   ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_arity6(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("arity 6 (five intermediates):   ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_str_first(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("&str first, scalar last:        ", ps, " ps/call");

    started, err = time::now_ns();
    checksum += run_word_first(span, rounds);
    finished, err = time::now_ns();
    ps = (finished - started) * 1000 / calls;
    io::println("scalar first, &str last:        ", ps, " ps/call");

    io::println("checksum ", checksum);
}
