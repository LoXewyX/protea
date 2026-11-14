use std::channel;
use std::io;
use std::time;

fn main() -> error {
    var started: i64;
    var finished: i64;
    var total: i64 = 0;
    var i: i64 = 0;
    var value: i64;
    var ok: bool;
    var err: error;
    var queue: *u8 = channel::new(1);

    started, err = time::thread_ns();
    if err != null { ret err; }
    while i < 200000 {
        channel::send(queue, (i * 17) ^ 91);
        value, ok = channel::recv(queue);
        if not ok { ret null; }
        total = total + value;
        i = i + 1;
    }
    finished, err = time::thread_ns();
    if err != null { ret err; }
    channel::close(queue);
    io::println(finished - started);
    io::println(total);
    channel::free(queue);
    ret null;
}
