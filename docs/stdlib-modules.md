# Standard-library module manifests

Protea does not have a compiler-side list of standard modules. A standard module is discovered from the standard-library root on disk.

For an import such as:

```protea
use std::math;
```

Protea first looks for the module directory:

```text
<stdlib-root>/std/math/math.pmod.yaml
```

For compatibility with custom roots, a flat manifest is also accepted:

```text
<stdlib-root>/std/math.pmod.yaml
```

If neither manifest exists, it falls back to a source module:

```text
<stdlib-root>/std/math/math.p
```

A flat `<stdlib-root>/std/math.p` source file is also accepted for custom roots.

The YAML manifest wins when both files exist. A source module exports its
`pub fn` declarations and can contain private helpers and imports like any
other Protea module.

For a nested path such as `use std::net::tcp;`, it loads `<stdlib-root>/std/net/tcp/tcp.pmod.yaml` (or the flat `<stdlib-root>/std/net/tcp.pmod.yaml`). The final path component is the local module namespace (`tcp::...`); the full `std::net::tcp::...` path is also accepted. Fully qualified calls such as `std::io::println(...)` load their module automatically. Module aliases are supported with `as`, and selected imports use Rust-style path-first braces: `use std::io::{println, print as write};`. A trailing wildcard imports every public name directly: `use std::io::*;`. Selected groups can nest: `use dir1::{mod1::{fn1, var1}, fn2};`. Imports whose names are never referenced are rejected unless marked `@unused`; wildcard imports still link only the runtime symbols and module functions that are actually reached. The Rust-style `mod math;` declaration resolves `math.p` or `math/mod.p`; inline module bodies are not implemented.

The default library root is the bundled `stdlib/` directory, which contains the `std/` namespace folder. It can be overridden using `PROTEA_STD_PATH` or the compiler's `--std-path <directory>` option; custom roots must also contain a `std/` folder.

