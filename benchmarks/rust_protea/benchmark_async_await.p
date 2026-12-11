use std::async;
use std::io;
use std::time;

const TASKS: i64 = 1024;

@thread_entry
fn noop(_value: i64) {}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var completed: i64 = 0;
    var err: error?;

    started, err = time::now_ns();
    if err != null { ret err; }

    var i: i64 = 0;
    while i < TASKS {
        var task: *u8 = async::spawn(noop, i);
        if task != null { if async::await(task) { completed = completed + 1; } }
        i += 1;
    }

    finished, err = time::now_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(completed);
    ret null;
}
