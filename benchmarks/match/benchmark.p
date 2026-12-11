// Integer dispatch: `match` against an if/else chain with the same arms.
//
// Three shapes, each `noinline`, fed by a 64-bit LCG so the selector is
// unpredictable and the branch predictor cannot learn it:
//
//   * `dispatch_*` -- eight arms with constant values (dispatch width 8);
//   * `compute_*`  -- eight arms whose value depends on a second argument
//                     (`y * K + i`), so the arm cannot fold to a constant;
//   * `wide_*`     -- thirty-two arms with constant values (dispatch width 32).
//
// The same programs exist in C (`switch`/if chain) and Rust (`match`/if chain)
// in this directory. Build:
//   ./proteac.py benchmarks/match/benchmark.p -O2 -o /tmp/match_p
// Run:
//   taskset -c 0 /tmp/match_p

use std::io;
use std::time;

const ROUNDS: i64 = 20000000;

noinline fn dispatch_match(x: i64) -> i64 {
    ret match x {
        0 => 11,
        1 => 13,
        2 => 15,
        3 => 17,
        4 => 19,
        5 => 21,
        6 => 23,
        7 => 25,
        _ => 97,
    };
}

noinline fn dispatch_if(x: i64) -> i64 {
    if x == 0 {
        ret 11;
    }
    if x == 1 {
        ret 13;
    }
    if x == 2 {
        ret 15;
    }
    if x == 3 {
        ret 17;
    }
    if x == 4 {
        ret 19;
    }
    if x == 5 {
        ret 21;
    }
    if x == 6 {
        ret 23;
    }
    if x == 7 {
        ret 25;
    }
    ret 97;
}

noinline fn compute_match(x: i64, y: i64) -> i64 {
    ret match x {
        0 => y * 11 + 0,
        1 => y * 13 + 1,
        2 => y * 15 + 2,
        3 => y * 17 + 3,
        4 => y * 19 + 4,
        5 => y * 21 + 5,
        6 => y * 23 + 6,
        7 => y * 25 + 7,
        _ => y * 97 + 9,
    };
}

noinline fn compute_if(x: i64, y: i64) -> i64 {
    if x == 0 {
        ret y * 11 + 0;
    }
    if x == 1 {
        ret y * 13 + 1;
    }
    if x == 2 {
        ret y * 15 + 2;
    }
    if x == 3 {
        ret y * 17 + 3;
    }
    if x == 4 {
        ret y * 19 + 4;
    }
    if x == 5 {
        ret y * 21 + 5;
    }
    if x == 6 {
        ret y * 23 + 6;
    }
    if x == 7 {
        ret y * 25 + 7;
    }
    ret y * 97 + 9;
}

noinline fn wide_match(x: i64) -> i64 {
    ret match x {
        0 => 11,
        1 => 13,
        2 => 15,
        3 => 17,
        4 => 19,
        5 => 21,
        6 => 23,
        7 => 25,
        8 => 27,
        9 => 29,
        10 => 31,
        11 => 33,
        12 => 35,
        13 => 37,
        14 => 39,
        15 => 41,
        16 => 43,
        17 => 45,
        18 => 47,
        19 => 49,
        20 => 51,
        21 => 53,
        22 => 55,
        23 => 57,
        24 => 59,
        25 => 61,
        26 => 63,
        27 => 65,
        28 => 67,
        29 => 69,
        30 => 71,
        31 => 73,
        _ => 97,
    };
}

