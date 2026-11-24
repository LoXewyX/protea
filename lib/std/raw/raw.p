// Unsafe escape hatches for performance-sensitive code.
//
// These are the Protea equivalents of the primitives Polars reaches for when
// the safe API is too expensive: unchecked indexing, buffers that are not
// zero-filled, raw pointers shared across threads, a trusted-length iterator
// contract, and zero-copy reinterpretation.
//
// Standard-library sources are trusted, so the `@unsafe` markers below are
// documentation of intent rather than a permission check on the module body.
// Callers remain responsible for every invariant stated next to a function:
// lengths, liveness, alignment, and the absence of concurrent conflicting
// writes. A dangling or too-short pointer still corrupts memory.
//
// These are ordinary calls. In a hot loop, hoist `values.as_ptr()` once and
// index the raw pointer instead: the generic helpers are not inlined, so a
// per-element helper call can cost more than the bounds check it removes.
// See benchmarks/unsafe/RESULTS.md for the measurements.

use std::arena;

// --- Unchecked indexing -----------------------------------------------------
//
// The index is not compared with the array length. Reading past `len` returns
// whatever lives after the element; writing past it corrupts memory.

@unsafe
pub fn load_unchecked<T>(pointer: *T, index: i64) -> T {
    ret pointer[index];
}

@unsafe
pub fn store_unchecked<T>(pointer: *T, index: i64, value: T) -> void {
    pointer[index] = value;
}

