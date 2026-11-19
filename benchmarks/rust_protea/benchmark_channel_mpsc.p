use std::channel;
use std::io;
use std::thread;
use std::time;

@thread_entry
fn producer(queue: *u8) {
    var i: i64 = 0;
    while i < 100000 {
        channel::mpsc_send(queue, (i * 17) ^ 91);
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

    var queue: *u8 = channel::mpsc_new(64);
    var first: *u8 = thread::spawn_ptr(producer, queue);
    var second: *u8 = thread::spawn_ptr(producer, queue);
    started, err = time::now_ns();
    if err != null { ret err; }
    while i < 200000 {
        value, ok = channel::mpsc_recv(queue);
        if not ok { ret null; }
        total += value;
        i += 1;
    }
    if first != null { thread::join(first); }
    if second != null { thread::join(second); }
    finished, err = time::now_ns();
    if err != null { ret err; }
    channel::close(queue);
    io::println(finished - started);
    io::println(total);
    channel::free(queue);
    ret null;
}
