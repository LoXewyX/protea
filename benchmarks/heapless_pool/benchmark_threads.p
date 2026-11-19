// Heap-free pool allocation benchmark: four threads.
//
// Every thread allocates from the shared static pool, so the pool spinlock
// is contended. Prints the wall-clock interval in nanoseconds; carry no
// checksum because the work is per-thread.
use std::array;
use std::io;
use std::thread::runtime;
use std::thread;
use std::time;

@thread_entry
fn allocate(rounds: i64) -> void {
    var round: i64 = 0;
    while round < rounds {
        var values: i64[] = array::new<i64>(2);
        values.push(round & 3);
        round += 1;
    }
}

fn main() -> error? {
    runtime::maxprocs(8);
    var started: i64;
    var started_error: error?;
    started, started_error = time::now_ns();
    if started_error != null { ret started_error; }

    var first: *u8 = thread::spawn(allocate, 250000);
    var second: *u8 = thread::spawn(allocate, 250000);
    var third: *u8 = thread::spawn(allocate, 250000);
    var fourth: *u8 = thread::spawn(allocate, 250000);
    thread::join(first);
    thread::join(second);
    thread::join(third);
    thread::join(fourth);

    var finished: i64;
    var finished_error: error?;
    finished, finished_error = time::now_ns();
    if finished_error != null { ret finished_error; }

    io::println(finished - started);
    ret null;
}
