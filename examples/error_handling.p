use std::io;
fn divide(numerator: i64, denominator: i64) -> (i64, error) {
    if denominator == 0 {
        ret 0, error("division by zero");
    }
    ret numerator / denominator, null;
}

// Propagate the pair unchanged, just as a Go function returns (value, err).
fn divide_forwarded(numerator: i64, denominator: i64) -> (i64, error) {
    ret divide(numerator, denominator);
}

// Explicit Go-style check-and-propagate pattern.
fn double_if_valid(value: i64) -> (i64, error) {
    var result: i64;
    var err: error;
    result, err = divide_forwarded(value, 1);
    if err != null {
        ret 0, err;
    }
    ret result * 2, null;
}

fn main() -> error {
    var value: i64;
    var err: error;

    value, err = divide(10, 0);
    if err != null {
        io::eprintln(err);
    }

    value, err = double_if_valid(5);
    if err != null {
        ret err;
    }

    // Each write_* function returns (bytes_written, error), like Go's io APIs.
    _, err = io::write_str("write_str succeeded: ");
    if err != null {
        ret err;
    }

    _, err = io::write_i64(value);
    if err != null {
        ret err;
    }

    _, err = io::write_char('λ');
    if err != null {
        ret err;
    }

    _, err = io::write_newline();
    if err != null {
        ret err;
    }
    null
}
