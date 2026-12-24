# Protea API Reference

**Applies to the current source tree, based on the 0.12.0 release.** The declaration syntax migration is tracked as unreleased in the changelog. This page describes supported behavior, not planned features.

## 1. Importing modules

Standard modules are imported with `use` and called through their module namespace:

```protea
use std::io;
use std::array;

fn main() {
    var values: i64[] = array::new<i64>(4);
    values.push(12);
    io::println(values.len());
    values.free();
}
```

Module aliases can appear after the path (`use std::io as console;`) or before it (`use std::io as console;`). Selected public items use path-first braces. Groups may nest, so `use dir1::{mod1::{fn1, var1}, fn2};` selects `fn1` and `var1` from `dir1::mod1` and `fn2` from `dir1`. Fully qualified standard-library calls such as `std::io::println(...)` also load their module automatically:

```protea
use std::io as console;
use std::io::{println, print as write};
use std::io::*;

fn main() {
    println("ready");
    write("Protea");
    console::println("!");
}
```

`mod math;` is the Rust-style file-module declaration. It resolves `math.p`, then `math/mod.p`, relative to the importing file and project root. Inline `mod math { ... }` bodies are not supported yet.

The same forms work with Protea source files. A quoted `.p` path imports a module namespace, while braces select public items directly, including types, enums, interfaces, constants, and globals:

```protea
use "stdlib/math.p" as math;
use "stdlib/shapes.p"::{Point, Color, double as twice};
use "stdlib/shapes.p" { Point, Color, double as twice };
```

Both brace spellings are selective: they bind only the listed public names, and unlisted names are not available in the importing file. An imported name that conflicts with a local declaration or another import is rejected; use `as` to rename it.

Public source-module types are declared with `pub type`, enums with `pub enum`, and interfaces with `pub iface`; `prot type`, `prot enum`, and `prot iface` are visible across the compilation unit. Their class implementations are available to the importing file. Type fields are private to the defining module by default; mark each field `pub` to export it or `prot` to make it visible across the compilation unit. A `class` block is private by default too. Both the block and each method need visibility: `pub class Type { pub fn f }` exports `f`, while `class Type { pub fn f }` or `pub class Type { fn f }` keeps it private.

`prot` is for splitting one library across several source files without widening its public API. Mark internal helpers that another file of the same compilation unit must call as `prot fn` (and shared types as `prot type`); they are reachable through the module namespace, but they do not appear in the public surface exported to downstream consumers. In practice, prefer `pub` only for the API you want documented and consumed, and `prot` for cross-file plumbing. Selective type imports (`use lib::{Secret}`) currently only accept `pub` types, so `prot type` values are visible through their defining module rather than as a selected import.

A source module can also overload one function name by argument count:

```protea
// stdlib/shape.p
pub fn pick(label: &str) -> i64 { ret 1; }
pub fn pick(label: &str, weight: i64) -> i64 { ret weight; }
```

Each overload gets its own symbol, and `shape::pick(...)` calls are resolved
from the argument count at compile time, so overload resolution adds no table,
branch, or allocation. Two definitions with the same name and the same arity
remain a compile error. A selected import (`use "stdlib/shape.p"::{pick}`) or a
bare function reference names a symbol without an argument count, so it cannot
target an overloaded name; call it through the module path instead. `std::http`
uses this for `res(body)` and `res(status, body)`.

Assembly files remain explicit about their ABI declarations and also accept namespace-first aliases:

```protea
use "native.asm" as native { fn native_add(a: i64, b: i64) -> i64; };
```

Only the functions and data symbols declared inside an Assembly import block are bound; an undeclared symbol cannot be called, and declared symbols that are never referenced are omitted from the generated program. Existing syntax such as `use std::io as console;`, `use std::io::{println};`, and `use "math.p" as math;` remains valid.

A standard module is resolved from the configured library root at `std/<module>/<module>.pmod.yaml`; a flat `std/<module>.pmod.yaml` is also accepted. If no manifest exists, `std/<module>/<module>.p` (or the flat `std/<module>.p`) is loaded as a Protea source module. A manifest takes precedence when both forms exist. Fully qualified calls such as `std::io::println(...)` load their module automatically; `use` remains available for a local module name or selected functions. The default root is the bundled `stdlib/` directory. Override it with `PROTEA_STD_PATH` or `--std-path <directory>`; the selected root must contain a `std/` folder. See [Standard-library modules](stdlib-modules.md) for adding custom modules.

## 2. Core types

| Type | Description |
|---|---|
| `i8`, `i16`, `i32`, `i64` | Signed fixed-width integers |
| `u8`, `u16`, `u32`, `u64` | Unsigned fixed-width integers |
| `f16` | IEEE-754 binary16 value; stored in 2 bytes, arithmetic widens to `f32` and rounds back |
| `f32`, `f64` | IEEE-754 floating-point values |
| `bool` | Boolean value |
| `char` | Unicode scalar value |
| `str` | Unsized UTF-8 string data; use through `&str` |
| `&str` | Borrowed UTF-8 string slice |
| `String` | Owned UTF-8 byte buffer; currently an alias for `i8[]` |
| `&String` | Reference to an owned string handle |
| `error` | Pointer to a static UTF-8 error message; never `null` |
| `error?` | Optional error: `null` means no error, a value means failure |
| `*T` | Nullable raw pointer to `T` |
| `&T` | Non-null shared immutable reference to `T` |
| `&mut T` | Exclusive mutable reference to `T` |
| `&[T]` / `&mut [T]` | Borrowed contiguous slice: data pointer plus element count |
| `std::atomic::AtomicI64` | Compiler-provided atomic cell with one `value: i64` field |
| `T[N]` | Fixed-size inline array of `N` elements |
| `T[N][M]` | Fixed-size inline array of `N` rows with `M` elements each; row-major |
| `T[]` | Pool-backed dynamic array handle for supported scalar element types |
| `Range<T>` | First-class integer or character range value |
| `fn(A, B) -> R` | Function-value type |

Protea does not provide numeric aliases such as `int`, `float`, or `double`. Numeric literals may use `_` digit separators and an optional `_type` suffix (`0_u64`, `255_u8`, `1.5_f32`) that sets the literal's type directly; suffixed values are range-checked against that type. Numeric values are not implicitly converted between different numeric types (except the legacy `u8`-to-`i64` widening conversion); representable literals can be contextually typed. Explicit scalar conversions use `value as Type` and support integer widths, `char`, `bool`, `f16`, `f32`, and `f64`. Named-field types, enums, pointers, references, ranges, and function values are not castable.

`f16` is a real 2-byte binary16 type, but x86-64 has no scalar binary16 arithmetic in the baseline ISA. Protea widens both operands to `f32`, performs one SSE operation, and rounds the result back to binary16. This is portable and keeps the storage width at 16 bits, but it is not a promise of native half-precision throughput and it may differ from a direct correctly-rounded binary16 operation in rare double-rounding cases. The type is useful for compact storage and low-precision data, not for replacing `f32` in hot arithmetic loops. It is experimental: functions that use `f16` in a signature, local type, literal, cast, or inferred type must be marked `@experimental_f16`, which emits no code and mirrors the `@unsafe` opt-in.

`f128` is not implemented, and it is not an alias for `f64`. A real binary128 primitive needs 16-byte values with 16-byte alignment, a second register/stack representation beyond the existing one-GPR `f32`/`f64` path, and software arithmetic from libgcc (`__addtf3`, `__multf3`, `__divtf3`, conversion and comparison helpers). `std::io` formatting and literal parsing would need additional quad-precision code. Use `f64` for the ordinary case, or an external quad-precision library through the assembly/C ABI when 113-bit precision is required.

`var` declares a mutable binding, `let` an immutable runtime binding, and `const` a module-level compile-time constant. `mut` is not a declaration keyword: it only appears in exclusive references and borrowed parameters, such as `&mut T`. Imported globals follow the same rule: `var` is writable, while `let` and `const` are read-only.

### Explicit casts

```protea
let narrow: i8 = 257 as i8;        // low 8 bits, interpreted as signed
let unsigned: u64 = narrow as u64;
let ratio: f64 = unsigned as f64;
let whole: i64 = ratio as i64;     // truncate toward zero
let enabled: bool = whole as bool;
let letter: char = 65 as char;     // 'A'
```

Integer-to-integer casts keep the low destination-width bits, then sign-extend signed destinations or zero-extend unsigned destinations. `bool` converts to numeric types as `0` or `1`; numeric-to-`bool` is false for zero and true otherwise. Integer-to-float and float-to-float casts use IEEE-754 conversion and the destination precision. Float-to-integer casts truncate toward zero and saturate at the destination range: values below/above the range become the minimum/maximum value, and NaN becomes zero. Float-to-`bool` treats NaN as true because it is nonzero under the conversion rule. Conversions to `char` preserve valid Unicode scalar values; integer values that truncate to an invalid scalar and floating-point values that are out of range or in the surrogate interval become U+FFFD. Negative floating-point values converted to `char` clamp to U+0000.

Array literals have their own type-directed construction form. An unannotated integer literal such as `[1, 2, 3]` infers `i64[3]`; `let values: u32[3] = [1, 2, 3]` or `[1, 2, 3] as u32[3]` constructs the elements directly as `u32`. For an array-literal operand, `as T[N]` is therefore a constructor/type annotation, not a runtime array cast. It also works recursively for nested shapes, such as `[[1, 2.5], [3, 4.5]] as f32[2][2]`. Non-literal numeric variables still require explicit scalar conversions when their types differ.

Fixed arrays may use repeated dimensions, for example `i64[2][3]` for two rows of three values. They support nested literal initialization, chained checked indexing, row-major storage, `for-in` iteration by row, and recursive list-format output when the leaf type has an `std::io` scalar formatter. Fixed arrays remain local values and cannot currently be function parameters or return values. Dynamic arrays remain one-dimensional. Floating-point values can be stored in fixed arrays, and `std::io` provides `f16`/`f32`/`f64` formatters; dynamic-array formatters are currently limited to `i8[]`, `i64[]`, and `&str[]`.

### Slices

`&[T]` and `&mut [T]` are first-class borrowed views. They use two words,
`(data pointer, element count)`, and share the `&str` ABI. `&array` and
`&mut array` borrow a fixed-size array with a compile-time count;
`as_slice(&array)` and `as_mut_slice(&array)` borrow a `u8[]` and read its
runtime length. `len(slice)` returns the element count.

```protea
use std::array;
use std::io;

fn view_len(bytes: &[u8]) -> i64 { ret len(bytes); }

fn main() {
    var fixed: u8[4] = [1, 2, 3, 4];
    io::println(view_len(&fixed));

    var dynamic: u8[] = array::new<u8>(2);
    dynamic.push(7);
    dynamic.push(8);
    io::println(view_len(as_slice(&dynamic)));
    dynamic.free();
}
```

Indexing and assignment on a slice are bounds-checked against the runtime
count:

```protea
fn sum(values: &[u8]) -> i64 {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < len(values) {
        total = total + (values[i] as i64);
        i = i + 1;
    }
    ret total;
}
```

A write requires `&mut [T]`; a shared `&[T]` rejects element assignment at
compile time. An out-of-range index traps through the normal bounds-failure
path. `for item in slice` iterates over the view using its runtime count. A
function returning a slice may return one of its slice parameters, but not a
view of a local array or a local dynamic-array handle. Slice-taking manifest entry points include `array::append_slice`,
`net::recv_slice`, `net::send_slice`, `io::write_file_slice`, and the
`channel::*_batch_slice` variants. They pass the data pointer and count in two
registers, so the callee cannot receive a count larger than the view.

### Named-field types and interfaces

Declare a fixed-layout named-field type or a type alias with `type`: `type Name { ... }` defines a struct, while `type Name = ...;` defines an alias. Interfaces use `iface`, and method blocks use `class` (`class Type { ... }`, `class Type: Iface { ... }`, `pub class Type { ... }`, or `pub class Type: Iface { ... }`). A plain `class` block is private. `pub` or `prot` before `class` raises the block's maximum, but each method still needs its own `pub` or `prot`.

```protea
type Point { x: i64, y: i64 }

iface Magnitude {
    fn magnitude(self: &Self) -> i64;
}

class Point: Magnitude {
    fn magnitude(self: &Point) -> i64 { self.x * self.x + self.y * self.y }
}

class Point {
    fn shift(self: &mut Point, dx: i64) { self.x = self.x + dx; }
}
```

Named-field values can also be passed and returned by value. Protea copies the aggregate into the callee's frame, and a returned value is written into storage owned by the caller, so the callee's frame can be discarded. A `Drop`-managed named-field type is rejected in those positions; pass it by reference instead. `extern` declarations still take and return these types through pointers only.

A field may be a fixed-size array of a scalar or pointer element type, as in `nums: i64[3]` or `nodes: *u8[4]`. The subscript binds before the pointer, so `*u8[4]` is four pointers, like C's `u8 *nodes[4]`. The whole array is initialized with an array literal in the type's literal, `Holder { nums: [1, 2, 3], nodes: [null, null, null, null] }`, and then elements are read and written with `value.nums[index]`; `len(value.nums)` folds to the literal count. Arrays of named-field elements are not supported yet.

Inherent methods can declare type parameters. The caller supplies concrete types explicitly, and the compiler emits one specialized function per distinct argument set:

```protea
class Point {
    fn identity<T>(self: &Point, value: T) -> T {
        ret value;
    }
}

fn main() {
    var point: Point = Point { x: 1, y: 2 };
    let value: i64 = point.identity<i64>(7);
}
```

Generic free functions and generic methods are monomorphized once per concrete type argument. Generic free functions may omit `->` (the specialization is `void`), and their type arguments are inferred from the call arguments when every type parameter appears in a parameter type, including through `&T`/`&mut T`, raw pointers, and dynamic-array parameters:

```protea
fn swap<T>(left: &mut T, right: &mut T) {
    let temporary: T = *left;
    *left = *right;
    *right = temporary;
}

fn main() {
    var left: i16 = 1;
    var right: i16 = 2;
    swap(&mut left, &mut right);   // inferred: swap<i16>
}
```

Generic methods still require an explicit return type and are limited to inherent `class Type { ... }` blocks. Generic interface implementations are not supported yet.

Interface declarations use `iface` with method signatures ending in `;`; `class` introduces method bodies. Only interface implementations use `:`; loop syntax still uses `for`.

Class blocks and `type` fields are private to the defining module by default. Both the class block and each method need explicit visibility. Each `type` field also needs its own modifier:

```protea
type Point { pub x: i64, y: i64 }

pub class Point {
    pub fn get_x(self: &Point) -> i64 { ret self.x; }
}
```

Here `class Point { pub fn get_x }` would keep `get_x` private, and `pub class Point { fn get_x }` would also keep it private. Marking the type `pub` does not make its fields public.

