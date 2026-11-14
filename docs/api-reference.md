# Protea API Reference

**Applies to the current source tree, based on the 0.12.0 release.** The declaration syntax migration is tracked as unreleased in the changelog. This page describes supported behavior, not planned features.

## 1. Importing modules

Standard modules are imported with `use` and called through their module namespace:

```protea
use std::io;
use std::array;

fn main() {
    var values: i64[] = array::new_i64(4);
    values.push(12);
    io::println(values.len());
    values.free();
}
```

Module aliases can appear after the path (`use std::io as console;`) or before it (`use std::io as console;`). Selected functions use path-first braces. Fully qualified standard-library calls such as `std::io::println(...)` also load their module automatically:

```protea
use std::io as console;
use std::io::{println, print as write};

fn main() {
    println("ready");
    write("Protea");
    console::println("!");
}
```

The same forms work with Protea source files. A quoted `.p` path imports a module namespace, while braces select public functions directly:

```protea
use "lib/math.p" as math;
use "lib/math.p"::{double as twice};
```

Assembly files remain explicit about their ABI declarations and also accept namespace-first aliases:

```protea
use "native.asm" as native { fn native_add(a: i64, b: i64) -> i64; };
```

Existing syntax such as `use std::io as console;`, `use std::io::{println};`, and `use "math.p" as math;` remains valid.

A standard module is resolved from the configured library root at `std/<module>.pmod.yaml`; if no manifest exists, `std/<module>.p` is loaded as a Protea source module. A manifest takes precedence when both files exist. Fully qualified calls such as `std::io::println(...)` load their module automatically; `use` remains available for a local module name or selected functions. The default root is the bundled `lib/` directory. Override it with `PROTEA_STD_PATH` or `--std-path <directory>`; the selected root must contain a `std/` folder. See [Standard-library modules](stdlib-modules.md) for adding custom modules.

## 2. Core types

| Type | Description |
|---|---|
| `i8`, `i16`, `i32`, `i64` | Signed fixed-width integers |
| `u8`, `u16`, `u32`, `u64` | Unsigned fixed-width integers |
| `f32`, `f64` | IEEE-754 floating-point values |
| `bool` | Boolean value |
| `char` | Unicode scalar value |
| `str` | Unsized UTF-8 string data; use through `&str` |
| `&str` | Borrowed UTF-8 string slice |
| `String` | Owned UTF-8 byte buffer; currently an alias for `i8[]` |
| `&String` | Reference to an owned string handle |
| `error` | Nullable pointer to a static UTF-8 error message |
| `*T` | Nullable raw pointer to `T` |
| `&T` | Non-null shared immutable reference to `T` |
| `&mut T` | Exclusive mutable reference to `T` |
| `T[N]` | Fixed-size inline array of `N` elements |
| `T[N][M]` | Fixed-size inline array of `N` rows with `M` elements each; row-major |
| `T[]` | Heap-backed dynamic array handle for supported scalar element types |
| `Range<T>` | First-class integer or character range value |
| `fn(A, B) -> R` | Function-value type |

Protea does not provide numeric aliases such as `int`, `float`, or `double`. Numeric values are not implicitly converted between different numeric types (except the legacy `u8`-to-`i64` widening conversion); representable literals can be contextually typed. Explicit scalar conversions use `value as Type` and support integer widths, `char`, `bool`, `f32`, and `f64`. Named-field types, enums, pointers, references, ranges, and function values are not castable.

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

Fixed arrays may use repeated dimensions, for example `i64[2][3]` for two rows of three values. They support nested literal initialization, chained checked indexing, row-major storage, `for-in` iteration by row, and recursive list-format output when the leaf type has an `std::io` scalar formatter. Fixed arrays remain local values and cannot currently be function parameters or return values. Dynamic arrays remain one-dimensional. Floating-point values can be stored in fixed arrays, but `std::io` does not yet provide `f32`/`f64` formatters; dynamic-array formatters are currently limited to `i8[]`, `i64[]`, and `&str[]`.

