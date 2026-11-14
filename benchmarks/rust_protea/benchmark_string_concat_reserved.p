use std::io;
use std::string;
use std::time;

fn main() -> error {
    var value: i8[] = string::new(1600000);
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var index: i64 = 0;
    var err: error;

    started, err = time::thread_ns();
    if err != null { ret err; }
    while index < 200000 {
        value.append_str("Protea!!");
        index = index + 1;
    }
    finished, err = time::thread_ns();
    if err != null { ret err; }
    checksum = value.len() * 17 + (value[0] as i64) + (value[value.len() - 1] as i64);
    io::println(finished - started);
    io::println(checksum);
    ret null;
}
