use std::http;
use std::io;
use std::string;
use std::time;

// Each @route function is called only when its method and path match.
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
// repeated as arguments. GET is the default method, so `@route("/hello")` is
// shorthand for `@route(method: "GET", path: "/hello")`; pass the method
// first for other verbs, as in `@route("POST", "/form")`.

@route("/")
fn index() -> String {
    http::res("Hello, World!")
}

@route("/health")
fn health() -> String {
    http::res("ok")
}

@route("/greet")
fn greet(query: &str) -> String {
    let name_owner: String = http::query_value(query, "name");
    let name: &str = name_owner.as_str();
    if name.byte_len() == 0 {
        ret http::res("Hello, stranger!");
    }
    http::res("Hello, {}!".fmt(name))
}

@route("/hello/:name")
fn hello_name(query: &str, name: &str) -> String {
    let note: String = http::query_value(query, "note");
    if note.byte_len() == 0 {
        ret http::res("Hello, {}!".fmt(name));
    }
    http::res("Hello, {}! ({})".fmt(name, note.as_str()))
}

@route("/files/*path")
fn file(path: &str) -> String {
    http::res("file={}".fmt(path))
}

@route("/query")
fn query_route(query: &str) -> String {
    let decoded: String = http::decode_query(query);
    http::res("query={}".fmt(decoded.as_str()))
}

@route("POST", "/form")
fn form(_query: &str, body: &str) -> String {
    let form_name_owner: String = http::query_value(body, "name");
    let form_name: &str = form_name_owner.as_str();
    if form_name.byte_len() == 0 {
        ret http::res("Hello, form stranger!");
    }
    http::res("Hello, {}!".fmt(form_name))
}

@route("POST", "/echo")
fn echo(query: &str, body: &str) -> String {
    http::res("query={} body={}".fmt(query, body))
}

@route("/json")
fn json_route() -> String {
    http::json("[1,2,3]")
}

@route("/time")
fn time_route() -> String {
    var now: i64;
    var now_error: error?;
    now, now_error = time::unix_ns();
    if now_error != null {
        ret http::res(500, "clock unavailable");
    }
    http::res("unix_ns={}".fmt(now))
}

fn main() -> error? {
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
}
