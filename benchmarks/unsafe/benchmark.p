// Cost of safe array indexing versus std::raw.
//
// Three access styles walk the same 1,000,000-element i64 column:
//
//   safe  `(*values)[index]`  - loads the length and checks the index (plus a
//                               null check and negative-index normalization)
//   api   `raw::load_unchecked<i64>(pointer, index)` - the library helper
//   raw   `pointer[index]`    - the same load with neither a check nor a call
//
// Every style produces the same checksum, once for a full sum and once for a
// filtered sum (`value % 3 == 0`). Each variant runs `ROUNDS` times so the
// millisecond clock has something to measure.
//
// Build:
//   ./proteac.py benchmarks/unsafe/benchmark.p -O2 -o /tmp/unsafe_bench
// Run:
//   taskset -c 0 /tmp/unsafe_bench            # safe, api, raw
//   taskset -c 0 /tmp/unsafe_bench reverse    # raw, api, safe

use std::array;
use std::io;
use std::time;
use std::raw as raw;

fn sum_safe(values: &i64[], count: i64) -> i64 {
    var total: i64 = 0;
    var index: i64 = 0;
    while index < count {
        total += (*values)[index];
        index += 1;
    }
    ret total;
}

fn sum_api(pointer: *i64, count: i64) -> i64 {
    var total: i64 = 0;
    var index: i64 = 0;
    while index < count {
        total += raw::load_unchecked<i64>(pointer, index);
        index += 1;
    }
    ret total;
}

@unsafe
fn sum_raw(pointer: *i64, count: i64) -> i64 {
    var total: i64 = 0;
    var index: i64 = 0;
    while index < count {
        total += pointer[index];
        index += 1;
    }
    ret total;
}

fn filter_safe(values: &i64[], count: i64) -> i64 {
    var total: i64 = 0;
    var index: i64 = 0;
    while index < count {
        let value: i64 = (*values)[index];
        if value % 3 == 0 {
            total += value;
        }
        index += 1;
    }
    ret total;
}

fn filter_api(pointer: *i64, count: i64) -> i64 {
    var total: i64 = 0;
    var index: i64 = 0;
    while index < count {
        let value: i64 = raw::load_unchecked<i64>(pointer, index);
        if value % 3 == 0 {
            total += value;
        }
        index += 1;
    }
    ret total;
}

@unsafe
fn filter_raw(pointer: *i64, count: i64) -> i64 {
    var total: i64 = 0;
    var index: i64 = 0;
    while index < count {
        let value: i64 = pointer[index];
        if value % 3 == 0 {
            total += value;
        }
        index += 1;
    }
    ret total;
}

// 0 = safe, 1 = std::raw helper, 2 = raw pointer indexing.
fn sum_for_mode(values: &i64[], pointer: *i64, count: i64, mode: i64) -> i64 {
    if mode == 0 {
        ret sum_safe(values, count);
    }
    if mode == 1 {
        ret sum_api(pointer, count);
    }
    ret sum_raw(pointer, count);
}

fn filter_for_mode(values: &i64[], pointer: *i64, count: i64, mode: i64) -> i64 {
    if mode == 0 {
        ret filter_safe(values, count);
    }
    if mode == 1 {
        ret filter_api(pointer, count);
    }
    ret filter_raw(pointer, count);
}

fn mode_name(mode: i64) -> &str {
    if mode == 0 {
        ret "safe";
    }
    if mode == 1 {
        ret "api";
    }
    ret "raw";
}

@unsafe
fn main(args: &str[]) -> error? {
    let rounds: i64 = 20;
    let count: i64 = 1000000;
    var values: i64[] = array::new<i64>(count);
    var index: i64 = 0;
    while index < count {
        values.push((index * 37) % 1001);
        index += 1;
    }
    let pointer: *i64 = values.as_ptr();
    let reverse: bool = len(args) > 1 && args[1] == "reverse";

    var sums: i64[] = array::new<i64>(3);
    var filter_sums: i64[] = array::new<i64>(3);
    var sum_ms: i64[] = array::new<i64>(3);
    var filter_ms: i64[] = array::new<i64>(3);
    var started: i64;
    var finished: i64;
    var err: error?;
    var round: i64 = 0;
    var step: i64 = 0;

    while step < 3 {
        let mode: i64 = if reverse { 2 - step } else { step };

        round = 0;
        var total: i64 = 0;
        started, err = time::now_ns();
        if err != null {
            ret err;
        }
        while round < rounds {
            total += sum_for_mode(&values, pointer, count, mode);
            round += 1;
        }
        finished, err = time::now_ns();
        if err != null {
            ret err;
        }
        sums.push(total);
        sum_ms.push((finished - started) / 1000000);

        round = 0;
        total = 0;
        started, err = time::now_ns();
        if err != null {
            ret err;
        }
        while round < rounds {
            total += filter_for_mode(&values, pointer, count, mode);
            round += 1;
        }
        finished, err = time::now_ns();
        if err != null {
            ret err;
        }
        filter_sums.push(total);
        filter_ms.push((finished - started) / 1000000);

        io::println("sum ", mode_name(mode), " ", sums[step], " ", sum_ms[step]);
        io::println("filter ", mode_name(mode), " ", filter_sums[step], " ", filter_ms[step]);
        step += 1;
    }

    sums.free();
    filter_sums.free();
    sum_ms.free();
    filter_ms.free();
    values.free();
    ret null;
}