noinline fn wide_if(x: i64) -> i64 {
    if x == 0 {
        ret 11;
    }
    if x == 1 {
        ret 13;
    }
    if x == 2 {
        ret 15;
    }
    if x == 3 {
        ret 17;
    }
    if x == 4 {
        ret 19;
    }
    if x == 5 {
        ret 21;
    }
    if x == 6 {
        ret 23;
    }
    if x == 7 {
        ret 25;
    }
    if x == 8 {
        ret 27;
    }
    if x == 9 {
        ret 29;
    }
    if x == 10 {
        ret 31;
    }
    if x == 11 {
        ret 33;
    }
    if x == 12 {
        ret 35;
    }
    if x == 13 {
        ret 37;
    }
    if x == 14 {
        ret 39;
    }
    if x == 15 {
        ret 41;
    }
    if x == 16 {
        ret 43;
    }
    if x == 17 {
        ret 45;
    }
    if x == 18 {
        ret 47;
    }
    if x == 19 {
        ret 49;
    }
    if x == 20 {
        ret 51;
    }
    if x == 21 {
        ret 53;
    }
    if x == 22 {
        ret 55;
    }
    if x == 23 {
        ret 57;
    }
    if x == 24 {
        ret 59;
    }
    if x == 25 {
        ret 61;
    }
    if x == 26 {
        ret 63;
    }
    if x == 27 {
        ret 65;
    }
    if x == 28 {
        ret 67;
    }
    if x == 29 {
        ret 69;
    }
    if x == 30 {
        ret 71;
    }
    if x == 31 {
        ret 73;
    }
    ret 97;
}


noinline fn work_light(x: i64, y: u64) -> u64 {
    ret match x {
        0 => ((y + 1) * (y + 1 + 7)),
        1 => ((y + 2) * (y + 2 + 7)),
        2 => ((y + 3) * (y + 3 + 7)),
        3 => ((y + 4) * (y + 4 + 7)),
        4 => ((y + 5) * (y + 5 + 7)),
        5 => ((y + 6) * (y + 6 + 7)),
        6 => ((y + 7) * (y + 7 + 7)),
        7 => ((y + 8) * (y + 8 + 7)),
        _ => ((y + 99) * (y + 99 + 7)),
    };
}

