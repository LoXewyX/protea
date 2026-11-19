use std::io;
use std::os;
use std::string;

fn main() -> error? {
    io::println("platform={} arch={}".fmt(
        os::platform(),
        os::arch()
    ).as_str());
    io::println("pid={} ppid={}".fmt(
        os::getpid(),
        os::getppid()
    ).as_str());

    let cwd: String = os::getcwd();
    io::println("cwd={}".fmt(cwd.as_str()).as_str());

    let host: String = os::hostname();
    io::println("host={} home={}".fmt(
        host.as_str(),
        os::home_dir().as_str()
    ).as_str());
    io::println("TMPDIR={}".fmt(
        os::temp_dir().as_str()
    ).as_str());
}
