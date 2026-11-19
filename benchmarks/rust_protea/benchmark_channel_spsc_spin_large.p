use std::channel;
use std::io;
use std::thread;
use std::time;

@thread_entry
fn producer(queue: *u8) {
    if queue == null { ret; }
    var i: i64 = 0;
    var ok: bool;
    while i < 20000000 {
        ok = channel::spsc_spin_send_unchecked(queue, (i * 17) ^ 91);
        if not ok { ret; }
        i += 1;
    }
}

fn main() {
    var started: i64;
    var finished: i64;
    var total: i64 = 0;
    var i: i64 = 0;
    var value: i64;
    var ok: bool;
    var err: error?;
    var queue: *u8 = channel::spsc_new(64);
    var producer_thread: *u8 = thread::spawn_ptr(producer, queue);
    if producer_thread == null {
        channel::close(queue);
        channel::free(queue);
        ret null;
    }
    started, err = time::now_ns();
    if err != null { ret err; }
    while i < 20000000 {
        value, ok = channel::spsc_spin_recv_unchecked(queue);
        if not ok { ret null; }
        total += value;
        i += 1;
    }
    thread::join(producer_thread);
    channel::close(queue);
    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(total);
    channel::free(queue);
}
