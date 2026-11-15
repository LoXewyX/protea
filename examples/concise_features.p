use std::io;

fn twice(value: i64) -> (i64, error) {
    ret value * 2, null;
}

fn checked(value: i64) -> (i64, error) {
    if value < 0 {
        ret 0, error("negative value");
    }
    ret value + 1, null;
}

// `?` propagates the error half of a (T, error) result and yields T.
// Inside a pair-returning function the propagation keeps the same ABI.
fn forwarded(value: i64) -> (i64, error) {
    let result = checked(value)?;
    ret result * 10, null;
}

fn main() -> error {
    // Repeat count must be a compile-time integer; the element is evaluated once.
    var zeros: i64[8] = [0; 8];
    var flags: bool[4] = [false; 4];

    // A literal suffix chooses its own type; `_` separates digit groups.
    var counters: u64[4] = [0_u64; 4];
    counters[2] = 18_446_744_073_709_551_615_u64;

    // Declare both halves of a two-result call in one statement.
    let (a, first_error) = twice(21);
    if first_error != null {
        ret first_error;
    }

    // In `main() -> error`, `?` yields the value and returns the error half.
    let b = twice(5)?;

    // Arrays and slices can yield their position as well as their value.
    var total: i64 = 0;
    for index, value in zeros {
        total += index;
    }
    zeros[7] = 7;

    // `_` discards the yielded value while keeping the iteration count.
    var scanned: i64 = 0;
    for _ in counters {
        scanned += 1;
    }

    // A discard evaluates its initializer but creates no binding.
    let _: u64 = counters[2];

    io::println(a);
    io::println(b);
    io::println(total);
    io::println(zeros[7]);
    io::println(flags[2]);
    io::println(counters[2]);
    io::println(scanned);

    let (ok, ok_error) = forwarded(3);
    if ok_error != null {
        ret ok_error;
    }
    io::println(ok);

    let (failed, failed_error) = forwarded(-1);
    io::println(failed);
    io::println(failed_error != null);
    ret null;
}
