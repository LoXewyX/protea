use std::{io, sync, thread};

@thread_entry
fn worker_counter(m: *u8) {
    var i: i64 = 0;
    while i < 1000 {
        sync::mutex_i64_lock(m);
        var v: i64 = sync::mutex_i64_get(m);
        sync::{
            mutex_i64_set(m, v + 1);
            mutex_i64_unlock(m);
        }
        i++;
    }
}

fn init_once() {
}

fn main() -> error? {
    // Mutex over i64.
    var {
        m: *u8 = sync::mutex_i64_new(0),
        t1: *u8 = thread::spawn_ptr(worker_counter, m),
        t2: *u8 = thread::spawn_ptr(worker_counter, m)
    };
    thread::{
        join(t1);
        join(t2);
    }
    io::println("mutex counter=", sync::mutex_i64_get(m));
    sync::mutex_i64_free(m);

    // Arc over i64 sharing a refcount.
    var {a: *u8 = sync::arc_i64_new(42), ac: *u8 = sync::arc_i64_clone(a)};
    io::{
        println("arc count=", sync::arc_i64_count(a));
        println("arc value=", sync::arc_i64_get(ac));
    }
    sync::{
        arc_i64_drop(ac);
        arc_i64_drop(a);
    }

    // OnceCell.
    var cell: *u8 = sync::oncecell_new();
    io::{
        println("oncecell set=", sync::oncecell_set(cell, cell));
        println("oncecell get ok=", sync::oncecell_get(cell) == cell);
    }
    sync::oncecell_free(cell);

    // Once gate.
    var once: *u8 = sync::once_new();
    sync::once_run(once, init_once);
    io::println("once done=", sync::once_done(once));
    sync::once_free(once);

    // Barrier.
    var b: *u8 = sync::barrier_new(1);
    sync::{
        barrier_wait(b);
        barrier_free(b);
    }

    io::println("sync example done");
}
