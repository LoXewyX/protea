use std::channel;
use std::io;
use std::thread;
use std::time;

noinline fn sum_batch(values: *i64, count: i64) -> i64 {
    var index: i64 = 0;
    var total: i64 = 0;
    while index < count {
        total = total + values[index];
        index = index + 1;
    }
    ret total;
}

fn producer(queue: *u8) {
    var values: i64[64] = [91, 74, 121, 104, 31, 14, 61, 44,
                           211, 194, 241, 224, 151, 134, 181, 164,
                           331, 378, 361, 280, 271, 318, 301, 476,
                           451, 498, 481, 400, 391, 438, 421, 596,
                           635, 618, 537, 520, 575, 558, 733, 716,
                           755, 738, 657, 640, 695, 678, 853, 836,
                           875, 794, 777, 824, 815, 990, 973, 1020,
                           995, 914, 897, 944, 935, 1110, 1093, 1140];
    var batches: i64 = 0;
    var sent: i64;
    while batches < 312500 {
        sent = channel::spsc_send_batch(queue, &raw values[0], 64);
        if sent < 64 { ret; }
        batches = batches + 1;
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

    var queue: *u8 = channel::spsc_new(256);
    var producer_thread: *u8 = thread::spawn_ptr(producer, queue);
    if producer_thread == null {
        channel::close(queue);
        channel::free(queue);
        ret null;
    }
    started, err = time::now_ns();
    if err != null { ret err; }
    while received < 20000000 {
        count = channel::spsc_recv_batch(queue, &raw values[0], 64);
        if count <= 0 { ret null; }
        total = total + sum_batch(&raw values[0], count);
        received = received + count;
    }
    thread::join(producer_thread);
    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(total);
    channel::free(queue);
    ret null;
}
