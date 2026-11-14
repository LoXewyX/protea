// Protea side of the HTTP throughput comparison.
// Serves "Hello, World!" on port 8080 using only std::http and std::net.
use std::http;

fn main() -> error {
    var status: i64;
    var server_error: error;
    status, server_error = http::serve(8080, "Hello, World!");
    ret server_error;
}
