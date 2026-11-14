use std::http;
use std::io;

fn main() -> error {
    var written: i64;
    var write_error: error;
    written, write_error = io::write_str("http server listening on http://127.0.0.1:8080\n");
    if write_error != null {
        ret write_error;
    }
    written, write_error = io::flush();
    if write_error != null {
        ret write_error;
    }

    // One route per line: METHOD, path, then the response body. Blank lines
    // and lines starting with '#' are ignored; unmatched paths get 404.
    var status: i64;
    var server_error: error;
    status, server_error = http::serve_routes(
        8080,
        "# method path body\nGET / Hello, World!\nGET /health ok\nGET /version Protea 1.0\nPOST /items created\nPUT /items updated\nPATCH /items patched\nDELETE /items deleted\n"
    );
    ret server_error;
}
