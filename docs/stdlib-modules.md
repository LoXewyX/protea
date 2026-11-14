# Standard-library module manifests

Protea does not have a compiler-side list of standard modules. A standard module is discovered from the standard-library root on disk.

For an import such as:

```protea
use std::math;
```

Protea first looks for:

```text
<lib-root>/std/math.pmod.yaml
```

If the manifest is absent, it falls back to a source module:

```text
<lib-root>/std/math.p
```

The YAML manifest wins when both files exist. A source module exports its
`pub fn` declarations and can contain private helpers and imports like any
other Protea module.

For a nested path such as `use std::net::tcp;`, it loads `<lib-root>/std/net/tcp.pmod.yaml`. The final path component is the local module namespace (`tcp::...`); the full `std::net::tcp::...` path is also accepted. Fully qualified calls such as `std::io::println(...)` load their module automatically. Module aliases are supported with `as`, and selected imports use Rust-style path-first braces: `use std::io::{println, print as write};`.

The default library root is the bundled `lib/` directory, which contains the `std/` namespace folder. It can be overridden using `PROTEA_STD_PATH` or the compiler's `--std-path <directory>` option; custom roots must also contain a `std/` folder.

## Manifest shape

A manifest is a YAML 1.2 document with these optional and required fields:

```yaml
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

- `assembly` lists NASM files relative to the manifest. They are linked only when the module is imported.
- `dependencies` lists other standard modules whose assembly sources and process-exit hooks are needed by this module. Dependencies are not implicitly re-exported.
- `process_exit` lists generic finalizer calls made after `main` returns. Each entry names an assembly `symbol`; optional `error_register` (`rax` or `rdx`) makes a nonzero result set the process exit status to `error_exit_status` (default `1`). Dependencies are loaded before their dependants, and hooks are de-duplicated by symbol.
- `functions` declares the module's public API. Each ordinary function names an assembly `symbol`, `params`, and `return`. Parameter types and return types use Protea's normal type syntax, including `i64[]`, `&str`, `error`, and `(i64, error)`.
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

The bundled `std::io` display formatters support signed `i8`, `i16`, `i32`, and `i64`, plus unsigned `u8`, `u16`, `u32`, and `u64`, as well as `bool`, `char`, `&str`, and `error`. Integer values are rendered in decimal. `u64` uses a dedicated unsigned conversion routine so values above `i64::MAX`, including `u64::MAX`, are printed correctly. `Range<T>` values with integer or character endpoints are rendered as `start..end` or `start..=end`, using the endpoint formatter. Floating-point formatters (`f32` and `f64`) are not yet implemented.

This is a generic lowering contract: semantic analysis validates values against the manifest-provided formatter map, while codegen emits the selected symbols. The module also declares `io_flush` as a generic process-exit hook, so the code generator does not need an I/O-specific exit path. It does not recognize `std::io`, `print`, `println`, or any particular module name.

## Add a standard module

1. Create `<lib-root>/std/math.pmod.yaml` (or a nested path) with its public signatures.
2. Add the NASM runtime file(s) listed in `assembly`.
3. Export the declared symbols from the NASM source.
4. Import it with `use std::math;` and call `math::twice(21)`.

No edits to `modules.py`, `sema.py`, `driver.py`, or the code generator should be necessary for an ordinary new assembly-backed module.

## Native interface implementations

A manifest can expose methods on a language type without requiring source-level wrapper functions. In Protea source, these methods belong to an `iface` and are implemented with `trait Type: Iface`. The YAML schema keeps its existing `traits` and `impls` keys: declare the interface and its required method signatures in `traits`, then bind each method in an `impls` entry to an assembly symbol.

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

Interface method signatures use `return` as the return-type key and may use `Self` in parameters or return types. Interfaces may declare `associated_types`; each native implementation binds them through an `associated_types` mapping. Native implementation methods use the same ordinary native-function signature fields (`symbol`, `params`, and `return`), plus optional `mutates_first_arg`. Mutating native methods therefore retain Protea's regular dynamic-array `var` check. A method call such as `values.push(10)` is type-checked against the selected `(target type, method name)` implementation and lowered to the assembly symbol. Manifest targets currently support named-field types and supported scalar dynamic-array types.

The standard `std::array` module declares an `Array` interface with associated type `Item` and implements it for supported scalar dynamic arrays (`i8`/`i16`/`i32`/`i64`, `u8`/`u16`/`u32`/`u64`, `f32`/`f64`, `bool`, `char`, and `error`). It supplies unsuffixed receiver methods `len`, `capacity`, `push`, `get`, `set`, `pop`, `insert`, `remove`, `clear`, `contains`, `clone`, and `free`. Constructors remain type-specific (`array::new_i64`, `array::new_f32`, etc.). Internal native symbols may retain type suffixes where the result ABI needs type-specific sign extension; those symbols are not public namespace utilities.

The standard `std::string` module builds on `i8[]` dynamic arrays. It provides exact-size two-slice concatenation, UTF-8 append methods, and compile-time-checked `string::format` templates. Templates accept borrowed `&str` slices and shared `&i8[]` references to owned strings. The `format` lowering is a compiler-assisted operation declared by the manifest; when nested directly in the generic `std::io::print` or `println` lowering, it writes each piece to the shared output buffer without constructing a temporary array.

The `std::fmt` manifest depends on `std::string` and exposes the same lowering as `fmt::format(...)`, a shorter namespace spelling for callers.

The standard `std::arena` module provides a low-level bump allocator. `arena::new` reserves one mapping, `arena::alloc` serves aligned raw-pointer storage, and `mark`/`rewind` support nested temporary regions. `reset`, `used`, `remaining`, `contains`, and `free` manage the mapping. Arena allocations are intentionally outside compiler ownership tracking; callers must free the arena exactly once.

## Concurrency modules

The bundled concurrency modules use Linux x86-64 syscalls and require no libc:

- `std::thread` / `std::async`: create OS threads with `spawn(fn(i64) -> void, value)` or `spawn_ptr(fn(*u8) -> void, pointer)`, wait with `join` / `await`, and expose yield/sleep helpers. `thread::current_id()` reports the Linux TID. `thread::pin_cpu(cpu_id)` pins the calling OS thread to one logical CPU ID and returns false if the CPU is outside the process/container's allowed affinity mask. Call it at the start of a worker to pin that worker.
- `std::task`: `pool_new(worker_count, queue_capacity)` creates a fixed set of reusable native worker threads and a bounded FIFO task queue. `pool_submit` and `pool_submit_ptr` enqueue individual function-pointer tasks. `pool_submit_batch` and `pool_submit_ptr_batch` atomically enqueue multiple copies of one task/argument pair with one queue-lock acquisition and one worker notification; a batch is all-or-nothing and returns false if it cannot fit or the pool is stopping. `pool_wait` waits until the outstanding-task count reaches zero; callers should coordinate producers before using it as a batch barrier. `pool_free` stops acceptance, drains queued tasks, joins workers, and releases the pool mapping. Do not race pool destruction with submissions or waits. The requested worker count must fit under `runtime::parallelism()`. This is a worker pool layered over 1:1 Linux threads, not an M:N scheduler.
- `std::runtime`: `num_cpus()` reports the number of CPUs available in the process affinity mask; `current_cpu()` reports the logical CPU running the caller, or -1 on error. `maxprocs(0)` queries the concurrency limit; a positive argument sets it and returns the prior limit. The limit bounds active spawned threads; a spawn over the limit returns `null` instead of entering a runtime-managed queue.
- `std::channel`: bounded `i64` channels. `new` plus `send`/`recv` supports multiple senders and receivers. `mpsc_new` plus `mpsc_send`/`mpsc_recv` is specialized for multiple senders and exactly one receiver; its receiver skips the consumer lock on the common dequeue path. `spsc_new`, `spsc_send`, `spsc_recv`, `spsc_try_send`, `spsc_try_recv`, `spsc_send_batch`, and `spsc_recv_batch` use a lock-free single-producer/single-consumer ring and must not be called by additional producers or consumers. `spsc_new` preserves the requested capacity while rounding its physical storage up to a power of two. Its cache-line-separated 576-byte header and slot array share one contiguous mapping; SPSC access paths derive the slot base directly from the handle, while MPMC channels retain separate mappings. Blocking single-value calls wait when full/empty, with a short spin before futex sleep. The `try` variants are nonblocking and do not notify or park either participant; they return `false`/`(0, false)` immediately on full/empty so callers can choose their retry policy. They intentionally do not notify or wake a blocking peer; use try operations on both endpoints or ensure the peer is actively polling. On x86-64, their aligned ordinary loads/stores provide the required TSO release/acquire order for slot publication and consumption. Batch send functions copy from a raw `*i64` slice and continue until all values are accepted or the channel closes; batch receive functions copy into a raw destination slice and return after receiving currently available values. Closing wakes blocking waiters; queued values can still be received after close.
- `std::sync`: a futex-backed wait group (`waitgroup_new`, `waitgroup_add`, `waitgroup_done`, `waitgroup_wait`, `waitgroup_free`). Add the full task count before starting workers, and free only after wait completes.

Direct `std::thread`/`std::async` spawning uses a 1:1 OS-thread model, not an M:N task scheduler. Each direct spawn allocates a 1 MiB stack and has no automatic queue. `std::task` adds an explicit bounded queue and reuses a fixed set of 1:1 worker threads; it does not implement work stealing or task-level suspension. `maxprocs` is a cap on simultaneously active Protea child threads, including pool workers, not a count of runtime scheduler workers. CPU affinity is explicit and applies to the calling OS thread; CPU IDs are logical Linux CPU IDs, not ordinal positions within the allowed mask. Join every successful handle exactly once. Channel and wait-group storage must outlive all concurrent users.


## Rust-style imports

Protea supports module aliases and path-first selected imports:

```protea
use std::io as console;
use std::io::{println, print as write};

