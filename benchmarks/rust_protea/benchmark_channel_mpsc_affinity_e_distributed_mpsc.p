use std::channel;
use std::io;
use std::thread;
use std::time;

fn produce(queue: *u8, cpu: i64) {
    // Pin only this worker. The ret is intentionally ignored so the source
    // still runs when invoked without the matching outer taskset mask.
    thread::pin_cpu(cpu);
    var i: i64 = 0;
    while i < 100000 {
        if not channel::mpsc_send(queue, (i * 17) ^ 91) { ret; }
        i += 1;
    }
}

@thread_entry
fn producer_first(queue: *u8) { produce(queue, 4); }
@thread_entry
fn producer_second(queue: *u8) { produce(queue, 5); }

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var total: i64 = 0;
    var i: i64 = 0;
    var value: i64;
    var ok: bool;
    var err: error?;

    var queue: *u8 = channel::mpsc_new(64);
    var first: *u8 = thread::spawn_ptr(producer_first, queue);
    var second: *u8 = thread::spawn_ptr(producer_second, queue);
    thread::pin_cpu(6);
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
