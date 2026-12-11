use std::time::Instant;

const ROUNDS: i64 = 20_000_000;

#[inline(never)]
fn dispatch_match(x: i64) -> i64 {
    match x {
        0 => 11,
        1 => 13,
        2 => 15,
        3 => 17,
        4 => 19,
        5 => 21,
        6 => 23,
        7 => 25,
        _ => 97,
    }
}

#[inline(never)]
fn dispatch_if(x: i64) -> i64 {
    if x == 0 { 11 } else
    if x == 1 { 13 } else
    if x == 2 { 15 } else
    if x == 3 { 17 } else
    if x == 4 { 19 } else
    if x == 5 { 21 } else
    if x == 6 { 23 } else
    if x == 7 { 25 } else { 97 }
}

#[inline(never)]
fn compute_match(x: i64, y: i64) -> i64 {
    match x {
        0 => y * 11 + 0,
        1 => y * 13 + 1,
        2 => y * 15 + 2,
        3 => y * 17 + 3,
        4 => y * 19 + 4,
        5 => y * 21 + 5,
        6 => y * 23 + 6,
        7 => y * 25 + 7,
        _ => y * 97 + 9,
    }
}

#[inline(never)]
fn compute_if(x: i64, y: i64) -> i64 {
    if x == 0 { y * 11 + 0 } else
    if x == 1 { y * 13 + 1 } else
    if x == 2 { y * 15 + 2 } else
    if x == 3 { y * 17 + 3 } else
    if x == 4 { y * 19 + 4 } else
    if x == 5 { y * 21 + 5 } else
    if x == 6 { y * 23 + 6 } else
    if x == 7 { y * 25 + 7 } else { y * 97 + 9 }
}

#[inline(never)]
fn wide_match(x: i64) -> i64 {
    match x {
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
    }
}

#[inline(never)]
fn wide_if(x: i64) -> i64 {
    if x == 0 { 11 } else
    if x == 1 { 13 } else
    if x == 2 { 15 } else
    if x == 3 { 17 } else
    if x == 4 { 19 } else
    if x == 5 { 21 } else
    if x == 6 { 23 } else
    if x == 7 { 25 } else
    if x == 8 { 27 } else
    if x == 9 { 29 } else
    if x == 10 { 31 } else
    if x == 11 { 33 } else
    if x == 12 { 35 } else
    if x == 13 { 37 } else
    if x == 14 { 39 } else
    if x == 15 { 41 } else
    if x == 16 { 43 } else
    if x == 17 { 45 } else
    if x == 18 { 47 } else
    if x == 19 { 49 } else
    if x == 20 { 51 } else
    if x == 21 { 53 } else
    if x == 22 { 55 } else
    if x == 23 { 57 } else
    if x == 24 { 59 } else
    if x == 25 { 61 } else
    if x == 26 { 63 } else
    if x == 27 { 65 } else
    if x == 28 { 67 } else
    if x == 29 { 69 } else
    if x == 30 { 71 } else
    if x == 31 { 73 } else { 97 }
}


fn run(label: &str, mode: i64) {
    let mut state: u64 = 88172645463325252;
    let mut sum: i64 = 0;
    let started = Instant::now();
    for _ in 0..ROUNDS {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        let selector = ((state >> 60) & 15) as i64;
        sum += match mode {
            0 => dispatch_match(selector),
            1 => dispatch_if(selector),
            2 => compute_match(selector, 3),
            3 => compute_if(selector, 3),
            4 => wide_match(((state >> 59) & 63) as i64),
            _ => wide_if(((state >> 59) & 63) as i64),
        };
    }
    let elapsed = started.elapsed();
    println!("{} ns/op {} sum {}", label, elapsed.as_nanos() as i64 / ROUNDS, sum);
}


#[inline(always)]
fn mix_light(y: u64, k: u64) -> u64 {
    (y + k).wrapping_mul(y + k + 7)
}

#[inline(always)]
fn mix_heavy(y: u64, k: u64) -> u64 {
    let a = (y + k).wrapping_mul(0x9e3779b97f4a7c15);
    let b = (a ^ (a >> 29)).wrapping_mul(0xc2b2ae3d27d4eb4f);
    b ^ (b >> 32)
}

#[inline(never)]
fn work_light(x: i64, y: u64) -> u64 {
    match x {
        0 => mix_light(y, 1),
        1 => mix_light(y, 2),
        2 => mix_light(y, 3),
        3 => mix_light(y, 4),
        4 => mix_light(y, 5),
        5 => mix_light(y, 6),
        6 => mix_light(y, 7),
        7 => mix_light(y, 8),
        _ => mix_light(y, 99),
    }
}

#[inline(never)]
fn work_heavy(x: i64, y: u64) -> u64 {
    match x {
        0 => mix_heavy(y, 1),
        1 => mix_heavy(y, 2),
        2 => mix_heavy(y, 3),
        3 => mix_heavy(y, 4),
        4 => mix_heavy(y, 5),
        5 => mix_heavy(y, 6),
        6 => mix_heavy(y, 7),
        7 => mix_heavy(y, 8),
        _ => mix_heavy(y, 99),
    }
}

#[inline(never)]
fn work_if_light(x: i64, y: u64) -> u64 {
    if x == 0 { mix_light(y, 1) }
    else if x == 1 { mix_light(y, 2) }
    else if x == 2 { mix_light(y, 3) }
    else if x == 3 { mix_light(y, 4) }
    else if x == 4 { mix_light(y, 5) }
    else if x == 5 { mix_light(y, 6) }
    else if x == 6 { mix_light(y, 7) }
    else if x == 7 { mix_light(y, 8) }
    else { mix_light(y, 99) }
}

#[inline(never)]
fn work_if_heavy(x: i64, y: u64) -> u64 {
    if x == 0 { mix_heavy(y, 1) }
    else if x == 1 { mix_heavy(y, 2) }
    else if x == 2 { mix_heavy(y, 3) }
    else if x == 3 { mix_heavy(y, 4) }
    else if x == 4 { mix_heavy(y, 5) }
    else if x == 5 { mix_heavy(y, 6) }
    else if x == 6 { mix_heavy(y, 7) }
    else if x == 7 { mix_heavy(y, 8) }
    else { mix_heavy(y, 99) }
}

fn run_work(label: &str, mode: i64) {
    let mut state: u64 = 88172645463325252;
    let mut sum: u64 = 0;
    let started = Instant::now();
    for _ in 0..ROUNDS {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        let selector = ((state >> 60) & 15) as i64;
        sum = sum.wrapping_add(match mode {
            0 => work_light(selector, 0x0123456789abcdef),
            1 => work_heavy(selector, 0x0123456789abcdef),
            2 => work_if_light(selector, 0x0123456789abcdef),
            _ => work_if_heavy(selector, 0x0123456789abcdef),
        });
    }
    let elapsed = started.elapsed();
    println!("{} ns/op {} sum {}", label, elapsed.as_nanos() as i64 / ROUNDS, sum);
}

fn main() {
    run("match8", 0);
    run("if8", 1);
    run("cmatch8", 2);
    run("cif8", 3);
    run("match32", 4);
    run("if32", 5);
    run_work("rwork_light", 0);
    run_work("rwork_heavy", 1);
    run_work("rwork_if_light", 2);
    run_work("rwork_if_heavy", 3);
}
