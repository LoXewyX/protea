// Integer band dispatch: range `match` against nested comparison chains.
//
// One function per spelling, all `noinline` and fed by the same 64-bit LCG so
// every run sees the same unpredictable sequence:
//
//   * match_ranges -- `0..=49`, `50..=199`, ...
//   * if_lt        -- ascending `if x < bound` chain;
//   * if_le        -- ascending `if x <= bound` chain;
//   * if_gt        -- descending `if x > bound` chain.
//
// Each arm returns `y * K + band` so the optimizer cannot fold the result to
// a constant table. Build and run:
//   ./proteac.py benchmarks/range_match/benchmark.p -O2 -o /tmp/range_match
//   taskset -c 0 /tmp/range_match

use std::io;
use std::time;

const ROUNDS: i64 = 20000000;

noinline fn match_ranges(x: i64, y: i64) -> i64 {
    ret match x {
        -100..=49 => y * 3 + 1,
        50..=199 => y * 5 + 2,
        200..=349 => y * 7 + 3,
        350..=499 => y * 11 + 4,
        500..=649 => y * 13 + 5,
        650..=799 => y * 17 + 6,
        800..=949 => y * 19 + 7,
        950..=1099 => y * 23 + 8,
        _ => y * 29 + 9,
    };
}

noinline fn if_lt(x: i64, y: i64) -> i64 {
    if x < 50 {
        ret y * 3 + 1;
    }
    if x < 200 {
        ret y * 5 + 2;
    }
    if x < 350 {
        ret y * 7 + 3;
    }
    if x < 500 {
        ret y * 11 + 4;
    }
    if x < 650 {
        ret y * 13 + 5;
    }
    if x < 800 {
        ret y * 17 + 6;
    }
    if x < 950 {
        ret y * 19 + 7;
    }
    if x < 1100 {
        ret y * 23 + 8;
    }
    ret y * 29 + 9;
}

noinline fn if_le(x: i64, y: i64) -> i64 {
    if x <= 49 {
        ret y * 3 + 1;
    }
    if x <= 199 {
        ret y * 5 + 2;
    }
    if x <= 349 {
        ret y * 7 + 3;
    }
    if x <= 499 {
        ret y * 11 + 4;
    }
    if x <= 649 {
        ret y * 13 + 5;
    }
    if x <= 799 {
        ret y * 17 + 6;
    }
    if x <= 949 {
        ret y * 19 + 7;
    }
    if x <= 1099 {
        ret y * 23 + 8;
    }
    ret y * 29 + 9;
}

noinline fn if_gt(x: i64, y: i64) -> i64 {
    if x > 1099 {
        ret y * 29 + 9;
    }
    if x > 949 {
        ret y * 23 + 8;
    }
    if x > 799 {
        ret y * 19 + 7;
    }
    if x > 649 {
        ret y * 17 + 6;
    }
    if x > 499 {
        ret y * 13 + 5;
    }
    if x > 349 {
        ret y * 11 + 4;
    }
    if x > 199 {
        ret y * 7 + 3;
    }
    if x > 49 {
        ret y * 5 + 2;
    }
    ret y * 3 + 1;
}

fn run(label: &str, mode: i64) {
    var state: u64 = 88172645463325252;
    var sum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var err: error?;
    var i: i64 = 0;
    started, err = time::now_ns();
    while i < ROUNDS {
        state = state * 6364136223846793005 + 1442695040888963407;
        // -100..1199, so the wildcard band and both edges are exercised.
        let x: i64 = ((state >> 54) & 2047) as i64 - 100;
        if mode == 0 {
            sum += match_ranges(x, 3);
        } else if mode == 1 {
            sum += if_lt(x, 3);
        } else if mode == 2 {
            sum += if_le(x, 3);
        } else {
            sum += if_gt(x, 3);
        }
        i += 1;
    }
    finished, err = time::now_ns();
    io::println(label, " ns/op ", (finished - started) / ROUNDS, " sum ", sum);
}

fn main() {
    run("match_ranges", 0);
    run("if_lt", 1);
    run("if_le", 2);
    run("if_gt", 3);
}
