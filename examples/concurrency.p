use std::{channel, io, thread, thread::runtime};

@thread_entry
fn producer(output: *u8) {
    channel::{
        send(output, 21);
        send(output, 21);
        close(output);
    }
}

fn main() {
    var queue: *u8 = channel::new(2);
    let {
        cpus: i64 = runtime::num_cpus(),
        old_limit: i64 = runtime::set_parallelism(cpus),
        producer_thread: *u8 = thread::spawn_ptr(producer, queue)
    };
    if producer_thread == null {
        channel::close(queue);
    }

    var first: i64;
    var first_ok: bool;
    first, first_ok = channel::recv(queue);
    var second: i64;
    var second_ok: bool;
    second, second_ok = channel::recv(queue);
    var ignored: i64;
    var closed_ok: bool;
    ignored, closed_ok = channel::recv(queue);

    if producer_thread != null {
        thread::join(producer_thread);
    }
    runtime::set_parallelism(old_limit);
    io::println("cpus=", cpus, " old_limit=", old_limit);
    io::println("received=",
        first + second,
        " valid=",
        first_ok and second_ok,
        " closed=",
        not closed_ok);
    channel::free(queue);
}