noinline fn work_heavy(x: i64, y: u64) -> u64 {
    ret match x {
        0 => (((((y + 1) * 0x9e3779b97f4a7c15) ^ (((y + 1) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 1) * 0x9e3779b97f4a7c15) ^ (((y + 1) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        1 => (((((y + 2) * 0x9e3779b97f4a7c15) ^ (((y + 2) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 2) * 0x9e3779b97f4a7c15) ^ (((y + 2) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        2 => (((((y + 3) * 0x9e3779b97f4a7c15) ^ (((y + 3) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 3) * 0x9e3779b97f4a7c15) ^ (((y + 3) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        3 => (((((y + 4) * 0x9e3779b97f4a7c15) ^ (((y + 4) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 4) * 0x9e3779b97f4a7c15) ^ (((y + 4) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        4 => (((((y + 5) * 0x9e3779b97f4a7c15) ^ (((y + 5) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 5) * 0x9e3779b97f4a7c15) ^ (((y + 5) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        5 => (((((y + 6) * 0x9e3779b97f4a7c15) ^ (((y + 6) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 6) * 0x9e3779b97f4a7c15) ^ (((y + 6) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        6 => (((((y + 7) * 0x9e3779b97f4a7c15) ^ (((y + 7) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 7) * 0x9e3779b97f4a7c15) ^ (((y + 7) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        7 => (((((y + 8) * 0x9e3779b97f4a7c15) ^ (((y + 8) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 8) * 0x9e3779b97f4a7c15) ^ (((y + 8) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
        _ => (((((y + 99) * 0x9e3779b97f4a7c15) ^ (((y + 99) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 99) * 0x9e3779b97f4a7c15) ^ (((y + 99) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)),
    };
}


noinline fn work_if_light(x: i64, y: u64) -> u64 {
    ret if x == 0 { ((y + 1) * (y + 1 + 7)) }
    else if x == 1 { ((y + 2) * (y + 2 + 7)) }
    else if x == 2 { ((y + 3) * (y + 3 + 7)) }
    else if x == 3 { ((y + 4) * (y + 4 + 7)) }
    else if x == 4 { ((y + 5) * (y + 5 + 7)) }
    else if x == 5 { ((y + 6) * (y + 6 + 7)) }
    else if x == 6 { ((y + 7) * (y + 7 + 7)) }
    else if x == 7 { ((y + 8) * (y + 8 + 7)) }
    else { ((y + 99) * (y + 99 + 7)) };
}

noinline fn work_if_heavy(x: i64, y: u64) -> u64 {
    ret if x == 0 { (((((y + 1) * 0x9e3779b97f4a7c15) ^ (((y + 1) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 1) * 0x9e3779b97f4a7c15) ^ (((y + 1) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else if x == 1 { (((((y + 2) * 0x9e3779b97f4a7c15) ^ (((y + 2) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 2) * 0x9e3779b97f4a7c15) ^ (((y + 2) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else if x == 2 { (((((y + 3) * 0x9e3779b97f4a7c15) ^ (((y + 3) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 3) * 0x9e3779b97f4a7c15) ^ (((y + 3) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else if x == 3 { (((((y + 4) * 0x9e3779b97f4a7c15) ^ (((y + 4) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 4) * 0x9e3779b97f4a7c15) ^ (((y + 4) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else if x == 4 { (((((y + 5) * 0x9e3779b97f4a7c15) ^ (((y + 5) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 5) * 0x9e3779b97f4a7c15) ^ (((y + 5) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else if x == 5 { (((((y + 6) * 0x9e3779b97f4a7c15) ^ (((y + 6) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 6) * 0x9e3779b97f4a7c15) ^ (((y + 6) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else if x == 6 { (((((y + 7) * 0x9e3779b97f4a7c15) ^ (((y + 7) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 7) * 0x9e3779b97f4a7c15) ^ (((y + 7) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else if x == 7 { (((((y + 8) * 0x9e3779b97f4a7c15) ^ (((y + 8) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 8) * 0x9e3779b97f4a7c15) ^ (((y + 8) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) }
    else { (((((y + 99) * 0x9e3779b97f4a7c15) ^ (((y + 99) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) ^ (((((y + 99) * 0x9e3779b97f4a7c15) ^ (((y + 99) * 0x9e3779b97f4a7c15) >> 29)) * 0xc2b2ae3d27d4eb4f) >> 32)) };
}







fn run(label: &str, mode: i64) {
    var state: u64 = 88172645463325252;
    var sum: i64 = 0;
    var started: i64 = 0;
    var finished: i64 = 0;
    var err: error?;
    var i: i64 = 0;
    var selector: i64 = 0;
    var sum64: u64 = 0;
    started, err = time::now_ns();
    while i < ROUNDS {
        state = state * 6364136223846793005 + 1442695040888963407;
        selector = ((state >> 60) & 15) as i64;
        if mode == 0 {
            sum += dispatch_match(selector);
        } else if mode == 1 {
            sum += dispatch_if(selector);
        } else if mode == 2 {
            sum += compute_match(selector, 3);
        } else if mode == 3 {
            sum += compute_if(selector, 3);
        } else if mode == 4 {
            selector = ((state >> 59) & 63) as i64;
            sum += wide_match(selector);
        } else if mode == 6 {
            sum64 = sum64 + work_light(selector, 0x0123456789abcdef);
        } else if mode == 7 {
            sum64 = sum64 + work_heavy(selector, 0x0123456789abcdef);
        } else if mode == 8 {
            sum64 = sum64 + work_if_light(selector, 0x0123456789abcdef);
        } else if mode == 9 {
            sum64 = sum64 + work_if_heavy(selector, 0x0123456789abcdef);
        } else {
            selector = ((state >> 59) & 63) as i64;
            sum += wide_if(selector);
        }
        i += 1;
    }
    finished, err = time::now_ns();
    io::println(label, " ns/op ", (finished - started) / ROUNDS, " sum ", sum, " sum64 ", sum64);
}

fn main() {
    run("match8", 0);
    run("if8", 1);
    run("cmatch8", 2);
    run("cif8", 3);
    run("match32", 4);
    run("if32", 5);
    run("work_light", 6);
    run("work_heavy", 7);
    run("work_if_light", 8);
    run("work_if_heavy", 9);
}
