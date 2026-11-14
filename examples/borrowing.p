use std::io;
fn main() {
    var score: i64 = 10;

    // One exclusive mutable borrow. The borrow ends after its final use (*score_ref = 42).
    let score_ref: &mut i64 = &mut score;
    *score_ref = 42;

    // The original value can be accessed again after the borrow's last use.
    io::println(score);
    io::println();

    // Multiple shared borrows may coexist.
    let first: &i64 = &score;
    let second: &i64 = &score;
    io::println(*first);
    io::println(*second);
    io::println();

    0
}
