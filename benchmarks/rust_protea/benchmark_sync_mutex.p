use std::array;
use std::io;
use std::sync;
use std::thread;
use std::time;

fn bump(counter: *u8, rounds: i64) {
    var i: i64 = 0;
    while i < rounds {
        sync::mutex_i64_lock(counter);
        sync::mutex_i64_set(counter, sync::mutex_i64_get(counter) + 1);
        sync::mutex_i64_unlock(counter);
        i += 1;
    }
}

@thread_entry
fn worker(counter: *u8) {
    bump(counter, 50000);
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var err: error?;
    var counter: *u8 = sync::mutex_i64_new(0);
    if counter == null { ret null; }
    var handles: i64[] = array::new<i64>(4);
    var i: i64 = 0;
    while i < 4 {
        var worker_thread: *u8 = thread::spawn_ptr(worker, counter);
        if worker_thread != null { handles.push(worker_thread as i64); }
        i += 1;
    }

    started, err = time::now_ns();
    if err != null { ret err; }
    bump(counter, 50000);
    i = 0;
    while i < handles.len() {
        thread::join(handles[i] as *u8);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(sync::mutex_i64_get(counter));
    handles.free();
    sync::mutex_i64_free(counter);
    ret null;
}
