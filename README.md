# Protea 0.0.1 — a small systems language

Protea is a deliberately small, statically typed teaching language that compiles to Linux x86-64 assembly in NASM Intel syntax. It is designed for learning how variables, fixed arrays, pointers, references, function calls, and assembly modules map to machine code.

Scalar locals and fixed-size arrays live in function stack frames; string literals and static error messages live in `.rodata`. Standard-library modules are discovered from module manifests in the configured standard-library root; the compiler does not maintain a list of standard module names or signatures. Every standard module is described by an on-disk manifest; the bundled `std::io`, `std::array`, and `std::time` modules are examples, not a compiler-maintained list. There is no garbage collector. Memory checking is performed by compiler passes rather than a runtime collector.

> Protea is an experimental teaching compiler, not a production-safe language. Its safe-reference checker intentionally implements a limited subset of Rust's borrowing rules. Raw pointers and imported assembly remain unsafe escape hatches.

## Performance and memory-safety improvements through 0.0.1

- Ownership now covers pool-backed dynamic arrays and named-field types with user-defined `Drop`. Drop-managed values can move between local bindings and be reassigned; the source drop flag is cleared, the destination flag is activated, and an old destination is destroyed before replacement. Partial moves from fields are rejected.
- `Drop` runs deterministically in reverse local declaration order at function and nested lexical-scope exits, including loop-body exits caused by `break` and `skip`. Nested Drop-managed fields are also destroyed. Dead-store elimination preserves locals with observable destructors, and tail-call lowering is disabled when it would skip resource cleanup.
- Borrow checking now tracks references to named-field type fields through their owning root and ends a local loan after its last statically observed use. This remains a conservative, partially path-insensitive analysis; raw pointers and imported assembly remain outside safe-reference guarantees.
- The canonical compiler command is `proteac.py`, the Python package is `protea`, example/module sources use `.p`, and benchmark artifacts use Protea naming. `pebblec.py` and `.peb` source imports remain as deprecated migration compatibility paths.
- Assembly-focused regression tests count static `CALL` sites and inspect backward loop spans. Scalar `while`, range, fixed-array, CSE and dynamic-array iteration loops are checked for unnecessary helper calls; explicit `noinline` calls are separately tested as intentional loop call sites.
- Signed division and remainder by compile-time `i64` constants use exact magic-multiplier sequences instead of `IDIV` for non-power-of-two divisors. Dynamic divisors retain the checked division path.
- At `-O1`, multiplying a pure signed integer expression by `-1` lowers to a single negation instead of an `IMUL`. The assembly peephole also removes redundant 64-bit self-moves written as `LEA reg, [reg]` or `LEA reg, [reg + 0]`.
- At `-O3`, a vectorized dynamic-array XOR reduction whose traversal is the only accumulator user inside an enclosing loop keeps its four SSE2 accumulators packed for the whole loop and folds them once afterwards. Addition modulo 2^64 is associative, so the double sum is unchanged, and the serialized horizontal fold plus scalar accumulator update leave the loop-carried path. The transform is declined when the accumulator is read elsewhere in the loop or the loop contains `break`/`skip`.
- At `-O3`, a vectorized fixed-array i64 sum whose traversal is the only accumulator user inside an enclosing loop keeps its eight SSE2 accumulators packed for the whole loop and folds them once afterwards, with the (at most fifteen element) scalar tail accumulating into the scalar accumulator on every traversal. The transform is declined when the accumulator is read elsewhere in the loop or the loop contains `break`/`skip`.
- At `-O3`, counted `while i < N` loops whose body is `dst[i] = src[i] OP K` (or a chain of up to three `+`, `-`, `^`, `&`, `|`, `<<` steps) over fixed `i64`/`u64`/`i32`/`u32` arrays are lowered to two 64-bit lanes or four 32-bit lanes of SSE2 `MOVDQU`/`PADDQ`/`PADDD` (and friends), with scalar tail iterations for lengths that are not a multiple of the lane count. The induction may start at any value, the destination may alias the source, and the wrap-around results match the scalar loop; a non-literal bound, extra statements, or calls keep the scalar lowering.
- At `-O3`, large fixed-size `i64` array sum loops with a single pure accumulator update are vectorized using eight independent SSE2 accumulators and a memory-operand `PADDQ` reduction. Only arrays selected for this lowering are over-aligned to 16 bytes in the stack frame; all other fixed arrays retain natural element alignment. The transformation preserves modulo-2^64 arithmetic and emits a scalar tail for lengths not divisible by sixteen. Loops with extra statements, calls, or other side effects keep the scalar lowering.
- Ordinary fixed-array range loops with a register-backed induction variable now address elements directly through `[RBP + index*scale - offset]`, removing a per-iteration base-address `LEA`.
- Fixed-array `for value in array` loops prioritize their hidden induction variable, yielded item, and loop-carried accumulators for preserved-register allocation. This avoids per-iteration stack traffic when the function's register pressure permits it.
- At `-O3`, loop-invariant code motion hoists proven-safe scalar arithmetic and comparisons out of `while`, `for`, and `for_in` loops when their inputs are unchanged. It deliberately excludes calls, memory reads, division/remainder, exponentiation, pointer dereferences, and address-taken locals.
- At `-O3`, a top-level null guard that dominates all accesses to a stable SPSC handle lets eligible inlined `try`/`spin` loops omit repeated per-item null branches. The optimization is declined for handles that are reassigned, aliased, address-taken, or passed to opaque calls. Native channel receive tuple results also use their documented canonical `EDX` boolean directly, and boolean-local conditions test their register/byte storage without materializing the value through `RAX`.
- At `-O3`, a narrowly proven `state = state * A + C` counted recurrence is evaluated with binary exponentiation modulo 2^64, reducing its recurrence work from O(n) to O(log n). The transform is declined when state, counter, or bound addresses are taken, or when the counter is read after the loop.
- At `-O3`, the exact scalar tail-recursive accumulator pattern `n <= 0 ? total : f(n - 1, total + n)` is replaced by a triangular-number formula. The even factor is divided before multiplication to preserve wrapping `i64` semantics, including at `i64::MAX`.
- Scalar SPSC send/receive checks the waiter flag before using an atomic exchange. If no waiter is registered, the hot path avoids the locked operation; a waiter that registers afterward rechecks the queue condition before sleeping, preventing a lost wakeup. A transient full/empty interval is retried inline for up to 128 `PAUSE` iterations before the blocking runtime is called; long waits, close/drain behavior, and the bounded futex protocol remain in the runtime.
- At `-O2` and above, basic-block common-subexpression elimination reuses repeated pure scalar expressions, including `f16`/`f32`/`f64`, across straight-line statements. A per-variable version map invalidates a cached expression whenever one of its inputs changes. At `-O3`, CSE runs after counted-loop unrolling so its materialized temporaries do not prevent the unroller from recognizing canonical loops. CSE temporaries local to a loop iteration use lexical live intervals and can share a physical register when their uses do not overlap. Paired counted-loop reductions with affine state updates can keep one state register live, substitute the odd iteration's state expression, and update the next even state with one multiply plus `LEA`; a body that is exactly one affine recurrence plus the reduction that consumes it is unrolled four-way with the closed form for `state[i+4]` and one shared accumulator. Both are declined for address-taken state or accumulators. Control-flow joins are region boundaries; address-taken inputs, short-circuit expressions, memory reads, pointer operations, calls inside candidates, side effects, and potentially trapping arithmetic are excluded. Very small pure scalar leaf functions, including imported Protea-module helpers, are inlined automatically to a fixed point; `inline fn` opts larger bounded leaf functions in, while `noinline fn` prevents body inlining.
- The backend uses conservative live intervals to reuse registers for non-overlapping scalar locals and parameters. Loop-carried values declared outside a loop body and `for` initializer variables remain live across the loop back edge; scalar locals declared inside the body keep lexical within-iteration intervals and can reuse registers when their uses do not overlap. Loop use remains strongly weighted, and address-taken values and compiler-generated match bindings remain stack-backed.
- For commutative `i64`/`bool` expression trees, the backend uses Sethi-Ullman scheduling when both operands are pure eager scalar expressions: it evaluates the subtree with greater temporary pressure first, reducing simultaneously live values and stack spills. Calls, external globals, address-taken locals, short-circuit expressions, memory operations, division/remainder, exponentiation, and other potentially trapping or effectful expressions retain source evaluation order.
- Simple assignments to stack-backed scalar locals now evaluate the right-hand side first and write directly to the known stack slot, avoiding an unnecessary lvalue-address temporary across calls.

At `-O3`, independent register-resident `i64` products with `2^k ± 1` coefficients can be interleaved before their sum (for example `a * 17 + b * 31 + 11`) to expose instruction-level parallelism; memory-backed operands and other forms retain the ordinary expression lowering. Paired affine reductions now use `LEA`/`SUB` for the common `7 * state + index + offset` step and update the paired state in its destination register, avoiding a redundant copy through `RAX`. Expression-pressure estimates mirror direct-operand code generation more closely so unused callee-saved temporaries are not pushed/popped around hot loops. At call sites, simple scalar argument suffixes are now evaluated directly into safe System V argument registers (`RDI`, `RSI`, `R8`, and `R9`) instead of being pushed and popped through the stack. Potentially clobbered slots (`RDX` and `RCX`) remain stack-staged. Nested calls and complex expressions force stack staging for values they could clobber; a later safe scalar suffix can still use direct registers. At `-O3`, the generated O(log n) affine-recurrence kernel uses caller-saved registers when it is a scalar leaf function, and can reuse an incoming argument register after that parameter's last read; this avoids callee-save prologue/epilogue overhead in repeated small-kernel calls. This register-allocation fast path is disabled for functions with calls, division, strings, array/index scratch, or SIMD operations. The compiler also lowers compatible scalar tail returns to direct jumps (including scalar tail recursion), removes unused results after pure helper calls are inlined, and preserves ordinary calls for indirect targets or pointer/reference/string/range/aggregate ABIs. `noinline fn` prevents body expansion but does not disable a safe tail jump. The compiler also strength-reduces safe affine expressions of a canonical counted-loop induction variable (for example, `i * 3 + 7` passed to a non-inlined function) into a running value, and mirrors negated induction values where safe. Eligible counted `while` loops use a condition latch rather than a top-tested branch plus unconditional jump. Scalar functions whose live values fit in registers can omit the frame pointer; functions containing calls do so only when all locals are register-resident in callee-saved registers and call-site stack alignment is preserved. Known `i64` register-to-register copies avoid an unnecessary `RAX` round-trip. The recurrence benchmark repeats 4,096 independent logarithmic exponentiation calls so its timed region is long enough for a stable CPU-clock measurement. The suite also covers signed constant division/remainder, fixed-array traversal, loop-invariant arithmetic, repeated common-subexpression, and non-inlined function calls. Run all workloads with:

```bash
python benchmarks/rust_protea/run_benchmarks.py --workload all --runs 15 --warmups 3
```

Each workload also reports whole-process CPU utilization (CPU time divided by
wall time, so it can exceed 100% across threads) and sampled peak RSS for both
binaries. `--workload all` adds geometric-mean CPU and peak-RSS ratios. Peak
RSS is sampled from `VmHWM`; workloads shorter than a few milliseconds may
under-sample it.

### Measuring a small change reliably

The runner reports a ratio of central tendencies plus each side's median
absolute deviation (MAD). On a noisy desktop host the default settings can
report a 15–25% MAD, which is larger than most compiler changes are worth: a
1.06× result measured that way means nothing. Two settings make repeated runs
converge to under 1% MAD, enough to resolve a 5% difference:

```bash
python benchmarks/rust_protea/run_benchmarks.py \
    --workload common-subexpression --runs 51 --warmups 10 --stat min
```

- `--stat min` reports the fastest run of each side. Interference from other
  processes only ever makes a run slower, so the minimum is the most stable
  estimator here; `--stat median` and `--stat trimmed` with few runs are not
  sufficient for sub-5% comparisons.
- Keep the default CPU pinning. `--pin none` measured a 17–26% MAD on the same
  workload.
- Compare against the same run: rebuild both sides each time, and read the
  "matching checksum" line before trusting any timing.
- To measure a lowering change rather than a gap against Rust, build both
  binaries and compare them directly: `--ab OLD NEW` runs the two Protea
  binaries interleaved on one workload, checks that both print the expected
  checksum, and reports the ratio of mins plus the median paired ratio (below
  1.0 means `NEW` is faster). Rust's binary does not move with the compiler, so
  it cannot resolve a 1-3% change on its own.

### Where the CSE loop stands

The counted-loop affine reduction in `common-subexpression` now runs four-way:
`-O3` unrolls it with the closed form
`state = 2401 * state + 400 * index + 1266` (plus the per-half offsets derived
from `A^3 + A^2 + A + 1`) and feeds all four halves into one accumulator. The
loop-carried chain costs one `IMUL` (3 cycles) plus one `LEA` (1 cycle) per four
iterations, the body is 11 instructions per iteration against the Rust
reference's 11.25, and the ratio of mins against Rust is 1.042-1.052× (pinned,
21-31 runs across four sessions, matching checksum) for 5M iterations.

That is where it stops: four live halves leave no callee-saved register for the
loop bound or the latch counter, so both live in the frame and the pre-guard is
dropped, which is why the loop sits above 1.03× instead of at it. A variant with
one accumulator per half spilled the state and the counter to memory and
measured 6% slower than the shared-accumulator form.

Closed forms are required, not incidental. Replacing the closed form with
sequential `state = 7 * state + index + k` steps removes an `IMUL` per half but
puts two dependent update steps on the loop-carried path, and measured **1.81×**
slower against the reference (checksum still correct).


## API reference

See the [Protea API Reference](docs/api-reference.md) for the built-in functions, core types, standard-library modules, array methods, concurrency APIs, and CPU intrinsics in this release.

## Modules and imports

Protea uses `::` for module-qualified functions and `.` is reserved for instance fields/methods. Use `use` to import standard-library modules, Protea source modules, or assembly modules:

```protea
use std::io;
use std::array;
use std::time;
use std::io as io;
use "math.p"::{count_digits as count};
use platform as "platform.asm" { fn read_counter() -> i64; }

fn main() {
    var values: i64[] = array::new<i64>(4);
    values.push(42);
    io::println("values = ", values);
    var digits: i64 = count(42);
    var ticks: i64 = platform::read_counter();
    values.free();
}
```

A Protea source module exports `pub fn` functions, `pub type` structs and `type` aliases, `pub enum` enums, and `pub iface` interfaces (`prot iface` is visible across the compilation unit); their class implementations travel with them. Unmarked declarations are private to that module. Type fields are private by default: mark each field `pub` to export it or `prot` to expose it to the whole compilation unit. A `class` block and each of its methods also need explicit visibility: `pub class` raises the block's maximum to public, but a method is still private unless it is marked `pub`. To call `foo` from an importer, write `pub class N { pub fn foo }`; either permission alone is not enough. Separate modules can export functions with the same name because each module has its own namespace (`math::parse`, `json::parse`). A root module can also define its own `parse`. A source module may also overload one name by arity: `pub fn pick(label: &str)` and `pub fn pick(label: &str, weight: i64)` coexist, each gets its own symbol, and `pick(...)` calls are resolved at compile time by argument count. Two definitions with the same name and the same arity remain compile errors. Imports are resolved relative to the importing source file first, then the project directory. Cyclic imports and importing a second `main` entry point are rejected.

`use std::path::module;` resolves to `<stdlib-root>/std/path/module.pmod.yaml`, or to `<stdlib-root>/std/path/module.p` when no manifest exists. Fully qualified calls such as `std::io::println(...)` load the module automatically, without an import declaration. By default, `<stdlib-root>` is the bundled `stdlib/` directory. Set `PROTEA_STD_PATH` or pass `--std-path <directory>` to use another library root containing a `std/` folder. Module names are discovered from files, so a standard module can be written as ordinary Protea source without compiler changes. See [Standard-library modules](docs/stdlib-modules.md).

