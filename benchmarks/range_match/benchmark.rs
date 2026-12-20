// Integer band dispatch in Rust: the same four variants as benchmark.p.
//
// `match_ranges` uses Rust's range patterns, which is the direct counterpart of
// the Protea `match`. The other three variants are the ascending `if` chains.

use std::time::Instant;

const ROUNDS: i64 = 20_000_000;

#[inline(never)]
fn match_ranges(x: i64, y: i64) -> i64 {
    match x {
        -100..=49 => y * 3 + 1,
        50..=199 => y * 5 + 2,
        200..=349 => y * 7 + 3,
        350..=499 => y * 11 + 4,
        500..=649 => y * 13 + 5,
        650..=799 => y * 17 + 6,
        800..=949 => y * 19 + 7,
        950..=1099 => y * 23 + 8,
        _ => y * 29 + 9,
    }
}

#[inline(never)]
fn if_lt(x: i64, y: i64) -> i64 {
    if x < 50 { y * 3 + 1 }
    else if x < 200 { y * 5 + 2 }
    else if x < 350 { y * 7 + 3 }
    else if x < 500 { y * 11 + 4 }
    else if x < 650 { y * 13 + 5 }
    else if x < 800 { y * 17 + 6 }
    else if x < 950 { y * 19 + 7 }
    else if x < 1100 { y * 23 + 8 }
    else { y * 29 + 9 }
}

#[inline(never)]
fn if_le(x: i64, y: i64) -> i64 {
    if x <= 49 { y * 3 + 1 }
    else if x <= 199 { y * 5 + 2 }
    else if x <= 349 { y * 7 + 3 }
    else if x <= 499 { y * 11 + 4 }
    else if x <= 649 { y * 13 + 5 }
    else if x <= 799 { y * 17 + 6 }
    else if x <= 949 { y * 19 + 7 }
    else if x <= 1099 { y * 23 + 8 }
    else { y * 29 + 9 }
}

#[inline(never)]
fn if_gt(x: i64, y: i64) -> i64 {
    if x > 1099 { y * 29 + 9 }
    else if x > 949 { y * 23 + 8 }
    else if x > 799 { y * 19 + 7 }
    else if x > 649 { y * 17 + 6 }
    else if x > 499 { y * 13 + 5 }
    else if x > 349 { y * 11 + 4 }
    else if x > 199 { y * 7 + 3 }
    else if x > 49 { y * 5 + 2 }
    else { y * 3 + 1 }
}

#[inline(never)]
fn loop_match_ranges() -> i64 {
    let mut state: u64 = 88172645463325252;
    let mut sum: i64 = 0;
    for _ in 0..ROUNDS {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        // -100..1199, so the default band and both edges are exercised.
        let x = ((state >> 54) & 2047) as i64 - 100;
        let y = ((state >> 40) & 7) as i64;
        sum = sum.wrapping_add(match_ranges(x, y));
    }
    sum
}

#[inline(never)]
fn loop_if_lt() -> i64 {
    let mut state: u64 = 88172645463325252;
    let mut sum: i64 = 0;
    for _ in 0..ROUNDS {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        // -100..1199, so the default band and both edges are exercised.
        let x = ((state >> 54) & 2047) as i64 - 100;
        let y = ((state >> 40) & 7) as i64;
        sum = sum.wrapping_add(if_lt(x, y));
    }
    sum
}

#[inline(never)]
fn loop_if_le() -> i64 {
    let mut state: u64 = 88172645463325252;
    let mut sum: i64 = 0;
    for _ in 0..ROUNDS {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        // -100..1199, so the default band and both edges are exercised.
        let x = ((state >> 54) & 2047) as i64 - 100;
        let y = ((state >> 40) & 7) as i64;
        sum = sum.wrapping_add(if_le(x, y));
    }
    sum
}

#[inline(never)]
fn loop_if_gt() -> i64 {
    let mut state: u64 = 88172645463325252;
    let mut sum: i64 = 0;
    for _ in 0..ROUNDS {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        // -100..1199, so the default band and both edges are exercised.
        let x = ((state >> 54) & 2047) as i64 - 100;
        let y = ((state >> 40) & 7) as i64;
        sum = sum.wrapping_add(if_gt(x, y));
    }
    sum
}

fn report(label: &str, sum: i64, started: Instant, finished: Instant) {
    println!("{} ns/op {} sum {}", label, (finished - started).as_nanos() as i64 / ROUNDS, sum);
}

fn main() {
    let started = Instant::now();
    let sum = loop_match_ranges();
    report("match_ranges", sum, started, Instant::now());

    let started = Instant::now();
    let sum = loop_if_lt();
    report("if_lt", sum, started, Instant::now());

    let started = Instant::now();
    let sum = loop_if_le();
    report("if_le", sum, started, Instant::now());

    let started = Instant::now();
    let sum = loop_if_gt();
    report("if_gt", sum, started, Instant::now());
}