### Named-field types and interfaces

Declare a fixed-layout named-field type with `type`, an interface with `iface`, and methods with `trait`. An inherent method block uses `trait Type { ... }`; an interface implementation uses `trait Type: Iface { ... }`.

```protea
type Point { x: i64, y: i64 }

iface Magnitude {
    fn magnitude(self: &Self) -> i64;
}

trait Point: Magnitude {
    fn magnitude(self: &Point) -> i64 { self.x * self.x + self.y * self.y }
}

trait Point {
    fn shift(self: &mut Point, dx: i64) { self.x = self.x + dx; }
}
```

The old `struct` declaration and `impl Iface for Type` form are not accepted. Interface declarations use `iface` with method signatures ending in `;`; `trait` introduces method bodies. Only interface implementations use `:`; loop syntax still uses `for`.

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

`len` accepts only fixed-size and dynamic arrays. For a fixed-size array, the compiler folds the result to its known element count. It does not report the array's byte size. There is no `sizeof`, `size_of`, or `align_of` intrinsic in this release.

`error` accepts exactly one string literal. Error messages are static and heap-free; dynamically formatted error messages are not supported. `null` is the no-error value and can be compared with an `error` using `==` or `!=`.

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

The current ABI passes a `Range<T>` function parameter as a pointer to a caller-owned descriptor; the compiler manages the lifetime of that descriptor for the duration of the call. Protea functions may accept ranges, but returning `Range<T>` by value, using it as a named-field type field, and using it in an `extern` function signature (as a parameter or return type) are not supported yet.

`match` also accepts range patterns for `i64` and `char` values. These patterns are separate from stored `Range<T>` values:

```protea
let category: i64 = match score {
    0..=49 => 0,
    50..=79 => 1,
    80..=100 => 2,
    _ => 3,
};
```

## 5. `std::io`

Import with `use std::io;`.

| Function | Signature / behavior |
|---|---|
| `io::print(values...)` | Writes zero or more supported values to stdout without a newline |
| `io::println(values...)` | Writes zero or more supported values to stdout, then one newline |
| `io::eprintln(err)` | Writes one `error` value to stderr; flushes pending stdout first |
| `io::write_str(value)` | `(&str) -> (i64, error)` |
| `io::write(value)` | Alias for `write_str`; returns `(bytes_written, error)` |
| `io::write_i64(value)` | `(i64) -> (i64, error)` |
| `io::write_char(value)` | `(char) -> (i64, error)` |
| `io::write_newline()` | `() -> (i64, error)` |
| `io::flush()` | `() -> (i64, error)` |

`print` and `println` select formatters using compile-time types and write arguments consecutively without automatic separators. `println` appends exactly one newline. Scalar formatters cover signed and unsigned integer widths, `bool`, `char`, `&str`, and `error`; `f32` and `f64` output are not currently implemented. `Range<T>` values for integer and character endpoints are printed in source notation (`start..end` or `start..=end`). Fixed-size arrays, including arrays of `&str`, are formatted recursively as nested lists when their leaf scalar type has a formatter. Dynamic-array formatting is currently provided for `i8[]`, `i64[]`, and the immutable `&str[]` command-line argument slice.

The convenience formatting functions do not return I/O errors. Use the fallible `write_*` functions or `flush` when the caller must handle write failures. The output buffer is flushed automatically before process exit and when it fills.

Input and file operations return owned `i8[]` byte arrays or an error pair:

| Function | Signature / behavior |
|---|---|
| `io::read_line()` / `io::input()` | `() -> i8[]`; reads one stdin line, consumes but omits `\n` |
| `io::read_all()` | `() -> i8[]`; reads the remaining stdin through EOF |
| `io::read_file(path)` | `(&str) -> i8[]`; reads the complete file, `null` on failure |
| `io::write_file(path, text)` | `(&str, &str) -> (i64, error)`; create or truncate |
| `io::append_file(path, text)` | `(&str, &str) -> (i64, error)`; create or append |
| `io::write_file_bytes(path, data, count)` | `(&str, *i8, i64) -> (i64, error)`; writes a raw byte range |

