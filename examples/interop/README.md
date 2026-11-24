# Rust, C, and C++ interoperability

Calls Rust, C, and C++ from Protea to see exactly how far the native boundary
goes. `interop.p` imports four assembly modules:

| Import | Produced by | Symbols |
|---|---|---|
| `native/interop_rust.s` | `rustc --emit asm` on `rust/src/lib.rs` | `rust_add`, `rust_scale`, `rust_sum`, `rust_fill` |
| `native/interop_c.s` | `cc -S` on `c/helper.c` | `c_add`, `c_fill` |
| `native/interop_cpp.s` | `c++ -S` on `cpp/helper.cpp` | `cpp_scale`, `cpp_mix` |
| `native/preprocessed.S` | hand-written, preprocessed by `cc` | `asm_tag` |

Build and run everything:

```sh
bash examples/interop/build.sh
```

```
rust  add(20, 22)    = 42
rust  scale(2.5, 4)  = 10
c     add(19, 23)    = 42
c++   scale(1.5, 4)  = 6
c++   mix(21, 2.0)   = 42
asm   tag()          = 42
rust  sum(array)     = 100
buffers              = 4 and 1 bytes
buffer[0]            = 114 and 99
rust  point scale    = 6, 5 (ok=1)
rust  point new      = 7, 1.25 (ok=1)
```

## How the boundary works

Protea imports native code as NASM `.asm` or GNU Assembly `.s`/`.S`, declares the
symbols with `extern "C" fn` (System V AMD64 ABI), and lets `proteac` assemble
and link. Imported functions are namespaced by the assembly file's stem, so
`rust_add` in `native/interop_rust.s` is called as
`interop_rust::rust_add(...)`, and every imported call needs an `@unsafe`
caller.

The driver produces its own objects and links them with `ld`. It has no option
for a prebuilt `.o` or `.a`, so a library cannot be linked as-is: the supported
path is to export it to assembly first (`--emit asm`, `cc -S`). `build.sh` does
that and nothing else.

## Cargo crates

`cargo_serde/` uses real crates.io dependencies (`serde` with `derive` and
`serde_json`, both `default-features = false`) from a Protea program:

```sh
bash examples/interop/cargo_serde/build.sh
# serde_json pair sum = 42
```

How it works:

- The crate sets `lto = "fat"` and is built with
  `cargo rustc --release -- --emit asm`. Fat LTO emits **one** `.s` containing
  the crate, serde, serde_json, `core`, and `alloc`; without LTO the dependencies
  stay in `.rlib` archives and the export is incomplete.
- `build.sh` strips the `.file`/`.loc` DWARF line-table directives (binutils'
  `as` rejects the DWARF 5 form rustc emits) and rewrites `.prefalign` to
  `.p2align`.
- The crate provides a `#![no_std]` `GlobalAlloc` built on the `mmap` syscall
  and an aborting `@panic_handler`, so no libc, Rust runtime, or unwinder is
  needed.
- The only symbols left undefined are the compiler-generated
  `memcpy`/`memmove`/`memset`/`bcmp` calls; `build.sh` appends small stubs for
  them to the export.
- The program can no longer be compiled with Protea's removed `--heap` profile;
  the crate's allocator maps pages, which the heap-free language rejects.

Limits: the exported assembly is about 1 MB and must be a single file; every
allocation leaks (`dealloc` is a no-op in the demo); panics abort by spinning;
and `std` facilities (threads, files, TLS) are still out of reach.

## What works

- Integer arguments and returns (`i8`…`i64`, `u8`…`u64`), in the GP registers.
- `f32`/`f64` arguments and returns, in the independent SSE register sequence.
- Mixed GP and SSE signatures (`cpp_mix(long, double)`).
- Up to six scalar/pointer arguments, matching the documented extern limit.
- Raw pointers into caller-owned memory, in both directions: Protea passes
  `&raw array[0]`, the foreign side reads or writes it, the count/size is passed
  separately and checked by the foreign side.
- `@repr(C)` structs through raw pointers: Protea declares `type Point { x: i64,
  y: f64 }` and Rust declares the matching `@repr(C) struct Point`, so both
  sides agree on offsets (0 and 8) and Rust can read or write Protea's storage.
- Imported globals declared with `var` (writable) or `let`/`const` (read-only).
- Preprocessed `.S` files: `#define`/`#if` run through the C preprocessor.

## What is limited or unsupported

- **No by-value aggregates.** `@repr(C)` types are passed by pointer only
  (`Point` in `interop.p` shows the layout contract in both directions);
  Protea `String`, `&str`, dynamic arrays, enums, and `Range<T>` cannot cross.
- **No callbacks or variadics.** Function pointers in an extern signature and
  `printf`-style argument lists are rejected.
- **No libc or C runtime.** The driver links with `ld`, so `printf`, `malloc`,
  `memcpy`, and friends are unresolved unless a module provides them itself.
- **No prebuilt objects or archives.** `.o`/`.a` inputs and extra linker flags
  are not accepted; export assembly instead.
- **Rust must stay `no_std`, but `alloc` works.** Use `#![no_std]`,
  `-C panic=abort`, a `@panic_handler`, and `@no_mangle extern "C"` on
  every exported symbol. A crate that needs `String`/`Vec` is usable when the
  crate also supplies a `GlobalAlloc` (see [Cargo crates](#cargo-crates));
  `std` itself, unwinding panics, and TLS still cannot cross.
- **New rustc assembly needs one fixup.** rustc 1.100 emits `.prefalign`, which
  binutils 2.43's `as` rejects; `build.sh` rewrites it to `.p2align`.
- **C++ must avoid libstdc++.** Compile with `-fno-exceptions -fno-rtti` and do
  not use `std::string`, iostreams, or anything that throws; those need runtime
  support that is not linked.

So the interoperability is **limited but usable**: scalars, pointers, and
caller-owned buffers work in all three languages, which covers compute kernels,
encoders, parsers, and syscall-free helpers. Anything that needs allocations,
exceptions, unwinding, or an object/archive link step does not cross the
boundary today.

Verified with rustc 1.100.0, GCC, and binutils 2.43 on x86-64 Linux.
