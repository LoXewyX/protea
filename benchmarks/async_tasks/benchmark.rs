// Rust side of the async-task comparison in this directory.
//
// Same work as `benchmark.p` and `benchmark.c`: N awaited calls of
// `leaf(x) = x * 3`, then N calls of a task that awaits twice, with the same
// checksums. The executor is the standard-library-only `block_on`: a no-op
// waker and a loop that re-polls until the future is ready.
//
// Two rows per workload, because they answer different questions:
//
//   * `inline` -- `leaf(i).await` directly. This is what Rust is designed for:
//     the compiler inlines the callee's body into the caller's `poll`, so the
//     await has no frame, no allocation and no runtime call.
//   * `boxed` -- `Box::pin(leaf(i))` stored in a variable and awaited later,
//     which is what a task handle means and what `std::sm::start` gives you: a
//     heap allocation, an indirect call and a frame that outlives the caller.
//
// Build and run:
//   rustc -O --edition 2021 -o /tmp/async_tasks_rs benchmarks/async_tasks/benchmark.rs
//   taskset -c 0,2 /tmp/async_tasks_rs

use std::hint::black_box;
use std::future::Future;
use std::pin::Pin;
use std::task::{Context, Poll, RawWaker, RawWakerVTable, Waker};
use std::time::Instant;

const N: i64 = 100000;

// `#[inline(never)]` is the same barrier as the `@noinline` in `benchmark.p`:
// with the await inlined away, the optimizer would otherwise fold the whole
// loop and the row would time nothing.
#[inline(never)]
fn mix(x: i64) -> i64 {
    x * 3
}

async fn leaf(x: i64) -> i64 {
    mix(x)
}

async fn two_awaits(x: i64) -> i64 {
    let a = leaf(x).await;
    let b = leaf(a).await;
    a + b
}

fn noop_waker() -> Waker {
    fn clone(_: *const ()) -> RawWaker {
        RawWaker::new(std::ptr::null(), &VTABLE)
    }
    fn noop(_: *const ()) {}
    static VTABLE: RawWakerVTable = RawWakerVTable::new(clone, noop, noop, noop);
    unsafe { Waker::from_raw(RawWaker::new(std::ptr::null(), &VTABLE)) }
}

fn block_on<F: Future>(future: F) -> F::Output {
    let waker = noop_waker();
    let mut context = Context::from_waker(&waker);
    let mut future = Box::pin(future);
    loop {
        match future.as_mut().poll(&mut context) {
            Poll::Ready(value) => return value,
            Poll::Pending => continue,
        }
    }
}

fn main() {
    let start = Instant::now();
    let sum = block_on(async {
        let mut sum = 0;
        for i in 0..N {
            sum += leaf(black_box(i)).await;
        }
        black_box(sum)
    });
    let elapsed = start.elapsed().as_nanos() as i64;
    println!("inline_leaf_ns={}", elapsed / N);
    println!("leaf_check={}", sum);

    let start = Instant::now();
    let sum = block_on(async {
        let mut sum = 0;
        for i in 0..N {
            let mut handle: Pin<Box<dyn Future<Output = i64>>> = Box::pin(leaf(black_box(i)));
            sum += handle.as_mut().await;
        }
        black_box(sum)
    });
    let elapsed = start.elapsed().as_nanos() as i64;
    println!("boxed_leaf_ns={}", elapsed / N);
    println!("boxed_check={}", sum);

    let start = Instant::now();
    let sum = block_on(async {
        let mut sum = 0;
        for i in 0..N {
            sum += two_awaits(black_box(i)).await;
        }
        black_box(sum)
    });
    let elapsed = start.elapsed().as_nanos() as i64;
    println!("two_awaits_ns={}", elapsed / N);
    println!("two_awaits_check={}", sum);
}