Every module is described by one manifest next to its sources: `stdlib/std/<module>/<module>.pmod.yaml` for top-level modules, and flat manifests such as `stdlib/std/thread/runtime.pmod.yaml` for submodules grouped under a parent (that one describes `std::thread::runtime`). The manifest binds its `.p`/`.asm` sources and declares the attributes or derives it contributes; see [Module descriptors](#module-descriptors).

## Manifest shape

A manifest is a YAML 1.2 document with these optional and required fields:

```yaml
internal: false
assembly:
  - math.asm
dependencies:
  - std::io

process_exit:
  - symbol: io_flush
    error_register: rdx
    error_exit_status: 1

functions:
  twice:
    symbol: math_twice
    params:
      - [value, i64]
    return: i64
```

- `internal` (optional, default `false`) marks a module as callable only from the standard-library source tree or from another standard-module dependency. User imports and fully-qualified `std::...` calls receive a compile-time error. Use it for raw-pointer or syscall helpers that trust a caller-supplied buffer extent, such as `std::os_native`; expose a checked public wrapper instead.
- `unsafe` (optional, default `false`) on a function declaration requires the caller to be marked `@unsafe`. Standard-library sources are trusted and may call these functions directly. Use it for pointer + length entry points such as `net::recv` and `channel::send_batch`; prefer the slice-taking wrapper when one exists. Note that source-level externs declared directly in Protea (`extern "C" fn ...;` and functions inside `use "x.asm" { ... }`) are marked `unsafe` automatically, so a manifest function is the way to expose a vetted safe wrapper.
- `assembly` lists NASM files relative to the manifest. They are linked only when the module is imported.
- `dependencies` lists other standard modules whose assembly sources, process-exit hooks, or shared manifest declarations are needed by this module. Dependencies are loaded before their dependants, so a manifest that implements a trait declared in another manifest (for example `std::convert`'s `AsPtr`, `AsRef`, and `Deref`) must list it, or trait validation fails. Dependencies are not implicitly re-exported and are not source imports: a `.p` module still needs its own `use` declarations. An entry that only repeats a source-level `use` and contributes no assembly, hooks, or shared declarations is documentation, not a mechanism.
- `process_exit` lists generic finalizer calls made after `main` returns. Each entry names an assembly `symbol`; optional `error_register` (`rax` or `rdx`) makes a nonzero result set the process exit status to `error_exit_status` (default `1`). Dependencies are loaded before their dependants, and hooks are de-duplicated by symbol.
- `functions` declares the module's public API. Each ordinary function names an assembly `symbol`, `params`, and `return`. Parameter types and return types use Protea's normal type syntax, including `i64[]`, `&str`, `error`, and `(i64, error?)`.
- Optional `mutates_first_arg: true` declares that a native function mutates its first array argument. Sema then enforces the normal `var` mutability rule without knowing the function's name.

The signature fields are parsed through Protea's regular parser and then checked by the regular external-call type checker. This avoids a second, special-purpose type grammar.

## Generic native lowerings

Most manifest functions map directly to an assembly symbol. A small number of operations need backend support that cannot be represented as an ordinary fixed-arity ABI call. Those are declared with a `lowering` descriptor instead of `symbol`.

The bundled I/O formatter uses:

```yaml
lowering: display
return: void
newline: true
stream: stdout
formatters:
  i64: __protea_io_print_i64
  u8: __protea_io_print_i64
  u64: __protea_io_print_u64
  bool: __protea_io_print_bool
  char: __protea_io_print_char
  "&str": __protea_io_print_str
  error: __protea_io_print_error
array_formatters:
  i64: __protea_io_print_i64_array
  "&str": __protea_io_print_str_array
newline_symbol: io_write_newline
flush_symbol: io_flush
stderr_symbol: io_write_stderr_error
```

A display descriptor may also set `format: braces` to expose a formatted-output function. `std::io::printf` uses this to require a string-literal `{}`/`{N}` template, validate its placeholders like `string::fmt`, and stream the resulting literal and value pieces through the same display formatters without allocating a temporary string; `newline` still controls the optional trailing newline.

The bundled `std::io` display formatters support signed `i8`, `i16`, `i32`, and `i64`, plus unsigned `u8`, `u16`, `u32`, and `u64`, as well as `bool`, `char`, `&str`, and `error`. Integer values are rendered in decimal. `u64` uses a dedicated unsigned conversion routine so values above `i64::MAX`, including `u64::MAX`, are printed correctly. `Range<T>` values with integer or character endpoints are rendered as `start..end` or `start..=end`, using the endpoint formatter. Floating-point formatters (`f32` and `f64`) are implemented: they print up to 15 fractional digits with trailing zeros trimmed, plus `NaN`/`inf`/`-inf`. They always use fixed notation (unlike `std::display`'s `ToString`, which switches to scientific notation outside `[1e-15, 1e16)`): from 2^53 up they print the integer part alone, because no fractional precision remains, and from 2^63 up they print the exact decimal expansion of the value, which can be hundreds of digits.

This is a generic lowering contract: semantic analysis validates values against the manifest-provided formatter map, while codegen emits the selected symbols. The module also declares `io_flush` as a generic process-exit hook, so the code generator does not need an I/O-specific exit path. It does not recognize `std::io`, `print`, `println`, or any particular module name.

## Module descriptors

Every module under `stdlib/std` lives in its own directory and ships exactly one
`<module>.pmod.yaml` manifest there, next to its sources and any templates.
The same file binds the module's sources and declares the language extensions
it provides; there is no separate descriptor format:

```yaml
module:
  name: std::json
  description: JSON reader/writer and the Json derive.

source: json.p

derives:
  - name: Json
    template: templates/json.p
    field_kinds:
      - kind: int
        tags: [number]
        types:
          i8: {number_type: i64, read_cast: " as i8"}
          i64: {number_type: i64}
        writer: push_{number_type}
        reader: "{number_type}_at"
```

```yaml
module:
  name: std::http
  description: HTTP server, request helpers, and the route attribute.

source: http.p

attributes:
  - name: route
    kind: parameterized
    targets: [fn]
    args: [method, path]
    positional: true
    defaults:
      method: "GET"
    required: [method, path]
    constraints:
      path: {prefix: "/"}
    dispatch:
      function: routes
      template: templates/dispatcher.p
      group_by: method
      path_field: path
      capture_prefix: ":"
      wildcard_prefix: "*"
      handler:
        context_parameters:
          - {name: query, type: "&str", argument: "query.as_str()"}
          - {name: body, type: "&str", argument: "body.as_str()"}
        capture_type: "&str"
        return: [String, infer]
      helpers:
        module: std::http
        match_path: match_path
        path_param: path_param
        fallback: {function: response_status, arguments: [404, "Not Found"]}
```

`positional: true` lets callers omit leading arguments that have defaults:
`@route("/path")` supplies only the path and uses method `GET`, while
`@route("POST", "/path")` supplies both. The named form remains accepted.

The compiler discovers every `stdlib/std/**/*.pmod.yaml` and merges the
`attributes` and `derives` lists. A new attribute or derive therefore only
needs its module manifest plus, for derives, a `.p` template next to it;
neither `parser.py` nor `attributes.py` mentions a concrete name. Derive field
classification is declarative: `field_kinds` maps field types to template
kinds, `reject_types` names unsupported types, and `writer`/`reader`/
`write_expr` templates receive `{name}`, `{type}`, and `{number_type}`. The
`dispatch` block asks the compiler to generate a dispatcher for a
parameterised attribute; grouping, path syntax, helper functions, handler ABI,
and the generated signature all come from the manifest and its template.

Language markers (`@unused`, `@inline`, `@noinline`, `@unsafe`, `@test`,
`@experimental_f16`, `@uninit`) and the shared derives (`PartialEq`, `Eq`) live
in `stdlib/std/core/core.pmod.yaml`. A marker entry uses `kind: marker` plus optional
`targets`, `values`, and `repeatable` fields:

```yaml
attributes:
  - name: inline
    kind: marker
    targets: [fn]
    values: [always, never]
  - name: unused
    kind: marker
    targets: [fn, item, statement, use, let]
    repeatable: true
```

Only the structural forms `@cfg(...)`, `@repr(C)`, and `@derive(...)` remain in
the parser, because they change how the surrounding declaration is parsed or
which declarations are synthesized.

## Add a standard module

1. Create `<stdlib-root>/std/math/math.pmod.yaml` (or a nested path such as `<stdlib-root>/std/net/tcp/tcp.pmod.yaml`) with a `module` block and its public signatures (or a `source` entry).
2. Put the Protea source and NASM runtime file(s) next to the manifest, and list the assembly files in `assembly`.
4. Export the declared symbols from the NASM source.
5. Import it with `use std::math;` and call `math::twice(21)`.

No edits to `modules.py`, `sema.py`, `driver.py`, or the code generator should be necessary for an ordinary new assembly-backed module.

## Native interface implementations

A manifest can expose methods on a language type without requiring source-level wrapper functions. In Protea source, these methods belong to an `iface` and are implemented with `class Type: Iface`. The YAML schema keeps its existing `traits` and `impls` keys: declare the interface and its required method signatures in `traits`, then bind each method in an `impls` entry to an assembly symbol.

```yaml
traits:
  - name: Array
    associated_types: [Item]
    methods:
      - name: len
        params: [[self, Self]]
        return: i64
      - name: push
        params: [[self, Self], [value, Item]]
        return: bool

impls:
  - trait: Array
    target: i64[]
    associated_types:
      Item: i64
    methods:
      len:
        symbol: array_len
        params: [[self, i64[]]]
        return: i64
      push:
        symbol: array_push
        params: [[self, i64[]], [value, i64]]
        return: bool
        mutates_first_arg: true
```

Interface method signatures use `return` as the return-type key and may use `Self` in parameters or return types. Interfaces may declare `associated_types`; each native implementation binds them through an `associated_types` mapping. Native implementation methods use the same ordinary native-function signature fields (`symbol`, `params`, and `return`), plus optional `mutates_first_arg`. Mutating native methods therefore retain Protea's regular dynamic-array `var` check. A method call such as `values.push(10)` is type-checked against the selected `(target type, method name)` implementation and lowered to the assembly symbol. Manifest targets currently support named-field types and supported scalar dynamic-array types. Protea-source trait implementations additionally support built-in integer and floating-point scalar types, `bool`, `char`, `error`, dynamic arrays, and `&str`.

The standard `std::array` module declares an `Array` interface with associated type `Item` and implements it for supported scalar dynamic arrays (`i8`/`i16`/`i32`/`i64`, `u8`/`u16`/`u32`/`u64`, `f32`/`f64`, `bool`, `char`, and `error`). It supplies unsuffixed receiver methods `len`, `capacity`, `push`, `get`, `set`, `pop`, `insert`, `remove`, `clear`, `contains`, `clone`, `sort`, and `free`. `sort` uses insertion sort for small arrays, counting sort for `bool`, LSD radix sort for large integer arrays, and in-place heapsort otherwise; the radix pass skips digit positions that are zero in every key, so small-magnitude keys sort in fewer full-array passes. Constructors use the generic spelling `array::new<T>` (the suffixed `array::new_i64` forms are no longer public). Internal native symbols may retain type suffixes where the result ABI needs type-specific sign extension; those symbols are not public namespace utilities.

The standard `std::string` module builds on `i8[]` dynamic arrays. It provides exact-size two-slice concatenation, UTF-8 append methods, and compile-time-checked `string::fmt` templates. Templates accept borrowed `&str` slices and shared `&i8[]` references to owned strings. The receiver spelling `"...".fmt(...)` uses the same lowering and requires `use std::string;`. The `format` lowering is a compiler-assisted operation declared by the manifest; when nested directly in the generic `std::io::print` or `println` lowering, it writes each piece to the shared output buffer without constructing a temporary array.

The standard `std::arena` module provides a low-level bump allocator. `arena::new` reserves one mapping, `arena::alloc` serves aligned raw-pointer storage, and `mark`/`rewind` support nested temporary regions. `reset`, `used`, `remaining`, `contains`, and `free` manage the mapping. Arena allocations are intentionally outside compiler ownership tracking; callers must free the arena exactly once.

The standard `std::mem` module provides generic `swap<T>`, `replace<T>`, and `take<T>` helpers (one compiled specialization per type argument; `take<T>` resets with the literal `0`, so it is numeric-only) plus generic dynamic-array `fill<T>`/`copy<T>` and slice-view `fill_slice`/`copy_slice`. The byte helpers derive their bounds from the dynamic-array length. `std::buffer` provides `recv`, `send`, and `write_file` wrappers that do the same for the raw pointer/length APIs in `std::net` and `std::io`; use it instead of passing a separate count. `std::raw` collects the deliberate escape hatches. `load_unchecked<T>`/`store_unchecked<T>` and the `get_unchecked<T>`/`set_unchecked<T>` array wrappers skip bounds checks. `uninit_buffer_new` reserves arena storage that is never zero-filled and hands out `write`/`read` by byte index. `shared_load<T>`/`shared_store<T>` plus `share_pointer`/`recover_pointer` move a raw pointer across a thread boundary without copying the pointee; they do not synchronize. The `TrustedLen` interface with `trusted_range` and `copy_unchecked`/`copy_trusted_range` accepts a length once instead of checking every element. `transmute_pointer<T, U>`, `bytes_of`, and `f64_from_bits`/`f64_to_bits` reinterpret storage without copying. Every function is a promise, not a check: lengths, liveness, alignment, and concurrent writes remain the caller's responsibility. `examples/unsafe.p` shows the intended shape (validate a range once, then run an unchecked kernel), and `benchmarks/unsafe/RESULTS.md` measures it: a hoisted raw pointer is 1.67x faster than safe indexing on a full sum and 1.26x on a filtered sum, while the generic helper called per element is not inlined and buys almost nothing, so hoist `as_ptr()` inside hot loops. `std::atomic` exposes sequentially consistent `i64` `load`, `store`, `compare_exchange`, `fetch_add`, `fetch_sub`, and `swap` operations over a caller-owned aligned `i64`. The language also has `&[T]`/`&mut [T]` slice views: `&array`/`&mut array` borrow fixed arrays, `as_slice`/`as_mut_slice` borrow a `u8[]`, `len` returns the element count, and slice indexing/assignment is bounds-checked. `array::append_slice`, `net::recv_slice`, `net::send_slice`, `io::write_file_slice`, and the `channel::*_batch_slice` functions accept views directly. `std::atomic::AtomicI64` is a built-in one-field cell with `atomic::*_cell` wrappers and native methods (`cell.load()`, `cell.store(...)`, `cell.compare_exchange(...)`, `cell.fetch_add(...)`, `cell.fetch_sub(...)`, `cell.swap(...)`).

## Concurrency modules

The bundled concurrency modules use Linux x86-64 syscalls and require no libc. They also run in the default heap-free profile: thread stacks, task pools, and synchronization handles come from static pools, and channel headers, rings, and per-slot sequence arrays come from one 8 MiB static region (a freed channel is reclaimed at process exit).

- `std::thread` / `std::async`: create OS threads with `spawn(fn(i64) -> void, value)` or `spawn_ptr(fn(*u8) -> void, pointer)`, wait with `join` / `await`, and expose yield/sleep helpers. `spawn_bytes(fn(*u8) -> void, data, size)` copies an arbitrary value into the child's own mapping first, so callers do not need to keep the original storage alive until the thread finishes. `thread::current_id()` reports the Linux TID. `thread::pin_cpu(cpu_id)` pins the calling OS thread to one logical CPU ID and returns false if the CPU is outside the process/container's allowed affinity mask. Call it at the start of a worker to pin that worker.
- `std::thread::task`: `pool_new(worker_count, queue_capacity)` creates a fixed set of reusable native worker threads and a bounded FIFO task queue. `pool_submit` and `pool_submit_ptr` enqueue individual function-pointer tasks. `pool_submit_batch` and `pool_submit_ptr_batch` atomically enqueue multiple copies of one task/argument pair with one queue-lock acquisition and one worker notification; a batch is all-or-nothing and returns false if it cannot fit or the pool is stopping. `pool_wait` waits until the outstanding-task count reaches zero; callers should coordinate producers before using it as a batch barrier. `pool_free` stops acceptance, drains queued tasks, joins workers, and releases the pool mapping. Do not race pool destruction with submissions or waits. `std::thread::task::owned` adds `TaskPool`, a move-only `Drop` wrapper: `owned::open(workers, capacity)` returns the guard, `submit`/`submit_ptr`/`wait`/`free` are methods, and the destructor frees the pool at scope exit (`free` clears the handle so it never runs twice). The requested worker count must fit under `runtime::parallelism()`. This is a worker pool layered over 1:1 Linux threads, not an M:N scheduler.
- `std::thread::runtime`: `num_cpus()` reports the number of CPUs available in the process affinity mask; `current_cpu()` reports the logical CPU running the caller, or -1 on error. `maxprocs(0)` queries the concurrency limit; a positive argument sets it and returns the prior limit. The limit bounds active spawned threads; a spawn over the limit returns `null` instead of entering a runtime-managed queue.
- `std::channel`: bounded `i64` channels. `new` plus `send`/`recv` supports multiple senders and receivers; producers reserve TAIL with CAS and publish a per-slot sequence (four counters share a cache line), so the producer's common path takes no endpoint lock, while the generic receiver serializes its claims on the consumer lock and treats a slot whose sequence is not yet published as not available. `mpsc_new` plus `mpsc_send`/`mpsc_recv` is specialized for multiple senders and exactly one receiver; its receiver skips the consumer lock on the common dequeue path. `spsc_new`, `spsc_send`, `spsc_recv`, `spsc_try_send`, `spsc_try_recv`, `spsc_send_batch`, and `spsc_recv_batch` use a lock-free single-producer/single-consumer ring and must not be called by additional producers or consumers. `spsc_new` preserves the requested capacity while rounding its physical storage up to a power of two. Its cache-line-separated 576-byte header and slot array share one contiguous mapping; SPSC access paths derive the slot base directly from the handle, while MPMC channels retain separate mappings. Blocking single-value calls wait when full/empty, with a short spin before futex sleep. The `try` variants are nonblocking and do not notify or park either participant; they return `false`/`(0, false)` immediately on full/empty so callers can choose their retry policy. They intentionally do not notify or wake a blocking peer; use try operations on both endpoints or ensure the peer is actively polling. On x86-64, their aligned ordinary loads/stores provide the required TSO release/acquire order for slot publication and consumption. Batch send functions copy from a raw `*i64` slice and continue until all values are accepted or the channel closes; batch receive functions copy into a raw destination slice and return after receiving currently available values. Closing wakes blocking waiters; queued values can still be received after close. `std::channel::owned` adds `Channel`, a move-only `Drop` wrapper: `owned::open`/`open_spsc`/`open_mpsc` return the guard, `send`/`try_send`/`recv`/`try_recv`/`close`/`is_open`/`free` are methods that dispatch on the channel mode, and the destructor frees the ring at scope exit (`free` clears the handle so it never runs twice). The raw `channel::*` functions remain the zero-overhead and batch path.
- `std::sync`: futex-backed synchronization primitives. Includes a wait group (`waitgroup_*`), a futex-backed mutex (`mutex_*`), a test-and-set spinlock (`spinlock_*`), a read-write lock (`rwlock_*`), a condition variable (`cond_new`, `cond_wait`, `cond_signal`, `cond_broadcast`, `cond_free`), a barrier (`barrier_new`, `barrier_wait`, `barrier_free`), a run-once gate (`once_new`, `once_run`, `once_free`), and a reference-counted handle over an opaque `*u8` data pointer (`arc_*`). Typed convenience wrappers protect/share a single `i64` (`mutex_i64_*`, `arc_i64_*`) or a single `*u8` (`mutex_ptr_*`, `arc_ptr_*`). A run-once cell (`oncecell_new`, `oncecell_get`, `oncecell_set`, `oncecell_free`) stores a `*u8` value at most once. Condition variables: `cond_new`, `cond_wait`, `cond_signal`, `cond_broadcast`, `cond_free`. Add the full task count before starting workers, and free only after wait completes; mutexes/spinlocks/rwlocks must be unlocked before freeing; `arc_drop`/`arc_i64_drop` free the handle (not the wrapped data) when the last reference is dropped.

Direct `std::thread`/`std::async` spawning uses a 1:1 OS-thread model, not an M:N task scheduler. Each direct spawn uses a 1 MiB stack and has no automatic queue; in the default heap-free profile the stack comes from a static pool of 32 that `join` returns for reuse. Heap-free synchronization handles come from a 64-slot static pool. `std::thread::task` adds an explicit bounded queue and reuses a fixed set of 1:1 worker threads; it does not implement work stealing or task-level suspension. `maxprocs` is a cap on simultaneously active Protea child threads, including pool workers, not a count of runtime scheduler workers. CPU affinity is explicit and applies to the calling OS thread; CPU IDs are logical Linux CPU IDs, not ordinal positions within the allowed mask. Join every successful handle exactly once; a repeated or stale join returns false. Channel and wait-group storage must outlive all concurrent users.


## Networking modules

`std::net` is an assembly-backed TCP runtime that uses Linux syscalls directly.
It exposes `listen`, `accept`, `recv`, `send`, `send_bytes`, `poll_fds`,
`set_nodelay`, `close`, and `shutdown` over raw `i64` descriptors, with Go-style
`(value, error?)` returns. Listeners enable `SO_REUSEADDR` and `SO_REUSEPORT`, so independent
processes can share one port.

`std::http` is a Protea source module built on `std::net`.
`http::serve(port, handler)` parses each request line, collects the body, and
calls `handler(method, path, query, body)` with
four owned `String` values (four `&str` arguments would exceed the six argument
registers), which returns the complete response and so can compute per-request
bodies and statuses; `http::query_value(body, name)` reads form fields from a
collected `application/x-www-form-urlencoded` body;
`http::query_value` splits parameters before decoding so encoded separators
round-trip, and `http::decode_query` decodes a whole string. Any method token
(`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`, ...) is matched;
matching is case-sensitive. `serve` reads `Content-Length` bodies and
decodes chunked bodies up to 8192 bytes; larger bodies get `413 Payload Too
Large` and are closed, and malformed chunk framing closes the connection.
A request with conflicting or ambiguous `Content-Length` framing, or with both
`Content-Length` and `Transfer-Encoding`, is rejected before any body is read.
`serve_routes` still does not expose bodies: a `Content-Length` body
is not read, so that connection is closed after the response, while a chunked
body is discarded incrementally, keeping the connection usable for the next
request. All three multiplex up
to 62 keep-alive connections with `poll(2)` in one thread. Header fields are not interpreted, and pipelined requests in one read are not
split. Add one process per CPU for
multi-core throughput. See `examples/http_server.p`; `benchmarks/http/` compares
the server against actix-web on requests per second.

## Data modules

`std::json` is a Protea source module built on `std::string`. `json::valid`
validates any JSON value and rejects trailing content. `json::has_key`,
`json::string_value`, `json::i64_value`, `json::f64_value`, `json::bool_value`,
and `json::raw_value` read a field from a top-level object; the typed accessors
return `(value, error?)` and validate the whole document first. The generic
spellings `json::value<T>(document, key)` and `json::at<T>(document, path)`
accept `i64`, `f64`, `bool`, or `String` and rewrite at compile time to the
matching typed reader (`i64_value`/`i64_at`, ...), with no run-time cast or
dispatch. Likewise `json::push<T>(output, value)` selects the matching
`push_i64`/`push_u64`/`push_f32`/`push_f64`/`push_bool` writer. `json::has_path`,
`json::raw_at`, `json::string_at`, `json::i64_at`, `json::u64_at`, `json::f64_at`, and
`json::bool_at` accept dotted paths such as `user.name` or `items.0` to reach
nested objects and arrays; `json::array_length` counts array elements and
integers outside the `i64`/`u64` range return an error.
`json::escape` and `json::quote` produce JSON string literals for responses. String decoding
handles the standard escapes and `\uXXXX` surrogate pairs, and nesting is
limited to 64 levels. The module does not build a value tree because the
language has no sum types or dynamic arrays of structs yet.

The document builders (`json::push_string`, `json::push_key`, `json::push_bool`,
`json::push_i64`, `json::push_u64`, `json::push_f32`, `json::push_f64`, and
`json::push_raw`) append to a caller-owned `String`, and `json::read_string`
decodes the string at a path into an existing buffer. `@derive(Json)` on a
named-field type uses them to generate `to_json(&self) -> String` and
`from_json(&mut self, text: &str) -> error?`, which read and write a flat object
whose keys are the field names. Supported field types are the integer widths,
`f32`/`f64`, `bool`, `String`, and other named types that also derive `Json`
(those become nested objects). `from_json` rewrites an existing value because
Drop-managed named-field types cannot be returned by value, so build the value
first and let the method fill it in:

```protea
@derive(Json)
type Person { name: String, age: i64 }

var person: Person = Person { name: string::new(0), age: 0 };
let parse_error: error? = person.from_json(r#"{"name":"Ada","age":36}"#);
io::println(person.to_json().as_str());
```

## Operating-system and display modules

`std::os` is a Protea source module backed by `std::os_native`, an assembly
module that calls Linux x86-64 syscalls directly and needs no libc. It exposes
process IDs (`getpid`, `getppid`), `getcwd`/`chdir`, the six `uname` fields,
`getenv` from `/proc/self/environ`, `home_dir`, `temp_dir`, `platform`, `arch`,
and `exit`. String queries return an empty `String` when the value is
unavailable; `chdir` returns an `error`. The environment snapshot is limited to
32768 bytes and paths to 4095 bytes. See `examples/os.p`.

`std::display` is a Protea source module that declares the `ToString` trait
and implements it for every integer width, `f32`/`f64`, `bool`, `char`,
`error`, and `&str`; owning `String` values reach the `&str` implementation
through `Deref`. Floats use fixed notation for magnitudes in `[1e-15, 1e16)`
and scientific notation outside it, with trailing fractional zeros trimmed.
Source-level trait implementations can now target built-in scalar types as
well as declared types, dynamic arrays, and `&str`. See `examples/display.p`.

### Graphics

`std::gfx` is a small software raster library with no libc or display-server
dependency.
`gfx::new(width, height)` allocates an RGB canvas from a private `std::arena`
bump allocator and returns a `Canvas` whose `pixels` field is a `*u32` of
`0xRRGGBB` values; `gfx::ready` reports whether the allocation succeeded and
`gfx::free` releases it. The caller owns the canvas, so call `free` when done.
`gfx::rgb` packs clamped channels, `gfx::red`/`green`/`blue` unpack them, and
`gfx::mix` interpolates two colors. Drawing primitives are `plot`, `blend`
(integer 0..255 coverage), `clear`, `line` (Bresenham), `rect`, `fill_rect`,
`circle`, `fill_circle`, and `gradient`; every primitive clips to the canvas.

`gfx::downsample(source, factor)` box-filters `factor` x `factor` blocks into
a new canvas, which is the cheap way to antialias: draw at twice the target
size and reduce by 2. Partial blocks along the right and bottom edges average
over the pixels they actually cover. The source stays untouched and both
canvases are freed separately.

`gfx::save_ppm` writes a binary P6 image and `gfx::save_png` writes an 8-bit
RGB PNG with correct CRCs, returning the byte count from both. The PNG stores
its pixel data in stored (uncompressed) deflate blocks: the file is valid and
lossless everywhere, but it is about the same size as the PPM because the
module carries no compressor. Both writers allocate their output at the exact
final size and fill it through raw pointers, packing each row with the native
`gfx_pack_rgb` routine, and the PNG checksums use a 256-entry CRC table with a
chunked Adler-32 pass. `gfx::present` paints the canvas on a truecolor terminal
with one upper-half block per two vertical pixels, using
`ESC[38;2;R;G;Bm` / `ESC[48;2;R;G;Bm` sequences and a reset per row. It only
emits an escape when the color changes and uses a full block when the two
pixel rows match, so flat regions cost one sequence and one glyph per cell.
Sizes are limited to 65535 per side so the arena request stays inside `i64`.
See `examples/fractal.p`, which renders the Mandelbrot set with smoothed
escape-time coloring at 2x resolution, downsamples to 160x100, saves
`fractal.png` and `fractal.ppm`, and prints the image to the terminal:

```protea
var large: Canvas = gfx::new(320, 200);
if !gfx::ready(&large) { ret error("canvas allocation failed"); }
gfx::gradient(&mut large, gfx::rgb(8, 12, 40), gfx::rgb(250, 180, 90));
var canvas: Canvas = gfx::downsample(&large, 2);
gfx::free(&mut large);
var written: i64 = 0;
var failure: error? = null;
written, failure = gfx::save_png(&canvas, "out.png");
gfx::free(&mut canvas);
```

### X11 windows

`std::display::x11` is a dependency-free X11 client: it connects to the server's Unix
socket, authenticates with the MIT-MAGIC-COOKIE-1 entry from `$XAUTHORITY` (or
`~/.Xauthority`), and speaks the wire protocol directly, so no libc, Xlib, or
XCB is involved. It implements the setup handshake, `CreateWindow`, `CreateGC`,
`MapWindow`, `InternAtom`, `ChangeProperty` (WM_NAME and WM_DELETE_WINDOW), and
`PutImage` with the canvas' BGRX pixels.

A window is a plain value, so start from `x11::empty_window()` and open it
mutably:

```protea
use std::gfx;
use std::display::x11;

var window: Window = x11::empty_window();
let failure: error? = x11::open(&mut window, 640, 400, "fractal");
if failure != null { ret failure; }
var written: i64 = 0;
written, failure = x11::put_image(&window, canvas.width, canvas.height, canvas.pixels);
var event: i64 = 0;
event, failure = x11::wait_event(&window, 16);
if event == x11::EVENT_CLOSE { ret null; }
if event == x11::EVENT_REPAINT { /* upload again */ }
x11::close(&mut window);
```

`x11::wait_event` polls the display socket with a timeout and returns
`EVENT_NONE`, `EVENT_REPAINT` (an Expose), or `EVENT_CLOSE` (Escape, the
window manager's close request, or DestroyNotify). For games, `next_event`
reports each input event without folding it into a summary:

```protea
var event: Event = x11::empty_event();
let failure: error? = x11::next_event(&window, 16, &mut event);
if event.kind == x11::EVENT_KEY_DOWN { /* event.keysym, event.keycode */ }
if event.kind == x11::EVENT_MOUSE_MOVE { /* event.x, event.y */ }
if event.kind == x11::EVENT_MOUSE_DOWN { /* event.button, event.pressed */ }
if event.kind == x11::EVENT_ENTER { /* pointer entered the window */ }
```

`x11::load_keymap` builds the keycode-to-keysym table so games can compare
`event.keysym` against ASCII (`'w'`, `'a'`, `'s'`, `'d'`) and the arrow keys
(`0xff51`..`0xff54`) instead of raw keycodes. Escape is reported as a normal
key event, so the caller decides what it means. Only local displays are
supported, the client uses the root visual, and the window keeps the size given
to `open`. See `examples/fractal_window.p`, which renders the fractal once,
animates the palette, and repaints on Expose.

### Wayland windows

`std::display::wayland` is the matching Wayland client. It connects to
`$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY` (defaulting to `/tmp/wayland-0`), binds
`wl_compositor`, `wl_shm`, `xdg_wm_base` and `wl_seat` from the registry, and
presents XRGB8888 frames through a `memfd` shared-memory buffer, so it also
needs no libc or libwayland. It reports `EVENT_CLOSE` (the toplevel close
request or a compositor error), keyboard and pointer events; the `EVENT_*`
numbers match the X11 backend. Its public types are `WaylandWindow` and
`WaylandEvent` so both display clients can be linked into one program.

```protea
use std::display::wayland;

var window: WaylandWindow = wayland::empty_window();
let failure: error? = wayland::open(&mut window, 640, 400, "hello");
if failure != null { ret failure; }
wayland::put_image(&window, canvas.width, canvas.height, canvas.pixels);
var event: WaylandEvent = wayland::empty_event();
let polled: error? = wayland::next_event(&mut window, 16, &mut event);
if event.kind == wayland::EVENT_CLOSE { /* closed */ }
if event.kind == wayland::EVENT_KEY_DOWN {
    let symbol: i64 = wayland::key_symbol(event.keycode);
}
wayland::close(&mut window);
```

Wayland delivers evdev keycodes instead of X11 keysyms; `wayland::key_symbol`
translates the common keys (letters, digits, arrows, Space, Enter, Escape,
Tab and Backspace) to the same keysym values the X11 backend reports. The
keymap event's file descriptor is consumed and closed by the client. The
window keeps the size given to `open`, and only the first seat is used.

### Choosing Wayland or X11

`std::display::window` wraps both clients and picks one at runtime. `open`
tries Wayland first and falls back to X11 when the compositor socket is missing
or the required globals are unavailable, so the same binary runs on either
session without a flag:

```protea
use std::display::window;

var surface: Surface = window::empty_window();
let failure: error? = window::open(&mut surface, 640, 400, "hello");
if failure != null { ret failure; }
var keymap: Keyboard = window::load_keymap(&surface);
window::put_image(&surface, canvas.width, canvas.height, canvas.pixels);
var event: InputEvent = window::empty_event();
window::next_event(&mut surface, 16, &mut event);
if event.kind == window::EVENT_KEY_DOWN {
    let symbol: i64 = window::key_symbol(&keymap, event.keycode);
}
window::free_keymap(&mut keymap);
window::close(&mut surface);
```

The event kinds and keysyms are the same on both backends, so input handling
does not branch. The public type names are `Surface`, `InputEvent` and
`Keyboard` because the compiler keeps one global type namespace and the X11
client already owns `Window`, `Event` and `Keymap`.

To require one protocol instead of trying both, pass `window::BACKEND_WAYLAND`
or `window::BACKEND_X11` to `window::open_backend`. An explicit backend never
falls back, so a missing compositor or X server is returned as an error;
`window::BACKEND_AUTO` matches the behavior of `window::open`.

### 2D game engine

`stdlib/game` is a small non-std engine on top of `std::display::window` (Wayland
when available, X11 otherwise), `std::gfx` and `std::io`. It owns the window, a
60 Hz frame loop, keyboard and mouse state as
action bitmasks (`down`, `just_pressed`, `just_released`), scene fades
(`go_to`), drawing helpers (rectangles, lines, circles, gradients, a 5x7 bitmap
font, buttons and hover tests), and synthesized PCM sound effects through the
ALSA backend in `std::io`. It is a library, not a `std` module, so a project
imports it through a path alias:

```toml
[paths]
"game" = ["../stdlib/game/game.p"]
```

```protea
use game::{App, empty_app, SCENE_MENU};

fn main() -> error? {
    var app: App = empty_app();
    let failure: error? = app.open(720, 520, "My Game");
    if failure != null { ret failure; }
    while app.is_running() {
        app.begin_frame();
        if app.scene == SCENE_MENU { /* ... draw the current scene ... */ }
        app.end_frame();
    }
    app.close();
    ret null;
}
```

Every function that takes an `App` is also a method on it, so a game can use
selective imports (`use game::{App, empty_app, SCENE_MENU, ACTION_LEFT};`) and
call `app.text(...)`, `(app.down() & ACTION_LEFT) != 0`, `app.go_to(...)`, and so
on. `app.button(...)` returns a `Button` with `hovered` and `clicked` fields. The
free functions (`game::text(&mut app, ...)`, `game::open(&mut app, ...)`) remain
available as the underlying implementation.

The engine keeps tuning in public constants and fields rather than game-specific
literals: `app.sample_rate` selects the audio rate passed to `io::audio_open`
(and `chiptune::start_engine_at`), `app.button_style` skins `button`/`button_big`,
and `move_with_input` updates a 2D point from the held action mask without call
overhead (`@inline`). `chiptune` contains no embedded soundtrack: projects
register flat score tables with `chiptune::request_score(track, data, steps)` for
track ids `0..TRACK_CAPACITY-1`, choosing layer masks and style flags
(`LAYER_LEAD`, `LAYER_PADS`, `STYLE_SOFT_PADS`, etc.). A track without a registered
score plays silence instead of reading a built-in melody.

`examples/orb_drift` is the full demo project (scenes, WASD and arrows, mouse hover
and click pulses, particles, pause, game over and sound), and
`stdlib/game/templates/game.p` is a copy-ready starter with a menu and a movable
player. Build the demo as a project, which also resolves the `game` alias:

```sh
cd examples/orb_drift && ../../protea.py build --release
./target/release/orb_drift
```

## Rust-style imports

Protea supports module aliases, path-first selected imports, and trailing wildcards:

```protea
use std::io as console;
use std::io::{println, print as write};
use std::io::*;

fn main() {
    println("hello");
    write("text");
    console::println("also works");
}
```

`.pmod.yaml` manifests are the only module descriptor format; they also carry the `module`, `attributes`, and `derives` blocks described above.

### Project path aliases

A project manifest may define TypeScript-style aliases in `[paths]`:

```toml
[paths]
"@/*" = ["src/utils/*"]
"@" = ["src/utils/"]
```

They are available to quoted imports, with or without the `.p` suffix:

```protea
use "@/math";
```

Targets are relative to the project root. Exact patterns take precedence over
wildcards, the wildcard with the longest prefix wins, and multiple targets are
tried in order. A target resolves to a `.p` file or a directory containing
`mod.p`.

### Module resolution order

Source imports that are not `std::` modules are resolved in this order:

- `use package::name;` resolves `name` from the project source directory (the
directory of `package.main`) and then from the project root. `package` is the
`[package] name` in `Protea.toml`, so `orb_drift::config` reaches
`src/config.p` in a project whose entry point is `src/main.p`.
- `use name;` and the equivalent `use "name";` try the importing file's
directory, then the project root, then the library root. At the library root,
`stdlib/game/game.p` and `stdlib/game/mod.p` are both accepted, so a local library
such as `stdlib/game` is imported as `use game;` without a path alias.
- `use "./name.p";` (and any quoted path with an extension) is file-relative:
it only looks next to the importing file and in the project root.
- `[paths]` aliases still win for quoted imports, and they remain the way to
name a library under an arbitrary alias.

## Protea source modules

A standard module can be implemented directly in Protea: its manifest binds
the source with `source: math.p`, and the file lives next to the manifest. A
`.p` file without a manifest is still accepted as a fallback for external
libraries. `pub fn`, `pub type`, `pub enum`, and `pub iface` declarations are
exported together with their trait implementations; `prot` versions are visible
across the compilation unit. Type fields are private to
the defining module by default: mark each one `pub` to export it or `prot` to
make it visible across the compilation unit. A `class` block and its methods are
private by default too; both need explicit visibility. `pub class Type { pub fn f }`
exports `f`, while `class Type { pub fn f }` and `pub class Type { fn f }` keep
it private. Private helpers remain available to functions in that source
module. Source modules
can import other standard modules and ordinary `.p` modules.

The bundled `stdlib/std/math/math.p` is a small example. Its `square`, `min`, and
`max` functions are ordinary generic Protea code, not compiler intrinsics:
`math::min(a, b)` infers the numeric type and `math::max<i32>(a, b)` names it.


## Protea source-module constants

Source modules may declare immutable compile-time constants with an explicit type:

```protea
const INTERNAL_LIMIT: i64 = 128;
pub const MAX_CONNECTIONS: i64 = 4096;
```

Only `pub const` declarations are visible to importing modules. Private constants remain usable by functions in their defining module. The root file is a module too: a `pub const` or `const` it declares is readable without a qualifier by the functions in that same file, and `pub` only matters when another file imports it. Public constants can be imported through the module namespace (`network::MAX_CONNECTIONS`) or selected imports (`use "network.p"::{MAX_CONNECTIONS as LIMIT};`).

Constants currently accept literals (including a leading numeric sign) and are substituted at compile time. They are imported by value: they do not create shared storage, cannot be assigned to, and cannot be borrowed directly. A caller that needs a reference can first copy the value into a local variable and borrow that local. Mutable module globals and reference-based shared state are not implemented; use functions to encapsulate state until global storage and synchronization semantics are added.


## Protea source-module tables

A source module may keep a fixed-size array in static storage. Give it a literal
initializer and read it by subscript from any importing module:

```protea
// tables.p
pub let WEIGHTS: f64[4] = [0.5, -1.25, 4.0, 0.0];
pub let STEPS: i64[3] = [1, 2, 3];
pub let BYTES: u8[2] = [0x7f, 0x00];
pub var COUNTERS: i64[2] = [10, 20];
```

`let` declares a read-only table and `var` a writable one. The values are
written into `.data` as one line of `dq`/`dd`/`dw`/`db`, and every read or write
is one RIP-relative access (`table[i]`, `table[3]`, `&raw table[0]`), so a table
costs no frame space and no per-call copy. Floating-point entries are emitted as
their exact bit pattern, so the assembler cannot round them again.

```protea
use "tables.p" as tables;

fn main() {
    var index: i64 = 1;
    io::println(tables::WEIGHTS[index]);
    tables::COUNTERS[0] += 1;
}
```

Rules:

- the element type must be a scalar (`i8`-`i64`, `u8`-`u64`, `f16`, `f32`, `f64`,
  `bool`, `char`); arrays of arrays and of structs are not supported yet;
- an initializer must be a literal list of scalar values with exactly as many
  items as the declared length; a module `const` is allowed as an item
  (`[CHUNK, -CHUNK]`), but a computed item such as `[1, 2 * 3]` is a
  compile-time error rather than a silently zeroed table;
- a table declared without an initializer is zero-filled, like a scalar global;
- `const` still means "substituted at compile time" and does not accept arrays,
  so a table that must exist in memory is declared with `let` or `var`.

One table is one symbol, so two modules that declare a table with the same name
keep separate storage under their own namespace.

