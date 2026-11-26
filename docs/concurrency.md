# Concurrency

Protea provides threads, tasks, channels, and atomic operations.
See `docs/api-reference.md`.

## Channel synchronization profile

`std::channel` is built for throughput and latency, not for sharing a core. Its
fast paths are syscall-free: a producer reserves with one compare-exchange on
TAIL, a consumer claims with one on HEAD, and each slot publishes a sequence so
a value becomes visible only after its payload is stored. Empty and full states
spin briefly before parking on a futex.

Measured on a 14-CPU x86-64 host with `benchmarks/rust_protea`, against Rust's
`sync_channel`:

- 200,000 values through a bounded channel: **13-26 syscalls** in total
  (6-19 futex calls) against **115-197** (24-110 futex), peak RSS of
  0.6-2.3 MiB against 2.5 MiB, and 64-value batches in 3.2 ms against 11.1 ms.
  Batching widens the gap: 200,000 values sent in 64-value batches cost
  **14 syscalls** against **5024** (4933 futex) for Rust, because the batch
  publishes once and signals once. Because the work finishes sooner, a batch
  uses about 27 ns of CPU per value against Rust's 42 ns even though the
  process reports a higher CPU share per wall second.
- Round-trip latency is equal (2.545 ms against 2.521 ms, min of 7 runs).
- Both endpoints on one core: `new` probes the calling thread's affinity and
  clears the spin budgets when only one CPU is available, so the endpoints park
  instead of competing for the same slice, and `send_batch` publishes every
  value but signals the receiver once per batch instead of once per value. The
  same workloads then take 2.8x (single values) and 1.7x (batches) longer,
  against 11.6x and 24.7x when the spin budgets are forced on.
  `set_park(channel, true)` selects the parking policy explicitly and
  `set_park(channel, false)` restores the spin path. Both sides stay well under
  one futex per value either way (10 syscalls and 3 futex for Protea against
  101 and 10 for Rust on 200,000 values), so this remaining gap is user-space
  work per value, not sleep/wake overhead.

Use channels on cores you can dedicate to them and size containers by CPU share
rather than by core count. The affinity probe runs once at creation, so call
`set_park` after changing a thread's affinity. When a deployment must
oversubscribe, `send_try` and `recv_try` never wait for space or data: they
return immediately and leave the park or yield policy to the caller.

Reproduce the syscall figures with `python
benchmarks/rust_protea/syscall_report.py --workload channel-mpmc-throughput`
after building the pair through `run_benchmarks.py`.
