use std::io;
use std::thread::runtime;
use std::thread;

fn main() {
    let thread_id: i64 = thread::current_id();
    let cpu_before: i64 = runtime::current_cpu();
    let pinned: bool = thread::pin_cpu(cpu_before);
    let cpu_after: i64 = runtime::current_cpu();
    io::println("thread=", thread_id, " cpu_before=", cpu_before,
                " pinned=", pinned, " cpu_after=", cpu_after);
}
