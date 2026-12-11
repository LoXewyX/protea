// Cost of the std::regex matching paths.
//
// `is_match(text, pattern)` compiles the pattern on every call, which is what a
// literal `/pattern/` would do if the engine had no handle. `compile` builds the
// NFA once and `matches`/`find` only simulate it.
//
// Build:
//   ./proteac.py benchmarks/regex/benchmark.p -O2 -o /tmp/regex_bench
// Run:
//   taskset -c 0 /tmp/regex_bench

use std::io;
use std::regex;
use std::string;
use std::time;

fn main() {
    let text: String = string::from_str("the quick brown fox jumps over the lazy dog 12345");
    let pattern: String = string::from_str("[a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [0-9]+");
    let rounds: i64 = 2000;
    var err: error?;
    var started: i64;
    var finished: i64;
    var hits: i64 = 0;

    started, err = time::now_ns();
    var i: i64 = 0;
    while i < rounds {
        if regex::is_match(text.as_str(), pattern.as_str()) {
            hits += 1;
        }
        i += 1;
    }
    finished, err = time::now_ns();
    let per_call_ns: i64 = (finished - started) / rounds;
    io::println("is_match (compile per call): ", per_call_ns, " ns");

    var compiled: Regex = regex::empty();
    err = regex::compile(&mut compiled, pattern.as_str());
    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        if regex::matches(&compiled, text.as_str()) {
            hits += 1;
        }
        i += 1;
    }
    finished, err = time::now_ns();
    let compiled_ns: i64 = (finished - started) / rounds;
    io::println("compile once + matches:     ", compiled_ns, " ns");

    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        if regex::find(&compiled, text.as_str()) {
            hits += 1;
        }
        i += 1;
    }
    finished, err = time::now_ns();
    io::println("find (linear scan):         ", (finished - started) / rounds, " ns");

    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        let literal: Regex = /[a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [a-z]+ [0-9]+/;
        if regex::matches(&literal, text.as_str()) {
            hits += 1;
        }
        i += 1;
    }
    finished, err = time::now_ns();
    io::println("literal /.../ per match:    ", (finished - started) / rounds, " ns");

    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        if regex::search(text.as_str(), pattern.as_str()) {
            hits += 1;
        }
        i += 1;
    }
    finished, err = time::now_ns();
    io::println("search (compile per call):  ", (finished - started) / rounds, " ns");

    regex::free(&mut compiled);
    io::println("matches counted:            ", hits);
}
