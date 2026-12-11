// Small memory helpers that operate on borrowed values.
//
// These do not allocate. `swap<T>`, `replace<T>` and `take<T>` are generic free
// functions: the compiler compiles one concrete specialization per type
// argument, so the same helper serves every scalar and any by-value named-field
// type. Type arguments may be written explicitly (`mem::swap<i16>(&mut a, &mut
// b)`) or inferred from the reference arguments (`mem::swap(&mut a, &mut b)`).
// `take<T>` resets the target with the literal `0`, so it is only instantiated
// for numeric types. The slice helpers derive their bounds from the view length,
// so they cannot be given a length larger than the allocation.

pub fn swap<T>(left: &mut T, right: &mut T) {
    let temporary: T = *left;
    *left = *right;
    *right = temporary;
}

pub fn replace<T>(target: &mut T, value: T) -> T {
    let previous: T = *target;
    *target = value;
    previous
}

pub fn take<T>(target: &mut T) -> T {
    ret replace<T>(target, 0);
}

pub fn fill<T>(values: &mut T[], value: T) {
    let count: i64 = len(*values);
    var index: i64 = 0;
    while index < count {
        (*values)[index] = value;
        index += 1;
    }
}

pub fn copy<T>(destination: &mut T[], source: &T[]) -> bool {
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
