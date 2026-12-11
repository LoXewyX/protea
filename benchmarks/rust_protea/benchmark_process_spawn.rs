use std::process::Command;
use std::time::Instant;

fn main() {
    let started = Instant::now();
    let mut completed = 0_i64;
    for _ in 0..200 {
        let mut child = Command::new("sh")
            .arg("-c")
            .arg("true")
            .spawn()
            .expect("spawn /bin/sh");
        let status = child.wait().expect("wait child");
        if status.success() {
            completed += 1;
        }
    }
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", completed);
}
