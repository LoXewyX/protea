use std::array;
use std::io;
use std::sync;
use std::thread;
use std::time;

@unsafe
@thread_entry
fn pong(job: *u8) {
    let slots: *i64 = job as *i64;
    let gate: *u8 = slots[0] as *u8;
    let bell: *u8 = slots[1] as *u8;
    let turns: *i64 = slots[2] as *i64;
    var i: i64 = 0;
    while i < 20000 {
        sync::mutex_i64_lock(gate);
        while sync::mutex_i64_get(gate) == 0 {
            sync::cond_wait(bell, gate);
        }
        sync::mutex_i64_set(gate, 0);
        turns[0] = turns[0] + 1;
        sync::cond_signal(bell);
        sync::mutex_i64_unlock(gate);
        i += 1;
    }
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var err: error?;
    var gate: *u8 = sync::mutex_i64_new(0);
    var bell: *u8 = sync::cond_new();
    if gate == null || bell == null { ret null; }
    var counter: i64[] = array::new<i64>(1);
    counter.push(0);
    var job: i64[] = array::new<i64>(3);
    job.push(gate as i64);
    job.push(bell as i64);
    job.push(counter.as_ptr() as i64);
    var worker: *u8 = thread::spawn_ptr(pong, job.as_ptr() as *u8);
    if worker == null { ret null; }

    started, err = time::now_ns();
    if err != null { ret err; }
    var i: i64 = 0;
    while i < 20000 {
        sync::mutex_i64_lock(gate);
        sync::mutex_i64_set(gate, 1);
        sync::cond_signal(bell);
        while sync::mutex_i64_get(gate) != 0 {
            sync::cond_wait(bell, gate);
        }
        sync::mutex_i64_unlock(gate);
        i += 1;
    }
    thread::join(worker);
    finished, err = time::now_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(i + counter[0]);
    job.free();
    counter.free();
    sync::cond_free(bell);
    sync::mutex_i64_free(gate);
    ret null;
}