Quoted `.asm`, `.s`, and `.S` imports declare external Assembly functions and scalar globals; quoted `.p` imports expose another Protea module's public functions, types, enums, interfaces, constants, and globals. Import syntax, ABI rules, and the C-to-Assembly workflow are described in [Process termination and Assembly interoperability](#process-termination-and-assembly-interoperability). Assembly and source paths resolve relative to the importing file first, then the project directory. Selected functions use path-first braces: `use std::io::{println, print as write};` or `use "math.p"::{count_digits as count};`. A trailing `*` imports every public name from the module without a namespace: `use std::io::*;` or `use "math.p"::*;`. Groups can nest: `use dir1::{mod1::{fn1, var1}, fn2};`. An import whose public names are never referenced is a compile error; write `@unused` on the import to keep it intentionally (for example for a side-effect-only module). A short unquoted source import such as `use math;` resolves `math.p` relative to the importing file (then the project root). `mod math;` is the Rust-style declaration form and also accepts `math/mod.p`; inline `mod math { ... }` bodies are not supported yet. If two imported modules would use the same namespace, assign distinct aliases.

Quoted source imports normally use `.p`; an extensionless quoted import resolves like the unquoted form (`use name;`): next to the importer or in the project root, then in the library root. `use "./name.p"` is explicitly file-relative, and `use <package>::name;` reaches a module in the project's source directory. The retired `.protea` suffix is rejected.



### Process termination and Assembly interoperability

`std::process::exit(status)` terminates immediately with the requested numeric
status. It intentionally skips Protea destructors and process-exit hooks;
flush buffered output first. The existing `main -> error?` form remains useful
for returning an error message with failure status 1, or `null` on success.

Protea imports NASM `.asm` files and GNU Assembly `.s`/`.S` files. `.s` is
assembled directly; `.S` is preprocessed before assembly. To use an existing C
implementation, compile it to Assembly outside Protea, for example:

```sh
cc -S -O2 -fno-pie -fno-stack-protector helper.c -o helper.s
```

Then declare its exported symbols:

```protea
use "helper.s" {
    extern "C" fn c_add(left: i32, right: i32) -> i32;
    const MAX_ITEMS: i64;
    var shared_counter: i64;
    let read_only_counter: i64;
}
```

`var` imported data is mutable; `let` and `const` imported data are read-only. The
`extern "C"` declaration uses the Linux x86-64 System V ABI: integer/pointer
arguments use GP registers and floating-point arguments use XMM registers.
Every source-level external declaration is treated as `unsafe` automatically, so
the function that calls it must be marked `@unsafe` (see `docs/unsafe.md`):

```protea
@unsafe
fn add(left: i32, right: i32) -> i32 { helper::c_add(left, right) }
```

Scalar and pointer return values are supported. `@repr(C)` types may be
passed through raw pointers using the supported scalar, pointer, and nested
C-layout field subset; aggregates are not passed by value. Protea does not compile `.c` files itself. For native C interoperability, compile C
with GCC or Clang to GNU Assembly (`.s`), then import that assembly module.
Optimizations stay enabled for unrelated functions; functions that directly
access imported Assembly globals are conservatively excluded from local-state
optimization passes.

To use C without a C-to-Protea translator, compile it to GNU Assembly and import
the resulting `.s` file:

```bash
gcc -O3 -fno-pie -fno-stack-protector -S helper.c -o helper.s
```

Declare exported C symbols with `extern "C"` in Protea, then compile/link the
Protea program with the generated assembly module. Keep imported C functions
self-contained: Protea currently links with `ld` and does not automatically link
the C runtime or libc. For a standalone C program, use `gcc -O3 helper.c -o helper`.

## Standard library

### `std::io`

The old global `print` and `println` built-ins have been removed. Import `std::io` and call `io::print(...)`, `io::println(...)`, or `io::eprintln(error)`. `io::printf` accepts a string-literal template with `{}` and positional `{N}` placeholders, escaped `{{`/`}}`, and writes the formatted values without appending a newline. Formatting is selected from each argument's static type using formatter declarations in `io.pmod.yaml`; `i8[]` values are written as raw UTF-8 bytes, while other supported arrays are formatted as lists. Output is accumulated in a shared 4 KiB buffer and flushed automatically before process exit or when full. When a program consists only of compile-time-known stdout displays, Protea instead folds the formatted bytes into `.rodata`, coalesces consecutive `print`/`println` calls, and emits a direct Linux `write` syscall without linking the I/O runtime; a trivial `main` is lowered directly into `_start`. String literals retain the `&str` pointer-plus-UTF-8-byte-length representation elsewhere and are not promoted to heap-owned `String` values.

`io::write(data: &[u8])`, `io::write_all(data: &[u8])`, `io::write_i64`, `io::write_char`, `io::write_newline`, and `io::flush` expose fallible operations returning `(bytes_written, error?)`; both write functions accept a `b"..."` literal or any other `&[u8]` view. `io::read_line()`, `io::read_to_end()`, and `io::read_to_string()` return owned byte arrays, and `io::eprint` mirrors `io::print` on stderr. `io::read_exact(buffer, count)` fills a byte buffer exactly or reports an unexpected end of file, and `io::copy()` streams standard input to standard output until EOF, returning the byte count. `io::read_line()` (also `io::input()`) returns one owned line without its trailing newline; `io::read_all()` reads the remaining standard input. Both return owned `i8[]` byte arrays. `io::read_file(path)` reads a whole file into an owned byte array and returns `null` on failure. `io::write_file(path, text)` creates or truncates a file, and `io::append_file(path, text)` creates or appends; both return `(bytes_written, error?)`. `io::write_file_bytes(path, pointer, count)` writes a raw byte slice, so a builder can be saved without making a second copy. File paths may contain at most 4095 bytes and cannot contain NUL. Call `io::flush()` when output must reach the file descriptor before continuing or when you need to handle a write error explicitly. `io::eprintln(error)` flushes pending stdout output before writing the error to stderr. `io::print`/`io::println` are convenience formatting functions and do not return I/O errors.

### `std::display::x11`, `std::display::wayland`, audio and the 2D game engine

`std::display::x11` and `std::display::wayland` are dependency-free display
backends: the X11 client authenticates with the MIT cookie, the Wayland client
binds `wl_compositor`/`wl_shm`/`xdg_wm_base`/`wl_seat`, and both present frames
from a `std::gfx` canvas without libc, Xlib or libwayland. Both report input one
event at a time with `next_event` (key press/release, mouse buttons, pointer
motion, Enter/Leave) and turn keycodes into X11 keysyms with
`load_keymap`/`key_symbol`. `std::display::window` wraps them and opens a
Wayland window when a compositor is available, falling back to X11 otherwise.
The default is enough for most programs; to force one backend, use
`window::open_backend` with `window::BACKEND_WAYLAND` or
`window::BACKEND_X11` (an explicit backend does not fall back, so a missing
server is reported as an error):

