# Mutable globals

Protea allows mutable global variables (`var` at module scope). Their semantics
are intentionally simple:

- A mutable global is a single storage location shared by all threads.
- Reads and writes are not automatically synchronized. Concurrent access from
  multiple threads is a data race unless external synchronization is used.
- For thread-safe counters and flags, use `std::atomic` (`atomic::*`).
- For mutual exclusion, use `std::sync` (mutex/condvar) or `std::channel`.

`os::exit` and `process::exit` terminate the process immediately and do not run
destructors or global cleanup. Use explicit cleanup before exiting when
required.