## 3. Compiler-provided functions

These names are compiler intrinsics; they do not need a `use` declaration.

| API | Result | Description |
|---|---|---|
| `len(array)` | `i64` | Number of elements in a fixed-size or dynamic array |
| `type(value)` | `&str` | Compile-time-known Protea type name |
| `type(value)` | `&str` | Alias for `type(value)` |
| `assert(condition)` | `void` | Terminates with status 104 if the boolean condition is false |
| `error("message")` | `error` | Creates a static error value from a string literal |
| `popcount(value)` | `i64` | Number of set bits in an `i64` value |
| `leading_zeros(value)` | `i64` | Number of leading zero bits in an `i64` value |
| `trailing_zeros(value)` | `i64` | Number of trailing zero bits in an `i64` value |
| `size_of(value)` | `i64` | Compile-time byte size of the value's type |
| `align_of(value)` | `i64` | Compile-time alignment of the value's type |
| `offset_of(value, "field")` | `i64` | Compile-time byte offset of a field |
| `sqrt_f64(value)` | `f64` | IEEE-754 square root; SSE2 `sqrtsd` |
| `sqrt_f32(value)` | `f32` | IEEE-754 square root; SSE2 `sqrtss` |
| `floor_f64(value)` | `f64` | IEEE-754 round down; SSE4.1 `roundsd` with an SSE2 fallback |
| `ceil_f64(value)` | `f64` | IEEE-754 round up; SSE4.1 `roundsd` with an SSE2 fallback |
| `trunc_f64(value)` | `f64` | IEEE-754 round toward zero; SSE4.1 `roundsd` with an SSE2 fallback |
| `fma_f64(a, b, c)` | `f64` | `a * b + c` rounded once; FMA3 `vfmadd213sd` with a `mulsd`+`addsd` fallback |
| `to_bits_f64(value)` | `u64` | Reinterpret an `f64` as its bit pattern |
| `from_bits_f64(value)` | `f64` | Reinterpret a `u64` bit pattern as `f64` |
| `to_bits_f32(value)` | `u32` | Reinterpret an `f32` as its bit pattern |
| `from_bits_f32(value)` | `f32` | Reinterpret a `u32` bit pattern as `f32` |
| `unreachable()` | `void` | Terminates with status 105; marks an impossible path |

`len` accepts only fixed-size and dynamic arrays. For a fixed-size array, the compiler folds the result to its known element count. It does not report the array's byte size; use `size_of` for that. Layout builtins are folded during semantic analysis and emit a single constant load, so they are safe in hot code. `offset_of` takes a field name as a string literal and currently supports named-field types and `Range<T>`. `sqrt_f64`/`sqrt_f32` use the x86-64 baseline SSE2 instructions and return the hardware IEEE-754 result; `floor_f64`/`ceil_f64`/`trunc_f64` are one `roundsd` when the CPU has SSE4.1 (`--cpu auto` probes it once at startup) and a truncation plus a branchless correction otherwise, and both paths leave infinities and NaN untouched and keep the sign of a zero result, so `trunc_f64(-0.5)` is `-0.0` on either one, as IEEE 754 and libm say; `std::math::sqrt` keeps its previous behavior of returning `0.0` for non-positive inputs. `fma_f64` fuses the multiply and the add with no rounding in between, so it is one instruction and one rounding where `mulsd` plus `addsd` rounds twice. A body that calls it is emitted twice by `--cpu auto`: one body with `vfmadd213sd`, one portable body, and a stub that tests the probed FMA3 flag and jumps once, so the choice costs nothing inside a chain. `--cpu baseline` emits only the portable body. An assignment of the shape `acc = fma_f64(acc, x, c)` is folded into the XMM home of `acc`, exactly like `acc = acc * x + c`, so a Horner step is a single instruction with no trip through RAX. `to_bits` and `from_bits` are zero-cost reinterpretations, not general `transmute`. `unreachable()` does not return; the optimizer may still emit dead code after it until it proves the call is a terminator.

`error` accepts exactly one string literal. Error messages are static and heap-free; dynamically formatted error messages are not supported. Errors are nullable only through the explicit optional type: `error?` holds either `null` (no error) or a message, and can be compared with `null` using `==` or `!=`. `T | null` is an alternative spelling for `T?` (for example `error | null`); only `null` may appear on one side of the `|`. Assigning `null` to a plain `error`, returning it from a function declared `-> error`, or comparing an `error` with `null` is a compile error, and a `-> error` function must produce an error value on every path.

### Example

```protea
use std::io;

fn main() {
    let values: i64[5] = [10, 20, 30, 40, 50];
    io::println("type: ", type(values)); // i64[5]
    io::println("elements: ", len(values)); // 5
    assert(len(values) == 5);
    io::println("bits set: ", popcount(15));
}
```

## 4. Ranges

The range operators are `..` (exclusive upper bound) and `..=` (inclusive upper bound). They create first-class `Range<T>` values, where `T` is one of the fixed-width integer types or `char`.

```protea
use std::io;

fn sum(values: Range<i64>) -> i64 {
    var total: i64 = 0;
    for value in values {
        total += value;
    }
    total
}

fn main() {
    let exclusive = 2..5;             // inferred as Range<i64>
    let inclusive: Range<i64> = 2..=5;

    io::println(type(inclusive));  // Range<i64>
    io::println(inclusive.start);     // 2
    io::println(inclusive.end);       // 5
    io::println(inclusive.inclusive); // true

    io::println(sum(exclusive));
    io::println(sum(1..=5));          // range literal can be passed directly

    for value in inclusive {          // 2, 3, 4, 5
        io::println(value);
    }
}
```

A range has three fields: `start` and `end` have type `T`, and `inclusive` has type `bool`. Bindings declared with `var` allow these fields to be changed; `let` bindings are immutable. Range values can be inferred, explicitly annotated, copied to another local, assigned, passed to Protea functions, inspected with `type`, and iterated with `for-in`. A `for-in` loop snapshots the range endpoints and inclusivity when the loop starts.

Range expressions require compatible integer or `char` endpoints. Representable integer literals can be contextually typed by an explicit `Range<T>` annotation or function parameter. Floating-point ranges are not supported.

The current ABI passes a `Range<T>` function parameter as a pointer to a caller-owned descriptor; the compiler manages the lifetime of that descriptor for the duration of the call. A `Range<T>` return value is written into a descriptor owned by the caller, addressed through the hidden argument slot after the declared parameters. Protea functions may accept and return ranges; using one as a named-field type field, or in an `extern` function signature (as a parameter or return type), is not supported yet.

`match` also accepts range patterns for `i64` and `char` values. These patterns are separate from stored `Range<T>` values:

```protea
let category: i64 = match score {
    0..=49 => 0,
    50..=79 => 1,
    80..=100 => 2,
    _ => 3,
};
```

`if let` and `while let` use the same pattern syntax to test one value without writing a `match` expression whose arms only produce booleans:

```protea
if let Axis::Horizontal = axis {
    io::println("horizontal");
} else if let 1..=3 = attempts {
    io::println("retrying");
}

while let 1..=3 = remaining {
    remaining -= 1;
}
```

Both forms accept literals, `|` alternatives, integer/`char` ranges, and enum variants, and lower to the same comparison dispatch as `match`. A single binding pattern is rejected (`if let n = value` cannot fail and does not introduce a scoped alias; declare a `let` instead), and `while let` rejects a wildcard pattern because it would never end the loop. `while let` re-evaluates its scrutinee at the top of each iteration, so the loop ends as soon as the pattern stops matching.

## 5. `std::io`

Import with `use std::io;`.

| Function | Signature / behavior |
|---|---|
| `io::print(values...)` | Writes zero or more supported values to stdout without a newline |
| `io::printf(template, values...)` | Writes a string-literal `{}`/`{N}` template to stdout without a newline |
| `io::println(values...)` | Writes zero or more supported values to stdout, then one newline |
| `io::eprintln(err)` | Writes one `error` value to stderr; flushes pending stdout first |
| `io::write(value)` | `(&[u8]) -> (i64, error?)`; writes raw bytes, including a `b"..."` literal |
| `io::write_all(value)` | `(&[u8]) -> (i64, error?)`; same write under its Rust-style name |
| `io::eprint(values...)` | Writes zero or more supported values to stderr without a newline |
| `io::read_to_end()` | `() -> i8[]`; reads the remaining standard input as bytes |
| `io::read_to_string()` | `() -> i8[]`; same read under its Rust-style name (no UTF-8 validation) |
| `io::read_exact(buffer, count)` | `(*u8, i64) -> (i64, error?)`; fills `count` bytes or fails at EOF; `unsafe` |
| `io::copy()` | `() -> (i64, error?)`; copies standard input to standard output until EOF, returns bytes written |
| `io::write_i64(value)` | `(i64) -> (i64, error?)` |
| `io::write_char(value)` | `(char) -> (i64, error?)` |
| `io::write_newline()` | `() -> (i64, error?)` |
| `io::flush()` | `() -> (i64, error?)` |

`print` and `println` select formatters using compile-time types and write arguments consecutively without automatic separators. `println` appends exactly one newline. `printf` requires a string literal as its first argument and uses the same `{}`/`{N}` placeholder grammar as `string::fmt`, including `{{`/`}}` escapes; it validates placeholder indices, argument counts, and formatter types at compile time and appends no newline. Scalar formatters cover signed and unsigned integer widths, `f16`, `f32`, `f64`, `bool`, `char`, `&str`, and `error`. `Range<T>` values for integer and character endpoints are printed in source notation (`start..end` or `start..=end`). Fixed-size arrays, including arrays of `&str`, are formatted recursively as nested lists when their leaf scalar type has a formatter. Dynamic-array formatting is currently provided for `i8[]`, `i64[]`, and the immutable `&str[]` command-line argument slice. A named-field value is printed as `Name { field: value, ... }`, with nested named-field fields formatted recursively and `&str` fields written as their bytes; a field whose type has no scalar formatter (an enum, raw pointer, or function value) prints as its type name.

The convenience formatting functions do not return I/O errors. Use the fallible `write_*` functions or `flush` when the caller must handle write failures. The output buffer is flushed automatically before process exit and when it fills.

Input and file operations return owned `i8[]` byte arrays or an error pair:

| Function | Signature / behavior |
|---|---|
| `io::read_line()` / `io::input()` | `() -> i8[]`; reads one stdin line, consumes but omits `\n` |
| `io::read_all()` | `() -> i8[]`; reads the remaining stdin through EOF |
| `io::read_file(path)` | `(&str) -> i8[]`; reads the complete file, `null` on failure |
| `io::write_file(path, text)` | `(&str, &str) -> (i64, error?)`; create or truncate |
| `io::append_file(path, text)` | `(&str, &str) -> (i64, error?)`; create or append |
| `io::write_file_bytes(path, data, count)` | `(&str, *i8, i64) -> (i64, error?)`; writes a raw byte range |

Reads preserve bytes as-is; they do not validate UTF-8. File paths are limited to 4095 bytes and embedded NUL bytes are rejected. The read routines use 4 KiB blocks, and `read_all` consumes any input already prefetched by `read_line`.

## 5.1. `std::string`

Import with `use std::string;`. String builders are owned `i8[]` UTF-8 byte arrays and follow the regular dynamic-array ownership rules. `String` is a source-level alias for `i8[]`; `&String` borrows the handle. This is not yet a distinct nominal string type, and `&String` does not implicitly coerce to `&str`.

| Function or method | Signature / behavior |
|---|---|
| `string::new(capacity)` | `i64 -> i8[]`; creates an empty builder |
| `string::concat(left, right)` | `(&str, &str) -> i8[]`; allocates once for both slices |
| `builder.append_str(value)` | `(&str) -> bool`; appends bytes in place |
| `builder.append_range(source, start, end)` | `(&str, i64, i64) -> bool`; copies a byte range without allocating |
| `builder.truncate(length)` | `(i64) -> bool`; keeps the first `length` bytes |
| `builder.append_i64(value)` | `(i64) -> bool` |
| `builder.append_bool(value)` | `(bool) -> bool` |
| `builder.append_char(value)` | `(char) -> bool`; encodes UTF-8 |
| `builder.append_error(value)` | `(error) -> bool` |
| `string::fmt(template, values...)` | Returns an owned `i8[]`; template must be a literal with `{}` or positional `{N}` placeholders |

Text indexing and slicing are Python-style. Because `String` is the `i8[]`
representation, this applies to `String` values, `&str` views and plain `i8[]`
buffers; use `u8[]` for numeric bytes. `text[i]` yields a `char` (the code point,
not the byte), negative indexes count from the end, and an out-of-range index
yields `'\0'`. `text[start:stop]` returns a new owned `String`, with negative
bounds counted from the end and out-of-range bounds clamped; only a step of 1
is supported. Indexing and slicing scan UTF-8, so they are O(n) on non-ASCII
text and O(1)/O(stop) on an ASCII prefix. Borrowing an element (`&raw text[0]`)
keeps the underlying `i8` byte and address so byte buffers still work.

```
use std::io;
use std::string;

io::println("text"[0]);      // t
io::println("text"[-1]);     // t
io::println("text"[1:]);     // ext
io::println("text"[:-1]);    // tex
io::println("text"[1:3]);    // ex
```

A subscript whose base is a string literal and whose bounds are compile-time
integers is folded by the compiler: `"text"[1:3]` emits the literal `"ex"`,
`""[:]` emits an empty literal and `"text"[0]` emits a `char`, so none of them
calls a runtime helper, allocates, scans, or needs `use std::string;`. A slice
of a runtime string is a new owned `String`; the full-range `s[:]` is one copy
with no UTF-8 scan. The index is a `char` rather than a one-character `String`
because the latter allocates: measured at 2 ns per `char` index against 39 ns
per one-character `String` slice (200 000-2 000 000 iterations, pinned, `-O2`).

Builder capacity grows geometrically. `string::fmt` accepts `&str`, `&i8[]`, `i64`, `u8`, `bool`, `char`, and `error`, with `{{` and `}}` escaping literal braces. Positional placeholders such as `{0}` and `{1}` may reorder or repeat arguments; all supplied arguments must be referenced. Pass `&builder` to format an owned string without moving it. When a format call is passed directly to `io::print` or `io::println`, its pieces are streamed to the existing output buffer without allocating a temporary `i8[]`. The receiver spelling `"name={}".fmt(name)` is equivalent and requires `use std::string;`.

## 5.2. `std::display`

Import with `use std::display;` and call `value.to_string()`. Source-level
trait implementations may target built-in scalar types in addition to declared
types, dynamic arrays, and `&str`.

| API | Behavior |
|---|---|
| `value.to_string()` | `Self -> String`; returns an owned representation |

