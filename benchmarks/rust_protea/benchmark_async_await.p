use std::io;
use std::time;

const TASKS: i64 = 1024;

// A native state-machine task: the async fn is lowered to a pollable frame
// instead of one OS thread per call. Each iteration creates a handle and awaits
// it, matching the per-task future construction and poll on the Rust side.
async fn noop(value: i64) -> i64 {
    ret value;
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var completed: i64 = 0;
    var err: error?;

    started, err = time::now_ns();
    if err != null { ret err; }

    var i: i64 = 0;
    while i < TASKS {
        var task: *u8 = noop(i);
        var result: i64 = task.await;
        if result == i { completed = completed + 1; }
        i += 1;
    }

    finished, err = time::now_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(completed);
    ret null;
}
