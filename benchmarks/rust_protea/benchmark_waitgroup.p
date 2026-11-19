use std::io;
use std::sync;
use std::thread;
use std::time;

@thread_entry
fn complete_one(group: *u8) {
    sync::waitgroup_done(group);
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var completed: i64 = 0;
    var round: i64 = 0;
    var err: error?;

    started, err = time::now_ns();
    if err != null { ret err; }
    while round < 128 {
        var group: *u8 = sync::waitgroup_new();
        sync::waitgroup_add(group, 4);
        var first: *u8 = thread::spawn_ptr(complete_one, group);
        var second: *u8 = thread::spawn_ptr(complete_one, group);
        var third: *u8 = thread::spawn_ptr(complete_one, group);
        var fourth: *u8 = thread::spawn_ptr(complete_one, group);
        sync::waitgroup_wait(group);
        if first != null { if thread::join(first) { completed = completed + 1; } }
        if second != null { if thread::join(second) { completed = completed + 1; } }
        if third != null { if thread::join(third) { completed = completed + 1; } }
        if fourth != null { if thread::join(fourth) { completed = completed + 1; } }
        sync::waitgroup_free(group);
        round += 1;
    }
    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(completed);
    ret null;
}
