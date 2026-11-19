use std::io;
use std::thread::task;
use std::sync;
use std::time;
use std::thread::runtime;

fn complete(group: *u8) {
    sync::waitgroup_done(group);
}

@unsafe
fn main() -> error? {
    let workers: i64 = 4;
    runtime::set_parallelism(workers);
    var pool: *u8 = task::pool_new(workers, 1024);
    if pool == null { ret error("task pool creation failed"); }
    var group: *u8 = sync::waitgroup_new();
    if group == null {
        task::pool_free(pool);
        ret error("wait group allocation failed");
    }
    sync::waitgroup_add(group, 1024);

    var started: i64;
    var finished: i64;
    var err: error?;
    started, err = time::now_ns();
    if err != null {
        task::pool_free(pool);
        sync::waitgroup_free(group);
        ret err;
    }

    if !task::pool_submit_ptr_batch(pool, complete, group, 1024) {
        task::pool_wait(pool);
        task::pool_free(pool);
        sync::waitgroup_free(group);
        ret error("task batch did not fit in the queue");
    }

    if !task::pool_wait(pool) {
        task::pool_free(pool);
        sync::waitgroup_free(group);
        ret error("task pool wait failed");
    }
    if !task::pool_free(pool) {
        sync::waitgroup_free(group);
        ret error("task pool shutdown failed");
    }
    finished, err = time::now_ns();
    if err != null {
        sync::waitgroup_free(group);
        ret err;
    }
    sync::waitgroup_free(group);
    io::println(finished - started);
    io::println(1024);
    ret null;
}