Reads preserve bytes as-is; they do not validate UTF-8. File paths are limited to 4095 bytes and embedded NUL bytes are rejected. The read routines use 4 KiB blocks, and `read_all` consumes any input already prefetched by `read_line`.

## 5.1. `std::string`

Import with `use std::string;`. String builders are owned `i8[]` UTF-8 byte arrays and follow the regular dynamic-array ownership rules. `String` is a source-level alias for `i8[]`; `&String` borrows the handle. This is not yet a distinct nominal string type, and `&String` does not implicitly coerce to `&str`.

| Function or method | Signature / behavior |
|---|---|
| `string::new(capacity)` | `i64 -> i8[]`; creates an empty builder |
| `string::concat(left, right)` | `(&str, &str) -> i8[]`; allocates once for both slices |
| `builder.append_str(value)` | `(&str) -> bool`; appends bytes in place |
| `builder.append_i64(value)` | `(i64) -> bool` |
| `builder.append_bool(value)` | `(bool) -> bool` |
| `builder.append_char(value)` | `(char) -> bool`; encodes UTF-8 |
| `builder.append_error(value)` | `(error) -> bool` |
| `string::format(template, values...)` | Returns an owned `i8[]`; template must be a literal with `{}` placeholders |

Builder capacity grows geometrically. `string::format` accepts `&str`, `&i8[]`, `i64`, `u8`, `bool`, `char`, and `error`, with `{{` and `}}` escaping literal braces. Pass `&builder` to format an owned string without moving it. When a format call is passed directly to `io::print` or `io::println`, its pieces are streamed to the existing output buffer without allocating a temporary `i8[]`.

## 5.2. `std::fmt`

`use std::fmt;` provides the shorter `fmt::format(template, values...)` spelling. It uses the same compile-time parser and output fusion as `string::format`.

## 6. `std::array`

Import with `use std::array;`.

### Constructors

Each constructor takes an initial capacity and returns a typed dynamic array handle. Allocation failure returns `null`.

| Constructor | Result type |
|---|---|
| `array::new_i8(capacity)` | `i8[]` |
| `array::new_u8(capacity)` | `u8[]` |
| `array::new_i16(capacity)` | `i16[]` |
| `array::new_u16(capacity)` | `u16[]` |
| `array::new_i32(capacity)` | `i32[]` |
| `array::new_u32(capacity)` | `u32[]` |
| `array::new_i64(capacity)` | `i64[]` |
| `array::new_u64(capacity)` | `u64[]` |
| `array::new_f32(capacity)` | `f32[]` |
| `array::new_f64(capacity)` | `f64[]` |
| `array::new_bool(capacity)` | `bool[]` |
| `array::new_char(capacity)` | `char[]` |
| `array::new_error(capacity)` | `error[]` |

### Array methods

The `Array` interface supplies the same receiver methods for every supported dynamic-array element type. `Item` below means the array's element type.

| Method | Return type | Behavior |
|---|---|---|
| `values.len()` | `i64` | Current number of elements |
| `values.capacity()` | `i64` | Current allocated capacity |
| `values.push(value)` | `bool` | Append an element; false on failure |
| `values.get(index)` | `(Item, error)` | Read an element; returns an error for an invalid index |
| `values.set(index, value)` | `error` | Replace an element; `null` means success |
| `values.pop()` | `(Item, error)` | Remove and return the final element |
| `values.insert(index, value)` | `bool` | Insert at an index; false on failure |
| `values.remove(index)` | `(Item, error)` | Remove and return the element at an index |
| `values.clear()` | `void` | Set the length to zero while retaining capacity |
| `values.contains(value)` | `bool` | Linear membership check |
| `values.clone()` | `Item[]` | Create an independent copy |
| `values.free()` | `void` | Release the array allocation |

Mutating methods (`push`, `set`, `pop`, `insert`, `remove`, and `clear`) require a `var` array binding. `clone` creates separately owned storage; call `free` on dynamic arrays when they are no longer needed. The immutable command-line `&str[]` slice is not a dynamic array and is not managed through these constructors.