`ToString` is implemented for `i8`, `i16`, `i32`, `i64`, `u8`, `u16`, `u32`,
`u64`, `f16`, `f32`, `f64`, `bool`, `char`, `error`, and `&str`. Owning `String`
values use the `&str` implementation through `Deref`, so the call borrows the
existing buffer and returns a copy. `error` renders its static message (empty
for `null`). Floats use fixed notation for magnitudes in `[1e-15, 1e16)` and
scientific notation outside it, keep at most 15 fractional digits, and trim
trailing fractional zeros; `NaN`, `inf`, and `-inf` have dedicated spellings.
The conversion allocates one owned `String`.

## 6. `std::array`

Import with `use std::array;`.

### Constructors

Each constructor takes an initial capacity and returns a typed dynamic array handle. Allocation failure returns `null`.

| Constructor | Result type |
|---|---|
| `array::new<T>(capacity)` | `T[]` (generic; `T` one of the supported scalar element types) |
| `array::allocation_count()` | `i64`; storage blocks reserved so far (headers, data buffers, growth blocks that could not be extended in place) |
| `array::growth_count()` | `i64`; growth operations so far, in place or allocate-and-copy |

### Array methods

The `Array` interface supplies the same receiver methods for every supported dynamic-array element type. `Item` below means the array's element type.

| Method | Return type | Behavior |
|---|---|---|
| `values.len()` | `i64` | Current number of elements |
| `values.capacity()` | `i64` | Current allocated capacity |
| `values.push(value)` | `bool` | Append an element; false on failure |
| `values.get(index)` | `(Item, error?)` | Read an element; returns an error for an invalid index |
| `values.set(index, value)` | `error?` | Replace an element; `null` means success |
| `values.pop()` | `(Item, error?)` | Remove and return the final element |
| `values.insert(index, value)` | `bool` | Insert at an index; false on failure |
| `values.remove(index)` | `(Item, error?)` | Remove and return the element at an index |
| `values.clear()` | `void` | Set the length to zero while retaining capacity |
| `values.contains(value)` | `bool` | Linear membership check |
| `values.clone()` | `Item[]` | Create an independent copy |
| `values.sort()` | `void` | Sort scalar elements ascending in place |
| `values.free()` | `void` | Release the array allocation |

`sort()` uses insertion sort for small arrays, counting sort for `bool`, LSD radix sort for large integer arrays, and in-place heapsort otherwise. Mutating methods (`push`, `set`, `pop`, `insert`, `remove`, `clear`, and `sort`) require a `var` array binding. `clone` creates separately owned storage; call `free` on dynamic arrays when they are no longer needed. The immutable command-line `&str[]` slice is not a dynamic array and is not managed through these constructors.

### Example

```protea
use std::array;
use std::io;

fn main() -> error? {
    var values: i64[] = array::new<i64>(2);
    if values == null { ret error("allocation failed"); }

    if !values.push(10) { values.free(); ret error("push failed"); }
    if !values.push(20) { values.free(); ret error("push failed"); }

    var first: i64;
    var err: error?;
    first, err = values.get(0);
    if err != null { values.free(); ret err; }

    io::println("first = ", first, ", length = ", values.len());
    values.free();
    // A trailing null error return is implicit.
}
```

## Ownership and borrowing

Protea uses static move semantics for owning dynamic arrays and named-field types that need `Drop`. There is no garbage collector and ordinary moves do not add reference counts.

Dynamic arrays (`T[]`, except the borrowed `&str[]` command-line argument slice) are move-only owning handles. Initializing or assigning another binding from an owner transfers ownership; the source becomes unavailable. `clone()` creates independent storage. Passing an owning array to a Protea function with a by-value `T[]` parameter and returning an array also transfer ownership. The standard `std::array` runtime must be imported when a function owns dynamic arrays so the `array_free` destructor is available.

Named-field types that implement `Drop`, or contain another type that implements `Drop`, are also move-only local values. Whole-value moves between local bindings are supported. The source's Drop flag is cleared and the destination's flag is activated. Replacing an existing destination first runs its destructor. Partial moves from a Drop-managed value's fields are rejected, as are moves through borrowed references. Drop-managed named-field types are also unsupported as by-value parameters and returns; pass these values by reference instead.

A user-defined destructor has the form `class Type: Drop { fn drop(self: &mut Self) { ... } }`. The destructor runs at function exit and nested lexical-scope exit, in reverse local declaration order. Resources declared in loop bodies are cleaned on each iteration, including `break` and `skip` paths. For a type containing nested Drop-managed fields, the outer `drop` method runs first, followed by recursive field destruction. Reassignment drops the previous value before storing its replacement. Dead-store elimination preserves locals whose destructors have observable effects.

```protea
use std::io;

type Guard { value: i64 }
class Guard: Drop {
    fn drop(self: &mut Self) { io::print(self.value); }
}

fn main() {
    var source: Guard = Guard { value: 1 };
    var destination: Guard = Guard { value: 2 };
    destination = source; // prints 2 now; source ownership moves to destination
} // prints 1; source is not dropped twice
```

A function can borrow an array or a local/field instead of transferring ownership:

```protea
use std::array;
fn inspect(values: &i64[]) -> i64 { len(*values) }
fn append(values: &mut i64[]) { (*values).push(1); }
fn main() {
    var values: i64[] = array::new<i64>(2);
    let count = inspect(&values);
    append(&mut values);
    values.free();
}
```

Multiple shared borrows may coexist. A mutable borrow is exclusive. The checker rejects mutation, movement, or freeing while conflicting local borrows remain live. Named-field type fields and constant array indices are tracked as separate places; dynamic indices and whole-root accesses remain conservative. Mutable reborrows such as `&mut *parent` suspend the parent loan until the child is no longer used. Local loans expire after their last statically observed use. References created in nested blocks cannot outlive the block. Moving a Drop-managed value through a borrowed reference, partially moving a field, or replacing an owning resource through an indirect place is rejected. The checker supports a conservative subset of borrowing; it is not yet a complete path-sensitive CFG or lifetime proof.

**Implementation limits:** owned/growable strings are not implemented. Structs containing dynamic-array fields are move-only and release those fields automatically; those `Drop`-managed structs stay reference-only when passed or returned, and full Rust-style reborrowing and fully path-sensitive CFG analysis remain unsupported. Explicit lifetime parameters are accepted and checked for declaration and reference-parameter provenance, but they do not replace the conservative CFG analysis. Raw pointers, the low-level `std::arena` API, and imported assembly are outside the safe-reference guarantees; dereferencing or indexing a raw pointer requires an enclosing `@unsafe` function or an `unsafe { ... }` block. Protea supports a Rust-style `?` operator: `expr?` evaluates `expr` and, if it is non-null, returns it immediately from the enclosing function. On a `(T, error?)` result it yields `T` and propagates the error half, so it works in functions returning `error?`, `error`, or `(T, error?)`. Fixed arrays can be initialized with a repeat literal `[value; count]`, and `let (value, err) = f();` binds both results of a two-result call in one declaration. Each binding can be annotated, either as a comma list (`let x, y: i64, u32 = f();`) or as a parenthesised tuple (`let (x, y): (i64, u32) = f();`); the annotation is checked against the call's results and emits exactly the code the inferred form does. Multi-result destructuring also accepts `..` to discard a middle or leading run (`let .., last = triple();`, `let (first, ..) = triple();`). Named-field values support field destructuring with optional renaming, discards, and `..` (`let Foo { x: xvar, y } = foo;`, `let Foo { x, .. } = foo;`), and fixed arrays support positional patterns (`let [a, .., last] = values;`, `let [a, b, c] = values;`). These patterns are resolved statically into ordinary field/index reads with no runtime matching cost; array patterns currently require a fixed-size array and reject dynamic arrays. First-class tuple values use the same aggregate storage as named-field types: `let tuple: i32, i32, i32 = 1, 2, 3;` can also be written as `(1, 2, 3)`, inferred with `let pair = 4, 5;`, passed as `(i32, i32)` parameters, read with `.0`/`.1`, and destructured with `let a, b = pair;`, `let (a, b) = pair;`, or `let .., last = tuple;`. A tuple-typed declaration can be mutable (`var pair: i32, i32 = 1, 2; pair.0 += 1;`). Slices may also borrow arrays of `&str`: `const names: &[&str] = &["foo", "bar", "baz"];` and local `let names: &[&str] = &["a", "b"];` materialize the backing array in static or frame storage, with indexing, `len`, and `for-in` yielding `&str` elements. Numeric literals accept `_` digit separators and optional type suffixes such as `0_u64`; `for _ in values` and `for _ in 0..n` discard the yielded value. A declaration can discard explicitly too: `let _ = expr;` or `let _: Type = expr;` evaluates the initializer, checks an explicit type, and creates no binding. See `examples/concise_features.p`. There is no garbage collector.

### `@cfg`

`@cfg(...)` is compile-time conditional inclusion. Disabled items and statements are removed before semantic analysis and code generation, so they cannot create symbols, imports, or runtime branches. Conditions support flags, `key = "value"`, and `all`, `any`, and `not`:

```protea
@cfg(linux)
fn platform_value() -> i64 { 11 }

@cfg(not(linux))
fn platform_value() -> i64 { 99 }

fn main() {
    @cfg(feature = "extra")
    io::println("extra");
}
```

Built-in flags are `linux`, `unix`, `protea`, and `x86_64`; built-in keys are `target_os`, `target_arch`, `target_family`, `target_pointer_width`, `target_endian`, and `endian`. Add flags or features with `--cfg NAME` and `--cfg 'feature="name"'`. A disabled import is not resolved. `@cfg` applies to item declarations and statements, not to arbitrary expressions.

### Attributes, imports, and `@route(...)`

Attributes are compiler built-ins. Protea has no user-defined attribute or
macro system, and attributes are not importable items: `use` loads
`.p` modules and `.asm`/`.s`/`.S` assembly, not attributes. A `@route(...)`
written on a function inside an imported `.p` module is retained by module
expansion, so that route is still registered in the root dispatcher.

`@route("/query")` marks a free function as an HTTP route; GET is the default
method. Pass the method first for another verb (`@route("POST", "/items")`),
or use the equivalent named form (`@route(method: "POST", path: "/items")`).
The compiler generates one ordinary `routes` function with a static method/path
if-chain and passes it to `http::serve`:

```protea
use std::http;

@route("/query")
fn query_route(query: &str) -> String {
    let decoded: String = http::decode_query(query);
    ret http::res(decoded.as_str());
}

fn main() -> error? {
    let (status, server_error) = http::serve(8080, routes);
    if status < 0 {
        ret server_error;
    }
    ret server_error;
}
```

A handler may take no parameters, `query: &str`, or `(query: &str, body: &str)`,
and must return `String`. The method and path are matched by the generated
dispatcher, so they are not repeated as handler arguments. Unmatched requests
get `404 Not Found`; duplicate method/path pairs are compile-time errors, and
routes from imported `.p` modules are included. The generated if-chain is the
same shape as a hand-written handler: it adds no runtime routing table, no
function-pointer dispatch beyond the existing `http::serve` callback,
and no per-request allocation except one owned `String` per captured segment.
`http::json(body)` and `http::html(body)` build responses with the
corresponding `Content-Type` without extra wrapper calls.

Paths may capture segments. `:name` matches exactly one non-empty segment and
`*name` matches the rest of the path, slashes included (it may be empty and
must be the last segment). Captures are passed after the optional `query` and
`body` parameters as `&str`, in path order:

```protea
@route("/users/:id")
fn user(query: &str, id: &str) -> String {
    ret http::res(string::fmt("id={} q={}", id, query));
}

@route("/files/*path")
fn file(path: &str) -> String {
    ret http::res(string::fmt("file={}", path));
}
```

Because the leading `query` and `body` parameters are optional, a pattern with
`N` captures accepts `N`, `N + 1`, or `N + 2` handler parameters: the first one
or two are `query` and `body`, and the trailing `N` are the captures. Exact
paths are compared before patterns, so `/users/me` wins over `/users/:id`, and
two patterns with the same shape (`/users/:id` and `/users/:name`) are reported
as duplicates. `http::match_path(pattern, path)` and
`http::path_param(pattern, path, name)` expose the same matching and capture
rules to ordinary code.

### Attributes

Attributes use the canonical `@name` or `@name(...)` spelling. They may be attached to declarations and statements; the older `@name` form is still accepted for source compatibility. This includes `@unsafe`, `@unused`, `@test`, `@uninit`, `@inline`, `@noinline`, `@experimental_f16`, `@repr(C)`, `@derive(...)`, `@cfg(...)`, and `@route(...)`.

Declarations are not hard-coded in the compiler. Marker attributes (`@unused`, `@inline`, `@noinline`, `@unsafe`, `@test`, `@experimental_f16`, `@uninit`) are declared in `stdlib/std/core/core.pmod.yaml`; `@route(...)` is declared in `stdlib/std/http/http.pmod.yaml`; and derives are declared in the module that provides them (`stdlib/std/core/core.pmod.yaml`, `stdlib/std/json/json.pmod.yaml`) with a template under that module's `templates/` directory. A manifest can bind a `.p` source and `.asm` runtime in the same file, and a `dispatch` block generates a dispatcher from the annotated functions. `@cfg`, `@repr`, and `@derive` remain grammar-level forms. See [Standard-library modules](stdlib-modules.md#module-descriptors) for the manifest schema.

### `@unsafe` and `@uninit`

`@uninit` skips the zero-fill of a fixed-size array local. The program must write every element before reading it; the compiler cannot prove that a native call filled the whole buffer. A function must therefore be marked `@unsafe` to use `@uninit`:

```protea
@unsafe
fn receive(buffer: *u8) {
    @uninit
    var scratch: u8[4096];
    // A native call fills scratch before it is read.
}
```

The attribute is a promise, not a run-time check. Standard-library source modules are trusted and may use `@uninit` without the attribute; user code cannot. Safe code should use a zero-initialized array when the write-before-read invariant is not obvious. `@unsafe` emits no code.

### `@unused`

A local declaration whose name is never referenced again, a function (including a public one), type, enum, variable, constant, or import that nothing references is a compile error. Mark the item `@unused` to state that it is intentionally kept:

```protea
@unused
fn future_helper() { }

fn main() {
    @unused
    let scratch: i64 = 40 + 2;
}
```

A later read or plain write counts as a use, so `var x: i64; x = f();` is fine. Names beginning with `_` are exempt, and destructuring declarations plus `for`/`for-in` bindings have no attribute position. `main`, test functions, trait methods, imported module internals, and trusted standard-library sources are not checked. `@unused` emits no code. Imported declarations that are not referenced are pruned before Assembly generation.

Raw pointer *operations* are gated the same way. Dereferencing a raw pointer (`*pointer`) and indexing one (`pointer[i]`) are allowed only inside a function marked `@unsafe`; safe code can still create, store, pass, compare, and null-check raw pointers:

