use std::http;
use std::io;
use std::string;
use std::time;

// Each #[route] function is called only when its method and path match.
// The compiler generates a `routes` dispatcher with a static if-chain, so the
// request path needs no routing table, allocation, or indirect call beyond the
// existing http::serve callback.
//
// Handler signatures may be:
//   fn() -> String
//   fn(query: &str) -> String
//   fn(query: &str, body: &str) -> String
// A path may capture segments with `:name` (one segment) or `*name` (the rest
// of the path); each capture is passed after the optional query and body, in
// path order. The route's method and path are already matched, so they are not
// repeated as arguments.

#[route(method: "GET", path: "/")]
fn index() -> String {
    http::res("Hello, World!")
}

#[route(method: "GET", path: "/health")]
fn health() -> String {
    http::res("ok")
}

#[route(method: "GET", path: "/greet")]
fn greet(query: &str) -> String {
    let name_owner: String = http::query_value(query, "name");
    let name: &str = name_owner.as_str();
    if name.byte_len() == 0 {
        ret http::res("Hello, stranger!");
    }
    http::res(string::fmt("Hello, {}!", name))
}

#[route(method: "GET", path: "/hello/:name")]
fn hello_name(query: &str, name: &str) -> String {
    let note: String = http::query_value(query, "note");
    if note.byte_len() == 0 {
        ret http::res(string::fmt("Hello, {}!", name));
    }
    http::res(string::fmt("Hello, {}! ({})", name, note.as_str()))
}

#[route(method: "GET", path: "/files/*path")]
fn file(path: &str) -> String {
    ret http::res(string::fmt("file={}", path));
}

#[route(method: "GET", path: "/query")]
fn query_route(query: &str) -> String {
    let decoded: String = http::decode_query(query);
    http::res(string::fmt("query={}", decoded.as_str()))
}

#[route(method: "POST", path: "/form")]
fn form(_query: &str, body: &str) -> String {
    let form_name_owner: String = http::query_value(body, "name");
    let form_name: &str = form_name_owner.as_str();
    if form_name.byte_len() == 0 {
        ret http::res("Hello, form stranger!");
    }
    http::res(string::fmt("Hello, {}!", form_name))
}

#[route(method: "POST", path: "/echo")]
fn echo(query: &str, body: &str) -> String {
    http::res(string::fmt("query={} body={}", query, body))
}

#[route(method: "GET", path: "/json")]
fn json_route() -> String {
    http::json("[1,2,3]")
}

#[route(method: "GET", path: "/time")]
fn time_route() -> String {
    var now: i64;
    var now_error: error;
    now, now_error = time::unix_ns();
    if now_error != null {
        ret http::res(500, "clock unavailable");
    }
    http::res(string::fmt("unix_ns={}", now))
}

fn main() -> error {
    var (written, write_error) = io::write(b"http server listening on http://127.0.0.1:8082\n");
    if write_error != null {
        ret write_error;
    }
    written, write_error = io::flush();
    if write_error != null {
        ret write_error;
    }

    let (status, server_error) = http::serve(8082, routes);
    if status < 0 {
        ret server_error;
    }
    server_error
}