```protea
use std::display::window;

var surface: Surface = window::empty_window();
// Wayland only:
let failure: error? = window::open_backend(
    &mut surface, 640, 400, "hello", window::BACKEND_WAYLAND
);
// X11 only: window::BACKEND_X11 does the same on X11.
// Automatic (the default in window::open): window::BACKEND_AUTO.
```
`std::io` exposes raw ALSA PCM output (`audio_open`, `audio_write`,
`audio_close`), implemented in assembly without libc or libasound. `stdlib/game`
builds a small non-std 2D engine on top of both:
window and 60 Hz loop, action-based input, scene fades, drawing primitives, a
bitmap font, hover/button helpers and synthesized sound effects. A project
imports it through a path alias (`"game" = ["../stdlib/game/game.p"]`) and
`use game;`; `examples/orb_drift` is a complete game project and
`stdlib/game/templates/game.p` a starter. See the [X11, Wayland and game-engine
section](docs/stdlib-modules.md#x11-windows) of the module guide.

### `std::string`

Import with `use std::string;`. Strings are owned `i8[]` UTF-8 byte arrays, so they use the normal dynamic-array ownership and automatic cleanup rules. `String` is currently a source-level alias for this owned byte-buffer type; `&String` borrows the array handle, while `&str` is a pointer-plus-byte-length slice. `string::new(capacity)` creates a builder, and `string::concat(left, right)` joins two borrowed `&str` slices with one exact-size allocation. Builder methods `append_str`, `append_i64`, `append_bool`, `append_char`, and `append_error` append in place; `append_range` copies a byte range without allocating and `truncate` keeps a prefix. Capacity grows geometrically, and each slice is copied in a block rather than rebuilding the full string.

`string::fmt("name={} ready={}", name, ready)` accepts a string literal with `{}` placeholders and escaped braces `{{` and `}}`. Positional placeholders `{0}`, `{1}`, etc. can reorder or repeat arguments; every supplied value must be used. Placeholder indices and types are checked at compile time; supported values are `&str`, `&i8[]`, `i64`, `u8`, `bool`, `char`, and `error`. Borrow an owned string with `&value` to include it without moving it. The formatter returns an owned `i8[]`. When used directly as an argument to `io::print` or `io::println`, the compiler streams its literal and formatted pieces into the existing output buffer without allocating an intermediate string. The receiver spelling `"name={}".fmt(name)` is equivalent and requires `use std::string;`.

### `std::display`

Import with `use std::display;` and call `value.to_string()`. The `ToString`
trait is implemented for every signed and unsigned integer width, `f16`,
`f32`, `f64`, `bool`, `char`, `error`, and `&str`; owning `String` values reach the
`&str` implementation through `Deref`, without moving the buffer. Each call
returns an owned `String`. Floats use fixed notation for magnitudes in
`[1e-15, 1e16)`, scientific notation outside that range, trim trailing
fractional zeros, and render `NaN`, `inf`, and `-inf`. See
`examples/display.p`.

### `std::array`

Import with `use std::array;`. Construct an array with the generic constructor `array::new<T>(capacity)` (for example `array::new<i64>(capacity)`, `array::new<f32>(capacity)`, `array::new<u8>(capacity)`). The element-type-specific spellings `array::new_i64(capacity)` and friends are no longer public; use `array::new<T>(capacity)`. Then use the same `Array` interface methods for every supported element type: `values.len()`, `values.capacity()`, `values.push(value)`, `values.get(index)`, `values.set(index, value)`, `values.pop()`, `values.insert(index, value)`, `values.remove(index)`, `values.clear()`, `values.contains(value)`, `values.clone()`, `values.sort()`, and `values.free()`. Mutating methods require a `var` binding; `clone()` creates independent storage. `sort()` orders scalar elements ascending in place; it uses insertion sort for small arrays, counting sort for `bool`, LSD radix sort for large integer arrays, and in-place heapsort otherwise. The radix pass skips digit positions that are zero in every key, so sorting small-magnitude integer keys avoids most of the full-array passes. The old suffixed utility functions (`push_i64`, `clone_i64`, etc.) are no longer public module functions; operation names are unsuffixed interface methods. Dynamic arrays support signed/unsigned integers, `f16`/`f32`/`f64`, `bool`, `char`, and `error` scalar elements.

### Concurrency: `std::thread` (with `task` and `runtime`), `std::async`, `std::channel`, and `std::sync`

`thread::spawn(fn(i64) -> void, argument)` and `thread::spawn_ptr(fn(*u8) -> void, pointer)` start an OS thread and return an opaque `*u8` handle, or `null` if the configured concurrency limit has been reached or the OS could not create the thread. `thread::spawn_bytes(fn(*u8) -> void, data, size)` copies the value at `data` into the child's own mapping before starting it (up to one 4096-byte page), so any value type can cross the thread boundary without keeping the caller's storage alive; use `size_of(value)` for the length. Call `thread::join(handle)` exactly once to wait for completion and release its stack/context; a second or stale join returns `false`. `thread::yield()` yields the calling thread; `thread::sleep_ms(ms)` sleeps for a nonnegative millisecond duration. `std::async` provides the same spawn operations with `async::await(handle)` as the join spelling. `std::thread::threads` exports a move-only `Thread` guard: import it with `use std::thread::threads;`, bind a successful handle with `Thread { handle: ... }`, and it joins at scope exit. Calling `Thread.join()` early is allowed; the runtime rejects the second join, so `Drop` cannot release the handle twice.

`std::thread::task` adds a reusable bounded worker pool. Create it with `task::pool_new(worker_count, queue_capacity)`, submit `fn(i64) -> void` work with `pool_submit` or `fn(*u8) -> void` work with `pool_submit_ptr`. The `pool_submit_batch` and `pool_submit_ptr_batch` variants enqueue multiple copies of one task/argument pair atomically, using one queue-lock acquisition and one notification; the complete batch is rejected if it does not fit. Wait for all accepted tasks with `pool_wait`, and stop/drain/join the workers with `pool_free`. Submission is non-blocking and returns `false` if the queue is full or the pool is stopping. `pool_free` drains already accepted tasks before joining workers; do not race pool destruction with submissions or waits. The worker count must fit under `runtime::parallelism()`. Each pool worker is still a native Linux thread, but workers are reused across tasks rather than created for every task.

`runtime::num_cpus()` reports the number of CPUs in the current process's affinity mask. `runtime::current_cpu()` reports the logical CPU on which the caller is running. `thread::current_id()` reports the Linux thread ID, and `thread::pin_cpu(cpu_id)` pins the calling OS thread to one allowed logical CPU (call it inside a worker to pin that worker). `runtime::maxprocs(0)` queries the effective concurrency limit; `runtime::maxprocs(n)` sets it to a positive value and returns the previous limit. `runtime::set_parallelism(n)` and `runtime::parallelism()` are descriptive alternatives. The limit is enforced when spawning: excess concurrent spawns return `null`, rather than being queued automatically.


`channel::new(capacity)` creates a bounded blocking MPMC `i64` channel. Its backing ring uses the next power-of-two physical slot count, while full checks still enforce the exact requested logical capacity; scalar indices therefore wrap with a mask, and batch copies use the physical stride. The physical stride is at least two slots (so a one-slot logical ring still has a spare slot for a consumer that has claimed a position but not yet read it), and the extra backing allocation is otherwise less than the requested ring size. MPMC producers reserve ring positions with CAS on TAIL and consumers claim them with CAS on HEAD, using one cache-line-padded slot per position that holds both the payload and its sequence word; neither endpoint takes a lock on the common path, and the sequence handshake also prevents a slot from being recycled before its payload has been read. On x86-64 the aligned payload store precedes the sequence publication and a consumer reads the payload before recycling the slot, so ordinary MOV ordering is sufficient. Only the full/empty futex registration path acquires the endpoint locks (always SEND before RECV) and rechecks the queue predicate before sleeping, preserving the no-lost-wakeup handshake. At `-O2`/`-O3` the compiler inlines the uncontended `channel::send` and `channel::recv` fast paths at each call site; full, empty, null, closed, or lost-CAS cases call the runtime blocking path. The specialized `channel::mpsc_send` and `channel::mpsc_recv` calls stay in the runtime, where the single consumer publishes HEAD to release a slot and does not rewrite the per-slot sequence. MPMC notifications account for multiple sleepers: each scalar send can wake one receiver, each scalar receive can wake one sender, and batch operations wake up to the number of values published or slots freed. `channel::send(channel, value)` blocks while full and returns `false` after close. `channel::recv(channel)` returns `(value, available)` and blocks while empty; after close, queued values are drained and then `available` becomes false. For multiple producers and exactly one consumer, `channel::mpsc_new`, `channel::mpsc_send`, and `channel::mpsc_recv` use the same sequence-backed bounded ring but specialize the single consumer: `mpsc_recv` owns HEAD and advances it with a plain store instead of a CAS, and it skips `MPMC_RECV_LOCK` on the common dequeue path, acquiring that lock only for the empty-queue wait registration. Publishing HEAD also releases the consumed slot, so the receive path performs no per-slot sequence rewrite; the producer's conservative HEAD check only admits a position whose previous use the single consumer has already consumed. Generic multi-consumer channels keep the per-slot probe and recycle. Producers reserve positions with CAS on TAIL and use a short bounded adaptive spin when a reservation collides or the ring is transiently full before entering the SEND -> RECV waiter-registration and FUTEX protocol. Per-slot sequence publication is fence-free: the payload is stored before the sequence word is published, and both park paths use a bounded `FUTEX_WAIT` so a registration racing the optimistic wake check recovers on the timeout. MPSC close blocks new reservations, lets pre-close reservations publish, and wakes blocked senders/receiver; queued values are drained before `mpsc_recv` reports unavailable. Do not call `mpsc_recv` concurrently from more than one thread; use `channel::new` when multiple consumers are required. For exactly one producer and one consumer, `channel::spsc_new`, `channel::spsc_send`, and `channel::spsc_recv` use a specialized blocking SPSC ring. SPSC construction places its 512-byte cache-line-separated header and power-of-two ring slots in one contiguous mapping; SPSC runtime and inline fast paths derive the slot base with `lea`, while MPMC channels retain separate header and ring mappings. At `-O2`/`-O3`, the compiler inlines the common send/receive path at the call site; full, empty, null, or closed cases use the runtime's blocking/FUTEX path. The separate `channel::spsc_try_send` and `channel::spsc_try_recv` operations are nonblocking: they return immediately when full/empty, do not park or wake the peer, and omit the blocking waiter protocol. They are suitable for caller-managed retry loops; use `thread::spin_loop()` as a CPU hint or `thread::yield()` when appropriate. The compiler inlines the try operations at `-O2`/`-O3`. For dedicated producer/consumer threads, `channel::spsc_spin_send` and `channel::spsc_spin_recv` combine the retry loop with the inline ring operation, keeping the channel/value in registers and avoiding the blocking waiter/FUTEX protocol. The opt-in `spsc_try_send_unchecked`, `spsc_spin_send_unchecked`, and `spsc_spin_recv_unchecked` variants are intended for fixed-count SPSC transfers with externally managed lifetime. `spsc_try_send_unchecked` returns `false` for a null handle or full ring, but omits the closed-state read. `spsc_spin_send_unchecked` retains the `bool` result (false for a null handle) and waits indefinitely while the ring is full; `spsc_spin_recv_unchecked` retains the `(value, available)` result (unavailable only for a null handle) and waits indefinitely while the ring is empty. Neither spin operation observes `channel::close`. Callers must keep the opposite endpoint active until the exact transfer count completes, must not close/free the channel concurrently, and must stop both endpoints before freeing it. At `-O3`, eligible single-direction loops using one stable SPSC handle keep their own monotonic HEAD/TAIL cursor in a callee-saved register across iterations; where register pressure permits, they also keep the endpoint-local cached peer cursor in a register and refresh it only when the ring appears empty/full. Eligible loops with no opaque calls (including nested retry loops containing only `thread::spin_loop()`, which lowers to `PAUSE`, and safe `break`/`skip` control flow) can additionally preload the channel handle in `r9` and the contiguous ring base in `rdi`, so the hot path avoids reloading the channel variable, shuffling the handle through argument registers, or recomputing the ring base for each element. At `-O3`, eligible loops also preload the immutable ring mask (and sender capacity) into scratch registers, removing repeated metadata loads from the per-element path. This is enabled only when the loop's scalar lowering cannot clobber those registers and no incoming argument occupies them; otherwise the header-backed path is retained. SPSC send payloads stay in `rsi` across the inline retry path. These volatile-register preloads are disabled when the loop makes other opaque calls or `r9`/`rdi` are allocated to locals/parameters; complex/high-pressure functions retain the cache-padded header fallback. Published HEAD/TAIL values are still written to the shared header for the other endpoint. This register-cursor optimization is deliberately disabled for reassigned, aliased, escaped, mixed-direction, or otherwise ambiguous handles. Both endpoints must use the spin APIs; they busy-wait and do not wake a peer using the blocking or try API. A closed receiver drains queued values before reporting unavailable. Do not mix spin/try operations with a blocking peer that may be parked, because these operations intentionally do not wake waiters. Do not use an SPSC handle with multiple producers or consumers. `channel::close` wakes blocked senders and receivers. `channel::free` is safe only after every concurrent user has stopped. `sync::waitgroup_new/add/done/wait/free` provides a futex-backed task counter for coordinating a known number of workers.

The direct `std::thread` and `std::async` APIs use one Linux thread per spawned task (1:1), with a fixed 1 MiB stack per task (taken from a static pool of 32 stacks that `join` returns for reuse) and a CPU-affinity-based concurrency cap. `std::thread::task` is a separate bounded pool layered over those native threads: it reuses a fixed set of workers and queues accepted tasks, but does not implement an M:N task scheduler, work stealing, stack growth, or language-level preemption. `maxprocs` caps active Protea child OS threads, including pool workers, rather than setting a pool size. CPU IDs refer to Linux logical CPU IDs in the system affinity mask, not a dense index into `num_cpus()`. Use channels or wait groups to coordinate tasks, check spawn handles for `null`, and always join handles before freeing shared state. See `examples/cpu_affinity.p` for explicit CPU pinning.

### `std::time`

Import with `use std::time;`. `time::now_ns()` returns monotonic nanoseconds, `time::unix_ns()` returns wall-clock Unix nanoseconds, and `time::thread_ns()` returns calling-thread CPU nanoseconds. These functions return `(value, error?)`. `time::print_utc()` writes the current UTC time as `HH:MM:SS UTC`. The time runtime automatically links the buffered I/O runtime because `print_utc()` flushes pending `std::io` output first, preserving output order.

### `std::os`

Import with `use std::os;`. The module wraps Linux x86-64 syscalls in
`std::os_native` and requires no libc. `os::getpid()` and `os::getppid()`
return process IDs; `os::getcwd()` returns the working directory as an owned
`String` (empty on failure); `os::chdir(path)` returns an error on failure.
`os::sysname()`, `os::hostname()`, `os::kernel_release()`,
`os::kernel_version()`, `os::machine()`, and `os::domainname()` read the
corresponding `uname` fields. `os::getenv(name)` reads `/proc/self/environ` and
returns an empty string when the variable is unset or unreadable;
`os::home_dir()` and `os::temp_dir()` are conveniences over it, with `/tmp` as
the `TMPDIR` fallback. `os::platform()` returns `"linux"`, `os::arch()`
returns `"x86_64"`, and `os::exit(status)` terminates immediately. Paths are
limited to 4095 bytes and the environment snapshot to 32768 bytes. See
`examples/os.p`.

### `std::fs`

Import with `use std::fs;`. The module wraps Linux x86-64 filesystem syscalls
in the internal `std::fs_native` module and needs no libc. `fs::mkdir(path)`
creates a directory with mode `0755`, `fs::create(path)` creates or truncates a
regular file with mode `0644`, `fs::remove(path)` deletes a file,
`fs::rmdir(path)` removes an empty directory, and `fs::rename(from, to)` moves
or renames an entry. These return `error?` with a static message on failure.
`fs::exists(path)`, `fs::is_file(path)`, and `fs::is_dir(path)` return `false`
when the path cannot be inspected, and `fs::size(path)` returns
`(bytes, error?)`. `fs::read_dir(path)` returns the entry names joined by
newlines, omits `.` and `..`, appends no trailing newline, and returns an empty
string when the directory cannot be opened. Entries are bare names, not joined
with the parent path. Paths are limited to 4095 bytes so they can be
NUL-terminated in a fixed buffer; the module does not expose permission,
ownerership, timestamp, or symlink metadata yet.

### `std::net`

Import with `use std::net;`. `net::listen(port)` creates an IPv4 TCP listener on
`0.0.0.0` with `SO_REUSEADDR` and `SO_REUSEPORT`, so several processes can share
one port. `net::accept`, `net::recv` (raw `*u8` buffer plus length), `net::send`
(a `&str` slice), `net::send_bytes` (a raw buffer plus length), `net::poll_fds`,
`net::set_nodelay`, `net::close`, and `net::shutdown` cover a blocking
connection-per-slot server. Fallible calls
return `(value, error?)`; `net::recv` returns 0 at end of stream. Sockets are raw
file descriptors (`i64`) and are not owned by the compiler, so every descriptor
must be closed exactly once.

### `std::http`

Import with `use std::http;`. `http::serve(port, handler)` listens, parses each
request line, collects the body, and calls `handler(method, path, query, body)`,
where `query` is the still-encoded query string and `body` is the collected
body; the four arguments are owned `String` values, since four `&str` arguments
would exceed the six argument registers. Up to 62 keep-alive connections are
multiplexed with `poll(2)` per worker, one worker thread per CPU (`SO_REUSEPORT`
shares the port). `http::serve_routes(port, routes)` serves several responses
from a newline-separated table of `METHOD /path body` lines: it parses the
request line, matches method and path (query strings are ignored), and answers
unmatched requests with `404 Not Found`. `http::query_value` splits parameters before
decoding, so encoded `&` and `=` inside a value round-trip, and
`http::decode_query` decodes a whole string; `http::query_value(body, name)`
reads `application/x-www-form-urlencoded` form fields from a collected body. The
handler returns the complete response, so routes can compute per-request bodies
and statuses. `http::res(body)` builds a `200 OK` response and
`http::res(status, body)` builds one with an explicit status code, and
`http::serve_connection(connection, response_text)` serves a single
already-accepted connection. Method tokens are matched verbatim, so `GET`, `HEAD`, `POST`, `PUT`, `PATCH`,
`DELETE`, `OPTIONS`, and other methods all work (matching is case-sensitive).
Header fields are not interpreted. `serve` reads `Content-Length`
bodies and decodes `Transfer-Encoding: chunked` bodies (chunk sizes,
extensions, trailers, and the final empty chunk are validated) up to 8192
bytes; larger bodies get `413 Payload Too Large` and the connection is closed,
and malformed chunk framing also closes it. `serve_routes` still does not
expose bodies: a `Content-Length` body closes the connection after the
response, while a chunked body is discarded incrementally so the connection
stays usable. Pipelined requests in one read are not split. See
`examples/http_server.p`, `examples/http_handler_server.p`, and
`benchmarks/http/` for runnable servers and the actix-web comparison.

### `std::json`

Import with `use std::json;`. `json::valid(text)` accepts any JSON value and
rejects trailing content. `json::has_key`, `json::string_value`,
`json::i64_value`, `json::f64_value`, `json::bool_value`, and
`json::raw_value` read a field from a top-level object; the typed accessors
return `(value, error?)` and validate the whole document first.
`json::has_path`, `json::raw_at`, `json::string_at`, `json::i64_at`,
`json::f64_at`, and `json::bool_at` accept dotted paths such as `user.name`
or `items.0` to reach nested objects and arrays; `json::array_length` counts
the elements of an array. Integers that do not fit `i64` return an error. `json::escape` and `json::quote` build string
literals for responses. Strings decode `\n`, `\t`, `\"`, `\\`, `\/`, `\b`,
`\f`, `\r`, and `\uXXXX` (including surrogate pairs); `i64_value` accepts only
integer syntax, `f64_value` also accepts fractions and exponents, and nesting
is limited to 64 levels. See `examples/json.p`.

### `std::map`

Import with `use std::map;`. A map has its own `Map` type, so a binding, a
parameter or a return value says "map" instead of the general `String`. The
JSON object lives in a buffer the map owns, and `Map::as_str` (or
`map::as_str`) is readable by `std::json` directly: `json::has_key`,
`json::raw_value`, `json::i64_value`, `json::has_path`, and the `*_at`
accessors all work on the same text. A declaration can start from a literal,
`var person: Map = {name: "ada", age: 36};`, where all-constant values are
rendered to one JSON text at compile time and copied once; a literal with
runtime values falls back to one `set` per member. `map::new()` creates a
dynamic map whose `set_*` functions grow the buffer as needed;
`map::new_static(capacity)` reserves a fixed capacity, and the `try_set_*`
functions never reallocate it, reporting an error when the new document would
not fit. `map::set_raw` stores any valid JSON value, so nested objects and
arrays are supported, while `map::get_*_at` reads them with dotted paths.
`map::set<T>` accepts scalars, `&str`, a `Map` (embedded without re-encoding),
and any named-field type with a `pub class T: ToJson` implementation; a function
value is rejected at compile time because it has no JSON spelling.
`map::add_null` and `try_add_null` insert a null member idempotently in one
scan. `map::get_*` return the same typed views as `std::json`, and
`map::get<T>` names the typed reader directly (`get<i64>`, `get<f64>`,
`get<bool>`, `get<String>`); the compiler lowers it to the matching `get_*`
call, so no generic body or per-call parsing rule is involved. `map::len`,
`map::has`, `map::has_path`, `map::keys_json` (a JSON array in insertion
order), `map::remove`, and `map::clear` complete the surface. A `Map` owns one
arena block and must be released with `map::free`; copies of the handle alias
the same text. New keys append in place and a replacement shifts the text around the old
value, so it does not re-serialize the object and insertion order is kept. A
removal is lazy: it unlinks the member and zeroes its bytes instead of moving
the tail. The next read that needs the text compacts the holes, so the output
is still the compact JSON spelling. A persistent hash index over the top-level
members makes lookup and insertion O(1) expected; a replacement still moves the
text tail (O(n) bytes) but no longer rescans or revalidates the document, and
the index follows the shifted offsets.
Keys may contain dots because map operations address top-level keys literally. Keys are text only (`&str`): numeric, float, char,
struct and function keys are not accepted, so `1`, `1.0` and `"1"` cannot name
the same member. A `*_at` path writes a literal dot as `\.` and a literal
backslash as `\\`, and `map::escape_path_segment` escapes a segment built
from untrusted text; `from_json` and object/array values passed to `set_raw`
reject duplicate keys at any depth. Use `std::dict` for a general
string-to-string map with O(1) operations, or `std::hashmap` for O(1) `i64`
values, when the JSON document does not have to be the live representation.
See `examples/map.p`.

### `std::set`

Import with `use std::set;`. A `Set` is its own type backed by a `std::map`
whose members are stored as `null` values, so the text is a JSON object such as
`{"a":null,"b":null}` that `std::json` can inspect with `has_key` through
`Set::as_str`. `set::new()` and `set::new_static(capacity)` mirror the map
constructors, and `set::add`/`try_add`, `set::has`, `set::remove`, `set::len`,
`set::clear`, `set::as_str`, and `set::values_json` (a JSON array in insertion
order) operate on it. `set::union(target, other)` adds every member of `other`,
and `set::intersection(target, other)` keeps only members present in both; both
take `&Set` and build a temporary hash index of decoded keys, running in O(n+m)
expected time. `set::parse`, `set::from_json`, and `set::is_set` accept any JSON
object, ignoring its values. Members are text (`&str`), the same key rule as
`std::map`. Adding an existing member is a no-op; removing an absent member
reports an error. A set owns an arena block, so release it with `set::free`.
See `examples/set.p`.

### `std::hashset`

Import with `use std::hashset;`. A `HashSet` is a hash-table set backed by an
arena, with keys of up to 4 bytes stored inline, so `add`, `has`, and `remove`
are O(1) expected time and building n members is O(n) expected time. It is the fast container when the JSON object
does not need to be the live representation; use `std::set` when insertion
order and direct `std::json` access matter.

`hashset::new()`, `hashset::with_capacity(capacity)`, and
`hashset::new_capacity(slots)` create a set; `with_capacity` sizes it for a
member count, and `hashset::reserve(target, additional)` grows an existing set
without rehashing. `hashset::add`, `has`, `remove`, `len`, `clear`, `union`,
and `intersection` operate on the handle. `values_json` and `to_json` produce
JSON
on demand, and `from_json`/`parse` accept any JSON object, so a hash set can
still cross the `std::json` boundary. Iteration follows table order, not
insertion order. A hash set owns raw memory and must be released with
`hashset::free`. See `examples/hashset.p`.

### `std::hashmap`

Import with `use std::hashmap;`. A `HashMap` is an open-addressing table of
string keys to `i64` values, the in-memory counterpart of `std::map`: `set`,
`get`, `has`, and `remove` are O(1) expected time and building n members is
O(n) expected time, with keys packed into the map's own arena so an insertion
never allocates per key. It is the fast container when the map does not need to
be a JSON document; use `std::map` when the JSON object must be the live value
or when values are arbitrary JSON.

`hashmap::new()`, `hashmap::with_capacity(members)`, and
`hashmap::new_capacity(slots)` create a map; `with_capacity` sizes it for a
member count and `hashmap::reserve(target, additional)` grows an existing map
without rehashing. `hashmap::set`, `get`, `get_or`, `has`, `remove`, `len`,
`capacity`, and `clear` operate on the handle; `set` overwrites an existing key
and `remove` reports an error when the key is absent. Iteration follows table
order, not insertion order. A hash map owns raw memory and must be released
with `hashmap::free`; `clear` empties it without releasing the table. See
`examples/hashmap.p`.

### `std::btree`

Import with `use std::btree;`. A `BTree` is an ordered string-to-`i64` map: an
order-8 B-tree whose keys stay sorted, so `set`, `get`, `get_or`, `has` and
`remove` take O(log n) comparisons. Keys are copied into arena-backed 64 KiB
chunks; a full chunk links to the next one, so growing the tree never copies
existing nodes. Removal marks a slot deleted and a later `set` of the same key
revives it, keeping removal O(log n). Use it when the map needs key order or a
logarithmic worst case; use `std::hashmap` for O(1) expected lookups and
`std::map` when the map itself must be a JSON document.

`btree::new()` creates an empty tree; `btree::set`, `get`, `get_or`, `has`,
`remove`, `len`, `clear` and `free` operate on the handle. A tree owns raw
memory and must be released with `btree::free`.

Iteration is in key order. `btree::first(&tree)` returns a `Cursor` positioned
at the smallest live key, and `btree::advance(&tree, &mut cursor)` moves it to
the next one; `cursor.valid` turns false past the largest key:

```protea
var cursor: Cursor = btree::first(&tree);
while cursor.valid {
    io::println(cursor.key, " ", cursor.value);
    btree::advance(&tree, &mut cursor);
}
```

`cursor.key` is a view of the tree's arena, so it is valid until the tree is
cleared or freed. Each step costs O(log n) comparisons and allocates nothing;
the walk skips tombstones left by `remove`. `benchmarks/map` measures the tree
against `std::hashmap`, `std::map`, C and Rust.

### `std::dict`

Import with `use std::dict;`. A `Dict` is an open-addressing table of string
keys to string values: `set`, `get_into`, `get_or`, `has`, and `remove` are O(1)
expected time, and building n members is O(n) expected time, with keys and
values copied into an arena the dict owns. It is the general map for data
structures; `std::map` keeps a JSON document as the live value, so every
operation there validates and copies the text. On the same workload at 1 000
members a lookup costs 54 ns here against 38 736 ns through `std::map`; see
`benchmarks/dict/RESULTS.md`.

`dict::new()`, `dict::with_capacity(members)`, and `dict::new_capacity(slots)`
create a map. `dict::set` overwrites an existing key, `dict::remove` reports an
error when the key is absent, and `dict::len`, `has`, `clear`, and `free`
complete the surface. `dict::get_into(target, key, &mut buffer)` copies the
value into a caller buffer with no allocation per read, and `dict::get_or`
returns an owned copy or a fallback. `dict::to_json` builds a JSON object of
strings on demand, so the result can cross the `std::json` boundary; there is no
`from_json` yet. Iteration follows table order, not insertion order. A dict owns
raw memory and must be released with `dict::free`. See `examples/dict.p`.

### `std::slab`

Import with `use std::slab;`. A slab is a generational slot table for
entity-like records: values live in reusable slots and every insertion returns
an `i64` handle that stays stable while other entries are removed, because the
handle carries both a slot index (low 32 bits) and the generation that owns it
(high 32 bits). A handle to a removed slot is rejected instead of silently
aliasing the next occupant, including after `slab::clear`.

`slab::new(capacity)` returns a table handle (`null` when the static pool is
exhausted, `0` selects the default capacity) and `slab::insert(table, value)`
returns a handle, or `0` on failure. `slab::get`, `slab::remove`, and
`slab::set` return `(value, error?)`/`error?` with `slab: null table`,
`slab: stale handle`, or `slab: slot out of range` diagnostics. `slab::contains`,
`slab::len`, `slab::capacity`, `slab::slot_count`, `slab::value_at`,
`slab::clear`, and `slab::free` complete the surface; `value_at` walks the
touched slots for a dense scan and reports a free slot as an error, so a loop
over `slot_count` can skip removed entries without a second lookup.

Insertion and removal are O(1): removal pushes the slot onto an intrusive free
list, so a table that churns at a fixed live count never grows, leaves no
tombstones, and reuses its slots in LIFO order. The slot block grows
geometrically and, while it is the newest static-pool reservation, extends in
place with no copy and no second block. Slot storage is `capacity * 16` bytes
for the value plus its generation word, so 512 live entities occupy 8 KiB.
`free` is a no-op like the other static-runtime handles. A 20,000-round
spawn/read/despawn benchmark of 512 entities completes with four syscalls total
(`write`, `execve`, two `clock_gettime`) and no mapping calls. See
`examples/slab.p`.

## Requirements on Arch Linux

```bash
sudo pacman -S --needed python nasm binutils
```

Python 3.10+, NASM, and GNU binutils (`ld`) are required. GCC and Clang are not required. Protea currently targets Linux x86-64 (including Intel Core and Core Ultra processors), not ARM64.

## Build and run

From the project directory:

```bash
./proteac.py examples/hello.p -o hello
./hello

# Standalone string example (a .p file is Protea source, not a Python script)
./proteac.py examples/strings.p -O2 -o /tmp/protea-strings
/tmp/protea-strings
```

### Project CLI

The project CLI provides a small Cargo-like workflow. It uses `Protea.toml`,
`src/main.p`, and `target/<profile>/`:

```bash
./protea.py new hello
./protea.py check --manifest-path hello/Protea.toml
./protea.py run --manifest-path hello/Protea.toml
./protea.py build --manifest-path hello/Protea.toml --release
```

From inside a project, omit `--manifest-path`; the CLI searches the current
directory and its parents. Arguments after `--` are passed to the executable:

```bash
cd hello
python3 /path/to/protea/protea.py run -- --example-argument
```

The generated manifest looks like this:

```toml
[package]
name = "hello"
version = "0.1.0"
edition = "2025"

[profile.dev]
opt-level = 1
cpu = "auto"

[profile.release]
opt-level = 3
cpu = "auto"
```

`package.main` (or `build.source`) can select another `.p` entry point.
`build.target-dir` changes the artifact directory and `build.std-path` selects
a custom standard-library root. Command-line `-O` and `--cpu` options override
the selected profile.

### Project path aliases

`Protea.toml` accepts TypeScript-style path aliases in a top-level `[paths]`
table. Targets are resolved from the project root (the manifest directory),
match one `*` wildcard, and may provide ordered fallback candidates:

```toml
[paths]
"@/*" = ["src/utils/*"]
"@" = ["src/utils/"]
"~/*" = ["src/shared/*", "vendor/shared/*"]
```

Use a quoted import to opt in. The `.p` suffix may be omitted:

```protea
use "@/math";
use "~/settings";

fn main() {
    @unused let value: i64 = math::answer();
}
```

Exact keys are tried before wildcard keys, and the wildcard with the longest
prefix wins. For each matching key, targets are tried in order; source targets
resolve to a `.p` file or a directory containing `mod.p`. Targets are always
resolved from the manifest directory, not from the importing file. Aliases
apply to quoted source imports (including selected imports); unquoted module
paths keep their existing relative resolution.

More examples:

```bash
./proteac.py examples/fibonacci.p -o fibonacci && ./fibonacci
./proteac.py examples/text.p -o text && ./text
./proteac.py examples/bytes_pointers.p -o bytes_pointers && ./bytes_pointers
./proteac.py examples/borrowing.p -o borrowing && ./borrowing
./proteac.py examples/register_pressure.p -o register_pressure && ./register_pressure
./proteac.py examples/register_loops.p -o register_loops && ./register_loops
./proteac.py examples/control_flow_math.p -o control_flow_math && ./control_flow_math
./proteac.py examples/for_match_guards.p -o for_match_guards && ./for_match_guards
./proteac.py examples/time.p -o time && ./time
./proteac.py examples/parallel.p -o parallel && ./parallel
./proteac.py examples/concurrency.p -o concurrency && ./concurrency
./proteac.py examples/match_guard_spill.p -o match_guard_spill && ./match_guard_spill
./proteac.py examples/cpu_dispatch.p -o cpu_dispatch && ./cpu_dispatch
./proteac.py examples/simd_avx.p -o simd_avx && ./simd_avx
./proteac.py examples/null_safety.p -o null_safety && ./null_safety
./proteac.py examples/error_handling.p -o error_handling && ./error_handling
./proteac.py examples/concise_features.p -o concise_features && ./concise_features
./proteac.py examples/dynamic_arrays.p -o dynamic_arrays && ./dynamic_arrays
./proteac.py examples/standard_library.p -o standard_library && ./standard_library
./proteac.py examples/modules_demo.p -o modules_demo && ./modules_demo
./proteac.py examples/assembly_import.p -o assembly_import && ./assembly_import
./proteac.py examples/power_trap.p -o power_trap && ./power_trap  # exits with status 103
```

Check a source file without assembling or linking:

```bash
./proteac.py examples/borrowing.p --check
```

Print the typed intermediate representation:

```bash
./proteac.py examples/borrowing.p --dump-ir --check
```

Choose an optimization level:

```bash
./proteac.py examples/fibonacci.p -O0 --check  # no IR passes; backend register allocation remains active
./proteac.py examples/fibonacci.p -O1 --check  # folding, identities, strength reduction, dead code
./proteac.py examples/fibonacci.p -O2 --check  # + constant propagation and dead stores
./proteac.py examples/fibonacci.p -O3 --check  # fixed point + logarithmic affine recurrence exponentiation + safe LICM
```

Select how the executable targets older and newer x86-64 CPUs:

```bash
./proteac.py examples/cpu_dispatch.p --cpu=auto -O2 -o cpu_dispatch
./proteac.py examples/cpu_dispatch.p --cpu=baseline -O2 -o cpu_dispatch_legacy
```

`--cpu=baseline` emits only the baseline x86-64 instruction paths. `--cpu=auto` emits CPUID feature checks only for features that the optimized program actually uses, runs those checks at process startup, and dispatches to an advanced instruction only when both the CPU and operating system support it. The portable path remains in the executable for older CPUs or virtual machines that mask the feature bit. AVX dispatch checks CPUID AVX + OSXSAVE and verifies XCR0 enables both XMM and YMM state with `XGETBV`; AVX2 additionally checks `CPUID.(7,0):EBX[5]`. It never executes `XGETBV` until OSXSAVE is reported.

The compiler writes generated NASM source next to the output executable by default. Override it with `--emit-asm`:

```bash
./proteac.py examples/bytes_pointers.p -o bytes_pointers --emit-asm /tmp/bytes_pointers.asm
```

Run the compiler's tests:

```bash
python -m pytest tests -q           # parallel by default through pytest-xdist
# or: make test
# serial fallback: python -m unittest discover -s tests -v  (or: make test-unittest)
```

Optional static checks (development only, the compiler has no runtime
dependencies):

```bash
python -m pip install mypy
python -m mypy                       # nine core modules, configured in pyproject.toml
ruff check protea tests
```

## Compiler architecture

The former single-file compiler has been split into small modules:

```text
proteac.py             single-file compiler CLI entry point
protea.py              project CLI (`new`, `init`, `check`, `build`, `run`)
protea/
  cli.py               Protea.toml project management and profiles
  lexer.py             tokenization
  parser.py            syntax and AST construction
  typesys.py           types, sizes, alignments, coercions
  sema.py              name/type checks, initialization, borrow checks
  ir.py                typed Protea IR (PIR) and IR printer
  optimizer.py          folding, propagation, strength reduction, dead-code and dead-store elimination
  registers.py          temporary-register pressure and spill planning
  codegen/              x86-64 NASM backend, one module per lowering area
    __init__.py         public API: Compiler, FunctionCompiler, peephole pipeline
    common.py          shared constants, display helpers, error tracing
    assembly.py         line-level peephole pipeline and register liveness
    compiler.py         program layout, .rodata, _start, externs
    function.py         FunctionCompiler assembled from the mixins below
    support.py          frame, registers, lookups, value plumbing
    allocation.py       live intervals and register assignment
    pressure.py         spilling pressure, operand choice and branch planning
    xmm.py              f64 homes, XMM trees, casts and float operations
    calls.py            call lowering, arguments and return placement
    statements.py       statement, block and multi-value lowering
    loops.py            while/for/for-in lowering and counted-loop forms
    expressions.py      expression lowering, addressing and comparisons
    aggregates.py       arrays, structs, pools, strings and formatting
    intrinsic_ops.py    built-in, intrinsic and SIMD lowering
    vector.py           vectorized reductions and affine loop updates
    concurrency.py      SPSC/MPMC and slab lowerings
    cleanup.py          Drop, ownership and resource cleanup
  driver.py             compilation pipeline, module imports, assembler/linker
  modules.py            Protea/assembly module loading and namespace resolution
  errors.py             compiler diagnostics
stdlib/std/<module>/       one directory per standard module: manifest, sources, templates
stdlib/std/io/io.asm       Buffered Linux x86-64 I/O runtime
stdlib/std/array/array.asm Width-aware scalar dynamic-array runtime
stdlib/std/time/time.asm   Linux x86-64 wall-clock and monotonic time functions
stdlib/std/fs/fs.p         Filesystem helpers (Protea source over fs_native)
stdlib/std/map/map.p       JSON-object maps with dynamic and fixed-capacity modes
stdlib/std/btree/btree.p   Ordered string-to-i64 B-trees with arena-backed nodes
stdlib/std/set/set.p       JSON-object sets over std::map
stdlib/std/net/net.asm     Linux x86-64 TCP socket and poll runtime
stdlib/std/http/http.p     HTTP/1.1 server helpers (Protea source module)
examples/               language examples
tests/                  compiler regression and optional native tests
```

The compilation pipeline is:

```text
source
  -> lexer
  -> parser / AST
  -> semantic analysis
  -> typed Protea IR (PIR)
  -> constant folding, strength reduction, constant propagation, dead-store elimination, and basic-block CSE (O2+)
  -> CPU feature requirement analysis + optional CPUID dispatch
  -> heuristic function-wide scalar register allocation (RBX/R12-R15), literal hoisting, expression-temp planning and spills
  -> NASM x86-64 + safe instruction selection + assembly peepholes
  -> object files + ld
  -> Linux executable
```

PIR is a typed tree IR: expressions have resolved type annotations, while statements preserve explicit control-flow structure. It is deliberately simpler than SSA, but it creates a stable boundary between semantic analysis, optimization, and machine-code generation. The backend uses a conservative live-interval allocator to assign up to five frequently reused scalar numeric and boolean parameters and locals to ABI-preserved registers when estimated expression pressure permits (`RBX`, then available registers from `R12`-`R15`). Non-overlapping straight-line lifetimes may share a physical register; loop-carried values are conservatively live across the entire loop, while compiler-generated CSE temporaries declared inside a loop retain iteration-local lexical lifetimes so sequential unrolled iterations can reuse registers. Address-taken values and compiler-generated match bindings remain stack-resident. Fixed-array range loops can keep their induction index and item binding in preserved registers, and short-lived common-subexpression temporaries are prioritized when they occur on hot paths. Large literal operands used in loops can also be hoisted into preserved registers before the function body. Simple scalar conditions branch directly from `CMP` without materializing a boolean in `RAX`, and left-associated arithmetic updates rooted at a register-local variable can update that register in place. Remaining expression temporaries use whichever `R12`-`R15` registers remain free, with stack spills when necessary. In safe call-free scalar leaf functions, otherwise-free caller-saved `R8`/`R9` can extend that temporary pool; they are reserved only when the function has no calls, division, string, membership, array/index, or SIMD lowering that could clobber them, and incoming argument registers are never reused. This is still a heuristic allocator, not a liveness-based graph-coloring or SSA register allocator. At `-O2` and above, basic-block CSE can reuse repeated pure scalar subexpressions across straight-line statements using input-version tracking; it deliberately avoids control-flow joins, address-taken inputs, memory access, short-circuit boundaries, side effects, and potentially trapping operations. Simple stack-local assignments evaluate the RHS before storing directly to the known slot, avoiding an unnecessary live lvalue address. Leaf functions that have only register-passed parameters, no local storage, no calls, and no address-taken parameters can omit the frame pointer and use incoming ABI registers directly. A final assembly peephole pass removes redundant self-moves, adjacent push/pop pairs, jumps to the immediately following label, and unreachable fall-through instructions after unconditional terminators.

## CPU targets and instruction selection

Protea keeps a portable x86-64 path and can add faster instruction paths when the running processor and operating system support them:

| Feature | Modern instruction | Portable fallback |
|---|---|---|
| POPCNT | `POPCNT` | SWAR population count |
| LZCNT | `LZCNT` | `BSR` plus zero handling |
| BMI1 | `TZCNT` | `BSF` plus zero handling |
| BMI2 | `SHLX`, `SHRX`, `SARX` for register-count shifts | `SHL`, `SHR`, `SAR` |
| AVX | 256-bit `VANDPD`, `VORPD`, `VXORPD` on raw bits | Four scalar 64-bit operations |
| AVX2 | 256-bit `VPADDQ`, `VPSUBQ`, `VPAND`, `VPOR`, `VPXOR` | Four scalar 64-bit operations |

`--cpu=auto` performs only the CPUID checks needed by the program before `main`. For AVX-family instructions, it also checks `OSXSAVE`, the AVX bit, and `XCR0[2:1]` via `XGETBV`; AVX2 is selected only after those checks and the AVX2 CPUID bit. Every vector intrinsic has a scalar fallback. `--cpu=baseline` omits the AVX instructions and CPU probing entirely.

The first SIMD interface is deliberately explicit rather than a first-class vector type. It operates on four consecutive `i64` lanes through raw pointers:

```protea
fn main() {
    var left: i64[4] = [1, 2, 3, 4];
    var right: i64[4] = [10, 20, 30, 40];
    var output: i64[4] = [0, 0, 0, 0];

    avx2_add_i64x4(&raw output[0], &raw left[0], &raw right[0]);
    output[0]
}
```

Available operations are `avx_and_i64x4`, `avx_or_i64x4`, `avx_xor_i64x4`, `avx2_add_i64x4`, `avx2_sub_i64x4`, `avx2_and_i64x4`, `avx2_or_i64x4`, `avx2_xor_i64x4`, and `avx2_cmpeq_mask_i64x4`. The last compares four `i64` lanes and returns a four-bit equality mask. Each takes `(dst: *i64, lhs: *i64, rhs: *i64)` and writes four lanes to `dst`. They use unaligned vector loads/stores, so 32-byte alignment is not required. These are raw-pointer intrinsics: each pointer must be valid for four consecutive `i64` values; partial overlapping ranges are unsupported. Exact in-place operation (`dst == lhs` or `dst == rhs`) is supported. Integer addition and subtraction wrap modulo 2^64, matching Protea's `i64` arithmetic.

The AVX-only bitwise functions use packed-double AVX bitwise instructions on the raw 256-bit patterns; they do not interpret the lanes as floating-point values. The current language does not yet have first-class vector values or floating-point vector arithmetic.

An explicit cast uses `value as Type`. Casts are available between fixed-width integer types, `char`, `bool`, `f16`, `f32`, and `f64`; structs, enums, pointers, references, ranges, and function values cannot be cast. Integer-to-integer casts truncate to the destination width. Float-to-integer casts truncate toward zero and saturate at the destination bounds (`NaN` becomes zero); float-to-bool treats nonzero values and NaN as true. Integer-to-`char` casts map invalid Unicode scalar values to U+FFFD. The compiler's integer operations use 64-bit wraparound semantics for addition, subtraction and multiplication. Signed division and remainder truncate toward zero. Division or remainder by a power of two uses a sign-correction sequence rather than `IDIV`, preserving the language's negative-number semantics. Constant division by zero is rejected during compilation; dynamic division checks for zero and the `INT64_MIN / -1` overflow case and exits with status 103 instead of raising a hardware divide exception. Runtime exponentiation uses exponentiation by squaring.

## Language tour

### Types

| Type | Meaning | Representation |
|---|---|---:|
| `i8`, `i16`, `i32`, `i64` | signed 8-, 16-, 32-, and 64-bit integers | 1, 2, 4, 8 bytes |
| `u8`, `u16`, `u32`, `u64` | unsigned 8-, 16-, 32-, and 64-bit integers | 1, 2, 4, 8 bytes |
| `f16` | IEEE-754 half-precision float (binary16); arithmetic widens to `f32` and rounds back to 16 bits; experimental, functions using it must opt in with `@experimental_f16` | 2 bytes |
| `f32`, `f64` | IEEE-754 single- and double-precision floats | 4, 8 bytes |
| `bool` | boolean | 1 byte in memory |
| `char` | Unicode scalar value | 4 bytes |
| `*T` | nullable raw pointer to `T` | 8 bytes |
| `&T` | non-null shared immutable reference to `T` | 8 bytes |
| `&mut T` | exclusive mutable reference to `T` | 8 bytes |
| `str` | unsized UTF-8 string data; use through `&str` | no standalone value |
| `&str` | borrowed UTF-8 string slice | 16 bytes |
| `String` | owned UTF-8 byte buffer (`i8[]` alias) | 8-byte handle |
| `&String` | reference to an owned string handle | 8 bytes |
| `error` | pointer to a static, NUL-terminated UTF-8 message; never `null` | 8 bytes |
| `error?` | optional `error`: `null` means "no error", a value means failure | 8 bytes |
| `T[N]` | fixed-size array of `N` elements | inline |
| `T[N][M]` | fixed-size array of `N` rows, each containing `M` elements | inline, row-major |
| `T[]` | growable scalar dynamic array handle (static `.bss` pool) | 8-byte handle |
| `Range<T>` | integer or `char` range with start, end, and inclusivity | 24-byte inline descriptor |
| `&str[]` | immutable process argument slice accepted by `main` | 8-byte handle |

Primitive type names are exact: Protea has no built-in numeric type aliases. Use the fixed-width spellings in the table (`i64`, `u32`, `f64`, and so on). Names such as `int`, `uint`, `float`, `double`, `byte`, and `short` are rejected as unknown types.

Numeric variables are not implicitly converted to one another, apart from the legacy `u8`-to-`i64` widening conversion. A numeric literal can be contextually typed by an explicitly annotated variable, parameter, return value, or same-typed expression when its value is representable in the destination type. Use `value as Type` for explicit conversions. Integer casts retain the low destination-width bits and then sign- or zero-extend; float-to-integer casts truncate toward zero and saturate, with NaN becoming zero. Integer-to-`char` casts replace invalid Unicode scalar values with U+FFFD. `bool` casts map zero to `false` and nonzero to `true`. `void` is permitted as a function return type, not as a variable or parameter type.

### User-defined types and function values

Protea supports fixed-layout named-field types and type aliases declared with `type` (`type Name { ... }` and `type Name = ...;`), fieldless enums, interfaces declared with `iface`, and method blocks declared with `class`. Use `class Type { ... }` for inherent methods and `class Type: Iface { ... }` to implement an interface. A plain `class` block is private, and its methods are private as well. Both levels must be granted: `pub class Type { pub fn f }` exports `f`, while `class Type { pub fn f }` and `pub class Type { fn f }` both keep it private. Use `prot` on both the block and the method for compilation-unit visibility. Type fields follow the same per-member rule: `pub type` exports the type, but each field still needs its own `pub` or `prot`. Methods use static dispatch and are lowered to ordinary functions; an implementation must provide every declared method with a matching signature. The colon separates the target type from its interface; `for` remains the loop keyword.

```protea
type Point { x: i64, y: i64 }
enum Axis { Horizontal, Vertical }

iface Magnitude {
    fn magnitude(self: &Self) -> i64;
}

class Point: Magnitude {
    fn magnitude(self: &Point) -> i64 {
        self.x * self.x + self.y * self.y
    }
}

class Point {
    fn shift(self: &mut Point, dx: i64) {
        self.x = self.x + dx;
    }
}
```

Rust-style spellings cover these declarations: `@derive(PartialEq, Eq)` on a named-field type generates a field-wise `eq` method, `@derive(Json)` generates `to_json(&self) -> String` and `from_json(&mut self, text: &str) -> error?` (see [Standard library](docs/stdlib-modules.md#data-modules)), `<Form as UsernameWidget>::get(&form)` and `Form::get(&form)` call a trait method by its declared name instead of through a receiver, and `@test` functions are compiled only with `--cfg test` (see [Conditional compilation](#conditional-compilation)). Explicit lifetimes such as `&'static str` are accepted on parameters and returns. `Clone`, `Debug`, and `Default` are not derivable because the compiler has no derive expansion for them (`io::print`/`io::println` already format named-field values with field labels), and `Box<dyn Trait>` is unavailable (there is no heap `Box`, generic type parameters, or vtable); use `iface` and `trait` static dispatch instead. Conversions follow the same model: implement a `from` method on a scalar target and a receiver-typed `into` method, as in `examples/rust_syntax.p`.

Methods and free functions can declare type parameters with `fn name<T>(...)`; each distinct set of type arguments is monomorphized into a concrete function. A generic method is called with explicit arguments, `value.name<i64>(...)`, while a generic free function may infer them from its arguments (`swap(&mut left, &mut right)`) or take them explicitly (`swap<i16>(&mut left, &mut right)`). Inference follows references, raw pointers, and dynamic-array parameters, and a generic function that omits `->` specializes to `void`. Generic methods currently require an explicit return type and are limited to inherent method blocks (`class Type { ... }`); generic interface implementations and trait constraints (`T: Trait`) are not supported yet.

Named-field types can be declared as local values, initialized with `Point { x: 1, y: 2 }`, and accessed or mutated through fields. Values of these types can be passed to and returned from Protea functions by value, which copies the aggregate into the callee frame (or into caller-provided storage for a return); `extern` C functions still take and return them through pointers, because the C ABI has no portable aggregate convention here. Types that need `Drop` remain reference-only by value. Dynamic-array fields are supported as move-only owned fields and are released recursively with their containing value; fixed-size array fields of scalar or pointer element types (`i64[3]`, `*u8[4]`) are supported and are initialized with an array literal inside the type's literal (`Holder { nodes: [null, null, null, null] }`), while recursive by-value fields are not supported. Printing a named-field value uses field labels (`Point { x: 1, y: 2 }`), and a `&str` field is initialized from any string slice. Enums currently have unit variants only (no tuple or record payloads); matching an enum must cover all variants or include an unguarded wildcard/binding arm.

Function values have an explicit `fn(ParamTypes...) -> ReturnType` type. Top-level functions can be used as values, and lambdas use `|name: Type| -> ReturnType { ... }` (or `|| -> ReturnType { ... }` for zero parameters). Lambdas are currently captureless: references to outer local variables are rejected. Function values use indirect calls and are not closures.

Attributes use the `@name` form. The legacy `#[name]` bracketed form is no longer accepted. Function attributes include `@inline`, `@inline(always)`, `@inline(never)`, and `@noinline`; the existing `inline fn` and `noinline fn` forms remain supported. At `-O2` and above, very small pure scalar leaf functions in the current source unit and imported Protea modules are automatically inlined to a fixed point. `@inline` opts a larger bounded leaf function into call-site expansion; `@inline(never)` and `@noinline` prevent body inlining, but a compatible scalar tail-position call may still become a jump. Inlining is restricted to expressions proven free of side effects and observable traps. Statement attributes include `@uninit` on a fixed-size array local: it skips the automatic zero-fill, so the program must write every element before reading it. This keeps large scratch buffers from expanding into per-byte initialization code; `stdlib/std/http/http.p` uses it for its connection buffers. `@unused` marks a local, function, public function, type, enum, variable, constant, or import that nothing references; without it such a declaration is a compile error. A later read or plain write counts as a use. Names beginning with `_` are exempt, and destructuring plus `for`/`for-in` bindings have no attribute position. `main`, test functions, trait methods, imported module internals, and trusted standard-library sources are not checked. Unreferenced imported declarations are also omitted from the generated Assembly.

### Conditional compilation

`@cfg(...)` removes items and statements before semantic analysis, so disabled code creates no functions, imports, locals, or runtime branches. Conditions support flags, `key = "value"`, and the combinators `all`, `any`, and `not`:

```protea
@cfg(linux)
fn platform_value() -> i64 { 11 }

@cfg(not(linux))
fn platform_value() -> i64 { 99 }

@cfg(all(unix, target_arch = "x86_64"))
fn portable_value() -> i64 { 22 }

fn main() {
    @cfg(feature = "extra")
    io::println("extra build");

    @cfg(not(feature = "extra"))
    io::println("standard build");
}
```

The built-in flags are `linux`, `unix`, `protea`, and `x86_64`; built-in keys are `target_os`, `target_arch`, `target_family`, `target_pointer_width`, `target_endian`, and `endian`. Add custom flags and features from the command line:

```bash
./proteac.py app.p --cfg debug_assertions --cfg 'feature="extra"' -o app
```

A disabled import is not resolved, so platform-specific imports can be guarded without requiring the file on every target. `@cfg` applies to item declarations and statements; it is not an expression form.

`@test` marks a function as test-only and implies `@cfg(test)`: the function is absent from ordinary builds and appears only when the `test` flag is enabled. Test functions must take no parameters and return no value. `./proteac.py tests.p --test -o tests` enables the flag, synthesizes a `main` that calls every top-level `@test` function in source order, builds the binary, and runs it; the command returns the binary's exit status. `--check --test` only verifies the file. Test mode requires at least one `@test` function and rejects sources that already define `main`. The synthesized runner is a single process with no isolation and no per-test reporting: tests run in source order, and a failed `assert` traps with exit status 104, which ends the run, so tests after the failing one do not execute and buffered `std::io` output from earlier tests is not flushed. Call the functions explicitly if you need a custom entry point or per-test reporting.

### Variables and initialization

```protea
let limit: i64 = 100; // immutable binding
var total: i64 = 0;   // mutable binding
let inferred = 42;    // type inferred from initializer
var also_inferred = 7;

use std::io;
var pending: i64;
pending = 42;
io::print(pending);       // no newline
io::println(pending);    // appends a newline
io::println(type(pending)); // "i64"
```

The `: Type` annotation is optional for both `let` and `var` when an initializer is present; the inferred type is the initializer's type. A bare integer literal defaults to `i64`, so annotate when a different width matters. Explicit types at function boundaries remain required. A `var` without an initializer still needs an explicit type, and an uninitialized `let` cannot be assigned later under the current immutability rules.

`let` bindings cannot be reassigned. `var` bindings can. For arrays, `let` also prevents element mutation and calls to mutating dynamic-array utilities; `var` permits them. `mut` is not a declaration keyword: it only marks exclusive references and borrowed parameters, as in `&mut T`. Module and Assembly globals follow the same rule: `var` is writable, while `let` and `const` are read-only; `const` additionally needs a literal initializer. Scalar locals must be initialized before they are read; the compiler performs definite-initialization analysis across branches and loops. Fixed-size arrays without an initializer are zero-filled; arrays with an initializer do not receive redundant pre-zeroing stores. Large zero fills (including `[0; N]` and explicit all-zero literals) are emitted as compact `rep stos` loops instead of one store per element. See `examples/zeroed_arrays.p`.

### Concise initialization and error propagation

Three forms remove the boilerplate that dominates the benchmark sources:

```protea
var zeros: i64[64] = [0; 64];          // repeat literal: value evaluated once
let (value, err) = time::now_ns();     // destructure a two-result call
let ticks = time::now_ns()?;           // yield the value, return the error half
```

A repeat count must be a nonnegative compile-time integer, and repeated elements must be scalar values; nested rows are written explicitly. Destructuring declarations work with `let` and `var`, infer both result types, and support scalar, raw-pointer, and `error` results. Either half may be discarded with `_`, as in `let (value, _) = f();`, without creating a binding. The `?` operator accepts an `error` value as before, and now also a `(T, error?)` result: in a function returning `error` it returns the error half directly, while in a function returning `(T, error?)` it returns `(zero, error?)`. The result type `T` must be a scalar, raw pointer, or `error`.

An array or slice can also yield its position. The index is an immutable `i64` starting at zero:

```protea
for index, value in values {
    total += index * value;
}
```

Ranges already yield their value itself, so the indexed form is limited to arrays and slices. When the value is not needed, bind it to `_` instead: `for _ in 0..n { ... }` or `for _ in values { ... }`.

A declaration can discard its value in the same way. `let _ = expr;` evaluates `expr` for its side effects, and `let _: Type = expr;` additionally checks the declared type. A discarded declaration creates no binding, so it can be repeated freely and cannot use `var`.

Numeric literals accept `_` as a digit separator (`100_000`, `0xFFFF_FFFF`) and an optional `_type` suffix that fixes the literal's type: `[0_u64; 16]`, `255_u8`, `1.5_f16`, `1.5_f32`. A suffixed literal must fit its type, so `128_i8` and `-1_u8` are compile-time errors. The suffix is usually clearer than an equivalent cast because it describes the value itself and keeps array element types explicit across a repeat literal.

`io::print(...)` writes values without a trailing newline, while `io::println(...)` appends one. Their formatters are selected statically. Scalar values support `i8`/`i16`/`i32`/`i64`, `u8`/`u16`/`u32`/`u64`, `bool`, `char`, `&str`, and `error`. Integer and character ranges also print directly in source notation, for example `1..=3` or `'a'..'z'`. Fixed-size arrays can be printed directly, including nested fixed-size arrays and arrays of `&str`, when their leaf element type has a scalar formatter; output uses nested list notation such as `[[1, 2], [3, 4]]` or `[a, e, o]`. Scalar formatters also cover `f16`, `f32`, and `f64`. Named-field values print as a record with field labels, for example `Point { x: 1, y: 2 }`, recursively for nested named-field fields; a field whose type has no scalar formatter (an enum, pointer, or function value) prints as that type name. Dynamic-array output remains limited to the manifest array formatters (`i8[]`, `i64[]`, and `&str[]`). `type(value)` returns a compile-time-known `&str` containing the Protea type name, such as `i64`, `bool`, `&str[3]`, `i64[]`, `i64[2][3]`, or `Range<i64>`. `len(array)` returns the element count for a fixed-size or dynamic array; fixed-size array lengths are folded to constants.

Shadowing is not supported in this version.

### Assertions and runtime traps

`assert(condition)` is a built-in statement-like expression that requires `bool`. If the condition is false, the process exits with status 104. Runtime failure statuses are: 101 for fixed-array bounds violations, 102 for null raw-pointer dereferences, 103 for division by zero, signed division overflow, or a negative runtime exponent, and 104 for a failed assertion. Constant division or remainder by zero is diagnosed at compile time. These traps are deliberately small and do not require libc.

### Go-style error returns

Protea uses explicit error values rather than exceptions. A fallible function returns its ordinary result and an `error` as the final result, following Go's common `(value, err)` convention:

```protea
fn divide(numerator: i64, denominator: i64) -> (i64, error?) {
    if denominator == 0 {
        return 0, error("division by zero");
    }
    return numerator / denominator, null;
}

fn divide_forwarded(numerator: i64, denominator: i64) -> (i64, error?) {
    return divide(numerator, denominator); // forward both return registers
}

fn double_if_valid(value: i64) -> (i64, error?) {
    var result: i64;
    var err: error?;
    result, err = divide_forwarded(value, 1);
    if err != null {
        return 0, err;                    // explicit error propagation
    }
    return result * 2, null;
}
```

Callers declare destinations explicitly (Protea deliberately has no `:=` operator), then use multiple assignment:

```protea
use std::io;
var value: i64;
var err: error?;
value, err = double_if_valid(21);
if err != null {
    io::eprintln(err);
    return err;
}
```

The blank identifier `_` discards a result without declaring storage for it: `_, err = io::write(b"hello")`. Two-result functions use Protea's internal pair-return ABI: the first result is returned in `RAX`, the second in `RDX`. An imported assembly function can use the same convention. Function signatures support exactly two scalar results at present. If one result is `error` or `error?`, it must be the second result. A single `-> error` or `-> error?` return is also supported. A pair-return call must be consumed by a two-destination assignment or forwarded by `return other_function(...)`; it cannot be used as an ordinary scalar expression.

`error` is a plain, non-nullable error value: it always refers to a message. `error?` is the optional form, and only an `error?` can hold `null`, the no-error value. `T | null` is an alternative spelling for `T?` (for example `error | null`); only `null` may appear on one side of the `|`. Assigning `null` to a plain `error`, returning it from a function declared `-> error`, or comparing an `error` with `null` is a compile-time error; declare the slot `error?` instead: `var err: error? = null;`. `error("message")` creates a static error value of type `error` pointing to a NUL-terminated UTF-8 string in `.rodata`, and it coerces to `error?` where needed. The argument must be a string literal and cannot contain an embedded NUL. This keeps errors heap-free, but intentionally means Protea does not yet support dynamically formatted error messages or Go's `error` interface. Errors can be passed to functions and returned to callers.

Error strings are emitted with non-local NASM symbols such as `__protea_string_0`. They are intentionally not dot-prefixed local labels: NASM scopes `.local` labels to the most recently defined non-local symbol, which would make a string referenced inside a function resolve to a different symbol. This also prevents a missing string symbol from cascading into misleading `label-redef-late` diagnostics for later branch labels.

`std::io` provides buffered formatting (`io::print`, `io::println`, `io::eprintln`), standard-input reads (`io::input`, `io::read_line`, `io::read_all`), whole-file reads, and fallible file and stream writes. Fallible writes return `(bytes_accepted, error?)` and handle partial writes and retry `EINTR`; `io::flush()` returns `(bytes_flushed, error?)`. Output is buffered and flushed automatically before process exit. See the standard-library overview above for signatures and behavior.

`std::time` exposes `time::now_ns() -> (i64, error?)` for monotonic elapsed-time measurements, `time::unix_ns() -> (i64, error?)` for realtime nanoseconds since the Unix epoch, `time::thread_ns() -> (i64, error?)` for calling-thread CPU time, and `time::print_utc() -> (i64, error?)` for a UTC `HH:MM:SS` line. Clock functions return the value in `RAX` and an error pointer (or `null`) in `RDX`. Do not use the realtime clock for elapsed durations because it can be adjusted. The time module uses Linux `clock_gettime` and `write` syscalls directly and does not require libc; `print_utc` first flushes buffered `std::io` output to preserve ordering. See `examples/time.p` for usage.

These returned errors are for expected, recoverable failures. Compiler-inserted safety traps (bounds, null dereference, invalid division and failed assertions) remain fatal process exits with the documented status codes; they are not silently converted into `error` results.

### Arrays

Fixed arrays remain inline in the function's stack frame. An unannotated integer array literal defaults to `i64`; its length is part of the inferred type. An array literal may be used directly as an expression, including as a `print`/`println` argument. Use `as T[N]` to construct a literal with an explicit element type; for a literal this is a type-directed constructor, not a runtime cast. The compiler checks each element against the destination type and writes it directly in the final representation. The same contextual typing applies to an explicitly typed local initializer:

```protea
use std::io;
let inferred = [1, 2, 3];                 // i64[3]
let words = [1, 2, 3] as u32[3];         // typed array construction, not a cast
let floats: f32[3] = [1, 2, 3];          // direct IEEE-754 values
io::println([1, 2, 3]);                 // prints [1, 2, 3]
io::println(words);                     // prints [1, 2, 3]

var bytes: u8[3] = [65, 66, 67];
bytes[1] = 90;
io::println(bytes[1]);
```

Fixed arrays can have multiple dimensions. `i64[2][3]` contains two rows of three `i64` values and is stored contiguously in row-major order. Initialize nested dimensions with nested literals, index one dimension at a time, iterate rows and then their elements, and print the entire value as a nested list:

```protea
use std::io;
let matrix: i64[2][3] = [[1, 2, 3], [4, 5, 6]];
io::println(matrix);                    // [[1, 2, 3], [4, 5, 6]]
io::println([[7, 8], [9, 10]] as i64[2][2]);
```

The current ABI does not pass fixed arrays by value as function parameters or return them; use a reference or a dynamic array when a function boundary is required. Dynamic arrays remain one-dimensional and use scalar element types.

Constant out-of-range indices are compile-time errors. Dynamic indices into fixed-size arrays get a run-time bounds check; a failed check exits the process with status 101. When the index is the counter of an enclosing counted loop whose bound is a literal no larger than the array (`for i in 0..N` or `while i < N` with a straight-line body and a positive constant step, `i += 7` included), the check is hoisted out of the loop, and a negative starting index is still trapped by one guard before it. A `while` reduction over a local or dynamic `i64` array with a literal bound is additionally lowered as an SSE2 sum (eight `paddq` accumulators, scalar tail, same post-state and negative-start trap); a dynamic array pays one length check first. A strided accumulation (`i += 7`) is emitted as a pointer walk with the accumulator in a register. Raw-pointer indexing has no length information, so it cannot be bounds-checked, but it does receive a null check and exits with status 102 if the pointer is null. Safe references point to one element and cannot be used for pointer arithmetic or indexing.

Dynamic arrays are supported for scalar element types (`i8`/`i16`/`i32`/`i64`, `u8`/`u16`/`u32`/`u64`, `f16`/`f32`/`f64`, `bool`, `char`, and `error`) through the Linux x86-64 `stdlib/std/array/array.asm` runtime, which the compiler links automatically when `std::array` is imported. A dynamic array is written `T[]` (for example, `i64[]` or `f32[]`); it is a handle to a 32-byte header containing length, capacity, data pointer, and element width. The header address stays stable when the data mapping grows; both header and data live in a static pool. Element storage uses the scalar's native width (1, 2, 4, or 8 bytes), and capacity grows automatically on `push` and `insert`. Struct, enum, and string-slice elements are not supported by this runtime yet.

### Ownership of dynamic arrays

Dynamic arrays (`T[]`, except the borrowed `&str[]` process-argument slice) are move-only owning handles. Initializing another binding from an owner, assigning an owner to another binding, passing it to a Protea function whose parameter is `T[]`, or returning it from a function transfers ownership. The source binding becomes unavailable after the transfer; using it again is a compile-time error. `clone()` allocates independent storage and is the explicit way to duplicate an array.

```protea
use std::array;

fn consume(values: i64[]) -> i64 {
    // This function owns the parameter and releases it on return.
    values.len()
}

fn main() {
    var first: i64[] = array::new<i64>(4);
    first.push(10);

    let second: i64[] = first;  // move; first is no longer usable
    let independent: i64[] = second.clone();
    let count = consume(second); // move into consume
    independent.free();
}
```

Owned array locals and by-value array parameters are automatically freed on function exit unless they have been moved or explicitly freed. Reassignment drops the previous value before installing the new owner. Explicit `free()` remains supported and consumes the handle; a later use is rejected. The destructor is supplied by `std::array`, so a function owning `T[]` must have that runtime module available. The command-line `&str[]` slice is borrowed and is never freed by Protea.

A function may borrow an array handle instead of taking ownership:

```protea
use std::array;

fn inspect(values: &i64[]) -> i64 {
    len(*values)
}

fn append(values: &mut i64[]) {
    (*values).push(20);
}

fn main() {
    var values: i64[] = array::new<i64>(2);
    let count = inspect(&values); // shared borrow
    append(&mut values);          // exclusive borrow
    values.free();
}
```

Mutating an array while a shared borrow is live, or moving/freeing it while any incompatible borrow is live, is rejected. Array mutation through `&mut T[]` is permitted. Dynamic-array owners declared inside loops receive per-iteration cleanup, including `break` and `skip` exits.

Ownership also covers named-field types with user-defined `Drop` (and types containing other Drop-managed types). Whole Drop-managed values can move between local bindings; source and destination ownership flags are transferred, and reassignment destroys the old destination first. Dynamic-array fields are owned by their containing value and released recursively at scope exit. Partial field moves are rejected. Custom destructors run at function and nested lexical-scope exits in deterministic order. This remains a subset of Rust's model: owned/growable strings are unsupported, and the borrow checker does not yet provide full Rust-style reborrowing or fully path-sensitive CFG analysis. Explicit lifetime annotations are accepted and checked for declaration and reference-parameter provenance. Direct field and constant-index loans are disjoint when their places do not overlap; dynamic indices remain conservative. Raw pointers, unsafe operations, and imported assembly remain outside the safe ownership guarantees. No garbage collector is used.

```protea
use std::io;
use std::array;
fn main() {
    var values: i64[] = array::new<i64>(1);
    values.push(10);
    values.push(20); // grows capacity when needed
    values[0] = 7;
    for value in values {
        io::println(value);
    }

    let snapshot: i64[] = values.clone(); // independent immutable copy
    io::println(type(snapshot));
    snapshot.free();
    values.free();
}
```

`let` dynamic-array bindings are immutable: their elements cannot be assigned and they cannot be passed to mutating utilities. `var` bindings permit indexed writes and mutating operations. Assignment transfers ownership rather than copying the handle; use `values.clone()` to create an independent copy. The `Array` interface exposes the receiver methods `len`, `capacity`, `push`, `get`, `set`, `pop`, `insert`, `remove`, `clear`, `contains`, `clone`, `sort`, and `free`. `array::new<T>` constructs typed storage; normal array operations use interface methods rather than namespace functions. Low-level native symbols remain in the assembly runtime but are not the recommended source-level API. `get`, `set`, `pop`, and `remove` report expected failures through an `error` result; `push` and `insert` return a boolean success value. Owners are automatically released when their function exits; call `values.free()` for earlier deterministic release. Do not use a handle after moving or freeing it. There is no garbage collector.

### Raw pointers

Raw pointers intentionally use explicit address-of syntax:

```protea
@unsafe
fn store_thirty_nine(pointer: *i64) {
    *pointer = 39;
}

fn main() {
    var value: i64 = 12;
    var pointer: *i64 = &raw value;
    store_thirty_nine(pointer);
}
```

`&raw` creates a nullable raw pointer. A raw pointer may be initialized or assigned from `null`, and raw pointers of the same pointee type can be compared with `==` and `!=`:

```protea
var value: i64 = 12;
var pointer: *i64 = null;
if pointer == null {
    pointer = &raw value;
}
if pointer != null {   // null checks stay safe
    *pointer = 99;     // inside a @unsafe function
}
```

Dereferencing (`*pointer`) or indexing (`pointer[i]`) a raw pointer is allowed only inside a function marked `@unsafe`, so the unchecked access is visible at the declaration. Creating, storing, passing, comparing, and null-checking raw pointers remains safe code; standard-library sources are trusted and do not need the attribute. `@unsafe` emits no code and does not relax any other check.

`f16` is experimental: a function that mentions it in a signature, local type, literal (`1.5_f16`), cast (`as f16`), or an inferred type coming from an `f16` call such as `array::new<f16>` must be marked `@experimental_f16`. Like `@unsafe`, the attribute emits no code; it makes the opt-in visible at the declaration so accidental half-precision use does not slip into ordinary code.

Protea inserts a run-time null guard before every raw-pointer dereference and raw-pointer index operation. SIMD intrinsics also check all three pointer arguments before reading or writing. A null dereference exits the process with status 102; it does not continue into a CPU page fault. Null can only coerce to a raw-pointer type when an explicit type provides context; `let p = null` is rejected. `null` cannot initialize `&T` or `&mut T`: safe references are non-null and must be created from a real place with `&` or `&mut`. Protea also rejects creating a safe reference from a raw-pointer dereference or raw-pointer index; keep such accesses raw rather than laundering an unchecked address into a safe reference.

These checks prevent null dereferences, **not every invalid-pointer bug**. A `*T` value is nullable by design, so check it with `if pointer != null` before using it; the generated dereference guard remains as a final backstop. Protea cannot currently prove that a non-null raw pointer is live, points to a sufficiently large allocation, is correctly aligned, or obeys aliasing rules. A dangling or arbitrary non-null pointer can still crash or corrupt memory. Imported assembly is also trusted to honor its declared contracts. Use raw pointers only when that unchecked behavior is intended; prefer safe references for ordinary borrowing.

### Arenas and custom allocation

`std::arena` provides an explicit Linux x86-64 bump arena for workloads that need custom allocation policy. `arena::new(capacity)` reserves its capacity (plus a 32-byte header) from a shared 64 MiB static pool, `arena::alloc(arena, size, alignment)` returns aligned raw storage, and `arena::mark`/`arena::rewind` support stack-like temporary regions. `arena::reset`, `arena::used`, `arena::remaining`, and `arena::contains` provide lifecycle and diagnostic operations; `arena::free` returns the slice to the static pool when it is the most recent allocation, and is a no-op otherwise (a bump allocator cannot move later live slices). Free slices in reverse allocation order to let a loop reuse the same space; anything still below a live allocation is reclaimed when the process exits. Allocation fails with `null` when the size, alignment, or remaining capacity is invalid, and `arena::new` fails once the pool is exhausted.

The arena is intentionally outside safe ownership tracking: allocations are raw pointers, are not dynamic-array owners, and do not receive automatic per-allocation drops. Free the arena exactly once, preferably from a `Drop`-managed wrapper whose destructor calls `arena::free`. This is the supported low-level custom allocator hook; it does not replace the standard dynamic-array runtime or let arrays select a user allocator.

### Heap-free builds

Builds are heap-free: dynamic arrays, strings, and `std::arena` draw on statically reserved `.bss` storage instead of `mmap`/`mremap`/`munmap`. A generated program issues no memory-mapping syscalls at all, including the `argv` slice: the startup wrapper writes it into a fixed static buffer. Array growth extends the current block in place while it is still the newest reservation of its region, so a geometric growth step costs neither a copy nor a second block; once another allocation has followed it, growth reserves a fresh static block and copies. `free()` is a no-op because the reservation is reclaimed when the process exits. Arrays and strings draw on a 256 MiB shared pool plus sixteen 16 MiB per-thread shards keyed to the first sixteen static thread stacks: a spawned thread allocates from its shard without taking the lock and falls back to the shared pool when the shard is exhausted, while the main thread and callers whose stack is not a static thread stack use a dedicated 16 MiB lock-free shard; only later stack slots or exhausted shards take the shared lock. Arenas use a separate 64 MiB pool. Allocation fails cleanly (`null`, a failed `push`, or a failed `insert`) when every region serving the caller is exhausted. The shared array/string pool and the arena pool take a spinlock per allocation, so arrays, strings, and arenas can be created from several threads; mutating one array handle from several threads still needs external synchronization, and each arena remains single-owner as documented. `benchmarks/heapless_pool/` measures both the lock and the shard speedup (see `benchmarks/heapless_pool/RESULTS.md`); CI runs it through `make bench-pools`, whose `--check` mode fails below a 3x shard speedup or above 150% uncontended lock overhead.

There is no heap allocator, but the bundled concurrency modules work anyway. `std::thread`, `std::async`, and `std::thread::task` take thread stacks, thread-scope handles, and task-pool control blocks from static pools: a spawn returns `null` once the 32-stack pool is exhausted, and `join` returns the stack for reuse. `std::sync` handles come from a 128-slot pool, and a `sync::*_new` call returns `null` when it is exhausted. `std::channel` headers, rings, and MPSC sequence arrays come from one 8 MiB static region; `free` only marks the end of use, and a constructor returns `null` when the region is exhausted. Imported assembly that maps memory is rejected at compile time: files are scanned for `mmap`, `munmap`, or `mremap` and produce a diagnostic. `std::io`, `std::string`, `std::json`, `std::net`, `std::os`, and `std::time` do not map memory and remain available.


```sh
./proteac.py app.p -O2 -o app                 # static pools, no allocator
./proteac.py tests.p --test -o tests          # same for test binaries
```

```protea
use std::arena;
use std::io;

type Scratch { handle: *u8 }
class Scratch: Drop {
    fn drop(self: &mut Self) { arena::free(self.handle); }
}

fn main() {
    var scratch: Scratch = Scratch { handle: arena::new(4096) };
    let mark: i64 = arena::mark(scratch.handle);
    let bytes: *u8 = arena::alloc(scratch.handle, 16, 8);
    *bytes = 65;
    io::println(*bytes);
    arena::rewind(scratch.handle, mark);
}
```

### Safe references and borrowing

```protea
use std::io;
var score: i64 = 10;
let shared: &i64 = &score;
io::println(*shared);

let exclusive: &mut i64 = &mut score;
*exclusive = 42;
```

The borrow checker enforces these core rules for direct local reference bindings and dynamic-array owners:

- Multiple shared (`&T`) borrows of the same owner may coexist.
- A mutable (`&mut T`) borrow cannot coexist with another live borrow.
- The original owner cannot be written while borrowed.
- The original owner cannot be read while an exclusive mutable borrow is live.
- Writing through `&T` is rejected; writing through `&mut T` is allowed.
- Dynamic arrays cannot be moved, freed, or mutated while conflicting borrows are live.
- Dynamic arrays cannot be mutated while being iterated with `for-in`.
- Borrow lifetimes end after the reference's last syntactic use (a basic non-lexical-lifetime rule).
- Returning a reference created from a function's local stack slot is rejected. A function may return an existing reference parameter.

This is a conservative implementation, **not Rust's complete borrow checker**. It supports direct local shared/exclusive borrows, basic reborrowing, explicit lifetime annotations, last-use loan expiry, and disjoint direct places for named-field type fields and constant array indices. Dynamic indices and whole-root accesses remain conservative. It does not yet implement full Rust-style reborrowing or a fully path-sensitive CFG analysis; explicit lifetime annotations are checked but do not replace that CFG proof. Dynamic arrays, including dynamic-array fields inside named-field types, and types with custom `Drop` are destroyed at function and nested lexical-scope exits, including loop-body `break` and `skip`; Drop-managed values can move as wholes between local bindings. Owned/growable strings remain unsupported. Raw pointers and imported assembly are unsafe escape hatches. Do not infer complete memory safety from acceptance by this compiler.

### Ownership, moves and destructors

A `T[]` dynamic array and a named-field type that implements `Drop` have one owner. Moving an owner transfers it and makes the source unavailable; `clone()` is the explicit way to duplicate a dynamic array. Drop-managed values can move between local variables, but individual fields cannot be moved out. Assignment destroys the old destination before taking the new value.

```protea
use std::io;

type Guard { id: i64 }
class Guard: Drop {
    fn drop(self: &mut Self) { io::print(self.id); }
}

fn main() {
    var source: Guard = Guard { id: 1 };
    var destination: Guard = Guard { id: 2 };
    destination = source; // emits 2
} // emits 1; the moved-from source is not dropped again
```

Destructors run in reverse local declaration order at function and nested-block exits, and on loop `break`/`skip` exits. For a type containing Drop-managed fields, its own destructor runs before its nested fields are destroyed. Arrays still require `use std::array;` so the `array_free` runtime is linked.

### Strings and characters

String and character values are UTF-8 at the I/O boundary. For fallible output, use `io::write` or `io::write_all` (`&[u8]`), `io::write_char`, `io::write_i64`, and `io::write_newline`, which return `(i64, error?)`; `io::eprint` writes to stderr without a newline. The buffered `io::print` and `io::println` formatters are convenience functions for code that intentionally handles write errors only at flush/exit.

```protea
use std::io;
let greeting: &[u8] = b"Hello, Protea!";
var written: i64;
var err: error?;
written, err = io::write_all(greeting);
if err != null { return err; }
written, err = io::write_char('λ');
if err != null { return err; }
```

`char` is a Unicode scalar value, not a UTF-8 byte. `&str` is a pointer-plus-byte-length pair over UTF-8 data. String literals live in `.rodata`; passing or returning the pair does not allocate or copy string bytes. `String` is currently an alias for the owned `i8[]` byte-buffer representation exposed by `std::string`; it is not yet a distinct nominal type with its own destructor or Rust-style `&String`-to-`&str` coercion. Use `&str` for borrowed UTF-8 slices.

### Operators and precedence

Protea supports fixed-width signed and unsigned integer arithmetic (`i8` through `i64`, `u8` through `u64`), IEEE-754 floating-point arithmetic (`f16`, `f32`, and `f64`), and boolean logic. Binary arithmetic normally requires both non-literal operands to have the same type; numeric literals may be contextually converted when representable. Operators, from lowest to highest precedence:

| Precedence | Operators | Meaning |
|---:|---|---|
| 0 | `..`, `..=` | half-open / inclusive integer range (for-in) |
| 1 | `\|\|`, `or` | boolean OR (short-circuit) |
| 2 | `&&`, `and` | boolean AND (short-circuit) |
| 3 | `\|` | bitwise OR |
| 4 | `^` | bitwise XOR |
| 5 | `&` | bitwise AND |
| 6 | `==`, `!=` | equality / inequality |
| 7 | `<`, `<=`, `>`, `>=`, `in` | ordered comparison / array membership |
| 8 | `\|>`, `<\|` | pipeline application; `\|>` left-, `<\|` right-associative |
| 9 | `<<`, `>>`, `>>>` | left, arithmetic-right, logical-right shift |
| 10 | `+`, `-` | addition / subtraction |
| 11 | `*`, `/`, `%` | multiplication / division / remainder |
| 12 | `**` | integer exponentiation; right-associative |

Unary operators are `+`, `-`, `!` (also `not`), `~`, address-of, and dereference. `!`, `not`, `&&`, `and`, `||`, and `or` operate on `bool`. The word forms are aliases for the symbolic forms. Boolean AND/OR short-circuit: the right operand is evaluated only when needed.

`|>` feeds a value into a function and `<|` applies a function to the value on its right, so `5 |> double` and `double <| 5` both mean `double(5)`. They bind tighter than comparisons and boolean operators but looser than arithmetic: `x + 1 |> double` pipes the sum and `x |> double == 6` compares the result. `|>` associates left (`3 |> double |> inc` is `inc(double(3))`) and `<|` associates right (`double <| inc <| 1` is `double(inc(1))`). A call on the function side receives the piped value as its first argument, so `x |> add(10)` is `add(x, 10)` and `x |> Type::method(10)` passes `x` as `self`; a bare method reference receives it as the only argument (`value |> builder.append`). Piping into a method call that already names its receiver (`x |> builder.append(1)`) is rejected, and the value must have a callable name on the function side. Pipelines lower to ordinary calls in the parser, so they add no runtime cost.

`^` is bitwise XOR; boolean XOR is not currently a separate operator. Comparisons produce `bool`. Signed integers use signed ordering, unsigned integers and `char` use unsigned ordering, and floats use IEEE-754 comparisons (including unordered/NaN behavior). `>>` sign-extends signed integers; `>>>` shifts in zero bits. Shift counts are masked to the low six bits for 64-bit operands and to the low five/four/three bits for 32-/16-/8-bit operands.

Integer addition, subtraction, multiplication, and shifts retain the low bits of the destination width (two's-complement wrapping for signed types). Integer `/` truncates toward zero and `%` returns the corresponding signed or unsigned remainder. Division by zero and signed minimum-value divided by `-1` trigger a controlled arithmetic trap (status 103). `f16`, `f32`, and `f64` support `+`, `-`, `*`, and `/`. `f16` values are stored as binary16 but arithmetic widens both operands to `f32` and rounds the result back to binary16; this is portable software conversion, not native half-precision arithmetic. Remainder, bitwise operations, shifts, and exponentiation are integer-only. `**` currently remains an `i64` operation, accepts only non-negative exponents, and uses exponentiation by squaring. `f128` is not provided: x86-64 has no binary128 hardware, and a real implementation would require 16-byte values plus a software-float ABI (libgcc's `__addtf3` family); use `f64` or an external quad-precision library when that precision is genuinely required.

The backend uses immediate operands where possible. For signed `i64`, multiplication by a literal power of two is emitted as a shift (and optionally a negation); division and remainder by a literal power of two use a sign-bias plus arithmetic shift; other nontrivial signed integer constants use a precomputed magic multiplier and correction sequence to avoid `IDIV`, preserving truncation-toward-zero semantics. Constant expressions are folded in the PIR optimizer. These are local code-generation optimizations, not a promise that every arithmetic expression is optimal on every CPU.

Compound assignment is supported for arithmetic/bitwise operators: `+=`, `-=`, `*=`, `/=`, `%=`, `&=`, `|=`, `^=`, `<<=`, `>>=`, and `>>>=` where the underlying operator is valid for the operand type. Prefix `++i`/`--i` and postfix `i++`/`i--` are supported on mutable integer local variables; prefix returns the updated value and postfix returns the previous value.

### Control flow, arrays and membership

```protea
// Three-clause loop with one initializer and one post action
for i = 0; i < 10; i++ {
    if i == 3 { skip; }
    if i == 8 { break; }
}

// Multiple initializers and post actions; no walrus operator is used.
var i: i64 = 0;
var b: i64 = 0;
for n = 0, a = 0; i < 10; n++, b = 1 {
    i++;
    total += n + a + b;
}

// Condition-only and infinite loops
for total < 100 { total += 1; }
for { if done { break; } }

// Iterate a fixed-size array by value
for value in numbers {
    total += value;
}

// Python-style membership test on a fixed-size array
if 42 in numbers { io::println(1); } else { io::println(0); }
```

A three-clause `for` accepts comma-separated initializer and post-action lists: `for n = 0, a = 0; condition; n++, b = 1 { ... }`. A bare `name = value` in the initializer declares a mutable inferred loop variable unless that name already exists, in which case it assigns to the existing variable. Header-declared variables are visible in the condition, post actions, and loop body, but not after the loop. `var name: type = value` and `let name = value` are also accepted in the initializer. The walrus operator `:=` is not part of Protea. `for item in array` iterates the elements of a named fixed-size or dynamic array. `for n in 1..6` iterates `1` through `5`; `for n in 1..=6` includes `6`. Ranges are values of type `Range<T>` (`T` is an integer type or `char`), with `.start`, `.end`, and `.inclusive` fields. They can be inferred or explicitly typed, copied, assigned, passed to Protea functions (including directly as `sum(1..=5)`), and iterated. Range loops snapshot their endpoints and inclusivity when iteration begins. The loop item is an immutable per-iteration scalar copy. `value in array` returns `bool` and performs a linear scan (O(n)); the right operand must be a named fixed-size or dynamic array. Neither construct allocates memory. `break` exits the innermost loop and `skip` advances it to the post-action list (or range increment); `continue` is not a keyword and now reports a rename error. Loops can be labeled (`'outer: for ...`) and `break 'outer` / `skip 'outer` target that loop; labeled jumps run cleanup for the scopes they leave, including nested loop locals.

`if` supports `else if`, and it can also be used as a value-producing expression:

```protea
let label: i64 = if score >= 90 { 1 } else if score >= 60 { 2 } else { 0 };
```

`match` is the Rust-like switch expression. `switch` is accepted as an alias:

```protea
let class: i64 = match score {
    value if value >= 90 => 1, // binding + guard
    0 => 0,
    1..=10 => 1,       // inclusive range
    11..20 => 2,       // exclusive upper bound
    30 | 31 | 32 => 3, // alternative patterns
    _ => 4,            // wildcard / default
};

// `if let` / `while let` test a refutable pattern against a value
if let Axis::Horizontal = axis {
    io::println("horizontal");
} else if let 1..=3 = attempts {
    io::println("retrying");
}
while let 1..=3 = remaining {  // re-tested at the top of every iteration
    remaining -= 1;
}
```

`if let` and `while let` accept the same patterns as `match` arms (literals, `|` alternatives, integer/`char` ranges, and enum variants) and compile to the same comparison dispatch. A plain binding pattern is rejected because it can never fail: use an ordinary `let` declaration for that, since bindings are immutable and are not unwrapped from enum payloads (Protea enum variants carry no data). `while let` also rejects a wildcard pattern, which would never end the loop.

Match arms return the same type. Guards use Rust-like `pattern if condition => expression` syntax. An identifier pattern binds the matched scalar immutably within that arm, so `n if n > 10 => n * 2` is valid. Guards must have type `bool`; guarded arms do not count toward exhaustiveness because their conditions may be false. Boolean matches must cover both `true` and `false` or include an unguarded `_`/binding arm; other match types require an unguarded `_`/binding arm because full value-domain exhaustiveness is not inferred. Supported patterns are integer, `u8`, `char`, and boolean literals; identifier bindings; `|` alternatives for non-binding patterns; ranges for `i64` and `char`; and `_`.

### Functions and returns

```protea
fn add(a: i64, b: i64) -> i64 {
    a + b // implicit return of the final expression
}

fn double(value: i64) {
    value * 2 // implicit return of the final expression
}
```

A final expression without a semicolon is returned implicitly, so a trailing `ret` is not required. A function returning two values accepts the same form with both expressions: `3 + 4, 0` as the last statement returns `7` and `0`, exactly like `ret 3 + 4, 0;`, and a terminal `if`/`else` may give each branch its own pair. The signature may be written `-> (i64, error?)` or, as shorthand, `-> i64, error?`. `ret expression;` and `ret;` are available for early exits. A function that falls through without a tail expression returns zero in the current backend. A function with no value-returning expression is inferred as `void`. An `fn main() -> error?` that reaches the end returns a null error implicitly.

`main` normally takes no parameters and does not return an integer process status. A normal entry point is `fn main()`: it exits with status 0, and any final expression is evaluated for side effects but its value is discarded. Integer-returning entry points such as `fn main() -> i64` are rejected.

To receive command-line arguments, declare one immutable `&str[]` parameter. The slice includes the executable path at index `0`, matching Go's `os.Args` and Rust's `std::env::args`; user-supplied arguments begin at index `1`. Use `len(args)` for the count, `args[index]` for indexed access, and `for argument in args` to iterate. Each item is a borrowed `&str`; the argument bytes remain owned by the operating system's initial process stack and are not copied. The slice itself is constructed by the startup wrapper and cannot be mutated.

```protea
use std::io;
fn main(args: &str[]) {
    io::println("argument count:");
    io::println(len(args));
    if len(args) > 1 {
        io::println("first user argument:");
        io::println(args[1]);
    }
    for argument in args {
        io::println(argument);
    }
}
```

Build and run with:

```bash
./proteac.py examples/command_line_args.p -o command_line_args
./command_line_args hello world
```

For Rust-style error reporting, declare either `fn main() -> error?` or `fn main(args: &str[]) -> error?`. Returning `null` means success (exit status 0). Returning a non-null `error`, usually created with `error("message")` or propagated from a fallible function, makes the startup wrapper print `Error: message` to stderr and exit with status 1. A non-optional `fn main() -> error` is also accepted, but then the function must always return an error value and cannot return `null`. Ordinary `fn main()` remains `void` by default and exits with status 0 when it completes normally. The complete out-of-bounds dynamic-array example in `examples/array_error_exit.p` intentionally returns an error; build and run it with:

```bash
./proteac.py examples/array_error_exit.p -o array_error_exit
./array_error_exit
printf 'exit status: %s\n' "$?"  # 1
```

For example, a minimal entry point is:

```protea
use std::io;
fn main() -> error? {
    var written: i64;
    var err: error?;
    written, err = io::write(b"hello\n");
    if err != null {
        ret err;
    }
    ret null;
}
```

`null` is the only null literal. `nil` is not a keyword and, unless declared as an ordinary identifier, produces an unknown-variable error.

### Assembly imports

Assembly modules are imported explicitly and their ABI is declared in the `use` block. The imported file stem provides its canonical module namespace:

```protea
use std::io;
use "native/platform.asm" {
    fn target_arch_tag() -> i64;
}
fn main() {
    io::println(platform::target_arch_tag());
}
```

The declarations are the API; the imported NASM file supplies the implementation. Imported functions must export matching global symbols and obey Protea's assembly ABI (System V general-purpose argument-register order, with floating-point bit patterns carried in general-purpose registers). For ordinary printing, use `std::io` rather than importing low-level output symbols directly. Time functions are available through `use std::time;`, array interface methods through `use std::array;`, and concurrency APIs through `std::thread`, `std::async`, `std::thread::task`, `std::channel`, `std::sync`, and `std::thread::runtime`.

Protea's internal function ABI uses up to six general-purpose argument-register slots; scalar floats are passed as their raw bit patterns in those slots. `&str` uses two slots (pointer and byte length), while ordinary references and raw pointers each use one. Imported assembly functions must follow Protea's scalar ABI: integer/pointer arguments use the System V AMD64 general-purpose register order, while `f32`/`f64` values travel as raw bit patterns in general-purpose registers and returns use `RAX`. This is not the System V floating-point ABI used by C.

## Current limitations

Protea is an experimental learning compiler. It has no general allocator injection into language-owned containers, garbage collector, globals, generic interface implementations, trait constraints on type parameters, or debugger. The low-level `std::arena` module provides explicit bump arenas, but its raw-pointer allocations remain outside automatic ownership and lifetime tracking. Dynamic arrays and Drop-managed named-field types, including types with dynamic-array fields, have move-only local ownership with deterministic cleanup at function and nested lexical-scope exits. Named-field type parameters and return values are passed by value unless the type needs `Drop`, in which case they stay reference-only; the owning `String` name is currently an alias for `i8[]`, not a distinct nominal type, and Rust-style `&String`-to-`&str` coercion is not implemented. The borrow checker supports direct shared/exclusive local borrows, basic reborrowing, explicit lifetime annotations, last-use-based loan expiry, and disjoint direct places for named-field type fields and constant indices, but it is not a complete path-sensitive CFG/lifetime analysis and does not implement full Rust-style reborrowing. Enum variants are fieldless; lambda functions cannot capture local variables. Namespaces are provided by imported modules rather than arbitrary inline namespace declarations. The standard array constructor remains in the canonical `array::` module path, while normal array operations use the `Array` interface methods. Its assembly runtime provides dynamic arrays for scalar integer, unsigned, floating-point, boolean, character, and error elements; the immutable borrowed `&str[]` command-line argument slice is not an owner. Raw pointers and imported assembly remain unsafe escape hatches. Concurrency currently uses bounded 1:1 Linux OS threads, not an M:N goroutine scheduler. Imported assembly is trusted and can violate Protea's safe-reference assumptions. Integer division by zero and signed division overflow use a controlled arithmetic trap. Range values can be accepted as Protea function parameters but cannot yet be returned by value, stored in named-field types, or used in `extern` function signatures. The backend uses a conservative live-interval allocator to reuse up to five ABI-preserved registers for frequently reused scalar numeric and boolean parameters/locals when estimated expression pressure permits; non-overlapping straight-line lifetimes may share a register, while values referenced inside loops are conservatively live for the whole loop. It is not a full CFG-aware graph-coloring or SSA allocator. Address-taken values and compiler-generated match bindings remain stack-backed. Fixed-array range indices/items and short-lived CSE values can be prioritized. Simple scalar comparisons use direct branches, and register-local arithmetic updates can be emitted in place. At `-O2` and above, basic-block common-subexpression elimination reuses repeated pure scalar expressions, including `f32` and `f64`, across straight-line statements with input-version tracking; control-flow joins, address-taken inputs, memory reads, pointer operations, short-circuit boundaries, side effects, and potentially trapping operations are excluded. The optimizer automatically inlines very small pure scalar leaf functions, including helpers from imported Protea modules, to a fixed point. Rust-style `@inline`/`@inline(always)` and `inline fn` allow larger bounded bodies; `@noinline`, `@inline(never)`, and `noinline fn` keep selected calls intact. At `-O3`, loop-invariant code motion hoists safe scalar expressions from loop bodies when all inputs are unchanged and non-address-taken; trapping and memory-dependent expressions are excluded. A separate guarded affine-recurrence pass recognizes a narrow counted-loop form (`state = state * A + C`, with a zero-based incrementing counter) and evaluates the repeated transform with binary exponentiation modulo 2^64. Eligible loops therefore take O(log n) recurrence steps instead of O(n); nonpositive trip counts preserve the original zero-iteration behavior. The pass declines counters that are read after the loop and any recurrence whose state, counter, or bound has its address taken; loops outside the proven pattern are unchanged. For commutative `i64` expressions, the backend can also evaluate a pure RHS first and consume a register/stack-local LHS directly, avoiding temporary-register copies introduced by the generic expression path. Remaining `R12`-`R15` registers serve as expression temporaries with stack spills; safe call-free scalar leaves can also use otherwise-free `R8`/`R9`, while call-containing and scratch-heavy functions keep the conservative preserved-register pool. The compiler also emits width-aware integer arithmetic, SSE scalar floating-point operations, direct `LEA` address arithmetic for register-local integer offsets, immediate arithmetic, power-of-two multiply/divide/remainder sequences, magic-multiplier division and remainder for other nontrivial `i64` constant divisors, and exponentiation-by-squaring for runtime integer powers. Simple scalar function-call arguments are placed directly into safe System V argument registers; nested calls, complex expressions, strings, and potentially clobbered argument slots retain conservative stack staging. A global/SSA register allocator is not implemented. Safe-reference analysis is intentionally limited and should not be treated as a complete Rust-equivalent safety proof.

## Benchmarks

A matching Rust/Protea scalar integer-loop microbenchmark and repeatable runner are in [`benchmarks/rust_protea`](benchmarks/rust_protea/README.md).


## Performance refinements (0.11.18)

At `-O3`, Protea now strength-reduces affine expressions of a canonical
zero-based counted `while` loop. When the loop has the form `i = 0; while i <
limit { ...; i = i + 1; }`, and the body is straight-line and does not modify
or expose the counter or bound, each repeated `i * coefficient + offset`
expression is replaced by a loop-carried scalar initialized to `offset` and
incremented by `coefficient` per iteration. This removes a multiply/add from hot
call arguments and other eligible expressions while preserving wrapping `i64`
semantics. The pass deliberately does not cross branches, counter/bound writes,
address-taking, or loops with `break`/`skip`; it leaves the original calls
and their order intact.

The SPSC code generator also recognizes a narrow fixed-count consumer poll:
`value, ready = spsc_try_recv(queue); if ready { break; }; thread::spin_loop()`.
When the handle is proven stable/non-null, the payload is register-backed, and
the availability flag has no other reads, a successful receive publishes the
consumer cursor and branches directly out of the retry loop. It avoids
materializing/testing the boolean tuple result; empty receives fall through to
`PAUSE` and retry. If any condition is not proven, normal tuple-return lowering
is retained.

The `function-calls` workload exercises this transformation. On the development
host, Protea's six `-O3` workloads were within approximately 2–6% of a Clang
`-O3 -march=x86-64` C reference in a 15-run paired proxy comparison; the
10-million-call workload measured within noise of that reference. This is not a
Rust comparison and does not establish universal Rust-level performance. The
standard Rust comparison remains available through the benchmark runner when
`rustc` and NASM are installed.

## Dynamic arrays and type-directed output (introduced in 0.11.17; module API in 0.11.19)

Scalar dynamic arrays (`T[]`) are provided by `std::array` and use only the canonical `array::` namespace. Element types include fixed-width signed/unsigned integers, `f16`, `f32`, `f64`, `bool`, `char`, and `error`. Capacity doubles on growth; Linux `mremap` is tried first to avoid a userspace copy, with allocate/copy as a fallback:

```protea
use std::array;
use std::io;
fn main() {
    var values: i64[] = array::new<i64>(4);
    values.push(10);
    values.push(20);
    io::println(values);          // [10, 20]
    io::println(values.len());
    values.free();
}
```

`array::new<T>` constructs typed storage. The `Array` interface supplies unsuffixed `len`, `capacity`, `push`, `get`, `set`, `pop`, `insert`, `remove`, `clear`, `contains`, `clone`, and `free` receiver methods for all supported scalar element types.

`io::print` and `io::println` are selected from each argument's static type at compile time. They accept zero or more arguments; values are written in sequence with no implicit separators, and `io::println` appends exactly one newline after all arguments. Scalar forms support `i64`, `u8`, `bool`, `char`, `&str`, and `error`. Dynamic `i8[]` values are emitted as raw bytes; supported non-string arrays and the immutable `&str[]` command-line argument slice are formatted as `[a, b, c]`. Array formatting uses specialized assembly helpers and does not perform runtime type dispatch. `string::fmt` used directly as a print argument streams into the same buffered output path without constructing a temporary string. This formatted API is part of buffered `std::io`; there are no global print built-ins.

### YAML manifests and expanded imports (0.11.30)

Standard-library manifests use YAML (`stdlib/std/*.pmod.yaml`); only YAML manifests with the `.pmod.yaml` suffix are supported. Imports support aliases before or after module paths and selected functions from modules or `.p` files:

```protea
use std::io as console;
use std::io::{println, print as write};
use "math.p"::{double as twice};

fn main() {
    println("hello");
    write("world");
    console::println(twice(21));
}
```

Assembly files can also use a namespace-first alias while declaring their external function signatures.


### Standard-library manifests

Bundled standard-library modules use YAML 1.2 manifests (`stdlib/std/*.pmod.yaml`) for their ABI. Install compiler dependencies with `python -m pip install -r requirements.txt`. YAML manifests are loaded with `yaml.safe_load`; JSON and TOML manifest fallbacks have been removed; use `.pmod.yaml` exclusively.

Each module's `<module>.pmod.yaml` manifest also carries its non-ABI `module` description plus any `attributes`/`derives` definitions it contributes. The compiler merges every `stdlib/std/**/*.pmod.yaml`, so `@route(...)` lives in `http.pmod.yaml`, `@derive(Json)` in `json.pmod.yaml`, and shared derives in `core.pmod.yaml`.


Current release: **0.0.1**. Ownership covers move-only dynamic arrays and local named-field types with custom `Drop`, deterministic cleanup at nested lexical-scope exits, whole-value moves, and last-use-based shared/exclusive local borrowing. Named-field type parameters and return values are passed by value (copied into the callee and into caller-provided storage on return) unless the type needs `Drop`, where a reference is still required. The checker is conservative and intentionally does not claim Rust-equivalent path-sensitive lifetime or alias analysis.

### Call-overhead optimization

Protea's `-O2`/`-O3` optimizer automatically expands small pure scalar functions, including helpers from imported `.p` modules. It also removes unused results after those calls become pure expressions and lowers compatible scalar tail calls to jumps, including scalar tail recursion. `noinline fn` prevents body inlining but does not disable a safe tail-call jump. Calls involving pointers, references, strings, ranges, aggregates, indirect targets, or incompatible return types retain conservative call lowering.

### Standalone literal output

When a program's only output operations are `std::io::print`/`println` calls whose arguments are all string literals, Protea lowers the complete UTF-8 byte sequence (including a requested newline) to static read-only data and emits Linux `write(1, ...)` syscalls directly. The fast path retries interrupted and partial writes, uses no formatter or buffered-I/O runtime, and omits the `std::io`/array assembly objects from the final link. It is deliberately disabled when the program contains other calls that could interact with buffered output, preserving output ordering.

String literals have type `&str`: an immutable UTF-8 slice represented as a pointer plus byte length. Byte literals such as `b"\x00\xff"` have type `&[u8]`: the same pointer-plus-count representation over static bytes that need not be valid UTF-8. Neither form is heap-allocated, and both lengths are measured in bytes. `String` remains the owning, pool-backed type; the literal-output optimization does not change that distinction.


### MPSC affinity diagnostics

The benchmark runner includes pinned two-producer/one-consumer diagnostics:

- `channel-mpsc-affinity-p-balanced-mpsc`: producer CPUs 0 and 2; consumer CPU 1.
- `channel-mpsc-affinity-p-producers-together-mpsc`: producers CPUs 0 and 1; consumer CPU 2.
- `channel-mpsc-affinity-e-distributed-mpsc`: producer CPUs 4 and 5; consumer CPU 6.
- Matching `-generic` variants use the general MPMC channel API as a control.

The Rust and Protea benchmark threads pin themselves individually using Linux
`sched_setaffinity` / `thread::pin_cpu`. Run P-core workloads under
`taskset -c 0-3` and E-core workloads under `taskset -c 4-13`. This separates
CPU placement from the outer process affinity mask.

### MPSC adaptive-spin tuning matrix

The MPSC runtime exposes separate compile-time producer and consumer bounded
spin budgets in `stdlib/std/channel/channel.asm`:

- `MPSC_SEND_RETRY_PAUSES`: collision-only backoff after a lost `TAIL`
  CMPXCHG (default `256`). It gives the winning producer time to publish and
  the consumer time to advance `HEAD`; the uncontended path is unchanged. It is
  independent of the full-queue and empty-receive spin budgets.
- `MPSC_SEND_LOCK_POLL_INTERVAL`: read-only polling cadence within the
  producer-lock backoff window. By default it follows
  `MPSC_SEND_LOCK_PAUSES` (64 in the measured configuration), preserving the
  previous fixed-delay path; smaller values are experimental.
- `MPSC_SEND_ADAPTIVE_SPINS`: pauses while a producer sees a full ring, before
  entering the existing lock/FUTEX waiter-registration path.
- `MPSC_RECV_ADAPTIVE_SPINS`: pauses while the sole consumer sees an empty
  ring, before entering the existing lock/FUTEX waiter-registration path.

The current measured default is 32/32. In the producer-sharing P-core case,
32/32 measured 6.705 ms (4.1% MAD), while 128/128 measured 6.537 ms (3.9% MAD)
and 8/8 measured 6.836 ms (6.0% MAD). On distributed E-cores, 32/32 measured
12.126 ms (1.9% MAD), 128/128 measured 12.062 ms (2.4% MAD), and 8/8 measured
12.430 ms (2.6% MAD). The 128/128 improvement is small and requires four times
the spin budget, so 32/32 is retained as the more conservative default. The
asymmetric E-core case 8/32 measured 11.006 ms, but had 13.0% MAD and should be
repeated before being adopted. Zero receive spinning was consistently harmful
(17.133 ms on the P-core case and 17.803 ms on the E-core case in the tested
asymmetric variants). `benchmarks/rust_protea/run_mpsc_spin_matrix.sh` creates
isolated temporary copies of `stdlib/std`, substitutes spin budgets, and runs the
specialized MPSC affinity workloads. The source checkout is not modified. Use
`RUNS=30 WARMUPS=5` for measured runs. The defaults are wrapped in NASM
`%ifndef` guards so a build may override either budget independently.