```protea
fn peek_safe(pointer: *i64) -> bool { pointer != null }  // fine: no dereference

@unsafe
fn load(pointer: *i64) -> i64 { *pointer }               // explicit boundary
```

Every `extern "C" fn` declaration and every function declared inside an `use "x.asm" { ... }` block is treated as `unsafe` automatically: the compiler cannot inspect a foreign body, so calling one requires the caller to be marked `@unsafe`. Standard-library manifest functions that combine a raw pointer with a caller-supplied length are marked `unsafe` explicitly; calling them also requires a `@unsafe` caller. Standard-library source modules are trusted and do not need the attribute. The raw operations are still unchecked after the null guard described in section 13: the attribute makes the boundary visible, it does not make the access safe. Treat every raw dereference, raw index, and imported assembly call as an unsafe boundary. See [`unsafe.md`](unsafe.md) for the complete boundary rules.

### Loop call minimization

At `-O3`, Protea hoists the read-only dynamic-array methods `len()` and `capacity()` out of a loop when their receiver is not modified or address-taken in the loop. Mutating Array methods (`push`, `set`, `pop`, `insert`, `remove`, `clear`, `sort`, and `free`) invalidate this optimization for that owner. Range and fixed-array iteration are lowered without per-iteration runtime helper calls; dynamic-array `for-in` caches its length before entering the loop. Assembly regression tests inspect backward branches and count static `CALL` sites so that a newly introduced helper call in a hot loop is detected.

## 6.1. `std::arena`

Import with `use std::arena;` for an explicit Linux x86-64 bump arena. `arena::new` takes its capacity from a shared 64 MiB static pool and serves aligned raw-pointer slices from it until reset or rewind; `arena::free` returns a slice to the pool when it is the most recent allocation and is a no-op otherwise, because a bump allocator cannot move later live slices. Free in reverse allocation order so a loop can reuse the space.

| Function | Signature | Description |
|---|---|---|
| `arena::new(capacity)` | `i64 -> *u8` | Reserve an arena mapping; `null` on failure |
| `arena::alloc(arena, size, alignment)` | `(*u8, i64, i64) -> *u8` | Allocate aligned raw storage; `null` on invalid size/alignment/capacity |
| `arena::mark(arena)` | `(*u8) -> i64` | Return the current bump offset, or `-1` for `null` |
| `arena::rewind(arena, mark)` | `(*u8, i64) -> bool` | Rewind to a prior valid offset |
| `arena::reset(arena)` | `(*u8) -> void` | Release all allocations while retaining the mapping |
| `arena::used(arena)` | `(*u8) -> i64` | Return bytes consumed |
| `arena::remaining(arena)` | `(*u8) -> i64` | Return bytes still available |
| `arena::contains(arena, pointer)` | `(*u8, *u8) -> bool` | Check whether a pointer lies in the used region |
| `arena::free(arena)` | `(*u8) -> void` | Release the slice when it is the most recent allocation |

This is a low-level custom allocator, not a safe owner. Individual allocations are raw pointers and do not receive automatic drops; call `arena::free` exactly once, preferably from a `Drop`-managed wrapper. The standard dynamic-array runtime does not select or use an arena automatically.

## 7. `std::time`

Import with `use std::time;`.

| Function | Signature | Description |
|---|---|---|
| `time::now_ns()` | `() -> (i64, error?)` | Monotonic clock in nanoseconds; use for elapsed durations |
| `time::unix_ns()` | `() -> (i64, error?)` | Realtime clock: nanoseconds since the Unix epoch |
| `time::thread_ns()` | `() -> (i64, error?)` | CPU time consumed by the calling thread, in nanoseconds |
| `time::print_utc()` | `() -> (i64, error?)` | Writes the current UTC time as `HH:MM:SS UTC` |

Each operation returns its value and an error. Check the error before using the value. Use `now_ns` rather than `unix_ns` for elapsed-time measurements because the wall clock can be adjusted.

```protea
use std::time;
use std::io;

fn main() -> error? {
    var start: i64;
    var finish: i64;
    var err: error?;
    start, err = time::now_ns();
    if err != null { ret err; }
    finish, err = time::now_ns();
    if err != null { ret err; }
    io::println("elapsed ns: ", finish - start);
    // A trailing null error return is implicit.
}
```

## 7.1. `std::net`

Import with `use std::net;`. Sockets are raw Linux file descriptors of type
`i64`; they are not owned by the compiler, so each successful `listen`/`accept`
must be released with `close` exactly once.

| Function | Signature / behavior |
|---|---|
| `net::listen(port)` | `i64 -> (fd, error?)`; IPv4 listener on `0.0.0.0:port`, backlog 1024, `SO_REUSEADDR` + `SO_REUSEPORT` |
| `net::accept(listener)` | `i64 -> (fd, error?)`; blocks, retries `EINTR` |
| `net::recv(connection, buffer, length)` | `(i64, *u8, i64) -> (bytes_read, error?)`; 0 at end of stream |
| `net::recv_slice(connection, buffer)` | `(i64, &mut [u8]) -> (bytes_read, error?)`; receives at most the slice length |
| `net::send(connection, text)` | `(i64, &str) -> (bytes_written, error?)`; writes the whole slice |
| `net::send_bytes(connection, buffer, length)` | `(i64, *u8, i64) -> (bytes_written, error?)`; writes `length` bytes from a raw buffer |
| `net::send_slice(connection, buffer)` | `(i64, &[u8]) -> (bytes_written, error?)`; writes the whole view |
| `net::poll_fds(fds, count, timeout_ms, ready)` | `(*i64, i64, i64, *u8) -> (ready_count, error?)`; writes ready indices as `u8`; a negative timeout blocks |
| `net::set_nodelay(connection)` | `i64 -> bool`; disables Nagle's algorithm |
| `net::close(connection)` | `i64 -> void` |
| `net::shutdown(connection)` | `i64 -> void`; `SHUT_RDWR` |
| `net::udp_bind(port)` | `i64 -> (fd, error?)`; IPv4 UDP socket bound to `0.0.0.0:port` |
| `net::udp_send(socket, ip, port, text)` | `(i64, i64, i64, &str) -> (bytes, error?)`; `ip` is IPv4 in host byte order |
| `net::udp_recv(socket, buffer, length)` | `(i64, *u8, i64) -> (bytes, error?)` |
| `net::udp6_bind(port)` | `i64 -> (fd, error?)`; IPv6 UDP socket bound to `::port` |
| `net::udp6_send(socket, ip, port, text)` | `(i64, *u8, i64, &str) -> (bytes, error?)`; `ip` points to 16 bytes |
| `net::udp6_recv(socket, buffer, length)` | `(i64, *u8, i64) -> (bytes, error?)` |

`poll_fds` watches 1 to 256 descriptors. Indices with pending input or hangup
are written to `ready` in descriptor order. Negative descriptors are ignored by
`poll`, so an unused array slot can be marked `-1`.

## 7.1b. `std::dns`

Import with `use std::dns;`. DNS A-record lookup over UDP.

| Function | Signature / behavior |
|---|---|
| `dns::resolve(host)` | `&str -> (i64, error?)`; returns an IPv4 address in host byte order |

## 7.2. `std::http`

Import with `use std::http;`.

| Function | Signature / behavior |
|---|---|
| `http::serve(port, handler)` | `(i64, fn(String, String, String, String) -> String) -> (i64, error?)`; calls `handler(method, path, query, body)` per request |
| `http::serve_routes(port, routes)` | `(i64, &str) -> (i64, error?)`; serves a routing table, `404` for unmatched requests |
| `http::query_value(query, name)` | `(&str, &str) -> String`; decoded value of `name` in a raw query string, empty when absent |
| `http::decode_query(query)` | `(&str) -> String`; percent- and `+`-decode a whole query string |
| `http::match_path(pattern, path)` | `(&str, &str) -> bool`; `:name` matches one segment, `*name` the rest of the path |
| `http::path_param(pattern, path, name)` | `(&str, &str, &str) -> String`; owned capture text, empty when unmatched |
| `http::serve_connection(connection, response_text)` | `(i64, &str) -> void`; serves one accepted connection to EOF |
| `http::res(body)` | `(&str) -> String`; complete HTTP/1.1 200 response with `Content-Length` |
| `http::res(status, body)` | `(i64, &str) -> String`; complete response with the given status code |

`serve_routes` parses a newline-separated routing table once and prebuilds one
response per route. Each line is `METHOD SP /path SP body`, where the body runs
to the end of the line; blank lines and lines starting with `#` are ignored.
Per request it parses the request line and compares the method and path, cutting
the target at `?` so query strings do not affect matching. Unmatched requests
get `404 Not Found`. At most 16 routes are kept, with 16 method bytes, 128 path
bytes, and 1024 response bytes per route; larger routes are skipped. Request
header fields and bodies are not interpreted, and pipelined requests in one read
are not split.

`serve` parses the request line, collects the body, and calls
`handler(method, path, query, body)`. The four arguments are owned `String`
values, so the handler inspects them with `.as_str()`; four `&str` arguments
are not possible because they would need eight argument registers. `path` is
the target cut at `?`, `query` is the still-encoded query string (empty when
the target has none), and `body` is the collected request body (empty when the
request has none). The handler returns the complete response text, so it can
inspect the request and compute any body or status with `res(body)` or
`res(status, body)`; returning an empty string closes the connection.
`query_value(body, name)` reads an `application/x-www-form-urlencoded` form
field from the collected body.

`query_value(query, name)` splits the raw query on `&` and then at the first
`=` before decoding, so `%26` and `%3D` inside a value stay part of the value;
it returns that decoded value, or an empty string when the name is absent.
`decode_query(query)` decodes a whole string (`+` to space, `%XX` to bytes,
invalid escapes literal, UTF-8 preserved); because it decodes separators too,
the result cannot be split reliably, so use `query_value` for individual
parameters. The handler runs in the server thread and shares the same
62-connection poll loop and request-size limit.

`serve` and `serve_routes` accept any method token: `GET`, `HEAD`,
`POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`, and others are matched verbatim
against the route or passed to the handler, so matching is case-sensitive.
`serve` collects bodies: a `Content-Length` body is read into the body
buffer, and a `Transfer-Encoding: chunked` body is decoded with validation of
chunk sizes, extensions, trailers, and the final empty chunk. Bodies up to 8192
bytes are passed to the handler; a larger declared or decoded body gets
`413 Payload Too Large` and the connection is closed, and malformed chunk
framing also closes it. A declared length that overflows `i64`, repeats with a
different value, carries trailing junk, or appears together with
`Transfer-Encoding` makes the request unacceptable instead of being parsed.
Requests without a body, and requests whose body was fully read, keep the
connection alive. `serve_routes` still does not expose
bodies: a `Content-Length` body is not read, so that connection is
closed after the response because the unread body would otherwise be parsed as
the next request, while a chunked body is discarded incrementally so that
connection stays usable for the next request.

Because listeners set `SO_REUSEPORT`, running one process per CPU scales a
deployment across cores.

## 7.3. `std::json`

Import with `use std::json;`. The module validates JSON documents and reads
fields from a top-level object; it does not build a generic value tree, because
the language has no sum types or dynamic arrays of structs yet.

| Function | Signature / behavior |
|---|---|
| `json::valid(text)` | `(&str) -> bool`; exactly one JSON value, surrounding whitespace allowed, trailing content rejected |
| `json::field_status(document, key)` | `(&str, &str) -> i64`; `0` present, `-1` absent, `-2` invalid object |
| `json::string_span(text, start, end)` | `(&str, i64, i64) -> String`; decodes a quoted string token |
| `json::has_key(document, key)` | `(&str, &str) -> bool`; key present in the top-level object |
| `json::value<T>(document, key)` / `json::at<T>(document, path)` | `T` is `i64`, `f64`, `bool`, or `String`; rewritten at compile time to the matching typed reader, with no run-time cast |
| `json::push<T>(output, value)` | `T` is `i64`, `u64`, `f32`, `f64`, or `bool`; rewritten to the matching `push_*` writer |
| `json::string_value(document, key)` | `(&str, &str) -> String`; decoded string, empty when absent or not a string |
| `json::i64_value(document, key)` | `(&str, &str) -> (i64, error?)`; integer syntax only |
| `json::f64_value(document, key)` | `(&str, &str) -> (f64, error?)`; integer, fraction, and exponent syntax |
| `json::bool_value(document, key)` | `(&str, &str) -> (bool, error?)`; only `true` and `false` |
| `json::raw_value(document, key)` | `(&str, &str) -> String`; raw JSON text of the field, empty when absent |
| `json::has_path(document, path)` | `(&str, &str) -> bool`; dotted path into nested objects and arrays |
| `json::string_at(document, path)` | `(&str, &str) -> String`; decoded string at a dotted path |
| `json::i64_at(document, path)` | `(&str, &str) -> (i64, error?)`; integer at a dotted path |
| `json::f64_at(document, path)` | `(&str, &str) -> (f64, error?)`; floating-point value at a dotted path |
| `json::bool_at(document, path)` | `(&str, &str) -> (bool, error?)`; boolean at a dotted path |
| `json::raw_at(document, path)` | `(&str, &str) -> String`; raw JSON text at a dotted path |
| `json::array_length(document, path)` | `(&str, &str) -> (i64, error?)`; number of elements in the array at a path |
| `json::parse(document)` | `(&str) -> Parsed`; indexes every value once, `ok` is false for an invalid document |
| `json::valid_handle(parsed)` | `(&Parsed) -> bool`; whether the document indexed |
| `json::node_count(parsed)` | `(&Parsed) -> i64`; values in the index |
| `json::has_in(parsed, path)` | `(&Parsed, &str) -> bool`; path resolves |
| `json::raw_in(parsed, path)` | `(&Parsed, &str) -> String`; raw JSON text at a path |
| `json::str_in(parsed, path)` | `(&Parsed, &str) -> String`; decoded string at a path |
| `json::i64_in(parsed, path)` | `(&Parsed, &str) -> (i64, error?)` |
| `json::u64_in(parsed, path)` | `(&Parsed, &str) -> (u64, error?)` |
| `json::f64_in(parsed, path)` | `(&Parsed, &str) -> (f64, error?)` |
| `json::bool_in(parsed, path)` | `(&Parsed, &str) -> (bool, error?)` |
| `json::len_in(parsed, path)` | `(&Parsed, &str) -> (i64, error?)`; elements of the array or members of the object at a path |
| `json::release(&mut parsed)` | frees the index; the borrowed document is untouched |
| `json::escape(text)` | `(&str) -> String`; escape for a JSON string body, without quotes |
| `json::quote(text)` | `(&str) -> String`; complete quoted JSON string literal |

