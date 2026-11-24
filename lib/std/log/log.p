// Leveled logging helpers.
//
// Import with `use std::log;`. Messages are written synchronously to stdout
// or stderr. The active level defaults to info (1): debug=0, info=1,
// warn=2, error=3.

use std::io;
use std::string;

var log_level: i64 = 1;
var log_to_stderr: bool = false;

@unsafe
pub fn set_level(new_level: i64) -> void {
    log_level = new_level;
}

@unsafe
pub fn level() -> i64 {
    ret log_level;
}

@unsafe
pub fn set_stderr(enabled: bool) -> void {
    log_to_stderr = enabled;
}

@unsafe
pub fn stderr_enabled() -> bool {
    ret log_to_stderr;
}

@unsafe
fn emit(level_name: &str, message: &str) -> void {
    var line: String = "[{}] {}".fmt(level_name, message);
    if log_to_stderr {
        io::eprintln(line.as_str());
    } else {
        io::println(line.as_str());
    }
    line.free();
}

@unsafe
inline fn should_log(msg_level: i64, threshold: i64) -> bool {
    ret msg_level >= threshold;
}

@unsafe
pub fn log(msg_level: i64, message: &str) -> void {
    if !should_log(msg_level, log_level) {
        ret;
    }
    if msg_level == 0 {
        emit("DEBUG", message);
    } else if msg_level == 1 {
        emit("INFO", message);
    } else if msg_level == 2 {
        emit("WARN", message);
    } else {
        emit("ERROR", message);
    }
}

@unsafe
pub fn debug(message: &str) -> void {
    log(0, message);
}

@unsafe
pub fn info(message: &str) -> void {
    log(1, message);
}

@unsafe
pub fn warn(message: &str) -> void {
    log(2, message);
}

@unsafe
pub fn error(message: &str) -> void {
    log(3, message);
}
