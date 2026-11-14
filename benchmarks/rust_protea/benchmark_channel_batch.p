use std::channel;
use std::io;
use std::thread;
use std::time;

noinline fn fill_batch(values: *i64, base: i64) {
    var index: i64 = 0;
    while index < 64 {
        values[index] = ((base + index) * 17) ^ 91;
        index += 1;
    }
}

noinline fn sum_batch(values: *i64, count: i64) -> i64 {
    var index: i64 = 0;
    var total: i64 = 0;
    while index < count {
        total += values[index];
        index += 1;
    }
    ret total;
}

fn producer(queue: *u8) {
    var values: i64[64] = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                           0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                           0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                           0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
    var base: i64 = 0;
    var sent: i64;
    while base < 200000 {
        fill_batch(&raw values[0], base);
        sent = channel::send_batch_slice(queue, &values);
        if sent < 64 { ret; }
        base += 64;
    }
    channel::close(queue);
}

fn main() -> error {
    var started: i64;
    var finished: i64;
    var total: i64 = 0;
    var received: i64 = 0;
    var count: i64;
    var values: i64[64] = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                           0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                           0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                           0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
    var err: error;

    var queue: *u8 = channel::new(64);
    var producer_thread: *u8 = thread::spawn_ptr(producer, queue);
    if producer_thread == null {
        channel::close(queue);
        channel::free(queue);
        ret null;
    }
    started, err = time::now_ns();
    if err != null { ret err; }
    while received < 200000 {
        count = channel::recv_batch_slice(queue, &mut values);
        if count <= 0 { ret null; }
        total += sum_batch(&raw values[0], count);
        received += count;
    }
    thread::join(producer_thread);
    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(total);
    channel::free(queue);
    ret null;
}