`valid` accepts objects, arrays, strings, numbers, `true`, `false`, and `null`,
checks the JSON number grammar (including the leading-zero rule) and escape
sequences, and limits object/array nesting to 64 levels. Every accessor
validates the whole document first, so malformed input never produces partial
values. Field accessors read the top-level object; the `*_at` variants take a
dot-separated path such as `user.name` or `items.0`, where numeric segments
index arrays and other segments index object members. An empty path addresses
the whole document. `i64` conversion reports an error when the number does not
fit. `array_length` counts the elements of an array reached by a path. Strings
decode
`\n`, `\t`, `\"`, `\\`, `\/`, `\b`, `\f`, `\r`, and `\uXXXX`; surrogate pairs
are combined into one code point and a lone surrogate becomes U+FFFD. The
module is implemented in Protea source (`stdlib/std/json/json.p`) and has no runtime
dependencies beyond `std::string`.

### Index once, read many

Every accessor above validates the document and walks it from the root, so
reading six fields of one document scans it six times. `json::parse` builds an
index in one pass -- one record per value holding its span and the chain of its
children -- and the `*_in` accessors resolve a dotted path against that index,
touching the text only to decode the value they return:

```protea
var doc: Parsed = json::parse(body);        // one pass, validates too
if !json::valid_handle(&doc) {
    ret error("bad JSON");
}
let (age, age_error) = json::i64_in(&doc, "user.age");
let name: String = json::str_in(&doc, "user.name");
let roles: i64 = json::len_in(&doc, "user.roles")?;
json::release(&mut doc);
```

`Parsed` is a POD handle (plain pointers into an arena block), the same shape
`Regex` and `HashSet` use, because a struct with Drop-managed fields cannot be
passed or returned by value. It borrows the document, so the text must outlive
the handle, and `release` frees only the index. An invalid document indexes to
nothing: `valid_handle` is false and every `*_in` answers "missing" rather than
reading garbage. Paths are the same dotted form as the `*_at` variants, an empty
path addresses the whole document, and object keys are matched after decoding
their escapes. On `benchmarks/json` (a 273-byte document, six reads per round)
the indexed reads are 8.8x faster than the re-parsing accessors (19 ms against
169 ms for 20 000 rounds) after one 3.1 us index build.

## 7.4. `std::os`

Import with `use std::os;`. The public module is written in Protea and wraps
the Linux x86-64 syscalls in `std::os_native`; no libc is required. Functions
that read a string return an empty `String` when the value is unavailable, so
check `.byte_len()` when empty is meaningful.

| Function | Signature / behavior |
|---|---|
| `os::getpid()` | `() -> i64`; process ID |
| `os::getppid()` | `() -> i64`; parent process ID |
| `os::getcwd()` | `() -> String`; current working directory, empty on failure |
| `os::chdir(path)` | `(&str) -> error?`; changes the working directory |
| `os::sysname()` | `() -> String`; `uname` system name (for example `Linux`) |
| `os::hostname()` | `() -> String`; `uname` node name |
| `os::kernel_release()` | `() -> String`; kernel release |
| `os::kernel_version()` | `() -> String`; kernel build version |
| `os::machine()` | `() -> String`; hardware architecture (for example `x86_64`) |
| `os::domainname()` | `() -> String`; NIS/domain name, often empty |
| `os::getenv(name)` | `(&str) -> String`; environment value, empty when unset or unreadable |
| `os::home_dir()` | `() -> String`; `HOME` |
| `os::temp_dir()` | `() -> String`; `TMPDIR`, or `/tmp` when unset |
| `os::platform()` | `() -> &str`; `"linux"` |
| `os::arch()` | `() -> &str`; `"x86_64"` |
| `os::exit(status)` | `(i64) -> void`; terminates the process immediately |

`getenv` reads a snapshot of `/proc/self/environ` into a 32768-byte buffer and
matches NUL-separated `NAME=VALUE` entries. If the environment does not fit,
the call returns an empty string rather than a partial value. Paths passed to
`chdir` are limited to 4095 bytes so they can be NUL-terminated in the fixed
buffer. The uname fields are read with one `uname(2)` call per query.

## 7.5. `std::fs`

Import with `use std::fs;`. The public module is written in Protea and wraps
the Linux x86-64 syscalls in `std::fs_native`; no libc is required.

| Function | Signature / behavior |
|---|---|
| `fs::mkdir(path)` | `(&str) -> error?`; creates a directory with mode `0755` |
| `fs::create(path)` | `(&str) -> error?`; creates or truncates a regular file with mode `0644` |
| `fs::remove(path)` | `(&str) -> error?`; deletes a file (not a directory) |
| `fs::rmdir(path)` | `(&str) -> error?`; removes an empty directory |
| `fs::rename(from, to)` | `(&str, &str) -> error?`; renames or moves an entry |
| `fs::exists(path)` | `(&str) -> bool`; false when the path cannot be inspected |
| `fs::is_file(path)` | `(&str) -> bool`; true for regular files |
| `fs::is_dir(path)` | `(&str) -> bool`; true for directories |
| `fs::size(path)` | `(&str) -> (i64, error?)`; `st_size` in bytes |
| `fs::read_dir(path)` | `(&str) -> String`; entry names joined by `\n` |

`read_dir` omits `.` and `..`, appends no trailing newline, returns bare entry
names (not joined with the parent path), and returns an empty string when the
directory cannot be opened. `exists`, `is_file`, `is_dir`, and `size` follow
symbolic links through `newfstatat(AT_FDCWD, path, ..., 0)`. Paths are limited
to 4095 bytes. Permission, ownership, timestamp, and symlink metadata are not
exposed yet, and `read_dir` does not report an error separately from an empty
directory.

## 7.6. `std::mem`

Import with `use std::mem;`. These helpers operate on borrowed values or
dynamic arrays and do not allocate:

| Function | Signature | Description |
|---|---|---|
| `mem::swap<T>(left, right)` | `(&mut T, &mut T) -> void` | Exchange two values; `T` is explicit or inferred |
| `mem::replace<T>(target, value)` | `(&mut T, T) -> T` | Store a new value and return the previous one |
| `mem::take<T>(target)` | `(&mut T) -> T` | Replace with zero and return the previous value; numeric `T` only |
| `mem::fill<T>(values, value)` | `(&mut T[], T) -> void` | Fill every live element |
| `mem::copy<T>(destination, source)` | `(&mut T[], &T[]) -> bool` | Copy `source` into a destination with enough live length |
| `mem::fill_slice(values, value)` | `(&mut [u8], u8) -> void` | Fill a slice view |
| `mem::copy_slice(destination, source)` | `(&mut [u8], &[u8]) -> bool` | Copy between views with a destination-length check |

The array helpers derive their count from `len(*values)`, not from a
caller-supplied pointer/count pair. `copy<T>` returns false instead of writing
past the destination length.

## 7.7. `std::buffer`

Import with `use std::buffer;`. This module provides both dynamic-array and
slice wrappers over the raw pointer/length APIs in `std::net` and `std::io`.
A dynamic array and a slice already carry their length, so the wrapper cannot
be given a count larger than the allocation.

| Function | Signature | Description |
|---|---|---|
| `buffer::recv(connection, bytes)` | `(i64, &mut u8[]) -> (i64, error?)` | Receive at most the array's live length |
| `buffer::send(connection, bytes)` | `(i64, &u8[]) -> (i64, error?)` | Send the array's live bytes |
| `buffer::write_file(path, bytes)` | `(&str, &u8[]) -> (i64, error?)` | Write the array's live bytes to a file |
| `buffer::recv_slice(connection, bytes)` | `(i64, &mut [u8]) -> (i64, error?)` | Receive at most the view's count |
| `buffer::send_slice(connection, bytes)` | `(i64, &[u8]) -> (i64, error?)` | Send the view's bytes |
| `buffer::write_file_slice(path, bytes)` | `(&str, &[u8]) -> (i64, error?)` | Write the view's bytes to a file |
| `buffer::poll_fds(fds, ready, timeout_ms)` | `(&mut i64[], &mut u8[], i64) -> (i64, error?)` | Validate lengths, then poll descriptors |

An empty receive buffer returns an error instead of passing a zero length to
`net::recv`; an empty send/write is a successful zero-byte operation.

## 7.8. `std::map`

Import with `use std::map;`. A map has its own `Map` type: a binding, a
parameter or a return value says "map" instead of the very general `String`.
The text is a canonical JSON object in a buffer the map owns, so `Map::as_str`
is readable by `std::json` directly, and map operations address top-level keys
literally (dots included), while the `*_at` functions use `std::json`'s dotted
paths.

Keys are always text (`&str`). There is no key type parameter and no numeric,
float, `char`, struct or function key: each key has one unambiguous spelling,
and `1`, `1.0` and `"1"` are not silently aliases. Convert the value yourself
with `to_string` (or `map::escape_path_segment` for dotted paths) and pass the
text.

| Function | Signature / behavior |
|---|---|
| `map::new()` | `() -> Map`; empty dynamic map |
| `map::new_static(capacity)` | `(i64) -> Map`; pre-sized map for `try_set_*` |
| `map::from_literal(text)` | `(&str) -> Map`; owned copy of a literal's text, no validation |
| `map::from_json(out, text)` | `(&mut Map, &str) -> error?`; replace `out` |
| `map::is_map(text)` | `(&str) -> bool`; true for a valid JSON object |
| `map::to_json(map)` / `as_str(map)` | `(&Map) -> &str`; the map text itself |
| `map::free(map)` | `(&mut Map) -> void`; release the arena block |
| `map::len(map)` | `(&Map) -> i64`; top-level member count |
| `map::has(map, key)` / `has_path(map, path)` | `(&Map, &str) -> bool` |
| `map::escape_path_segment(segment)` | `(&str) -> String`; escape `.` and `\\` for a dotted path |
| `map::keys_json(map)` | `(&Map) -> String`; JSON array in insertion order |
| `map::at(map, key)` | `(&str, &str) -> &str`; borrowed raw JSON text of a member |
| `map::at_index(array, index)` | `(&str, i64) -> &str`; borrowed raw JSON element |
| `map::get_raw` / `get_str` / `get_i64` / `get_f64` / `get_bool` | top-level readers; typed readers return `(T, error?)` |
| `map::get<T>(map, key)` | generic spelling for `get_i64`, `get_f64`, `get_bool` (`(T, error?)`) and `get_str` (a `String`, empty when absent); `T` is `i64`, `f64`, `bool` or `String` |
| `map::get_*_at` | dotted-path readers |
| `map::set_raw(map, key, raw)` | `(&mut Map, &str, &str) -> error?`; valid JSON value, duplicate-free at any depth |
| `map::set<T>` / `set_raw` / `set_null` | generic, raw and null dynamic writers |
| `map::add_null` / `try_add_null` | idempotent one-scan insert of a `null` member |
| `map::merge_nulls(target, other)` / `retain_nulls` | `(&mut Map, &Map)`; hash-indexed set union / intersection, O(n+m) expected |
| `map::try_set<T>` / `try_set_raw` / `try_set_null` | fixed-capacity writers; never reallocate |
| `map::remove(map, key)` / `clear(map)` | `(&mut Map, ...)`; delete a member / remove all members |

A map literal initializes a declaration and needs no function call. It is also
an expression, so an array literal can hold documents directly and its elements
read members by key:

```
var person: Map = {name: "ada", age: 36, developer: true};
var id: i64 = 7;
io::println(person["name"]);
map::free(&mut person);
```

A map literal is an expression, so it can be passed as an argument
(`fn count(m: Map) -> i64` and `count({a: 1})`), but it cannot be stored in an
array: arrays of named-field types are not supported yet, and `Map` is a
named-field type. Use one binding per map and `set_raw`/`json` for nested
arrays of objects.

Keys may be identifiers or quoted strings (`{"two words": 1}`). When every
value is a constant -- a string, integer, fraction, `true`/`false` or `null`,
optionally negated -- the compiler renders the whole object to one compact JSON
text and lowers the declaration to `map::from_literal(text)`: one allocation and
one copy, with none of the per-member validation a `set` call performs. A
literal that mentions a runtime value falls back to `map::new()` plus one
`map::set` per member, which is O(n^2) in bytes scanned. Either way the result
is an ordinary map, and `{}` is the empty map. That fallback needs a statement
sequence, so a literal used as an expression (`[{id: id}]` or a function
argument) requires constant values and rejects a runtime value at compile time.
Nested objects and arrays are written with `set_raw`, not inside a literal.

Maps also support bracket access. `person["name"]` returns the raw JSON text of
the member as a borrowed `&str` (`"ada"`, `36`, `true`, `[...]`); it allocates
nothing and slices the existing document. Chaining reads inside nested values:
`person["items"][0]["id"]` indexes the JSON array and then the object element.
`m["missing"]` and out-of-range array positions return `""`.

A map-typed binding created by a literal or constructor can also index an array
directly, as in `map::keys_json(m)[0]` when the text is itself a JSON array.
Only a `Map`, a map-typed `String`, or an existing JSON view takes that path: an ordinary
`String` is text, so `s[0]` is its first code point as a `char` (Python-style)
and `s[a:b]` is a text slice. `at` and `at_index` are the backing functions and
can be called directly.

Ambiguity and safety. `from_json` rejects duplicate keys in every object, at
any depth, comparing decoded keys so `"a"` and `"\u0061"` collide; `set_raw`
applies the same check to object and array values, while scalar values skip it
so the common `set` path keeps its cost. `from_literal` remains the compiler's
unchecked entry point: it accepts any text, including duplicate keys or
malformed JSON, and readers only validate what they need, so
`from_literal("[\"x\"")` can read `"x"` through `at_index` while `len` reports
0; use `from_json` for external text.

Dots separate path segments. `\.` reads a literal dot and `\\` a literal
backslash, so a top-level key `a.b` is `get_i64_at(m, "a\\.b")` while `a.b`
still addresses the nested member. `map::escape_path_segment` escapes a
segment built from untrusted text (`a.b` becomes `a\.b`); concatenating raw
segments can still address nested members, so escape each one.

`m["key"]` returns a borrowed `&str` view and the compiler records it as a
loan of `m`: `map::set`, `clear`, `free`, or any other mutation of `m` is
rejected while the view is still used. Once the view's last use has passed,
the loan ends and mutation is allowed again. The same tracking covers `&str`
views produced by `s.as_str()`, `s.strip_prefix(...)`, `s.as_ref()` and other
`&str`-returning calls whose text argument is a local, so freeing or mutating
that owner is rejected too. The check is compile-time only and adds no runtime
cost. The remaining known gap is invalid UTF-8: the validator accepts invalid
byte sequences inside strings, so a `String` built from arbitrary bytes can
produce JSON that other parsers reject.

