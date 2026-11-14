// Small memory helpers that operate on borrowed values.
//
// These do not allocate. Scalar swap/replace helpers use ordinary loads and
// stores; the u8 helpers derive their bounds from the dynamic array length, so
// they cannot be given a length larger than the allocation.

pub fn swap_i64(left: &mut i64, right: &mut i64) {
    let temporary: i64 = *left;
    *left = *right;
    *right = temporary;
}

pub fn swap_u64(left: &mut u64, right: &mut u64) {
    let temporary: u64 = *left;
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

pub fn replace_i64(target: &mut i64, value: i64) -> i64 {
    let previous: i64 = *target;
    *target = value;
    previous
}

pub fn take_i64(target: &mut i64) -> i64 {
    ret replace_i64(target, 0);
}

pub fn replace_u64(target: &mut u64, value: u64) -> u64 {
    let previous: u64 = *target;
    *target = value;
    previous
}

pub fn take_u64(target: &mut u64) -> u64 {
    ret replace_u64(target, 0);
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