### Example

```protea
use std::array;
use std::io;

fn main() -> error {
    var values: i64[] = array::new_i64(2);
    if values == null { return error("allocation failed"); }

    if !values.push(10) { values.free(); return error("push failed"); }
    if !values.push(20) { values.free(); return error("push failed"); }

    var first: i64;
    var err: error;
    first, err = values.get(0);
    if err != null { values.free(); return err; }

    io::println("first = ", first, ", length = ", values.len());
    values.free();
    return null;
}
```

## Ownership and borrowing

Protea uses static move semantics for owning dynamic arrays and named-field types that need `Drop`. There is no garbage collector and ordinary moves do not add reference counts.

Dynamic arrays (`T[]`, except the borrowed `&str[]` command-line argument slice) are move-only owning handles. Initializing or assigning another binding from an owner transfers ownership; the source becomes unavailable. `clone()` creates independent storage. Passing an owning array to a Protea function with a by-value `T[]` parameter and returning an array also transfer ownership. The standard `std::array` runtime must be imported when a function owns dynamic arrays so the `array_free` destructor is available.

Named-field types that implement `Drop`, or contain another type that implements `Drop`, are also move-only local values. Whole-value moves between local bindings are supported. The source's Drop flag is cleared and the destination's flag is activated. Replacing an existing destination first runs its destructor. Partial moves from a Drop-managed value's fields are rejected, as are moves through borrowed references. Named-field type parameters and return values remain unsupported by value; pass these values by reference instead.

A user-defined destructor has the form `trait Type: Drop { fn drop(self: &mut Self) { ... } }`. The destructor runs at function exit and nested lexical-scope exit, in reverse local declaration order. Resources declared in loop bodies are cleaned on each iteration, including `break` and `continue` paths. For a type containing nested Drop-managed fields, the outer `drop` method runs first, followed by recursive field destruction. Reassignment drops the previous value before storing its replacement. Dead-store elimination preserves locals whose destructors have observable effects.

```protea
use std::io;

type Guard { value: i64 }
trait Guard: Drop {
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
    var values: i64[] = array::new_i64(2);
    let count = inspect(&values);
    append(&mut values);
    values.free();
}
```

Multiple shared borrows may coexist. A mutable borrow is exclusive. The checker rejects mutation, movement, or freeing while conflicting local borrows remain live. Named-field type fields and constant array indices are tracked as separate places; dynamic indices and whole-root accesses remain conservative. Mutable reborrows such as `&mut *parent` suspend the parent loan until the child is no longer used. Local loans expire after their last statically observed use. References created in nested blocks cannot outlive the block. Moving a Drop-managed value through a borrowed reference, partially moving a field, or replacing an owning resource through an indirect place is rejected. The checker supports a conservative subset of borrowing; it is not yet a complete path-sensitive CFG or lifetime proof.

**Implementation limits:** owned/growable strings are not implemented. Structs containing dynamic-array fields are move-only and release those fields automatically; passing and returning structs by value, full Rust-style reborrowing, and fully path-sensitive CFG analysis remain unsupported. Explicit lifetime parameters are accepted and checked for declaration and reference-parameter provenance, but they do not replace the conservative CFG analysis. Raw pointers, the low-level `std::arena` API, and imported assembly are outside the safe-reference guarantees. There is no garbage collector.

### Loop call minimization

At `-O3`, Protea hoists the read-only dynamic-array methods `len()` and `capacity()` out of a loop when their receiver is not modified or address-taken in the loop. Mutating Array methods (`push`, `set`, `pop`, `insert`, `remove`, `clear`, and `free`) invalidate this optimization for that owner. Range and fixed-array iteration are lowered without per-iteration runtime helper calls; dynamic-array `for-in` caches its length before entering the loop. Assembly regression tests inspect backward branches and count static `CALL` sites so that a newly introduced helper call in a hot loop is detected.

