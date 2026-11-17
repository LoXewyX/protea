// Protea side of the HTTP throughput comparison, using the #[route] attribute.
// The compiler generates the `routes` dispatcher, so the server parses the
// method and path and matches them against a static if-chain, the same work
// actix-web and ntex perform for `GET /`.
use std::http;

#[route(method: "GET", path: "/")]
fn index() -> String {
    ret http::res("Hello, World!");
}

fn main() -> error {
    var (status, server_error) = http::serve(8082, routes);
    server_error;
}
