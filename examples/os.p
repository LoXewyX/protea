use std::io;
use std::os;
use std::string;

fn main() -> error? {
    io::println(string::fmt(
        "platform={} arch={}",
        os::platform(),
        os::arch()
    ).as_str());
    io::println(string::fmt(
        "pid={} ppid={}",
        os::getpid(),
        os::getppid()
    ).as_str());

    let cwd: String = os::getcwd();
    io::println(string::fmt("cwd={}", cwd.as_str()).as_str());

    let host: String = os::hostname();
    io::println(string::fmt(
        "host={} home={}",
        host.as_str(),
        os::home_dir().as_str()
    ).as_str());
    io::println(string::fmt(
        "TMPDIR={}",
        os::temp_dir().as_str()
    ).as_str());
}