New keys append in place. A persistent open-addressing index over the
top-level members stores each key and value span, so lookup and insertion are
O(1) expected and a replacement finds its value without scanning. Replacement
still shifts the text tail (O(n) bytes, not a full rescan or revalidation), and
the index updates its offsets in O(1) at the front or back (live entries form a
linked list in text order); a middle edit walks the cheaper live side. Removal
is lazy: it unlinks the member and zeroes its bytes and separator comma without
moving the tail. A later read that needs the document (`as_str`, `get_raw`,
`keys_json`, `json::*`) compacts those holes in one pass into a fresh arena
block, so outstanding `&str` views stay valid, and marks the index for rebuild.
Insertion order and the compact spelling are kept. The index is rebuilt from
the text after `from_json`, and on the first lookup or mutation after
`from_literal`; any read falls back to the validating linear scan when the
index is unavailable (escaped keys included), so the JSON-document contract is
unchanged. Use `std::dict` when you need
O(1) set/get/remove with string values, or `std::hashmap` for `i64` values,
and no JSON text.

Values. `map::set`/`try_set` accept any value whose type implements `ToJson`:
the scalar types, `&str`, and any named-field type with a `pub class T: ToJson`
implementation (the implementation decides the JSON spelling). A map itself
implements `ToJson`, so it nests without re-encoding. A function value is
rejected at compile time ("no method 'to_json_value' for fn(...)"), because a
function pointer has no JSON representation; keep callbacks in a typed array or
struct field, not in a JSON map.

Lifetime. A `Map` owns its arena block and has no automatic destructor, so
release it once with `map::free`; copies of the handle alias the same text and
must not be freed twice. The compiler's borrow checker still treats a member
view (`m["key"]`) or `m.as_str()` as a loan of `m`, so freeing or mutating `m`
while the view is used is a compile error.

`is_map` accepts raw text and is unchanged by the type change. Use it when
importing external text, and `from_json` when an error value is wanted.

## 7.9. `std::set`

Import with `use std::set;`. A set is a `std::map` whose members are stored as
`null` values, so it is a JSON object and `std::json` can inspect it. Members
keep insertion order; add/has/len are O(1) expected through the map index,
while union/intersection build a temporary hash index of decoded keys and run
in O(n+m) expected time (the JSON text still shifts on removal).

| Function | Signature / behavior |
|---|---|
| `set::new()` | `() -> Set`; empty dynamic set |
| `set::new_static(capacity)` | `(i64) -> Set`; pre-sized set for `try_add` |
| `set::parse(text)` | `(&str) -> Set`; validated copy, empty when invalid |
| `set::from_json(out, text)` | `(&mut Set, &str) -> error?`; replace `out` |
| `set::is_set(text)` | `(&str) -> bool` |
| `set::add(target, value)` / `try_add` | `(&mut Set, &str) -> error?`; idempotent |
| `set::has(target, value)` | `(&Set, &str) -> bool` |
| `set::remove(target, value)` | `(&mut Set, &str) -> error?`; error when absent |
| `set::len(target)` | `(&Set) -> i64` |
| `set::values_json(target)` | `(&Set) -> String`; JSON array in insertion order |
| `set::as_str(target)` | `(&Set) -> &str`; JSON object for `std::json` |
| `set::clear(target)` | `(&mut Set) -> void` |
| `set::union(target, other)` | `(&mut Set, &Set) -> error?`; adds every member of `other` |
| `set::intersection(target, other)` | `(&mut Set, &Set) -> error?`; keeps members present in both |
| `set::free(target)` | `(&mut Set) -> void`; release the map arena |

Members are text (`&str`), the same rule as `std::map`. Any JSON object is
accepted as a set; its values are ignored. `Set` is a distinct type backed by a
`Map`, and it owns an arena block, so release it with `set::free`.


## 7.10. `std::regex`

Import with `use std::regex;`. Byte-oriented regular expressions compiled to an
NFA and matched with epsilon closure. Matching is linear in the input for the
supported operators; a step limit guards pathological patterns.

`is_match` and `search` compile the pattern on every call. To match the same
pattern repeatedly, compile it once into a `Regex` handle: `matches` and `find`
then only simulate the automaton and allocate nothing. The handle owns the
matcher's scratch space in one arena block, so it must be released with `free`
and must not be used from two threads at once.

| Function | Signature / behavior |
|---|---|
| `regex::is_match(text, pattern)` | `(&str, &str) -> bool`; full-string match, compiles per call |
| `regex::search(text, pattern)` | `(&str, &str) -> bool`; unanchored substring search, compiles per call |
| `regex::empty()` | `() -> Regex`; a handle with no pattern |
| `regex::compile(target, pattern)` | `(&mut Regex, &str) -> error?`; builds the automaton once |
| `regex::matches(target, text)` | `(&Regex, &str) -> bool`; full-string match |
| `regex::find(target, text)` | `(&Regex, &str) -> bool`; unanchored substring search |
| `regex::free(target)` | `(&mut Regex)`; releases the arena block |
| `regex::literal(pattern)` | `(&str) -> Regex`; the cached handle behind `/pattern/` |

A `/pattern/` literal is shorthand for `regex::literal("pattern")`: it evaluates
to a `Regex` handle whose automaton is compiled on first evaluation and reused
afterwards, so a literal inside a loop parses nothing. The `std::regex` module
is imported automatically when a literal appears. Only `\/` is unescaped, so
every other backslash reaches the engine as written; a newline ends the
literal, and a `/` inside a character class does not close it. A `/` after a
value is still division, so `total / 2` and `total /= 2` are unchanged. Do not
`free` a literal handle: the storage belongs to the cache.

Supported syntax: `.`, `*`, `+`, `?`, `|`, `(` `)`, `[` `]`, `^`, `$`, and
escapes `\d`, `\w`, `\s` plus backslash escapes for metacharacters.


## 7.11. `std::hashset`

Import with `use std::hashset;`. A `HashSet` is an open-addressing hash table
backed by `std::arena`. Unlike `std::set`, the live representation is not a
JSON object: `add`, `has`, and `remove` are O(1) expected time and building n
members is O(n) expected time. Keys of up to 4 bytes are stored inline in the table; longer keys are copied into the set's arena. Iteration
follows table order, not insertion order. The handle owns raw memory and must
be released with `free`.

| Function | Signature / behavior |
|---|---|
| `hashset::new()` | `() -> HashSet`; empty dynamic set |
| `hashset::with_capacity(capacity)` | `(i64) -> HashSet`; sized for at least `capacity` members |
| `hashset::new_capacity(capacity)` | `(i64) -> HashSet`; rounded-up pre-sized set by slots |
| `hashset::reserve(target, additional)` | `(&mut HashSet, i64) -> error?`; reserve slots for more members |
| `hashset::add(target, value)` | `(&mut HashSet, &str) -> error?`; idempotent |
| `hashset::has(target, value)` | `(&HashSet, &str) -> bool` |
| `hashset::remove(target, value)` | `(&mut HashSet, &str) -> error?`; error when absent |
| `hashset::len(target)` / `slot_count(target)` | `(&HashSet) -> i64`; members / allocated slots |
| `hashset::clear(target)` | `(&mut HashSet) -> void`; keeps the allocation |
| `hashset::values_json(target)` | `(&HashSet) -> String`; JSON array in table order |
| `hashset::to_json(target)` | `(&HashSet) -> String`; JSON object with `null` values |
| `hashset::from_json(out, text)` | `(&mut HashSet, &str) -> error?`; replace from any JSON object |
| `hashset::parse(text)` | `(&str) -> HashSet`; empty when invalid |
| `hashset::union(target, other)` | `(&mut HashSet, &HashSet) -> error?`; O(n+m) expected |
| `hashset::intersection(target, other)` | `(&mut HashSet, &HashSet) -> error?`; O(n+m) expected |
| `hashset::free(target)` | `(&mut HashSet) -> void`; release the arena |

Use `with_capacity` when the member count is known, or `reserve` before a
batch of inserts, to avoid rehashing; `new_capacity` takes slots directly.

Use `std::set` when the JSON object must be the live value, and `std::hashset`
when membership speed matters; `to_json`/`from_json` convert between them.

## 7.12. `std::hashmap`

Import with `use std::hashmap;`. A `HashMap` is an open-addressing table from
string keys to `i64` values, the in-memory counterpart of `std::map`. `set`,
`get`, `has` and `remove` are O(1) expected time and building n members is
O(n) expected time; keys are packed eight bytes per word into the map's own
arena, so an insertion never allocates per key. The handle owns raw memory and
must be released with `free`.

| Function | Signature / behavior |
|---|---|
| `hashmap::new()` | `() -> HashMap`; empty map, 8 slots |
| `hashmap::with_capacity(members)` | `(i64) -> HashMap`; sized for `members` before growth |
| `hashmap::new_capacity(slots)` | `(i64) -> HashMap`; rounded-up slot count directly |
| `hashmap::reserve(target, additional)` | `(&mut HashMap, i64) -> void`; room for more members |
| `hashmap::set(target, key, value)` | `(&mut HashMap, &str, i64) -> error?`; inserts or overwrites |
| `hashmap::get(target, key)` | `(&HashMap, &str) -> (i64, error?)`; error when absent |
| `hashmap::get_or(target, key, fallback)` | `(&HashMap, &str, i64) -> i64` |
| `hashmap::has(target, key)` | `(&HashMap, &str) -> bool` |
| `hashmap::remove(target, key)` | `(&mut HashMap, &str) -> error?`; error when absent |
| `hashmap::len(target)` / `capacity(target)` | `(&HashMap) -> i64`; members / slots |
| `hashmap::clear(target)` | `(&mut HashMap) -> void`; keeps the allocation |
| `hashmap::free(target)` | `(&mut HashMap) -> void`; release the arena |

Iteration order is the table's slot order, not insertion order, and there is no
slot iterator yet: read a member back with `get`, or keep the keys yourself.
`with_capacity`/`reserve` avoid rehashing but do not fault in pages; growth
rehashes into a fresh block and drops tombstones. `clear` empties the map
without releasing it, which is the way to reuse one table for the next batch.

The table lives in one block from the shared 64 MB arena pool (`std::arena`),
whose storage is not reclaimed until the process exits; a map that has to be
created and destroyed in a loop should call `clear` instead of `free` + `new`,
and very large tables (hundreds of thousands of members) can exhaust the pool.
`set` reports `hashmap: out of memory` instead of overrunning the arena.

Use `std::map` when the map itself must be a JSON document readable by
`std::json`, or when values are arbitrary JSON; use `std::hashmap` when the map
is an index of numbers, and `std::dict` when the values are strings.

## 7.13. `std::unicode`

Import with `use std::unicode;`. UTF-8 validation and code point helpers, plus
Unicode normalization (NFC, NFD, NFKC, NFKD) based on the Unicode Character
Database decomposition and combining-class data.

| Function | Signature / behavior |
|---|---|
| `unicode::is_valid(text)` | `(&str) -> bool` |
| `unicode::code_point_count(text)` | `(&str) -> i64` |
| `unicode::next_code_point(text, index)` | `(&str, i64) -> (i64, i64)` |
| `unicode::to_code_points(text)` | `(&str) -> u32[]` |
| `unicode::from_code_point(code_point)` | `(i64) -> String` |
| `unicode::normalize_nfd(text)` | `(&str) -> String` |
| `unicode::normalize_nfc(text)` | `(&str) -> String` |
| `unicode::normalize_nfkd(text)` | `(&str) -> String` |
| `unicode::normalize_nfkc(text)` | `(&str) -> String` |
| `unicode::normalize(text, form)` | `(&str, &str) -> String`; `form` is `"NFC"`, `"NFD"`, `"NFKC"`, or `"NFKD"` |

Normalization covers canonical and compatibility decompositions, canonical
combining-class reordering, and canonical composition.

## 7.14. `std::dict`

Import with `use std::dict;`. A `Dict` is an open-addressing table of string
keys to string values. Unlike `std::map`, whose live representation is a JSON
document, a `Dict` stores only the table: keys and values are packed into one
arena block owned by the dict, so an insertion touches one slot instead of
rewriting and validating the whole container.

| Function | Signature / behavior |
|---|---|
| `dict::new()` | `() -> Dict`; empty map, 8 slots |
| `dict::with_capacity(members)` | `(i64) -> Dict`; sized for `members` before growth |
| `dict::new_capacity(slots)` | `(i64) -> Dict`; rounded-up slot count directly |
| `dict::set(target, key, value)` | `(&mut Dict, &str, &str) -> error?`; inserts or overwrites |
| `dict::get_into(target, key, output)` | `(&Dict, &str, &mut String) -> error?`; clears `output`, then copies the value into it |
| `dict::get_or(target, key, fallback)` | `(&Dict, &str, &str) -> String`; owned copy, or `fallback` |
| `dict::has(target, key)` | `(&Dict, &str) -> bool` |
| `dict::len(target)` / `capacity(target)` | `(&Dict) -> i64`; members / slots |
| `dict::remove(target, key)` | `(&mut Dict, &str) -> error?`; error when absent |
| `dict::clear(target)` / `free(target)` | `(&mut Dict) -> void`; keep the allocation / release the handle |
| `dict::to_json(target)` | `(&Dict) -> String`; JSON object of strings, in table order |

The table is FNV-1a, linear probing and a 3/4 load factor; growth doubles the
slots and both byte regions, copying each member once. An update whose value
fits in the old value's bytes is written in place; a longer one is appended and
the slot repointed. `remove` marks a tombstone and leaves the bytes behind
until the next growth, `clear` or `free`, so a map that churns many distinct
keys should be rebuilt periodically. There is no `from_json` yet: load a
document with `std::map` or member by member. Iteration is table order, not
insertion order.

Reads copy the value out because a `(String, error?)` tuple return cannot
transfer an owned value; `get_into` exists so a loop can reuse one buffer and
allocate nothing per read. On the workload in `benchmarks/dict/RESULTS.md`
(1 000 members, `-O2`, pinned) a lookup costs 54 ns here and 38 736 ns through
`std::map`, whose cost is the document scan and validation; the equivalent C
table takes 12 ns and `HashMap<String, String>` with the same FNV hash 7 ns, the
difference being `memcpy`/`memcmp` and a borrowed return. Use `std::map` when
the map itself must stay a JSON document, and `std::hashmap` for `i64` values.

## 8. Concurrency APIs

The bundled concurrency modules use Linux x86-64 system calls. Direct `std::thread` and `std::async` spawning is **1:1**: each successful spawn creates one operating-system thread. `std::thread::task` provides a bounded queue and a fixed set of reusable native worker threads; it is not an M:N coroutine scheduler and does not provide work stealing or stackful task suspension.

### `std::thread`

Import with `use std::thread;`.