// Array convenience wrappers. They take a borrow so the caller keeps
// ownership of the array.
@unsafe
pub fn get_unchecked_i64(values: &i64[], index: i64) -> i64 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_i64(values: &i64[], index: i64, value: i64) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_u8(values: &u8[], index: i64) -> u8 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_u8(values: &u8[], index: i64, value: u8) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_i16(values: &i16[], index: i64) -> i16 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_i16(values: &i16[], index: i64, value: i16) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_i32(values: &i32[], index: i64) -> i32 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_i32(values: &i32[], index: i64, value: i32) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_u16(values: &u16[], index: i64) -> u16 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_u16(values: &u16[], index: i64, value: u16) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_u32(values: &u32[], index: i64) -> u32 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_u32(values: &u32[], index: i64, value: u32) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_f32(values: &f32[], index: i64) -> f32 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_f32(values: &f32[], index: i64, value: f32) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_f64(values: &f64[], index: i64) -> f64 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_f64(values: &f64[], index: i64, value: f64) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_u64(values: &u64[], index: i64) -> u64 {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_u64(values: &u64[], index: i64, value: u64) -> void {
    values.as_ptr()[index] = value;
}

@unsafe
pub fn get_unchecked_bool(values: &bool[], index: i64) -> bool {
    ret values.as_ptr()[index];
}

@unsafe
pub fn set_unchecked_bool(values: &bool[], index: i64, value: bool) -> void {
    values.as_ptr()[index] = value;
}

// --- Buffers without zero initialization -----------------------------------
//
// `uninit_buffer_new(bytes)` reserves raw storage from an arena without
// emitting any initialization code, the library equivalent of `@uninit` on a
// fixed array. Every byte must be written before it is read: reused arena
// memory still holds its previous contents, and the compiler cannot prove
// that a call filled the whole buffer.

pub type UninitBuffer {
    pub arena: *u8;
    pub bytes: *u8;
    pub count: i64;
}

pub fn uninit_buffer_new(bytes: i64) -> UninitBuffer {
    var buffer: UninitBuffer = UninitBuffer { arena: null, bytes: null, count: 0 };
    if bytes <= 0 {
        ret buffer;
    }
    let arena: *u8 = arena::new(bytes);
    if arena == null {
        ret buffer;
    }
    let storage: *u8 = arena::alloc(arena, bytes, 8);
    if storage == null {
        arena::free(arena);
        ret buffer;
    }
    buffer.arena = arena;
    buffer.bytes = storage;
    buffer.count = bytes;
    ret buffer;
}

pub fn uninit_buffer_valid(buffer: &UninitBuffer) -> bool {
    ret buffer.bytes != null;
}

pub fn uninit_buffer_len(buffer: &UninitBuffer) -> i64 {
    ret buffer.count;
}

@unsafe
pub fn uninit_buffer_write(buffer: &UninitBuffer, index: i64, value: u8) -> void {
    buffer.bytes[index] = value;
}

@unsafe
pub fn uninit_buffer_read(buffer: &UninitBuffer, index: i64) -> u8 {
    ret buffer.bytes[index];
}

pub fn uninit_buffer_free(buffer: UninitBuffer) -> void {
    if buffer.arena != null {
        arena::free(buffer.arena);
    }
}

// --- Raw pointers shared between threads -----------------------------------
//
// Protea raw pointers are plain values, so handing one to a worker is an
// ordinary copy. These helpers only make the read and the write explicit; they
// do not synchronize. Two threads that write the same location still need a
// mutex, atomics, or a channel to order the accesses.

@unsafe
pub fn shared_load<T>(pointer: *T) -> T {
    ret pointer[0];
}

@unsafe
pub fn shared_store<T>(pointer: *T, value: T) -> void {
    pointer[0] = value;
}

// Erase a typed pointer so a `fn(*u8) -> void` thread entry can take it.
pub fn share_pointer<T>(pointer: *T) -> *u8 {
    ret pointer as *u8;
}

@unsafe
pub fn recover_pointer<T>(pointer: *u8) -> *T {
    ret pointer as *T;
}

// --- TrustedLen -------------------------------------------------------------
//
// Rust's `TrustedLen` promises that `size_hint` is exactly the remaining
// element count, which lets a consumer reserve once and skip per-element
// checks. Protea has no iterator trait, so the contract is expressed as an
// interface: an implementation that lies makes every caller unchecked.

pub iface TrustedLen {
    fn size_hint(self: &Self) -> (i64, i64);
}

pub type CountedRange {
    pub start: i64;
    pub end: i64;
}

pub class CountedRange: TrustedLen {
    // Exact by construction: the range stores both endpoints.
    pub fn size_hint(self: &CountedRange) -> (i64, i64) {
        var count: i64 = self.end - self.start;
        if count < 0 {
            count = 0;
        }
        ret count, count;
    }
}

pub fn trusted_range(start: i64, end: i64) -> CountedRange {
    ret CountedRange { start: start, end: end };
}

// Copy exactly `count` elements through raw pointers. This is the primitive a
// trusted-length consumer uses once it has accepted the length: no per-element
// bounds check. The caller guarantees both pointers hold `count` initialized
// elements of the same type.
@unsafe
pub fn copy_unchecked<T>(destination: *T, source: *T, count: i64) -> void {
    var index: i64 = 0;
    while index < count {
        destination[index] = source[index];
        index += 1;
    }
}

// Copy the half-open range `[start, end)` without checking either endpoint.
@unsafe
pub fn copy_trusted_range<T>(destination: *T, source: *T, range: &CountedRange) -> void {
    var index: i64 = range.start;
    while index < range.end {
        destination[index] = source[index];
        index += 1;
    }
}

// --- Zero-copy reinterpretation --------------------------------------------
//
// This is a `transmute` at the pointer level: the address is unchanged and no
// byte is copied. The target type must be layout-compatible with the source;
// Protea cannot check that.

@unsafe
pub fn transmute_pointer<T, U>(pointer: *T) -> *U {
    ret pointer as *U;
}

@unsafe
pub fn bytes_of<T>(value: &T) -> *u8 {
    ret (&raw *value) as *u8;
}

// Bit-preserving float conversions, built on the language's `to_bits` and
// `from_bits` intrinsics. These are safe because the layouts are defined.
pub fn f64_from_bits(bits: u64) -> f64 {
    ret from_bits_f64(bits);
}

pub fn f64_to_bits(value: f64) -> u64 {
    ret to_bits_f64(value);
}
