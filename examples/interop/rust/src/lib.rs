//! Rust side of the Protea interoperability demo.
//!
//! Protea cannot link a prebuilt `.o`/`.a`, so this crate is exported as GNU
//! Assembly (`rustc --emit asm`) and imported by `examples/interop/interop.p`.
//! Everything here uses the C ABI (`extern "C"`) and stays `no_std`, because
//! the Protea driver links with `ld` and adds no C runtime, allocator, or
//! unwinder.
//!
//! Supported boundary: integer and floating-point scalars and raw pointers,
//! returned in registers. Not supported: Rust `std`, `alloc`, panics that
//! unwind, trait objects, `&str`, and by-value aggregates.

#![no_std]

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

#[no_mangle]
pub extern "C" fn rust_add(left: i64, right: i64) -> i64 {
    left + right
}

#[no_mangle]
pub extern "C" fn rust_scale(value: f64, factor: f64) -> f64 {
    value * factor
}

/// Sum `count` `i64` values from a Protea-owned array.
#[no_mangle]
pub extern "C" fn rust_sum(values: *const i64, count: i64) -> i64 {
    if values.is_null() || count < 0 {
        return 0;
    }
    let mut total = 0;
    let mut index = 0;
    while index < count {
        total += unsafe { *values.add(index as usize) };
        index += 1;
    }
    total
}

/// C-layout struct shared with Protea's `#[repr(C)] type Point`.
#[repr(C)]
pub struct Point {
    pub x: i64,
    pub y: f64,
}

/// Scale a caller-owned point in place; the pointer is the only way to pass an
/// aggregate across this boundary.
#[no_mangle]
pub extern "C" fn rust_point_scale(point: *mut Point, x_factor: i64, y_factor: f64) -> i64 {
    if point.is_null() {
        return 0;
    }
    unsafe {
        (*point).x *= x_factor;
        (*point).y *= y_factor;
    }
    1
}

/// Fill a caller-owned point from scalar arguments.
#[no_mangle]
pub extern "C" fn rust_point_new(x: i64, y: f64, out: *mut Point) -> i64 {
    if out.is_null() {
        return 0;
    }
    unsafe { *out = Point { x, y } };
    1
}

/// Write `rust` into a caller-owned buffer and return the byte count.
#[no_mangle]
pub extern "C" fn rust_fill(buffer: *mut u8, capacity: i64) -> i64 {
    if buffer.is_null() || capacity < 4 {
        return 0;
    }
    let text = b"rust";
    let mut index = 0;
    while index < text.len() {
        unsafe { *buffer.add(index) = text[index] };
        index += 1;
    }
    text.len() as i64
}
