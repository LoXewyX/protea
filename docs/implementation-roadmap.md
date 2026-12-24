# Protea implementation roadmap

## Current baseline

- The compiler is written in Python and uses an optional Rust accelerator (`rust/protea_accel/`). The plan to move the compiler itself to Rust, with its order, oracle and acceptance rules, is [`rust-migration.md`](rust-migration.md); the AST the Rust parser must reproduce is [`ast-schema.md`](ast-schema.md).

- `.p` is the sole supported Protea source-file and quoted source-module extension.
- `.pmod.yaml` is the sole supported standard-library manifest format.
- Legacy `.protea`, `.pmod.json`, and `.pmod.toml` inputs are rejected or no longer discovered.
- The compiler test suite currently passes in the development environment; native assembly execution still depends on NASM and the local linker.

## Concurrency runtime update

- Added `std::thread::task` as an explicit bounded worker pool over the existing 1:1 Linux thread primitive. The direct `std::thread` API remains available for callers that need OS-thread control.
- The pool reuses workers, queues accepted tasks, reports queue-full submission immediately, waits for outstanding work, and drains before shutdown.
- Benchmark coverage includes 1,024 no-op tasks through the Protea pool and a Rust worker-pool baseline. Performance conclusions require repeated runs on the target machine; the pool is intended to reduce thread lifecycle overhead, not necessarily outperform Rust's optimized synchronization primitives.

- Fixed the task-pool shutdown broadcast count so `pool_free` and pool-construction rollback request waking all futex waiters with a valid positive count; added source-level regression coverage. Native execution should be rechecked on the target Linux host.
- Reduced redundant task notifications: `pool_submit` broadcasts only when it changes the queue from empty to non-empty.
- Added all-or-nothing `pool_submit_batch` / `pool_submit_ptr_batch` APIs so a homogeneous batch acquires the queue lock once, updates counters once, and notifies workers once. The task-pool benchmark now uses batch submission on both Rust and Protea sides.
- Removed the queue spinlock from per-task completion: workers atomically decrement the outstanding count and notify `pool_wait` only on the transition to zero. Batch/single submission atomically increments outstanding so concurrent worker completions cannot lose updates. The benchmark retains its per-task completion counter for parity with Rust but no longer performs a redundant `waitgroup_wait` after `pool_wait`; remeasure throughput and stress concurrent submit/wait/shutdown behavior on the target Linux host.
- Workers now claim up to eight FIFO tasks per queue-lock acquisition, copy them into a private stack batch, and execute callbacks after releasing the queue lock. Per-task completion remains an independent atomic decrement; native multi-worker drain and FIFO/ring-wrap behavior should be revalidated on the target Linux host.

## Stabilization priorities

1. Keep source and manifest format rules consistent across parser, driver, module resolver, CLI, examples, Makefile, and documentation.
2. Run the complete suite in CI with NASM and binutils installed, including executable integration tests.
3. Add differential tests that compare `-O0` and optimized program results for control-flow, ownership, and arithmetic transformations.
4. Improve diagnostics for unsupported file extensions and missing module manifests.
5. Define compatibility policy and release/version synchronization before publishing stable releases.

## Process, source modules, and C boundary

- `std::process::exit(i64)` terminates with a numeric OS status using the Linux x86-64 `exit` syscall. It is intentionally immediate and skips destructors and process-exit hooks.
- A standard module lives in `<stdlib-root>/std/<name>/<name>.pmod.yaml` with its sources and templates; flat `<stdlib-root>/std/<name>.pmod.yaml` and `<stdlib-root>/std/<name>.p` forms are also accepted, and a manifest takes precedence when both forms exist.
- Native imports support NASM `.asm` and GNU Assembly `.s`/`.S` files. `extern "C"` declarations use the Linux x86-64 System V ABI for symbols such as C functions compiled to Assembly. Direct `.c` imports are intentionally unsupported; compile C with GCC or Clang to `.s` and import the resulting assembly.

- C ABI now supports `f32`/`f64` parameters and results using the independent System V XMM register sequence, alongside integer and pointer GP registers. C aggregate layout, variadics, callbacks, and libc startup remain future work.

- Added `@repr(C)` to Protea named types for the supported C-compatible scalar/pointer/nested-struct field subset. The first C struct interop form is pointer-only; by-value aggregate classification and return conventions remain future work.
