// Protea <-> Rust, C, and C++ interoperability demo.
//
// Every foreign function is exported as GNU Assembly and imported here: the
// Protea driver links objects itself and accepts only `.asm`/`.s`/`.S` imports,
// so there is no flag for a prebuilt `.o` object or `.a` archive.
//
// Build and run with `bash examples/interop/build.sh`.
use std::io;

// C layout shared with the Rust `@repr(C) struct Point`: i64 at offset 0,
// f64 at offset 8. Aggregates cross the ABI only through pointers.
@repr(C)
type Point {
    x: i64,
    y: f64,
}

use "native/interop_rust.s" {
    extern "C" fn rust_add(left: i64, right: i64) -> i64;
    extern "C" fn rust_scale(value: f64, factor: f64) -> f64;
    extern "C" fn rust_sum(values: *i64, count: i64) -> i64;
    extern "C" fn rust_fill(buffer: *u8, capacity: i64) -> i64;
    extern "C" fn rust_point_scale(point: *Point, x_factor: i64, y_factor: f64) -> i64;
    extern "C" fn rust_point_new(x: i64, y: f64, out: *Point) -> i64;
}

use "native/interop_c.s" {
    extern "C" fn c_add(left: i64, right: i64) -> i64;
    extern "C" fn c_fill(buffer: *u8, capacity: i64) -> i64;
}

use "native/interop_cpp.s" {
    extern "C" fn cpp_scale(value: f64, factor: f64) -> f64;
    extern "C" fn cpp_mix(value: i64, factor: f64) -> i64;
}

use "native/preprocessed.S" {
    extern "C" fn asm_tag() -> i64;
}

// Imported functions are an unsafe boundary: this body owns the layout of the
// buffers it hands out.
@unsafe
fn main() {
    io::{
        println("rust  add(20, 22)    = ", interop_rust::rust_add(20, 22));
        println("rust  scale(2.5, 4)  = ", interop_rust::rust_scale(2.5, 4.0));
        println("c     add(19, 23)    = ", interop_c::c_add(19, 23));
        println("c++   scale(1.5, 4)  = ", interop_cpp::cpp_scale(1.5, 4.0));
        println("c++   mix(21, 2.0)   = ", interop_cpp::cpp_mix(21, 2.0));
        println("asm   tag()          = ", preprocessed::asm_tag());
    }

    // A Protea-owned array passed as a raw pointer to Rust.
    var numbers: i64[4];
    numbers[0] = 10;
    numbers[1] = 20;
    numbers[2] = 30;
    numbers[3] = 40;
    io::println("rust  sum(array)     = ", interop_rust::rust_sum(&raw numbers[0], 4));

    // Caller-owned buffers written by the foreign side.
    var rust_buffer: u8[8];
    var c_buffer: u8[8];
    let {
        rust_written: i64 = interop_rust::rust_fill(&raw rust_buffer[0], 8),
        c_written: i64 = interop_c::c_fill(&raw c_buffer[0], 8)
    };
    io::{
        println("buffers              = ", rust_written, " and ", c_written, " bytes");
        println("buffer[0]            = ", rust_buffer[0], " and ", c_buffer[0]);
    }

    // A `@repr(C)` struct passed by pointer: Rust edits Protea's storage...
    var point: Point = Point { x: 3, y: 2.5 };
    let scaled: i64 = interop_rust::rust_point_scale(&raw point, 2, 2.0);
    io::println("rust  point scale    = ", point.x, ", ", point.y, " (ok=", scaled, ")");

    // ...and writes a value into storage Protea owns.
    var created: Point = Point { x: 0, y: 0.0 };
    let filled: i64 = interop_rust::rust_point_new(7, 1.25, &raw created);
    io::println("rust  point new      = ", created.x, ", ", created.y, " (ok=", filled, ")");
}
