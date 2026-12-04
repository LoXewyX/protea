use std::channel;
use std::io;
use std::thread;
use std::time;

@thread_entry
fn producer(queue: *u8) {
    thread::pin_cpu(2);
    var i: i64 = 0;
    while i < 200000 {
        channel::send(queue, (i * 17) ^ 91);
        i += 1;
    }
    channel::close(queue);
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var total: i64 = 0;
    var i: i64 = 0;
    var value: i64;
    var ok: bool;
    var err: error?;

    var queue: *u8 = channel::new(512);
    var producer_thread: *u8 = thread::spawn_ptr(producer, queue);
    thread::pin_cpu(0);
    started, err = time::now_ns();
    if err != null { ret err; }
    while i < 200000 {
        value, ok = channel::recv(queue);
        if not ok { ret null; }
        total += value;
        i += 1;
    }
    if producer_thread != null { thread::join(producer_thread); }

    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(total);
    channel::free(queue);
    ret null;
}
