# Async

Protea's `std::async` is a 1:1 OS-thread facade, not an M:N executor.
`async::spawn` creates a native thread and `async::await` joins it. The
compiler parses `await`, but this release has no futures or scheduler:
`async fn` is rejected with `E0204`. `await handle` lowers to the same join,
returns `bool`, and does not require a separate `use std::async;`.

## Function markers

- `@thread_entry fn` marks a free function as spawn-compatible. It must take
  exactly one `i64` or `*u8` parameter and return nothing. The marker is
  compile-time only; it emits the same code as a plain `fn`.
- `async fn` is not valid in this release; the parser rejects it with
  `E0204`. Use a plain `fn`, or mark a free function `@thread_entry` and
  spawn it with `thread::spawn`/`async::spawn`. There are no futures to await.
- `await handle` lowers to the same join as `async::await`, returns `bool`, and
  does not require an import. It only accepts a `*u8` thread handle. A repeated
  or stale await returns `false`.
- `thread fn` is not valid declaration syntax. Use `@thread_entry fn`.

## Join a set of tasks

`async::join_all` takes a slice of handles stored as `i64` and returns how
many joined successfully:

```protea
use std::array;
use std::async;

@thread_entry
fn work(value: i64) {}

fn main() {
    var tasks: i64[] = array::new<i64>(2);
    tasks.push(async::spawn(work, 1) as i64);
    tasks.push(async::spawn(work, 2) as i64);
    let completed: i64 = async::join_all(&tasks);
    tasks.free();
}
```

Null handles are skipped. The helper joins sequentially; it does not add a
barrier or cancel the remaining tasks if one join fails.

## Wait on two channels

`std::async::select::wait` polls a pair of channels and returns the first
ready value:

```protea
use std::async::select;
use std::channel;

fn main() {
    var first: *u8 = channel::new(4);
    var second: *u8 = channel::new(4);
    channel::send(second, 42);

    var index: i64;
    var value: i64;
    index, value = select::wait(first, second);
    // index == 1, value == 42

    channel::close(first);
    channel::close(second);
    index, value = select::wait(first, second);
    // index == -1, value == 0

    channel::free(first);
    channel::free(second);
}
```

The helper uses `channel::recv_try` and yields with `thread::yield` while
neither channel is ready. It returns `(-1, 0)` only after both channels are
closed and drained. It is intended for small fan-in sets, not as a
replacement for an event-loop reactor.

## Limits

There are no futures, wakers, cancellation tokens, timers, or work stealing
yet. Blocking a task blocks its OS thread. For CPU-bound fan-out use
`std::thread` or `std::thread::task`; for channel handoff use `std::channel`.
