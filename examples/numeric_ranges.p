use std::io;

fn scale_single(value: f32, factor: f32) -> f32 {
    value * factor
}

fn add_unsigned(left: u32, right: u32) -> u32 {
    left + right
}

fn main() {
    let single: f32 = scale_single(1.5, 2.0);
    let precise: f64 = 0.125e2 / 2.0;
    let small_signed: i16 = -120;
    let large_unsigned: u64 = 18446744073709551615;
    let mixed: i64 = if single > 2.0 { 1 } else { 0 };

    var total: i64 = mixed;
    let signed_flag: i64 = if small_signed < 0 { 1 } else { 0 };
    for value in 1..6 {
        total += value;
    }
    for other in 6..=8 {
        total += other;
    }

    let unsigned_result: u32 = add_unsigned(20, 22);
    let float_flag: i64 = if precise > 0.0 { 1 } else { 0 };
    let unsigned_flag: i64 = if large_unsigned != 0 { 1 } else { 0 };
    let result_flag: i64 = if unsigned_result > 0 { 1 } else { 0 };
    total += signed_flag + float_flag + unsigned_flag + result_flag;

    io::println(total);
}