## 6.1. `std::arena`

Import with `use std::arena;` for an explicit Linux x86-64 bump arena. The arena reserves one mapping and serves aligned raw-pointer slices from it until reset or rewind.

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
| `arena::free(arena)` | `(*u8) -> void` | Release the mapping |

This is a low-level custom allocator, not a safe owner. Individual allocations are raw pointers and do not receive automatic drops; call `arena::free` exactly once, preferably from a `Drop`-managed wrapper. The standard dynamic-array runtime does not select or use an arena automatically.

## 7. `std::time`

Import with `use std::time;`.

| Function | Signature | Description |
|---|---|---|
| `time::now_ns()` | `() -> (i64, error)` | Monotonic clock in nanoseconds; use for elapsed durations |
| `time::unix_ns()` | `() -> (i64, error)` | Realtime clock: nanoseconds since the Unix epoch |
| `time::thread_ns()` | `() -> (i64, error)` | CPU time consumed by the calling thread, in nanoseconds |
| `time::print_utc()` | `() -> (i64, error)` | Writes the current UTC time as `HH:MM:SS UTC` |

Each operation returns its value and an error. Check the error before using the value. Use `now_ns` rather than `unix_ns` for elapsed-time measurements because the wall clock can be adjusted.

```protea
use std::time;
use std::io;

fn main() -> error {
    var start: i64;
    var finish: i64;
    var err: error;
    start, err = time::now_ns();
    if err != null { return err; }
    finish, err = time::now_ns();
    if err != null { return err; }
    io::println("elapsed ns: ", finish - start);
    return null;
}
```

## 8. Concurrency APIs

The bundled concurrency modules use Linux x86-64 system calls. Direct `std::thread` and `std::async` spawning is **1:1**: each successful spawn creates one operating-system thread. `std::task` provides a bounded queue and a fixed set of reusable native worker threads; it is not an M:N coroutine scheduler and does not provide work stealing or stackful task suspension.

### `std::thread`

Import with `use std::thread;`.

| Function | Signature | Description |
|---|---|---|
| `thread::spawn(task, argument)` | `(fn(i64) -> void, i64) -> *u8` | Start a thread with an integer argument |
| `thread::spawn_ptr(task, pointer)` | `(fn(*u8) -> void, *u8) -> *u8` | Start a thread with a raw-pointer argument |
| `thread::join(handle)` | `(*u8) -> bool` | Wait for the thread and release its context |
| `thread::yield()` | `() -> void` | Yield the calling OS thread |
| `thread::spin_loop()` | `() -> void` | Emit the CPU `PAUSE` spin-loop hint without yielding the OS thread |
| `thread::sleep_ms(milliseconds)` | `(i64) -> bool` | Sleep for a nonnegative number of milliseconds |
| `thread::current_id()` | `() -> i64` | Return the Linux thread ID |
| `thread::pin_cpu(cpu_id)` | `(i64) -> bool` | Pin the calling thread to an allowed logical CPU ID |

A spawn can return `null` when the concurrency limit is reached or the operating system cannot create the thread. Check the handle and join every successful handle exactly once. Each spawned thread receives a fixed 1 MiB stack. CPU IDs are logical Linux CPU IDs, not indexes from zero through `num_cpus() - 1`. Call `pin_cpu` inside a worker to pin that worker.

### `std::task`

Import with `use std::task;`.

| Function | Signature | Description |
|---|---|---|
| `task::pool_new(workers, queue_capacity)` | `(i64, i64) -> *u8` | Create a pool with a fixed worker count and bounded queue; returns `null` on invalid sizes or worker creation failure |
| `task::pool_submit(pool, task, argument)` | `(*u8, fn(i64) -> void, i64) -> bool` | Enqueue an integer-argument task without blocking |
| `task::pool_submit_ptr(pool, task, pointer)` | `(*u8, fn(*u8) -> void, *u8) -> bool` | Enqueue a pointer-argument task without blocking |
| `task::pool_submit_batch(pool, task, argument, count)` | `(*u8, fn(i64) -> void, i64, i64) -> bool` | Atomically enqueue `count` copies of the same integer-argument task; rejects the whole batch if it does not fit |
| `task::pool_submit_ptr_batch(pool, task, pointer, count)` | `(*u8, fn(*u8) -> void, *u8, i64) -> bool` | Atomically enqueue `count` copies of the same pointer-argument task; rejects the whole batch if it does not fit |
| `task::pool_wait(pool)` | `(*u8) -> bool` | Wait until all accepted tasks have completed |
| `task::pool_free(pool)` | `(*u8) -> bool` | Stop accepting tasks, drain the queue, join workers and free the pool |

