use std::array;
use std::io;
use std::time;

fn workload(rounds: i64) -> i64 {
    var values: i64[] = array::new_i64(64);
    var i: i64 = 0;
    while i < 64 {
        values.push((i * 17) ^ 91);
        i = i + 1;
    }

    var total: i64 = 0;
    var round: i64 = 0;
    while round < rounds {
        for value in values {
            total = total + (value ^ round);
        }
        round = round + 1;
    }
    total
}

fn main() -> error {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = workload(250000);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
