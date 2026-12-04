use std::array;
use std::channel;
use std::io;
use std::thread;
use std::time;

fn produce(queue: *u8, cpu: i64) {
    thread::pin_cpu(cpu);
    var i: i64 = 0;
    while i < 100000 {
        if not channel::send(queue, (i * 17) ^ 91) { ret; }
        i += 1;
    }
}

@thread_entry
fn producer_first(queue: *u8) { produce(queue, 0); }

@thread_entry
fn producer_second(queue: *u8) { produce(queue, 2); }

fn consume(queue: *u8, count: i64) -> i64 {
    var total: i64 = 0;
    var i: i64 = 0;
    var value: i64;
    var ok: bool;
    while i < count {
        value, ok = channel::recv(queue);
        if not ok { break; }
        total += value;
        i += 1;
    }
    ret total;
}

@unsafe
@thread_entry
fn consumer(job: *u8) {
    thread::pin_cpu(3);
    let slots: *i64 = job as *i64;
    let queue: *u8 = slots[0] as *u8;
    let total: *i64 = slots[1] as *i64;
    total[0] = consume(queue, 100000);
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var err: error?;
    var queue: *u8 = channel::new(64);
    if queue == null { ret null; }
    var result: i64[] = array::new<i64>(1);
    result.push(0);
    var job: i64[] = array::new<i64>(2);
    job.push(queue as i64);
    job.push(result.as_ptr() as i64);
    var first: *u8 = thread::spawn_ptr(producer_first, queue);
    var second: *u8 = thread::spawn_ptr(producer_second, queue);
    var third: *u8 = thread::spawn_ptr(consumer, job.as_ptr() as *u8);
    if first == null || second == null || third == null {
        channel::close(queue);
        if first != null { thread::join(first); }
        if second != null { thread::join(second); }
        if third != null { thread::join(third); }
        job.free();
        result.free();
        channel::free(queue);
        ret null;
    }
    thread::pin_cpu(1);
    started, err = time::now_ns();
    if err != null { ret err; }
    var total: i64 = consume(queue, 100000);
    thread::join(first);
    thread::join(second);
    thread::join(third);
    total += result[0];
    finished, err = time::now_ns();
    if err != null { ret err; }
    io::println(finished - started);
    io::println(total);
    job.free();
    result.free();
    channel::free(queue);
    ret null;
}