The queue is bounded. Submission returns `false` when it is full or the pool is stopping; callers must apply backpressure or retry. `pool_wait` waits until the outstanding-task count reaches zero; coordinate producers before calling it if you need a batch barrier. `pool_free` drains queued work before joining workers. Do not concurrently destroy a pool while another thread submits to it or waits on it. The requested worker count must fit under the current `runtime::parallelism()` limit; pool workers count against that limit and each uses the existing 1 MiB native thread stack.

### `std::async`

Import with `use std::async;`. This module exposes `spawn(task, argument)`, `spawn_ptr(task, pointer)`, `await(handle)`, and `yield()`. `async::await(handle)` is the join operation for a handle created by `async::spawn`. Despite the module name, this release implements the same 1:1 OS-thread model as `std::thread`; it is not a separate async executor or M:N runtime.

### `std::runtime`

Import with `use std::runtime;`.

| Function | Signature | Description |
|---|---|---|
| `runtime::num_cpus()` | `() -> i64` | Number of logical CPUs available in the process affinity mask |
| `runtime::current_cpu()` | `() -> i64` | Current logical CPU, or `-1` on error |
| `runtime::maxprocs(maximum)` | `(i64) -> i64` | Query with `0`; set with a positive value; returns the prior limit |
| `runtime::parallelism()` | `() -> i64` | Query the current thread-spawn concurrency limit |
| `runtime::set_parallelism(maximum)` | `(i64) -> i64` | Set the concurrency limit and return its previous value |
| `runtime::num_cpu()` | `() -> i64` | Alias for `num_cpus()` |

The concurrency limit controls how many Protea child threads may be active, including `std::task` pool workers. Excess direct spawns return `null`; they are not placed in a scheduler queue. The task pool has its own bounded queue and rejects submissions when that queue is full. A zero argument to `maxprocs` queries the current limit; set it with a positive value.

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
| `channel::close(channel)` | `(*u8) -> void` | Close and wake blocked senders/receivers |
| `channel::free(channel)` | `(*u8) -> void` | Release channel storage after all users have stopped |

Closing a channel does not discard values already queued: receivers can drain them, after which `recv` returns `available == false`. MPSC producers reserve bounded ring positions with CAS and publish per-slot sequence numbers; no global producer lock is held during ordinary publication. A producer preempted between reservation and publication can temporarily stall the single FIFO consumer. MPSC close blocks new reservations and waits for all pre-close reservations to publish before exposing the closed state. Do not free a channel while another thread can still access it.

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

## 9. Scalar CPU intrinsics

The compiler provides `popcount`, `leading_zeros`, and `trailing_zeros` as `i64 -> i64` intrinsics. When the CPU supports the relevant instruction, the generated program can use POPCNT, LZCNT, or TZCNT; otherwise it uses a portable fallback. The compiler's default `--cpu auto` mode performs runtime feature detection. `--cpu baseline` omits CPU probing and selects baseline x86-64 code paths.

## 10. SIMD intrinsics

SIMD intrinsics operate on four consecutive `i64` lanes through raw pointers. Each function has the signature:

```protea
fn operation(dst: *i64, lhs: *i64, rhs: *i64) -> void;
```

Available functions:

- AVX: `avx_and_i64x4`, `avx_or_i64x4`, `avx_xor_i64x4`.
- AVX2: `avx2_add_i64x4`, `avx2_sub_i64x4`, `avx2_and_i64x4`, `avx2_or_i64x4`, `avx2_xor_i64x4`.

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

