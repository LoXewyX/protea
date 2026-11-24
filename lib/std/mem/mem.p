// Small memory helpers that operate on borrowed values.
//
// These do not allocate. Scalar swap/replace helpers use ordinary loads and
// stores; the u8 helpers derive their bounds from the dynamic array length, so
// they cannot be given a length larger than the allocation.

pub fn swap_i8(left: &mut i8, right: &mut i8) {
    let temporary: i8 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_i16(left: &mut i16, right: &mut i16) {
    let temporary: i16 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_i32(left: &mut i32, right: &mut i32) {
    let temporary: i32 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_i64(left: &mut i64, right: &mut i64) {
    let temporary: i64 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_u8(left: &mut u8, right: &mut u8) {
    let temporary: u8 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_u16(left: &mut u16, right: &mut u16) {
    let temporary: u16 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_u32(left: &mut u32, right: &mut u32) {
    let temporary: u32 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_u64(left: &mut u64, right: &mut u64) {
    let temporary: u64 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_f32(left: &mut f32, right: &mut f32) {
    let temporary: f32 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_f64(left: &mut f64, right: &mut f64) {
    let temporary: f64 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_bool(left: &mut bool, right: &mut bool) {
    let temporary: bool = *left;
    *left = *right;
    *right = temporary;
}

pub fn replace_i8(target: &mut i8, value: i8) -> i8 {
    let previous: i8 = *target;
    *target = value;
    previous
}

pub fn take_i8(target: &mut i8) -> i8 {
    ret replace_i8(target, 0);
}

pub fn replace_i16(target: &mut i16, value: i16) -> i16 {
    let previous: i16 = *target;
    *target = value;
    previous
}

pub fn take_i16(target: &mut i16) -> i16 {
    ret replace_i16(target, 0);
}

pub fn replace_i32(target: &mut i32, value: i32) -> i32 {
    let previous: i32 = *target;
    *target = value;
    previous
}

pub fn take_i32(target: &mut i32) -> i32 {
    ret replace_i32(target, 0);
}

pub fn replace_i64(target: &mut i64, value: i64) -> i64 {
    let previous: i64 = *target;
    *target = value;
    previous
}

pub fn take_i64(target: &mut i64) -> i64 {
    ret replace_i64(target, 0);
}

pub fn replace_u8(target: &mut u8, value: u8) -> u8 {
    let previous: u8 = *target;
    *target = value;
    previous
}

pub fn take_u8(target: &mut u8) -> u8 {
    ret replace_u8(target, 0);
}

pub fn replace_u16(target: &mut u16, value: u16) -> u16 {
    let previous: u16 = *target;
    *target = value;
    previous
}

pub fn take_u16(target: &mut u16) -> u16 {
    ret replace_u16(target, 0);
}

pub fn replace_u32(target: &mut u32, value: u32) -> u32 {
    let previous: u32 = *target;
    *target = value;
    previous
}

pub fn take_u32(target: &mut u32) -> u32 {
    ret replace_u32(target, 0);
}

pub fn replace_u64(target: &mut u64, value: u64) -> u64 {
    let previous: u64 = *target;
    *target = value;
    previous
}

pub fn take_u64(target: &mut u64) -> u64 {
    ret replace_u64(target, 0);
}

pub fn replace_f32(target: &mut f32, value: f32) -> f32 {
    let previous: f32 = *target;
    *target = value;
    previous
}

pub fn take_f32(target: &mut f32) -> f32 {
    ret replace_f32(target, 0.0);
}

pub fn replace_f64(target: &mut f64, value: f64) -> f64 {
    let previous: f64 = *target;
    *target = value;
    previous
}

pub fn take_f64(target: &mut f64) -> f64 {
    ret replace_f64(target, 0.0);
}

pub fn fill_u8(values: &mut u8[], value: u8) {
    let count: i64 = len(*values);
    var index: i64 = 0;
    while index < count {
        (*values)[index] = value;
        index += 1;
    }
}

pub fn copy_u8(destination: &mut u8[], source: &u8[]) -> bool {
    let count: i64 = len(*source);
    if len(*destination) < count {
        ret false;
    }
    var index: i64 = 0;
    while index < count {
        (*destination)[index] = (*source)[index];
        index += 1;
    }
    true
}

pub fn fill_slice(values: &mut [u8], value: u8) {
    let count: i64 = len(values);
    var index: i64 = 0;
    while index < count {
        values[index] = value;
        index += 1;
    }
}

pub fn copy_slice(destination: &mut [u8], source: &[u8]) -> bool {
    let count: i64 = len(source);
    if len(destination) < count {
        ret false;
    }
    var index: i64 = 0;
    while index < count {
        destination[index] = source[index];
        index += 1;
    }
    true
}
