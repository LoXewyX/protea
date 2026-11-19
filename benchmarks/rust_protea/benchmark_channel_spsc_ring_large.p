use std::channel;
use std::io;
use std::thread;
use std::time;

@thread_entry
fn producer(queue: *u8) {
    if queue == null { ret; }
    var i: i64 = 0;
    var value: i64;
    while i < 20000000 {
        value = (i * 17) ^ 91;
        while not channel::spsc_try_send_unchecked(queue, value) {
            thread::spin_loop();
        }
        i += 1;
    }
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var total: i64 = 0;
    var i: i64 = 0;
    var value: i64;
    var ok: bool;
    var err: error?;
    var queue: *u8 = channel::spsc_new(64);
    if queue == null { ret null; }
    var producer_thread: *u8 = thread::spawn_ptr(producer, queue);
    if producer_thread == null {
        channel::free(queue);
        ret null;
    }
    started, err = time::now_ns();
    if err != null { ret err; }
    while i < 20000000 {
        while true {
            value, ok = channel::spsc_try_recv(queue);
            if ok { break; }
            thread::spin_loop();
        }
        total += value;
        i += 1;
    }
    thread::join(producer_thread);
    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(total);
    channel::free(queue);
    ret null;
}
