use std::string;

fn consume(value: &str) {
}

fn main() {
    let owned: String = string::from_str("Protea");

    // AsRef creates a borrowed string view; it does not copy or free the data.
    let view: &str = owned.as_ref();
    consume(view);

    // Deref currently exposes the same borrowed view explicitly.
    let dereferenced: &str = owned.deref();
    consume(dereferenced);

    owned.free();
}
