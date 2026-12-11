use std::io;
use std::process;
use std::time;

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var err: error?;
    var completed: i64 = 0;
    var i: i64 = 0;

    started, err = time::now_ns();
    if err != null { ret err; }
    while i < 200 {
        var pid: i64 = process::spawn("true");
        if pid > 0 {
            var status: i64 = process::wait(pid);
            if status == 0 { completed += 1; }
        }
        i += 1;
    }
    finished, err = time::now_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(completed);
    ret null;
}
