use std::io;
use std::thread;
use std::time;

@thread_entry
fn noop(_value: i64) {}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var completed: i64 = 0;
    var round: i64 = 0;
    var err: error?;

    started, err = time::now_ns();
    if err != null { ret err; }

    while round < 256 {
        var first: *u8 = thread::spawn(noop, round);
        var second: *u8 = thread::spawn(noop, round + 1);
        var third: *u8 = thread::spawn(noop, round + 2);
        var fourth: *u8 = thread::spawn(noop, round + 3);
        if first != null { if thread::join(first) { completed = completed + 1; } }
        if second != null { if thread::join(second) { completed = completed + 1; } }
        if third != null { if thread::join(third) { completed = completed + 1; } }
        if fourth != null { if thread::join(fourth) { completed = completed + 1; } }
        round += 1;
    }

    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(completed);
    ret null;
}
