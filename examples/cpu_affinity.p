use std::{io, thread, thread::runtime};

fn main() {
    let {
        thread_id: i64 = thread::current_id(),
        cpu_before: i64 = runtime::current_cpu(),
        pinned: bool = thread::pin_cpu(cpu_before),
        cpu_after: i64 = runtime::current_cpu()
    };
    io::println("thread=",
        thread_id,
        " cpu_before=",
        cpu_before,
        " pinned=",
        pinned,
        " cpu_after=",
        cpu_after);
}
