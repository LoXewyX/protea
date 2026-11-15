use std::io;
use "native/platform.asm" {
    fn target_arch_tag() -> i64;
}

#[unsafe]
fn main() {
    io::println("platform tag = ", platform::target_arch_tag());
}