| Function | Signature | Description |
|---|---|---|
| `thread::spawn(task, argument)` | `(fn(i64) -> void, i64) -> *u8` | Start a thread with an integer argument |
| `thread::spawn_ptr(task, pointer)` | `(fn(*u8) -> void, *u8) -> *u8` | Start a thread with a raw-pointer argument |
| `thread::spawn_bytes(task, data, size)` | `(fn(*u8) -> void, *u8, i64) -> *u8` | Start a thread after copying `size` bytes of `data` (up to one page, 4096 bytes); the task receives a pointer to the copy, so the caller may drop or reuse the original immediately. Returns `null` for sizes above one page |
| `thread::join(handle)` | `(*u8) -> bool` | Wait for the thread and release its context; a second or stale join returns `false` |
| `thread::yield()` | `() -> void` | Yield the calling OS thread |
| `thread::spin_loop()` | `() -> void` | Emit the CPU `PAUSE` spin-loop hint without yielding the OS thread |
| `thread::sleep_ms(milliseconds)` | `(i64) -> bool` | Sleep for a nonnegative number of milliseconds |
| `thread::current_id()` | `() -> i64` | Return the Linux thread ID |
| `thread::pin_cpu(cpu_id)` | `(i64) -> bool` | Pin the calling thread to an allowed logical CPU ID |

A spawn can return `null` when the concurrency limit is reached or the operating system cannot create the thread. Check the handle and join every successful handle exactly once; a repeated or stale join returns `false`. Each spawned thread receives a fixed 1 MiB stack. CPU IDs are logical Linux CPU IDs, not indexes from zero through `num_cpus() - 1`. Call `pin_cpu` inside a worker to pin that worker.

`@thread_entry` declares a spawn-compatible entry point. It must be a free function with exactly one `i64` or `*u8` parameter and no return value; any other shape is a compile error. The annotation is checked entirely at compile time and emits exactly the same code as an ordinary `fn`, so it adds no runtime or assembly cost. `thread::spawn`, `thread::spawn_ptr`, and `thread::spawn_bytes` (and their `async::` aliases) require a directly named `@thread_entry` function; indirect function pointers keep the existing compatibility path. The parameter type still comes from the spawn API: `spawn` requires `i64`, while `spawn_ptr` and `spawn_bytes` require `*u8`.

### `std::thread::threads`

Import with `use std::thread::threads;`. The module exposes a move-only owning guard for a raw thread handle:

```protea
use std::thread;
use std::thread::threads;

@thread_entry
fn run(value: i64) { }

fn main() {
    var worker: Thread = Thread { handle: thread::spawn(run, 1) };
    if worker.handle == null { ret; }
    // `worker` joins at scope exit; `worker.join()` may be called earlier.
}
```

`Thread` has a public `handle: *u8` field and an inherent `join() -> bool`. It implements `Drop`, so it cannot be copied. The destructor calls `thread::join`; if the handle was already joined or is stale, the runtime returns `false` and the guard does not release it again. This is an owning wrapper, not a new scheduler.

### `std::thread::task`

Import with `use std::thread::task;`.

| Function | Signature | Description |
|---|---|---|
| `task::pool_new(workers, queue_capacity)` | `(i64, i64) -> *u8` | Create a pool with a fixed worker count and bounded queue; returns `null` on invalid sizes or worker creation failure |
| `task::pool_submit(pool, task, argument)` | `(*u8, fn(i64) -> void, i64) -> bool` | Enqueue an integer-argument task without blocking |
| `task::pool_submit_ptr(pool, task, pointer)` | `(*u8, fn(*u8) -> void, *u8) -> bool` | Enqueue a pointer-argument task without blocking |
| `task::pool_submit_batch(pool, task, argument, count)` | `(*u8, fn(i64) -> void, i64, i64) -> bool` | Atomically enqueue `count` copies of the same integer-argument task; rejects the whole batch if it does not fit |
| `task::pool_submit_ptr_batch(pool, task, pointer, count)` | `(*u8, fn(*u8) -> void, *u8, i64) -> bool` | Atomically enqueue `count` copies of the same pointer-argument task; rejects the whole batch if it does not fit |
| `task::pool_wait(pool)` | `(*u8) -> bool` | Wait until all accepted tasks have completed |
| `task::pool_free(pool)` | `(*u8) -> bool` | Stop accepting tasks, drain the queue, join workers and free the pool |

Import the owning guard with `use std::thread::task::owned;`. `owned::open(workers, queue_capacity)` returns a `TaskPool` with methods `is_open`, `submit`, `submit_ptr`, `wait` and `free`. `TaskPool` is move-only and runs `pool_free` at scope exit, and `free` clears the handle so the destructor never frees it twice. The raw `task::pool_*` functions stay available for batch submission.

The queue is bounded. Submission returns `false` when it is full or the pool is stopping; callers must apply backpressure or retry. `pool_wait` waits until the outstanding-task count reaches zero; coordinate producers before calling it if you need a batch barrier. `pool_free` drains queued work before joining workers. Do not concurrently destroy a pool while another thread submits to it or waits on it. The requested worker count must fit under the current `runtime::parallelism()` limit; pool workers count against that limit and each uses the existing 1 MiB native thread stack.

### `std::async`

Import with `use std::async;`. This module exposes `spawn(task, argument)`, `spawn_ptr(task, pointer)`, `await(handle)`, `yield()`, and `join_all(tasks)`. `async::await(handle)` is the join operation for a handle created by `async::spawn`. Despite the module name, this release implements the same 1:1 OS-thread model as `std::thread`; it is not a separate async executor or M:N runtime. `async fn` is rejected with `E0204`: this release has no futures or scheduler, so declare a plain `fn` and use `@thread_entry` plus a spawn API when you need another OS thread. `await` is only the join operation. `await handle` returns `bool`, does not require `use std::async;`, and returns `false` on a repeated or stale await. `thread fn` is not valid declaration syntax; use `@thread_entry fn`.

| Function | Signature | Description |
|---|---|---|
| `async::join_all(tasks)` | `(&i64[]) -> i64` | Join every handle in the slice and return how many joined successfully. Store each `*u8` handle as an `i64` (for example, `tasks.push(async::spawn(task, 1) as i64)`). Null handles are skipped. |

Import the channel-aware helper with `use std::async::select;`.

| Function | Signature | Description |
|---|---|---|
| `select::wait(first, second)` | `(*u8, *u8) -> (i64, i64)` | Poll two channels and return `(0, value)` or `(1, value)` for the first ready value, or `(-1, 0)` once both channels are closed and drained. It yields the calling thread while neither is ready. |

`join_all` and `select::wait` are convenience helpers over the 1:1 thread runtime; they do not add futures, cancellation, or a scheduler. `select::wait` polls with `channel::recv_try` and `thread::yield`, so it is suitable for small fan-in sets rather than large event loops.

### `std::thread::runtime`

Import with `use std::thread::runtime;`.

| Function | Signature | Description |
|---|---|---|
| `runtime::num_cpus()` | `() -> i64` | Number of logical CPUs available in the process affinity mask |
| `runtime::current_cpu()` | `() -> i64` | Current logical CPU, or `-1` on error |
| `runtime::maxprocs(maximum)` | `(i64) -> i64` | Query with `0`; set with a positive value; returns the prior limit |
| `runtime::parallelism()` | `() -> i64` | Query the current thread-spawn concurrency limit |
| `runtime::set_parallelism(maximum)` | `(i64) -> i64` | Set the concurrency limit and return its previous value |
| `runtime::num_cpu()` | `() -> i64` | Alias for `num_cpus()` |

The concurrency limit controls how many Protea child threads may be active, including `std::thread::task` pool workers. Excess direct spawns return `null`; they are not placed in a scheduler queue. The task pool has its own bounded queue and rejects submissions when that queue is full. A zero argument to `maxprocs` queries the current limit; set it with a positive value.

### `std::channel`

Import with `use std::channel;`. Channels are bounded, blocking queues of `i64` values.

| Function | Signature | Description |
|---|---|---|
| `channel::new(capacity)` | `(i64) -> *u8` | Create a bounded MPMC channel |
| `channel::mpsc_new(capacity)` | `(i64) -> *u8` | Create a bounded multi-producer/single-consumer channel; only one thread may receive from it |
| `channel::mpsc_send(channel, value)` | `(*u8, i64) -> bool` | MPSC send; blocks while full, returns false after close |
| `channel::mpsc_recv(channel)` | `(*u8) -> (i64, bool)` | MPSC receive; optimized for exactly one consumer and blocks while empty |
| `channel::spsc_new(capacity)` | `(i64) -> *u8` | Create a bounded ring for exactly one producer and one consumer; preserves the requested capacity and uses a lock-free fast path |
| `channel::spsc_send(channel, value)` | `(*u8, i64) -> bool` | SPSC send; blocks while full, returns false after close |
| `channel::spsc_try_send(channel, value)` | `(*u8, i64) -> bool` | Nonblocking SPSC send; returns false immediately when full or closed |
| `channel::spsc_send_batch(channel, values, count)` | `(*u8, *i64, i64) -> i64` | SPSC batch send from a valid raw slice; blocks as needed and returns accepted count |
| `channel::spsc_recv(channel)` | `(*u8) -> (i64, bool)` | SPSC receive; blocks while empty; bool indicates whether a value was received |
| `channel::spsc_try_recv(channel)` | `(*u8) -> (i64, bool)` | Nonblocking SPSC receive; returns `(0, false)` immediately when empty |
| `channel::spsc_recv_batch(channel, values, max_count)` | `(*u8, *i64, i64) -> i64` | SPSC batch receive into a valid raw destination slice; blocks while empty, then returns up to `max_count` |
| `channel::send(channel, value)` | `(*u8, i64) -> bool` | Send; blocks while full, returns false after close |
| `channel::send_batch(channel, values, count)` | `(*u8, *i64, i64) -> i64` | Copy values from a valid raw slice, blocking as needed; returns the accepted count and may be partial after close |
| `channel::recv(channel)` | `(*u8) -> (i64, bool)` | Receive; blocks while empty; bool indicates whether a value was received |
| `channel::recv_batch(channel, values, max_count)` | `(*u8, *i64, i64) -> i64` | Block while empty, then copy up to `max_count` queued values into a valid raw destination slice; returns the count, or zero after close and drain |
| `channel::send_try(channel, value)` | `(*u8, i64) -> bool` | Enqueue without waiting for space; `false` when the queue is full or closed |
| `channel::recv_try(channel)` | `(*u8) -> (i64, bool)` | Dequeue without waiting for data; `false` when the queue is empty or closed |
| `channel::set_park(channel, park)` | `(*u8, bool) -> void` | Park instead of spinning when the queue is empty or full (`true`), or restore the default spin budgets (`false`) |
| `channel::set_park_batch(channel, batch)` | `(*u8, i64) -> void` | Wake a parked receiver only after `batch` values are ready; `1` restores per-value wakes. Trades up to one park timeout (1 ms) of latency for one wake per batch instead of one per value on bulk streams |
| `channel::is_closed(channel)` | `(*u8) -> bool` | Whether `close` has been requested; accepted values are still delivered |
| `channel::close(channel)` | `(*u8) -> void` | Close and wake blocked senders/receivers |
| `channel::free(channel)` | `(*u8) -> void` | Release channel storage after all users have stopped |

Import the owning guard with `use std::channel::owned;`. `owned::open`, `owned::open_spsc` and `owned::open_mpsc` return a `Channel` with methods `is_open`, `send`, `try_send`, `recv`, `try_recv`, `close` and `free`. The method dispatches on the channel mode, so one type covers the three layouts. `Channel` is move-only and runs `free` at scope exit; an explicit `free` clears the handle, so the destructor never frees it twice. Use the raw `channel::*` functions when the per-operation mode branch matters or for the batch entry points.

Closing a channel does not discard values already queued: receivers can drain them, after which `recv` returns `available == false`. `channel::new` uses the lock-free MPMC layout: producers reserve ring positions with CAS on TAIL and consumers claim them with CAS on HEAD, coordinating through a cache-line-padded per-slot payload/sequence pair; the endpoint locks are entered only to register or wake a sleeping waiter. Physical ring capacity is a power of two and at least two slots, so a one-slot logical channel always has a spare physical slot that a claiming consumer has not recycled. At `-O2`/`-O3` the compiler inlines the uncontended generic send/receive fast path and falls back to the runtime for null, closed, full, empty, or a lost CAS. The specialized MPSC entry points stay in the runtime, where the single consumer releases a slot by publishing HEAD and does not rewrite the per-slot sequence; `channel::recv` on an MPSC handle uses that same single-consumer path. MPSC producers reserve bounded ring positions with CAS and publish per-slot sequence numbers; no global producer lock is held during ordinary publication. A producer preempted between reservation and publication can temporarily stall the single FIFO consumer. MPSC close blocks new reservations and waits for all pre-close reservations to publish before exposing the closed state. Do not free a channel while another thread can still access it.

### `std::atomic`

Import with `use std::atomic;`. These are sequentially consistent `i64`
operations over a caller-owned, naturally aligned `i64`:

| Function | Signature | Description |
|---|---|---|
| `atomic::load(pointer)` | `(*i64) -> i64` | Atomic load |
| `atomic::store(pointer, value)` | `(*i64, i64) -> void` | Atomic exchange-store |
| `atomic::compare_exchange(pointer, expected, desired)` | `(*i64, i64, i64) -> (bool, i64)` | CAS; returns success and the observed value |
| `atomic::fetch_add(pointer, value)` | `(*i64, i64) -> i64` | Add and return the previous value |
| `atomic::fetch_sub(pointer, value)` | `(*i64, i64) -> i64` | Subtract and return the previous value |
| `atomic::swap(pointer, value)` | `(*i64, i64) -> i64` | Exchange and return the previous value |

`std::atomic::AtomicI64` is a compiler-provided cell type with one field, `value: i64`. It
is layout-compatible with an `i64` and supports checked wrappers that take a
cell reference instead of a raw pointer:

| Function | Signature | Description |
|---|---|---|
| `atomic::load_cell(cell)` | `(&std::atomic::AtomicI64) -> i64` | Atomic load |
| `atomic::store_cell(cell, value)` | `(&mut std::atomic::AtomicI64, i64) -> void` | Atomic exchange-store |
| `atomic::compare_exchange_cell(cell, expected, desired)` | `(&mut std::atomic::AtomicI64, i64, i64) -> (bool, i64)` | CAS |
| `atomic::fetch_add_cell(cell, value)` | `(&mut std::atomic::AtomicI64, i64) -> i64` | Add and return previous |
| `atomic::fetch_sub_cell(cell, value)` | `(&mut std::atomic::AtomicI64, i64) -> i64` | Subtract and return previous |
| `atomic::swap_cell(cell, value)` | `(&mut std::atomic::AtomicI64, i64) -> i64` | Exchange and return previous |

`std::atomic::AtomicI64` also exposes the same operations as methods: `cell.load()`,
`cell.store(value)`, `cell.compare_exchange(expected, desired)`,
`cell.fetch_add(value)`, `cell.fetch_sub(value)`, and `cell.swap(value)`.
Methods borrow the cell automatically and use the same native symbols.

