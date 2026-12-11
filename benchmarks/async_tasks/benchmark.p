// Protea side of the async-task comparison in this directory.
//
// Same work as `benchmark.c` and `benchmark.rs`: N awaited calls of
// `leaf(x) = x * 3`, then N calls of a task that awaits twice, and the same
// checksums. Every row also runs 2000 nested chains of 1000 tasks, which only
// this backend can do without 1000 stacks (a frame per task, not a stack).
//
// A task here is a 128-byte frame plus a call to the compiled `poll`, so a row
// is the whole round trip: take a frame from the pool, spawn, poll, read the
// result, return the frame.
//
// Build and run:
//   ./proteac.py benchmarks/async_tasks/benchmark.p -O3 --cpu baseline -o /tmp/async_tasks_p
//   taskset -c 0,2 /tmp/async_tasks_p

use std::array;
use std::io;
use std::time;

const N: i64 = 100000;

// `@noinline` keeps the loop from being folded into a closed form now that the
// await of `leaf` costs nothing: without it, `sum += leaf(i).await` over a known
// trip count is collapsed by the optimizer and the row times nothing at all
// (it printed `0 ns`). Rust needs the same barrier, as `black_box`.
@noinline
fn mix(x: i64) -> i64 { ret x * 3; }

async fn leaf(x: i64) -> i64 { ret mix(x); }

async fn two_awaits(x: i64) -> i64 {
    var a: i64 = leaf(x).await;
    var b: i64 = leaf(a).await;
    ret a + b;
}

async fn yielding(x: i64) -> i64 {
    // Reports pending once, so this row pays a real suspend and resume.
    var a: i64 = std::sm::yield_now(x).await;
    ret a + 1;
}

async fn chain(n: i64) -> i64 {
    if n == 0 { ret 0; }
    ret chain(n - 1).await + 1;
}

// The same nesting with the await in the middle of the body: the caller still
// needs its frame after the child returns, so this one pays one frame per level.
async fn chain_body(n: i64) -> i64 {
    if n == 0 { ret 0; }
    var child: i64 = chain_body(n - 1).await;
    ret child + 1;
}

// The same nesting, but in tail position: the frame is re-armed as the callee's
// and the driver polls it again, so the whole chain runs in one frame.
async fn delegate(n: i64) -> i64 {
    if n == 0 { ret 7; }
    ret delegate(n - 1).await;
}

fn leaf_row() -> i64 {
    var sum: i64 = 0;
    var i: i64 = 0;
    while i < N { sum += leaf(i).await; i += 1; }
    ret sum;
}

fn two_awaits_row() -> i64 {
    var sum: i64 = 0;
    var i: i64 = 0;
    while i < N { sum += two_awaits(i).await; i += 1; }
    ret sum;
}

fn nested_row() -> i64 {
    var sum: i64 = 0;
    var i: i64 = 0;
    while i < 2000 { sum += chain(1000).await; i += 1; }
    ret sum;
}

fn chain_body_row() -> i64 {
    var sum: i64 = 0;
    var i: i64 = 0;
    while i < 2000 { sum += chain_body(1000).await; i += 1; }
    ret sum;
}

// One task handle per iteration, created and awaited inside the loop: the frame
// is taken once for the whole loop instead of once per iteration.
fn handle_loop_row() -> i64 {
    var sum: i64 = 0;
    var i: i64 = 0;
    while i < N {
        var task: *u8 = leaf(i);
        sum += task.await;
        i += 1;
    }
    ret sum;
}

fn delegate_row() -> i64 {
    var sum: i64 = 0;
    var i: i64 = 0;
    while i < 2000 { sum += delegate(1000).await; i += 1; }
    ret sum;
}

fn yielding_row() -> i64 {
    var sum: i64 = 0;
    var i: i64 = 0;
    while i < N { sum += yielding(i).await; i += 1; }
    ret sum;
}

// 60 000 frames alive at once, none of them nested, to report resident memory.
fn live_frames() -> i64 {
    var handles: i64[] = array::new<i64>(60000);
    var i: i64 = 0;
    while i < 60000 {
        handles.push(chain(0) as i64);
        i += 1;
    }
    ret handles.len();
}

fn main() -> error? {
    var t0: i64;
    var t1: i64;
    var err: error?;
    var check: i64 = 0;

    t0, err = time::now_ns();
    if err != null { ret err; }
    check = leaf_row();
    t1, err = time::now_ns();
    if err != null { ret err; }
    io::println("leaf_ns=", (t1 - t0) / N);
    io::println("leaf_check=", check);

    t0, err = time::now_ns();
    if err != null { ret err; }
    check = two_awaits_row();
    t1, err = time::now_ns();
    if err != null { ret err; }
    io::println("two_awaits_ns=", (t1 - t0) / N);
    io::println("two_awaits_check=", check);

    t0, err = time::now_ns();
    if err != null { ret err; }
    check = nested_row();
    t1, err = time::now_ns();
    if err != null { ret err; }
    io::println("nested_ns=", (t1 - t0) / 2000 / 1000);
    io::println("nested_check=", check);

    t0, err = time::now_ns();
    if err != null { ret err; }
    check = handle_loop_row();
    t1, err = time::now_ns();
    if err != null { ret err; }
    io::println("handle_loop_ns=", (t1 - t0) / N);
    io::println("handle_loop_check=", check);

    t0, err = time::now_ns();
    if err != null { ret err; }
    check = chain_body_row();
    t1, err = time::now_ns();
    if err != null { ret err; }
    io::println("nested_body_ns=", (t1 - t0) / 2000 / 1000);
    io::println("nested_body_check=", check);

    t0, err = time::now_ns();
    if err != null { ret err; }
    check = delegate_row();
    t1, err = time::now_ns();
    if err != null { ret err; }
    io::println("delegate_ns=", (t1 - t0) / 2000 / 1000);
    io::println("delegate_check=", check);

    t0, err = time::now_ns();
    if err != null { ret err; }
    check = yielding_row();
    t1, err = time::now_ns();
    if err != null { ret err; }
    io::println("suspend_resume_ns=", (t1 - t0) / N);
    io::println("suspend_resume_check=", check);

    io::println("live_frames=", live_frames());
    ret null;
}
