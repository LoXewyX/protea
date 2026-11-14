// Run with an extra argument to exercise the Rust/Go-style main error path.
fn main(args: &str[]) -> error {
    if len(args) > 1 {
        ret error("unexpected command-line argument");
    }
    ret null;
}