The underlying pointer functions remain available for foreign buffers. The
pointer must address valid storage that remains live while any thread can
access it. The implementation uses `lock xadd`, `lock cmpxchg`, and `xchg`; it
has no libc dependency and adds no runtime lock.

### `std::sync`

Import with `use std::sync;`. This module provides a futex-backed wait group for coordinating a known number of tasks.

| Function | Signature | Description |
|---|---|---|
| `sync::waitgroup_new()` | `() -> *u8` | Create a wait group |
| `sync::waitgroup_add(group, delta)` | `(*u8, i64) -> bool` | Add or subtract from the task count |
| `sync::waitgroup_done(group)` | `(*u8) -> bool` | Decrement the task count by one |
| `sync::waitgroup_wait(group)` | `(*u8) -> bool` | Block until the task count reaches zero |
| `sync::waitgroup_free(group)` | `(*u8) -> void` | Release storage after waiters/users have stopped |

Add the full task count before starting workers. Free the wait group only after `wait` has completed and no worker can access it.

### Type limits and special values

Limits describe a format, not arithmetic, so they hang off the type they
describe: `use std::f64;` then `f64::MAX`. Each format gets its own module —
`std::f64`, `std::f32`, `std::f16`, `std::i64`, `std::u64`, `std::i32`,
`std::u32`, `std::i16`, `std::u16`, `std::i8`, `std::u8` — and importing it
never shadows the type: `let x: f64 = f64::MAX;` needs no disambiguation.

A module constant must be a literal, and no literal spells a NaN or an
infinity, so the three specials are methods on the type whose body is the
`from_bits` intrinsic (the inliner collapses them into a constant load).

| Module | Constants | Methods |
|---|---|---|
| `std::f64` | `MAX`, `MIN`, `MIN_POS`, `MIN_NEG`, `EPSILON` | `nan()`, `inf()`, `neg_inf()` |
| `std::f32` | `MAX`, `MIN`, `MIN_POS`, `MIN_NEG`, `EPSILON` | `nan()`, `inf()`, `neg_inf()` |
| `std::f16` | `MAX`, `MIN`, `MIN_POS`, `MIN_NEG` | `nan()`, `inf()`, `neg_inf()` |
| `std::i64`, `i32`, `i16`, `i8` | `MAX`, `MIN` | — |
| `std::u64`, `u32`, `u16`, `u8` | `MAX` | — |

```protea
use std::f64;
use std::u32;

let largest: f64 = f64::MAX;
let missing: f64 = f64::nan();
let highest: u32 = u32::MAX;
```

`f16` is experimental: callers need `@experimental_f16`, as with any other use
of the type.

## 9. Scalar CPU intrinsics

The compiler provides `popcount`, `leading_zeros`, and `trailing_zeros` as `i64 -> i64` intrinsics, and `floor_f64`/`ceil_f64`/`trunc_f64` as `f64 -> f64` intrinsics. When the CPU supports the relevant instruction, the generated program can use POPCNT, LZCNT, TZCNT, or SSE4.1 ROUNDSD; otherwise it uses a portable fallback. The compiler's default `--cpu auto` mode performs runtime feature detection. `--cpu baseline` omits CPU probing and selects baseline x86-64 code paths.

## 10. SIMD intrinsics

SIMD intrinsics operate on four consecutive `i64` lanes through raw pointers. Each function has the signature:

```protea
fn operation(dst: *i64, lhs: *i64, rhs: *i64) -> void;
```

Available functions:

- AVX: `avx_and_i64x4`, `avx_or_i64x4`, `avx_xor_i64x4`.
- AVX2: `avx2_add_i64x4`, `avx2_sub_i64x4`, `avx2_and_i64x4`, `avx2_or_i64x4`, `avx2_xor_i64x4`, and `avx2_cmpeq_mask_i64x4` (returns a four-bit equality mask for four `i64` lanes).

Each pointer must address four valid consecutive `i64` elements. Unaligned loads/stores are used, so 32-byte alignment is not required. Exact in-place use (`dst == lhs` or `dst == rhs`) is supported; partially overlapping regions are not. AVX and AVX2 operations have scalar fallback implementations when the required CPU/OS support is unavailable. The AVX-only operations are bitwise operations on raw lane bits; they are not floating-point vector arithmetic.

```protea
fn main() {
    var left: i64[4] = [1, 2, 3, 4];
    var right: i64[4] = [10, 20, 30, 40];
    var output: i64[4] = [0, 0, 0, 0];
    avx2_add_i64x4(&raw output[0], &raw left[0], &raw right[0]);
}
```

## 11. Entry point and errors

The ordinary entry point is `fn main()`. To receive command-line arguments, declare `fn main(args: &str[])`; the slice includes the executable path at index `0`. To report an error to the process launcher, use `fn main() -> error?` or `fn main(args: &str[]) -> error?`. Returning `null` means success; a non-null error is printed to stderr and produces exit status 1.

Fallible functions can return two scalar results, for example `(i64, error?)`. Consume these with a two-destination assignment:

```protea
var value: i64;
var err: error?;
value, err = time::now_ns();
if err != null {
    return err;
}
```

Protea currently supports exactly two scalar return values in this pair form. If one result is `error` or `error?`, it must be the second result. A pair-return call must be consumed by a two-destination assignment or forwarded by a `return` statement.

## 12. Compiler command line

```bash
./proteac.py source.p -o program
```

| Option | Description |
|---|---|
| `-o`, `--output PATH` | Output executable path (default `a.out`) |
| `--emit-asm PATH` | Write generated NASM assembly to this path |
| `--check` | Parse, resolve imports, and type-check without assembling/linking |
| `--dump-ir` | Print typed Protea IR before assembly generation |
| `-O0` | Disable IR optimization passes |
| `-O1` | Basic optimization; default |
| `-O2` | Adds constant propagation, dead-store elimination, scalar CSE, and small-function inlining |
| `-O3` | Adds logarithmic affine-recurrence exponentiation, loop optimizations, and fixed-array optimizations |
| `--cpu auto` | Runtime CPU feature detection; default |
| `--cpu baseline` | Emit baseline x86-64 code without CPU feature probing |
| `--std-path DIRECTORY` | Select a library root containing `std/` manifests |

Protea currently targets Linux x86-64 and requires Python 3.10+, NASM, and GNU binutils (`ld`) to build executables. The `--check` mode does not assemble or link.

At `-O3`, Protea recognizes a narrow zero-based `i64` loop of the form `state = state * A + C` and replaces its repeated application with binary exponentiation of the affine transform. The eligible loop is reduced from O(n) recurrence updates to O(log n) updates while preserving wrapping `i64` behavior and the no-iteration result for nonpositive bounds. The transformation is skipped when the induction counter is read later, or when the state, counter, or bound has its address taken. At `-O2` and above, CSE reuses repeated pure scalar expressions. At `-O3`, counted-loop unrolling runs before CSE so materialized CSE temporaries do not prevent loop recognition; temporaries scoped to one loop iteration can share a register when their live intervals do not overlap. On x86-64, commutative `i64` operations can consume a directly addressable local operand after evaluating a pure expression on the other side, reducing temporary-register traffic.

## 13. Current API boundaries

The following are not part of the 0.12.0 API: using `Range<T>` as a named-field type field or in an `extern` signature; generic interface implementations and trait constraints on type parameters; dynamic arrays of named-field types, enums, or strings; a dedicated `String` type or automatic UTF-8 validation; closures that capture local variables; allocator injection into language-owned containers; and an M:N async executor. The low-level `std::arena` bump allocator is available, but its raw-pointer allocations are outside automatic ownership and lifetime tracking. Move/drop semantics for arrays and Drop-managed local named-field types, dynamic-array fields inside types, nested lexical-scope cleanup, whole-value moves, field-sensitive direct-place loans, basic reborrowing, explicit lifetime annotations, and last-use borrowing are implemented. Full Rust-style reborrowing and a fully path-sensitive CFG borrow checker are not. The safe-reference checker is intentionally limited and should not be treated as a complete Rust-equivalent memory-safety proof. Raw pointers and imported assembly require particular care.

### Call optimization

At `-O2` and `-O3`, Protea automatically inlines small pure scalar functions, including eligible functions from imported Protea source modules. Rust-style `@inline` and `@inline(always)` permit a larger bounded pure expression to be expanded; `@noinline` and `@inline(never)` prevent body inlining. The existing `inline fn` and `noinline fn` spellings remain valid. An explicit `inline fn` may also take reference parameters (`&T`, `&mut T`, `&str`) and return a scalar, as long as its body is one expression of arithmetic, casts, field reads and subscripts: `inline fn key_base(target: &Dict) -> i64 { target.capacity * 32 }` expands at the call site instead of building a frame. Such a body may read memory but never write it, so it is only expanded when no store can cross the expression, and an `@unsafe` helper is only expanded into an `@unsafe` caller or into the trusted standard-library sources. A no-inline hint does not disable a safe tail-call jump.

A scalar `return other_function(arguments)` in tail position can be lowered to a direct jump after restoring the caller's frame. Eligible calls require a matching scalar return type and scalar by-value parameters. This includes eligible scalar tail recursion, which does not grow the call stack. Indirect calls and calls involving pointers/references, strings, ranges, aggregates, or incompatible return ABIs keep the normal call/return sequence.

Pure calls that are inlined into unused expression results can be removed by dead-code elimination. Calls with observable side effects, including I/O, synchronization, system calls, and unknown external behavior, are retained.


## Process exit status

Use `std::process::exit(status)` to terminate the process with an explicit
numeric status (the operating system exposes the low eight bits). This is an
immediate exit: it does not unwind Protea scopes, run `Drop`, or run standard
library process-exit hooks. Flush buffered output explicitly before calling
it. For an error message and the existing error exit path, `main` may instead
be declared `-> error?` and return an `error` value (or `null` on success), or
`-> error` if it always fails.

## Assembly interoperability and C ABI

Protea imports native code as either NASM `.asm` or GNU Assembly `.s`/`.S`.
The upper-case `.S` form is preprocessed by the compiler driver. C source is
not imported or compiled by Protea. Compile it to Assembly separately, then
import the generated file. Imported C functions must not require libc unless
you arrange additional linking yourself; the default Protea driver links with
`ld` and does not add the C runtime:

```sh
cc -S -O2 -fno-pie -fno-stack-protector helper.c -o helper.s
```

```protea
use "helper.s" {
    extern "C" fn helper(value: i32) -> i32;
    const MAX_ITEMS: i64;
    var shared_counter: i64;
    let read_only_counter: i64;
}

fn main() {
    let result: i32 = helper(42);
}
```

`extern "C" fn` declares the System V AMD64 ABI for the imported symbol.
A function may declare up to six parameters. Integer/pointer arguments use the
GP register sequence; floating-point arguments use the independent XMM register
sequence. Scalar and pointer results are supported. `&str`, Protea arrays,
by-value aggregates, variadic functions, callbacks, and C ownership transfer
are not supported by this ABI boundary.

An imported global declared with `var` is mutable. An imported global declared
with `let` or `const` is read-only; the compiler rejects writes both in the root
source and when the import is re-exported through another Protea source module. Data
imports support `bool` and integer scalar types up to 64 bits. The assembly
source must export the named symbol (`global` in NASM or `.globl` in GNU AS).

### Compile-time verification of imported assembly

Every NASM module that a `.p` file imports is checked before `nasm` runs, unless
the file belongs to the bundled `stdlib/` directory. The check lives in the Rust
accelerator (`verify_asm_module`), reads the text only, and adds nothing to the
generated program: the cost is compile time only. It proves the following, so a
third-party module cannot silently corrupt the program:

- Every symbol the import declares is defined by the module (`global` or a label).
- Each `ret` on every control-flow path balances the stack, and each function
  restores what it pushed. A path the verifier cannot follow (an indirect `jmp`)
  is reported as `W0505` instead of being assumed correct.
- Every callee-saved register the module writes (`rbx`, `rbp`, `r12`-`r15`) is
  saved and restored.
- A constant written to `rax` before a `ret` fits the integer type the import
  declares, so a `-> u8` function cannot return 300 and wrap to 44.
- `div`/`idiv` never divide by a constant zero, which would raise `#DE`.
- The module does not call a memory-mapping syscall, and does not fall through
  the end of an exported function.

A proven fault is a compile error with a code: `E0704` (mapping syscall),
`E0705` (missing symbol), `E0706` (stack or control flow), `E0707` (clobbered
callee-saved register), `E0708` (constant return out of range), `E0709`
(division by zero). Alignment and wrap risks that depend on values the text does
not fix are warnings: `W0501` (stack analysis did not settle), `W0504` (a shift
by at least the register width, which wraps), and `W0505` (indirect jump).
Set a level for a code in `Protea.toml` or with `--warn W0505=deny`:

```toml
[warnings]
W0504 = "deny"    # allow, warn (default), or deny
```

C-compatible structs can be referenced through raw pointers when their Protea
declaration uses `@repr(C)`; the supported field subset is integer, boolean,
floating-point, raw-pointer, and nested `@repr(C)` struct fields. Layout uses
natural System V field alignment and trailing struct padding. Protea passes
these structs by pointer only, leaving allocation and lifetime management to
the caller. C source can be compiled independently with GCC or Clang to GNU Assembly (`.s`) and imported through the native assembly interface; Protea does not translate C source.

A C library that needs the C runtime -- libm, libc itself -- cannot be linked
by the driver as it stands: the final link is `ld --gc-sections -o out *.o` with
no `-lm`, `-lc` or `-dynamic-linker`, and there is no flag to add them. The
import compiles and assembles, and the link then fails with an undefined
symbol (`undefined reference to \`sin'`). Until such a flag exists, link by hand:
compile with `proteac --emit-asm` (or reuse `compile_source`), assemble every
import, and run `ld` yourself with the libraries. `benchmarks/interop_math/`
does exactly that (`link.py` plus `build.sh`) and measures what the boundary
costs: 1.6 ns per call, the same as any non-inlined Protea call, with glibc's
`sin` at 3.9 ns against 4.9 ns for `std::math::sin`.

Rust and C++ use the same export-then-import path. A `no_std` Rust crate built
with `rustc --crate-type=lib -C panic=abort --emit asm` produces a `.s` that
stands alone, because the driver links with `ld` and adds no Rust runtime,
allocator, or unwinder. Recent rustc versions emit `.prefalign`, which binutils
2.43 rejects; rewrite it to `.p2align` before importing. C++ needs
`-fno-exceptions -fno-rtti` and must not depend on libstdc++. There is no flag
for prebuilt `.o` objects or `.a` archives, so any library has to be exported
as assembly first. See `examples/interop/` for a working Rust, C, C++, and
preprocessed `.S` demo.