fn main() {
    println("hello");
    write("text");
    console::println("also works");
}
```

TOML `.pmod.yaml` manifests are the standard format. Legacy `.pmod.yaml` manifests are accepted temporarily for compatibility with external projects.


## Protea source modules

A standard module can be implemented directly in Protea instead of a YAML
manifest. For `std::math`, the resolver first checks
`<lib-root>/std/math.pmod.yaml`; if no manifest exists, it loads
`<lib-root>/std/math.p`. Only `pub fn` declarations are exported. Private
helpers remain available to functions in that source module. Source modules
can import other standard modules and ordinary `.p` modules.

The bundled `lib/std/math.p` is a small example. Its `square`, `min`, and
`max` functions are ordinary Protea code, not compiler intrinsics.


## Protea source-module constants

Source modules may declare immutable compile-time constants with an explicit type:

```protea
const INTERNAL_LIMIT: i64 = 128;
pub const MAX_CONNECTIONS: i64 = 4096;
```

Only `pub const` declarations are visible to importing modules. Private constants remain usable by functions in their defining module. Public constants can be imported through the module namespace (`network::MAX_CONNECTIONS`) or selected imports (`use "network.p"::{MAX_CONNECTIONS as LIMIT};`).

Constants currently accept literals (including a leading numeric sign) and are substituted at compile time. They are imported by value: they do not create shared storage, cannot be assigned to, and cannot be borrowed directly. A caller that needs a reference can first copy the value into a local variable and borrow that local. Mutable module globals and reference-based shared state are not implemented; use functions to encapsulate state until global storage and synchronization semantics are added.

