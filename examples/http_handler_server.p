use std::http;
use std::io;
use std::string;
use std::time;

// Called for every request with the parsed request line and collected body.
// The arguments are owned Strings; `query` is still percent-encoded, and
// `http::query_value` splits parameters before decoding, so encoded '&' and
// '=' inside a value round-trip. `body` is empty when the request has none.
fn handle(method: String, path: String, query: String, body: String) -> String {
    let method_text: &str = method.as_str();
    let path_text: &str = path.as_str();
    let body_text: &str = body.as_str();

    if path_text == "/echo" {
        ret http::response(string::format(
            "{} {} body={}",
            method_text,
            path_text,
            body_text
        ));
    }
    if path_text == "/form" {
        if method_text != "POST" {
            ret http::response_status(404, "Not Found");
        }
        let form_name_owner: String = http::query_value(body_text, "name");
        let form_name: &str = form_name_owner.as_str();
        if form_name.byte_len() == 0 {
            ret http::response("Hello, form stranger!");
        }
        ret http::response(string::format("Hello, {}!", form_name));
    }
    if method_text != "GET" {
        ret http::response_status(404, "Not Found");
    }
    if path_text == "/" {
        ret http::response("Hello, World!");
    }
    if path_text == "/health" {
        ret http::response("ok");
    }
    if path_text == "/greet" {
        let name_owner: String = http::query_value(query.as_str(), "name");
        let name: &str = name_owner.as_str();
        if name.byte_len() == 0 {
            ret http::response("Hello, stranger!");
        }
        ret http::response(string::format("Hello, {}!", name));
    }
    if path_text == "/query" {
        let decoded: String = http::decode_query(query.as_str());
        ret http::response(string::format("query={}", decoded.as_str()));
    }
    if path_text == "/time" {
        var now: i64;
        var now_error: error;
        now, now_error = time::unix_ns();
        if now_error != null {
            ret http::response_status(500, "clock unavailable");
        }
        ret http::response(string::format("unix_ns={}", now));
    }
    ret http::response_status(404, "Not Found");
}

fn main() -> error {
    var written: i64;
    var write_error: error;
    written, write_error = io::write_str("http server listening on http://127.0.0.1:8082\n");
    if write_error != null {
        ret write_error;
    }
    written, write_error = io::flush();
    if write_error != null {
        ret write_error;
    }

    var status: i64;
    var server_error: error;
    status, server_error = http::serve_handler(8082, handle);
    ret server_error;
}
