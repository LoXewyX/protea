// Process helpers for Linux x86-64.
//
// Import with `use std::process;`. Commands are run through /bin/sh -c, so
// shell syntax is supported. `spawn` returns a pid, `wait` returns the exit
// status, and `kill` sends a signal.

use std::process_native;
use std::string;

pub fn spawn(command: &str) -> i64 {
    ret process_native::spawn(command.as_ptr() as *u8, command.byte_len());
}

pub fn wait(pid: i64) -> i64 {
    ret process_native::wait(pid);
}

pub fn kill(pid: i64, signal: i64) -> error? {
    let result: i64 = process_native::kill(pid, signal);
    if result < 0 {
        ret error("process: kill failed");
    }
    ret null;
}

pub fn exec(command: &str) -> error? {
    let result: i64 = process_native::exec(command.as_ptr() as *u8, command.byte_len());
    if result < 0 {
        ret error("process: exec failed");
    }
    ret error("process: exec returned unexpectedly");
}

