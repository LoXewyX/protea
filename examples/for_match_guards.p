use std::io;
fn main() {
    var i: i64 = 0;
    var b: i64 = 0;
    var total: i64 = 0;

    // Header assignments without a walrus operator.
    // n and a are inferred loop-header locals; b is an existing variable.
    for n = 0, a = 0; i < 10; n++, b = 1 {
        total += n + a + b;
        i++;
    }

    io::println(total);

    let score: i64 = 86;
    let category: i64 = match score {
        points if points >= 90 => 1,
        points if points >= 80 => 2,
        0..=79 => 3,
        _ => 4,
    };

    io::println(category);
    0
}