The ordinary entry point is `fn main()`. To receive command-line arguments, declare `fn main(args: &str[])`; the slice includes the executable path at index `0`. To report an error to the process launcher, use `fn main() -> error` or `fn main(args: &str[]) -> error`. Returning `null` means success; a non-null error is printed to stderr and produces exit status 1.

Fallible functions can return two scalar results, for example `(i64, error)`. Consume these with a two-destination assignment:

```protea
var value: i64;
var err: error;
value, err = time::now_ns();
if err != null {
    return err;
}
```

Protea currently supports exactly two scalar return values in this pair form. If one result is `error`, it must be the second result. A pair-return call must be consumed by a two-destination assignment or forwarded by a `return` statement.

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

The following are not part of the 0.12.0 API: returning `Range<T>` values by value, using `Range<T>` as a named-field type field, or using `Range<T>` in an `extern` signature, `sizeof`/`size_of`/`align_of`; general-purpose generics; dynamic arrays of named-field types, enums, or strings; a dedicated `String` type or automatic UTF-8 validation; closures that capture local variables; allocator injection into language-owned containers; and an M:N async executor. The low-level `std::arena` bump allocator is available, but its raw-pointer allocations are outside automatic ownership and lifetime tracking. Move/drop semantics for arrays and Drop-managed local named-field types, dynamic-array fields inside types, nested lexical-scope cleanup, whole-value moves, field-sensitive direct-place loans, basic reborrowing, explicit lifetime annotations, and last-use borrowing are implemented. Full Rust-style reborrowing and a fully path-sensitive CFG borrow checker are not. The safe-reference checker is intentionally limited and should not be treated as a complete Rust-equivalent memory-safety proof. Raw pointers and imported assembly require particular care.

### Call optimization

At `-O2` and `-O3`, Protea automatically inlines small pure scalar functions, including eligible functions from imported Protea source modules. Rust-style `#[inline]` and `#[inline(always)]` permit a larger bounded pure expression to be expanded; `#[noinline]` and `#[inline(never)]` prevent body inlining. The existing `inline fn` and `noinline fn` spellings remain valid. A no-inline hint does not disable a safe tail-call jump.

A scalar `return other_function(arguments)` in tail position can be lowered to a direct jump after restoring the caller's frame. Eligible calls require a matching scalar return type and scalar by-value parameters. This includes eligible scalar tail recursion, which does not grow the call stack. Indirect calls and calls involving pointers/references, strings, ranges, aggregates, or incompatible return ABIs keep the normal call/return sequence.

Pure calls that are inlined into unused expression results can be removed by dead-code elimination. Calls with observable side effects, including I/O, synchronization, system calls, and unknown external behavior, are retained.


## Process exit status

Use `std::process::exit(status)` to terminate the process with an explicit
numeric status (the operating system exposes the low eight bits). This is an
immediate exit: it does not unwind Protea scopes, run `Drop`, or run standard
library process-exit hooks. Flush buffered output explicitly before calling
it. For an error message and the existing error exit path, `main` may instead
return the language's `error` value.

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
    let shared_counter: i64;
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

An imported global declared with `let` is mutable. An imported global declared
with `const` is read-only; the compiler rejects writes both in the root source
and when the import is re-exported through another Protea source module. Data
imports support `bool` and integer scalar types up to 64 bits. The assembly
source must export the named symbol (`global` in NASM or `.globl` in GNU AS).

C-compatible structs can be referenced through raw pointers when their Protea
declaration uses `#[repr(C)]`; the supported field subset is integer, boolean,
floating-point, raw-pointer, and nested `#[repr(C)]` struct fields. Layout uses
natural System V field alignment and trailing struct padding. Protea passes
these structs by pointer only, leaving allocation and lifetime management to
the caller. C source can be compiled independently with GCC or Clang to GNU Assembly (`.s`) and imported through the native assembly interface; Protea does not translate C source.
