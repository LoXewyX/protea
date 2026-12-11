use std::array;
use std::io;
use std::sync;
use std::thread;
use std::time;

@unsafe
fn read_rounds(lock: *u8, data: *i64, rounds: i64) -> i64 {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < rounds {
        sync::rwlock_read_lock(lock);
        total += data[0];
        sync::rwlock_read_unlock(lock);
        i += 1;
    }
    ret total;
}

@unsafe
@thread_entry
fn reader(job: *u8) {
    let slots: *i64 = job as *i64;
    let total: i64 = read_rounds(slots[0] as *u8, slots[1] as *i64, 100000);
    let out: *i64 = slots[2] as *i64;
    out[0] = total;
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var err: error?;
    var lock: *u8 = sync::rwlock_new();
    if lock == null { ret null; }
    var data: i64[] = array::new<i64>(1);
    data.push(1);
    var totals: i64[] = array::new<i64>(3);
    var i: i64 = 0;
    while i < 3 {
        totals.push(0);
        i += 1;
    }
    var jobs: i64[] = array::new<i64>(9);
    var workers: i64[] = array::new<i64>(3);
    i = 0;
    while i < 3 {
        jobs.push(lock as i64);
        jobs.push(data.as_ptr() as i64);
        jobs.push((totals.as_ptr() as i64) + i * 8);
        var worker_thread: *u8 = thread::spawn_ptr(reader, (jobs.as_ptr() as i64 + i * 24) as *u8);
        if worker_thread != null { workers.push(worker_thread as i64); }
        i += 1;
    }

    started, err = time::now_ns();
    if err != null { ret err; }
    var own: i64 = read_rounds(lock, data.as_ptr(), 100000);
    i = 0;
    while i < workers.len() {
        thread::join(workers[i] as *u8);
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null { ret err; }

    var checksum: i64 = own;
    i = 0;
    while i < 3 {
        checksum += totals[i];
        i += 1;
    }
    io::println(finished - started);
    io::println(checksum);
    jobs.free();
    workers.free();
    totals.free();
    data.free();
    sync::rwlock_free(lock);
    ret null;
}
