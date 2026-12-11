// Minimal HTTP/1.1 server helpers built on std::net.
//
// Two serving modes are available:
//
//   * `serve(port, handler)` parses each request line, collects the body, and
//     calls a handler that computes the response for that request.
//   * `serve_routes(port, routes)` answers from a `METHOD /path body` table,
//     falling back to 404.
//
// Each mode spins up one worker thread per CPU (SO_REUSEPORT shares the
// listening port), and every worker multiplexes up to 62 keep-alive
// connections with poll(2). Each worker enables TCP_NODELAY on its listening
// socket; Linux inherits it for accepted connections, so the request path
// avoids one setsockopt per connection.
//
// `serve` collects Content-Length and chunked bodies up to MAX_BODY_BYTES and
// passes them to the handler. `serve_routes` does not read a Content-Length
// body, so that connection is closed after the response; a chunked body is
// discarded incrementally so the connection stays usable. Header fields are
// not interpreted, and pipelined requests in a single read are not split. A
// client that waits for each response (the normal keep-alive pattern) is
// handled correctly.
//
// Framing is validated strictly before a request is answered. A request that
// repeats Transfer-Encoding, lists any coding other than a single final
// `chunked`, states Content-Length together with chunked, puts whitespace
// before a framing field's colon, or continues a header on an obs-fold line is
// rejected instead of guessed at, so a proxy in front of this server cannot
// disagree about where the body ends. Chunk data must be followed by exactly
// CRLF, and a connection that holds partial request bytes without making
// progress is closed after POLL_TICK_MS * IDLE_LIMIT_TICKS milliseconds.

use std::array;
use std::net;
use std::thread::runtime;
use std::string;
use std::thread;

// Client connections tracked by one event loop.
const MAX_CONNECTIONS: i64 = 62;
// Request headers larger than this are rejected by closing the connection.
const MAX_REQUEST_BYTES: i64 = 2048;
// Routing table limits: rows, stored method bytes, stored path bytes, and the
// complete response bytes for one route. Array lengths in this module must be
// integer literals, so the table declarations repeat these values.
const MAX_ROUTES: i64 = 16;
const MAX_METHOD_BYTES: i64 = 16;
const MAX_PATH_BYTES: i64 = 128;
const MAX_RESPONSE_BYTES: i64 = 1024;
// Largest request body collected for a handler. Larger bodies get 413.
const MAX_BODY_BYTES: i64 = 8192;
// Milliseconds the event loop waits in poll(2) before it re-checks clients
// whose request is incomplete, and how many ticks such a client may hold a
// slot. Without a bound a slowloris client pins every slot forever.
const POLL_TICK_MS: i64 = 1000;
const IDLE_LIMIT_TICKS: i64 = 30;

// Reason phrase for the status codes this module emits.
inline fn status_text(status: i64) -> &str {
    match status {
        201 => "201 Created",
        204 => "204 No Content",
        400 => "400 Bad Request",
        404 => "404 Not Found",
        413 => "413 Payload Too Large",
        500 => "500 Internal Server Error",
        _ => "200 OK",
    }
}

// Build a complete response into one exactly-sized buffer. The reason phrase,
// content type, and body are copied directly and the length is written with
// `append_i64`, so no format machinery runs and the string never grows.
fn build_response(status: i64, content_type: &str, body: &str) -> String {
    let reason: &str = status_text(status);
    let length: i64 = body.byte_len();
    var response: String = string::new(
        reason.byte_len() + content_type.byte_len() + length + 96
    );
    response.append_str("HTTP/1.1 ");
    response.append_str(reason);
    response.append_str("\r\nContent-Type: ");
    response.append_str(content_type);
    response.append_str("\r\nContent-Length: ");
    response.append_i64(length);
    response.append_str("\r\nConnection: keep-alive\r\n\r\n");
    response.append_str(body);
    ret response;
}

fn response_status(status: i64, body: &str) -> String {
    build_response(status, "text/plain; charset=utf-8", body)
}

// Case-insensitive comparison of the header name or token in `[start, end)`
// against `wanted`.
fn token_equals(source: *u8, start: i64, end: i64, wanted: &str) -> bool {
    let wanted_ptr: *i8 = wanted.as_ptr();
    let wanted_length: i64 = wanted.byte_len();
    if end - start != wanted_length {
        ret false;
    }
    var index: i64 = 0;
    while index < wanted_length {
        var byte: i64 = source[start + index] as i64;
        if byte < 0 {
            byte += 256;
        }
        if byte >= 65 && byte <= 90 {
            byte += 32;
        }
        var expected: i64 = wanted_ptr[index] as i64;
        if expected < 0 {
            expected += 256;
        }
        if byte != expected {
            ret false;
        }
        index += 1;
    }
    ret true;
}

// End of the header field name starting at `line_start`: the colon, a space or
// tab, or the end of the line.
fn header_name_end(source: *u8, line_start: i64, line_end: i64) -> i64 {
    var index: i64 = line_start;
    while index < line_end
        && source[index] != 58
        && source[index] != 32
        && source[index] != 9
    {
        index += 1;
    }
    ret index;
}

// Classify one Transfer-Encoding value: 1 when its only coding is `chunked`,
// and -1 when the field is unsupported or ambiguous.
fn transfer_encoding_value_state(source: *u8, start: i64, end: i64) -> i64 {
    var index: i64 = start;
    var codings: i64 = 0;

    while index < end {
        while index < end
            && (source[index] == 32 || source[index] == 9 || source[index] == 44)
        {
            index += 1;
        }
        var token_start: i64 = index;
        while index < end && source[index] != 44 && source[index] != 13 {
            index += 1;
        }
        var token_end: i64 = index;
        while token_end > token_start
            && (source[token_end - 1] == 32 || source[token_end - 1] == 9)
        {
            token_end -= 1;
        }
        if token_end > token_start {
            codings += 1;
            if !token_equals(source, token_start, token_end, "chunked") {
                // Any coding other than chunked moves where the body ends.
                ret -1;
            }
        }
        if index < end && source[index] == 13 {
            index += 1;
        }
    }

    if codings != 1 {
        ret -1;
    }
    ret 1;
}

// Framing state of the Transfer-Encoding header: 0 when the request has none,
// 1 when its only coding is `chunked`, and -1 when the field is present but
// unsupported or ambiguous (repeated fields, several codings, parameters, or
// chunked not the only coding). A -1 request is rejected instead of being
// treated as body-less: a proxy that honours the header would frame it
// differently, which is the classic request-smuggling setup.
fn transfer_encoding_state(source: *u8, length: i64) -> i64 {
    var state: i64 = 0;
    var seen: i64 = 0;
    var line_start: i64 = 0;

    while line_start < length {
        var line_end: i64 = line_start;
        while line_end < length && source[line_end] != 10 {
            line_end += 1;
        }

        let name_end: i64 = header_name_end(source, line_start, line_end);
        if name_end < line_end
            && source[name_end] == 58
            && token_equals(source, line_start, name_end, "transfer-encoding")
        {
            seen += 1;
            if seen > 1 {
                ret -1;
            }
            state = transfer_encoding_value_state(source, name_end + 1, line_end);
            if state < 0 {
                ret -1;
            }
        }

        line_start = line_end + 1;
    }

    ret state;
}

// True when the header block contains a line that names a framing field with
// syntax another parser may read differently: an obs-fold continuation line,
// or whitespace before the colon. Silently ignoring such a field lets an
// upstream proxy and this server disagree about where the body ends, so the
// whole request is rejected.
fn has_malformed_framing_header(source: *u8, length: i64) -> bool {
    var line_start: i64 = 0;
    while line_start < length {
        var line_end: i64 = line_start;
        while line_end < length && source[line_end] != 10 {
            line_end += 1;
        }
        if source[line_start] == 32 || source[line_start] == 9 {
            ret true;
        }
        let name_end: i64 = header_name_end(source, line_start, line_end);
        if name_end < line_end && source[name_end] != 58 {
            if token_equals(source, line_start, name_end, "content-length")
                || token_equals(source, line_start, name_end, "transfer-encoding")
            {
                ret true;
            }
        }
        line_start = line_end + 1;
    }
    ret false;
}

// Body bytes declared by the request headers: a non-negative Content-Length,
// or -1 when the request declares no body. A malformed Content-Length forces
// a close.
fn declared_body_length(source: *u8, length: i64) -> i64 {
    var declared: i64 = -1;
    var line_start: i64 = 0;

    while line_start < length {
        var line_end: i64 = line_start;
        while line_end < length && source[line_end] != 10 {
            line_end += 1;
        }

        let name_end: i64 = header_name_end(source, line_start, line_end);
        if name_end < line_end
            && source[name_end] == 58
            && token_equals(source, line_start, name_end, "content-length")
        {
            var digit_index: i64 = name_end + 1;
            while digit_index < line_end
                && (source[digit_index] == 32 || source[digit_index] == 9)
            {
                digit_index += 1;
            }

            var value: i64 = 0;
            var digits: i64 = 0;
            var invalid_tail: bool = false;
            while digit_index < line_end {
                var byte: i64 = source[digit_index] as i64;
                if byte < 0 {
                    byte += 256;
                }
                if byte < 48 || byte > 57 {
                    break;
                }
                // Accumulate only while the value still fits the body cap.
                // Anything above MAX_BODY_BYTES is rejected below, so this
                // keeps an absurd Content-Length from wrapping i64 while
                // preserving the exact value for the common case.
                if value <= MAX_BODY_BYTES {
                    value = value * 10 + (byte - 48);
                }
                digits += 1;
                digit_index += 1;
            }
            // Only optional trailing OWS and CR may follow the value. A second
            // value (`5 5`), a comma list (`5, 5`), or any other suffix is
            // ambiguous between parsers, so reject the whole request instead
            // of accepting a length an upstream proxy may not agree with.
            while digit_index < line_end {
                var trailing: i64 = source[digit_index] as i64;
                if trailing < 0 {
                    trailing += 256;
                }
                if trailing == 13 || trailing == 32 || trailing == 9 {
                    digit_index += 1;
                } else {
                    invalid_tail = true;
                    digit_index = line_end;
                }
            }

            var parsed: i64 = value;
            if digits == 0 || invalid_tail || value > MAX_BODY_BYTES {
                // A missing or oversized length cannot describe a body this
                // server accepts; force the caller to reject or close.
                parsed = MAX_BODY_BYTES + 1;
            }
            if declared >= 0 && declared != parsed {
                // Conflicting Content-Length fields are a request-smuggling
                // primitive; make the whole request unacceptable.
                declared = MAX_BODY_BYTES + 1;
            } else {
                declared = parsed;
            }
        }

        line_start = line_end + 1;
    }

    ret declared;
}


// Build the complete HTTP/1.1 200 response used by `serve`.
pub fn res(body: &str) -> String {
    response_status(200, body)
}

// Build a complete HTTP/1.1 response with an explicit status code. This is a
// compile-time overload of `res` chosen by argument count, so both forms share
// the same response builder.
pub fn res(status: i64, body: &str) -> String {
    response_status(status, body)
}

// Build the complete HTTP/1.1 200 response for a JSON document. The caller
// supplies already-encoded JSON; this helper only sets the response headers.
pub fn json(body: &str) -> String {
    build_response(200, "application/json", body)
}

// Build the complete HTTP/1.1 200 response for an HTML document.
pub fn html(body: &str) -> String {
    build_response(200, "text/html; charset=utf-8", body)
}

// Serve one accepted connection until the peer closes it or a read/write
// fails. Each complete request header is answered with `response_text`.
// The HTTP listeners enable TCP_NODELAY once, and accepted sockets inherit it;
// call `net::set_nodelay` yourself for sockets from elsewhere.
pub fn serve_connection(connection: i64, response_text: &str) {
    var buffer: u8[2048];
    var buffered: i64 = 0;
    var open: bool = true;

    while open {
        if buffered >= MAX_REQUEST_BYTES {
            open = false;
        } else {
            var received: i64;
            var receive_error: error?;
            received, receive_error = net::recv(
                connection,
                &raw buffer[buffered],
                MAX_REQUEST_BYTES - buffered
            );

            if receive_error != null || received <= 0 {
                open = false;
            } else {
                buffered += received;

                // Look for the CRLFCRLF that ends the request headers.
                var header_end: i64 = -1;
                var scan: i64 = 0;
                while scan + 3 < buffered {
                    if buffer[scan] == 13
                        && buffer[scan + 1] == 10
                        && buffer[scan + 2] == 13
                        && buffer[scan + 3] == 10
                    {
                        header_end = scan + 4;
                        scan = buffered;
                    } else {
                        scan += 1;
                    }
                }

                if header_end > 0 {
                    // This helper answers with one fixed response and never
                    // reads a body. Answering a request that declares a body
                    // and then keeping the socket open would parse the unread
                    // body bytes as the next request.
                    let declared: i64 = declared_body_length(&raw buffer[0], header_end);
                    let transfer_state: i64 = transfer_encoding_state(&raw buffer[0], header_end);
                    if has_malformed_framing_header(&raw buffer[0], header_end)
                        || transfer_state < 0
                        || declared > MAX_BODY_BYTES
                        || (declared >= 0 && transfer_state == 1)
                    {
                        open = false;
                    } else {
                        var sent: i64;
                        var send_error: error?;
                        sent, send_error = net::send(connection, response_text);
                        if send_error != null || sent <= 0 {
                            open = false;
                        } else if declared > 0 || transfer_state == 1 || buffered > header_end {
                            open = false;
                        } else {
                            buffered = 0;
                        }
                    }
                }
            }
        }
    }
}

// True when the header line between `start` and `end` begins with `name`
// (case-insensitively) followed by `:`.
fn header_line_matches(source: *u8, start: i64, end: i64, name: &str) -> bool {
    let name_ptr: *i8 = name.as_ptr();
    let name_length: i64 = name.byte_len();

    if end - start <= name_length {
        ret false;
    }
    if source[start + name_length] != 58 {
        ret false;
    }

    var index: i64 = 0;
    while index < name_length {
        var byte: i64 = source[start + index] as i64;
        if byte < 0 {
            byte += 256;
        }
        if byte >= 65 && byte <= 90 {
            byte += 32;
        }

        var wanted: i64 = name_ptr[index] as i64;
        if wanted < 0 {
            wanted += 256;
        }
        if byte != wanted {
            ret false;
        }
        index += 1;
    }

    ret true;
}

// Discard chunked body bytes. The caller stores the state: 1 reads a chunk
// size (started at -1 so a size of 0 is distinguishable from no digits),
// 2 skips chunk extensions, 3 consumes chunk data, 4 waits for the CRLF after
// chunk data, 5 skips trailer lines, and 0 means the body is complete. In
// state 5 `remaining` counts bytes in the current trailer line. Returns false
// on malformed framing. Bytes after the final empty line are ignored because
// pipelined requests are not supported.
fn discard_chunked(
    source: *u8,
    length: i64,
    state: *i64,
    remaining: *i64,
    size: *i64
) -> bool {
    var index: i64 = 0;
    while index < length {
        var byte: i64 = source[index] as i64;
        if byte < 0 {
            byte += 256;
        }
        index += 1;

        let phase: i64 = *state;

        if phase == 1 {
            var digit: i64 = -1;
            if byte >= 48 && byte <= 57 {
                digit = byte - 48;
            }
            if byte >= 65 && byte <= 70 {
                digit = byte - 55;
            }
            if byte >= 97 && byte <= 102 {
                digit = byte - 87;
            }

            if digit >= 0 {
                if *size < 0 {
                    *size = digit;
                } else if *size <= MAX_BODY_BYTES {
                    // A chunk larger than the body cap is never accepted, and
                    // stopping accumulation avoids i64 wraparound here too.
                    *size = *size * 16 + digit;
                }
            } else if byte == 59 {
                *state = 2;
            } else if byte == 10 {
                if *size < 0 || *size > MAX_BODY_BYTES {
                    ret false;
                }
                if *size == 0 {
                    *state = 5;
                    *remaining = 0;
                } else {
                    *remaining = *size;
                    *size = -1;
                    *state = 3;
                }
            } else if byte != 13 {
                ret false;
            }
        } else if phase == 2 {
            if byte == 10 {
                if *size < 0 || *size > MAX_BODY_BYTES {
                    ret false;
                }
                if *size == 0 {
                    *state = 5;
                    *remaining = 0;
                } else {
                    *remaining = *size;
                    *size = -1;
                    *state = 3;
                }
            }
        } else if phase == 3 {
            if *remaining > 0 {
                *remaining = *remaining - 1;
                if *remaining == 0 {
                    *state = 4;
                }
            }
        } else if phase == 4 {
            // Chunk data must be followed by exactly CRLF. Accepting a bare LF
            // lets a proxy and this server disagree where the next size starts.
            if byte == 13 {
                *state = 6;
            } else {
                ret false;
            }
        } else if phase == 6 {
            if byte == 10 {
                *state = 1;
                *size = -1;
            } else {
                ret false;
            }
        } else if phase == 5 {
            if byte == 10 {
                if *remaining == 0 {
                    *state = 0;
                } else {
                    *remaining = 0;
                }
            } else if byte != 13 {
                *remaining = *remaining + 1;
            }
        }
    }

    ret true;
}



// Collect chunked body bytes into `body`, tracking its length. The caller
// stores the state: 1 reads a chunk size (started at -1 so a size of 0 is
// distinguishable from no digits), 2 skips chunk extensions, 3 copies chunk
// data, 4 waits for the CRLF after chunk data, 5 skips trailer lines, and 0
// means the body is complete. `value` holds the size accumulator, the
// remaining chunk data, or the current trailer line length depending on the
// state. Returns 0 on success, -1 on malformed framing, and -2 when the body
// exceeds MAX_BODY_BYTES. Bytes after the final empty line are ignored because
// pipelined requests are not supported.
fn read_chunked(
    source: *u8,
    length: i64,
    state: *i64,
    value: *i64,
    body: *u8,
    body_length: *i64
) -> i64 {
    var index: i64 = 0;
    while index < length {
        var byte: i64 = source[index] as i64;
        if byte < 0 {
            byte += 256;
        }
        index += 1;

        let phase: i64 = *state;

        if phase == 1 {
            var digit: i64 = -1;
            if byte >= 48 && byte <= 57 {
                digit = byte - 48;
            }
            if byte >= 65 && byte <= 70 {
                digit = byte - 55;
            }
            if byte >= 97 && byte <= 102 {
                digit = byte - 87;
            }

            if digit >= 0 {
                if *value < 0 {
                    *value = digit;
                } else if *value <= MAX_BODY_BYTES {
                    // Cap the accumulator: a single chunk larger than the
                    // body limit can never be accepted, and stopping here
                    // prevents i64 wraparound on a long hex size.
                    *value = *value * 16 + digit;
                }
            } else if byte == 59 {
                *state = 2;
            } else if byte == 10 {
                if *value < 0 {
                    ret -1;
                }
                if *value > MAX_BODY_BYTES {
                    ret -2;
                }
                if *value == 0 {
                    *state = 5;
                    *value = 0;
                } else {
                    *state = 3;
                }
            } else if byte != 13 {
                ret -1;
            }
        } else if phase == 2 {
            if byte == 10 {
                if *value < 0 {
                    ret -1;
                }
                if *value > MAX_BODY_BYTES {
                    ret -2;
                }
                if *value == 0 {
                    *state = 5;
                    *value = 0;
                } else {
                    *state = 3;
                }
            }
        } else if phase == 3 {
            if *value > 0 {
                if *body_length >= MAX_BODY_BYTES {
                    ret -2;
                }
                body[*body_length] = byte as u8;
                *body_length = *body_length + 1;
                *value = *value - 1;
                if *value == 0 {
                    *state = 4;
                }
            }
        } else if phase == 4 {
            // Chunk data must be followed by exactly CRLF; a bare LF would let
            // an upstream proxy frame the next chunk differently.
            if byte == 13 {
                *state = 6;
            } else {
                ret -1;
            }
        } else if phase == 6 {
            if byte == 10 {
                *state = 1;
                *value = -1;
            } else {
                ret -1;
            }
        } else if phase == 5 {
            if byte == 10 {
                if *value == 0 {
                    *state = 0;
                } else {
                    *value = 0;
                }
            } else if byte != 13 {
                *value = *value + 1;
            }
        }
    }

    ret 0;
}

// Listen on `port` and answer requests from a routing table.
//
// `routes` is a newline-separated table. Each route is
//
//     METHOD SP /path SP body
//
// where `body` runs to the end of the line and may be empty. Blank lines and
// lines whose first byte is `#` are ignored. A request whose method and path
// match no route gets `404 Not Found`. Query strings are ignored during
// matching, so a route for `/search` also answers `/search?q=term`.
//
// Example:
//
//     "GET / Hello, World!\nGET /health ok\n"
//
// The table is parsed once at startup and every response is prebuilt, so the
// per-request path only parses the request line, finds a route, and writes the
// stored bytes. Routes beyond the table limits (16 routes, 16 method bytes,
// 128 path bytes, or a response over 1024 bytes) are skipped.
fn serve_routes_raw(port: i64, routes: &str) -> (i64, error?) {
    var listener: i64;
    var listen_error: error?;
    listener, listen_error = net::listen(port);
    if listen_error != null {
        ret -1, listen_error;
    }
    net::set_nodelay(listener);

    // Parse the table once. Row `n` stores one route's method, path, and the
    // complete response bytes.
    var spec: String = string::from_str(routes);
    let spec_length: i64 = len(spec);

    var route_methods: u8[16][16];
    var method_lengths: i64[16];
    var route_paths: u8[16][128];
    var path_lengths: i64[16];
    var route_responses: u8[16][1024];
    var response_lengths: i64[16];
    var route_count: i64 = 0;

    var spec_line_start: i64 = 0;
    while spec_line_start < spec_length && route_count < MAX_ROUTES {
        var spec_line_end: i64 = spec_line_start;
        while spec_line_end < spec_length && spec[spec_line_end] != '\n' {
            spec_line_end += 1;
        }
        var spec_content_end: i64 = spec_line_end;
        if spec_content_end > spec_line_start && spec[spec_content_end - 1] == '\r' {
            spec_content_end -= 1;
        }

        var spec_usable: bool = spec_content_end > spec_line_start
            && spec[spec_line_start] != '#';

        if spec_usable {
            var spec_method_end: i64 = spec_line_start;
            while spec_method_end < spec_content_end && spec[spec_method_end] != ' ' {
                spec_method_end += 1;
            }
            var spec_path_start: i64 = spec_method_end + 1;
            var spec_path_usable: bool = spec_method_end > spec_line_start
                && spec_path_start < spec_content_end;

            if spec_path_usable {
                var spec_path_end: i64 = spec_path_start;
                while spec_path_end < spec_content_end && spec[spec_path_end] != ' ' {
                    spec_path_end += 1;
                }
                var spec_body_usable: bool = spec_path_end > spec_path_start;

                if spec_body_usable {
                    var spec_body_start: i64 = spec_path_end + 1;
                    if spec_body_start > spec_content_end {
                        spec_body_start = spec_content_end;
                    }

                    let body_byte_length: i64 = spec_content_end - spec_body_start;
                    let method_byte_length: i64 = spec_method_end - spec_line_start;
                    let path_byte_length: i64 = spec_path_end - spec_path_start;

                    var header_owner: String = "HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {}\r\nConnection: keep-alive\r\n\r\n".fmt(
                        body_byte_length
                    );
                    let header_ptr: *i8 = header_owner.as_ptr();
                    let header_length: i64 = len(header_owner);

                    var fits: bool = header_length + body_byte_length <= MAX_RESPONSE_BYTES
                        && method_byte_length <= MAX_METHOD_BYTES
                        && path_byte_length <= MAX_PATH_BYTES;

                    if fits {
                        var header_copy: i64 = 0;
                        while header_copy < header_length {
                            route_responses[route_count][header_copy] = header_ptr[header_copy] as u8;
                            header_copy += 1;
                        }

                        var body_copy: i64 = 0;
                        while body_copy < body_byte_length {
                            route_responses[route_count][header_length + body_copy] = spec[spec_body_start + body_copy] as u8;
                            body_copy += 1;
                        }

                        var method_copy: i64 = 0;
                        while method_copy < method_byte_length {
                            route_methods[route_count][method_copy] = spec[spec_line_start + method_copy] as u8;
                            method_copy += 1;
                        }

                        var path_copy: i64 = 0;
                        while path_copy < path_byte_length {
                            route_paths[route_count][path_copy] = spec[spec_path_start + path_copy] as u8;
                            path_copy += 1;
                        }

                        method_lengths[route_count] = method_byte_length;
                        path_lengths[route_count] = path_byte_length;
                        response_lengths[route_count] = header_length + body_byte_length;
                        route_count += 1;
                    }
                }
            }
        }

        spec_line_start = spec_line_end + 1;
    }

    // Prebuild the 404 response so unmatched requests also avoid allocation.
    var missing_owner: String = response_status(404, "Not Found");
    let missing_ptr: *i8 = missing_owner.as_ptr();
    let missing_length: i64 = len(missing_owner);
    var missing_response: u8[1024];
    var missing_copy: i64 = 0;
    while missing_copy < missing_length && missing_copy < 1024 {
        missing_response[missing_copy] = missing_ptr[missing_copy] as u8;
        missing_copy += 1;
    }

    // Prebuild the 413 response used for oversized or malformed framing.
    var too_large_owner: String = response_status(413, "Payload Too Large");
    let too_large_ptr: *i8 = too_large_owner.as_ptr();
    let too_large_length: i64 = len(too_large_owner);
    var too_large_response: u8[1024];
    var too_large_copy: i64 = 0;
    while too_large_copy < too_large_length && too_large_copy < 1024 {
        too_large_response[too_large_copy] = too_large_ptr[too_large_copy] as u8;
        too_large_copy += 1;
    }

    // Poll slot 0 is the listener; slots 1..=MAX_CONNECTIONS are clients.
    var fds: i64[63];
    var counts: i64[63];
    var idle_ticks: i64[63];
    @uninit var buffers: u8[63][2048];
    var ready: u8[63];
    var chunk_states: i64[63];
    var chunk_remaining: i64[63];
    var chunk_sizes: i64[63];

    fds[0] = listener;
    var clear_slot: i64 = 1;
    while clear_slot < 63 {
        fds[clear_slot] = -1;
        clear_slot += 1;
    }

    while true {
        var ready_count: i64;
        var poll_error: error?;
        ready_count, poll_error = net::poll_fds(&raw fds[0], 63, POLL_TICK_MS, &raw ready[0]);
        if poll_error != null {
            net::close(listener);
            ret -1, poll_error;
        }

        if ready_count == 0 {
            // No client made progress during this tick. A connection that is
            // still holding partial request bytes is a slowloris candidate.
            var idle_slot: i64 = 1;
            while idle_slot < 63 {
                if fds[idle_slot] >= 0
                    && (counts[idle_slot] > 0 || chunk_states[idle_slot] != 0)
                {
                    idle_ticks[idle_slot] += 1;
                    if idle_ticks[idle_slot] > IDLE_LIMIT_TICKS {
                        net::close(fds[idle_slot]);
                        fds[idle_slot] = -1;
                        counts[idle_slot] = 0;
                        chunk_states[idle_slot] = 0;
                    }
                } else {
                    idle_ticks[idle_slot] = 0;
                }
                idle_slot += 1;
            }
        }

        var ready_index: i64 = 0;
        while ready_index < ready_count {
            let slot: i64 = ready[ready_index] as i64;
            ready_index += 1;

            if slot == 0 {
                var accepted_connection: i64;
                var accept_error: error?;
                accepted_connection, accept_error = net::accept(listener);

                if accept_error == null {
                    var free_slot: i64 = -1;
                    var probe: i64 = 1;
                    while probe < 63 {
                        if fds[probe] < 0 {
                            free_slot = probe;
                            probe = 63;
                        } else {
                            probe += 1;
                        }
                    }

                    if free_slot > 0 {
                        fds[free_slot] = accepted_connection;
                        counts[free_slot] = 0;
                        chunk_states[free_slot] = 0;
                        chunk_remaining[free_slot] = 0;
                        chunk_sizes[free_slot] = 0;
                        idle_ticks[free_slot] = 0;
                    } else {
                        net::close(accepted_connection);
                    }
                }
            } else {
                let client: i64 = fds[slot];
                let used: i64 = counts[slot];
                idle_ticks[slot] = 0;

                if chunk_states[slot] != 0 {
                    // Discard the rest of a chunked request body before treating new bytes
                    // as a request.
                    var body_received: i64;
                    var body_error: error?;
                    body_received, body_error = net::recv(
                        client,
                        &raw buffers[slot][0],
                        MAX_REQUEST_BYTES
                    );

                    if body_error != null || body_received <= 0 {
                        net::close(client);
                        fds[slot] = -1;
                        counts[slot] = 0;
                        chunk_states[slot] = 0;
                    } else {
                        var body_parse_ok: bool = discard_chunked(
                            &raw buffers[slot][0],
                            body_received,
                            &raw chunk_states[slot],
                            &raw chunk_remaining[slot],
                            &raw chunk_sizes[slot]
                        );
                        if body_parse_ok {
                            counts[slot] = 0;
                        } else {
                            net::close(client);
                            fds[slot] = -1;
                            counts[slot] = 0;
                            chunk_states[slot] = 0;
                        }
                    }
                } else if used >= MAX_REQUEST_BYTES {
                    net::close(client);
                    fds[slot] = -1;
                    counts[slot] = 0;
                } else {
                    var received: i64;
                    var receive_error: error?;
                    received, receive_error = net::recv(
                        client,
                        &raw buffers[slot][used],
                        MAX_REQUEST_BYTES - used
                    );

                    if receive_error != null || received <= 0 {
                        net::close(client);
                        fds[slot] = -1;
                        counts[slot] = 0;
                    } else {
                        let total: i64 = used + received;
                        counts[slot] = total;

                        var header_end: i64 = -1;
                        var scan: i64 = 0;
                        while scan + 3 < total {
                            if buffers[slot][scan] == 13
                                && buffers[slot][scan + 1] == 10
                                && buffers[slot][scan + 2] == 13
                                && buffers[slot][scan + 3] == 10
                            {
                                header_end = scan + 4;
                                scan = total;
                            } else {
                                scan += 1;
                            }
                        }

                        if header_end > 0 {
                            // Request line: METHOD SP target SP version. The
                            // target ends at SP; its path ends at `?`.
                            let request_body_length: i64 = declared_body_length(
                                &raw buffers[slot][0],
                                header_end
                            );
                            let transfer_state: i64 = transfer_encoding_state(
                                &raw buffers[slot][0],
                                header_end
                            );
                            let request_chunked: bool = transfer_state == 1;

                            // Reject anything this server cannot frame the same
                            // way a proxy would: malformed field syntax,
                            // unsupported or ambiguous codings, and
                            // Content-Length disagreeing with chunked.
                            if has_malformed_framing_header(&raw buffers[slot][0], header_end)
                                || transfer_state < 0
                                || (request_body_length >= 0 && request_chunked)
                            {
                                net::close(client);
                                fds[slot] = -1;
                                counts[slot] = 0;
                                skip;
                            }
                            if request_body_length > MAX_BODY_BYTES {
                                var large_sent: i64;
                                var large_error: error?;
                                large_sent, large_error = net::send_bytes(
                                    client,
                                    &raw too_large_response[0],
                                    too_large_length
                                );
                                net::close(client);
                                fds[slot] = -1;
                                counts[slot] = 0;
                                skip;
                            }

                            var method_end: i64 = 0;
                            while method_end < total
                                && buffers[slot][method_end] != 32
                                && buffers[slot][method_end] != 13
                            {
                                method_end += 1;
                            }
                            var target_start: i64 = method_end + 1;
                            var target_end: i64 = target_start;
                            while target_end < total
                                && buffers[slot][target_end] != 32
                                && buffers[slot][target_end] != 13
                            {
                                target_end += 1;
                            }
                            var query_start: i64 = target_start;
                            while query_start < target_end && buffers[slot][query_start] != 63 {
                                query_start += 1;
                            }

                            var matched: i64 = -1;
                            var route_index: i64 = 0;
                            while route_index < route_count && matched < 0 {
                                if method_lengths[route_index] == method_end
                                    && path_lengths[route_index] == query_start - target_start
                                {
                                    var same: bool = true;
                                    var compare: i64 = 0;
                                    while compare < method_end {
                                        if route_methods[route_index][compare] != buffers[slot][compare] {
                                            same = false;
                                            compare = method_end;
                                        } else {
                                            compare += 1;
                                        }
                                    }

                                    var path_compare: i64 = 0;
                                    while same && path_compare < query_start - target_start {
                                        if route_paths[route_index][path_compare] != buffers[slot][target_start + path_compare] {
                                            same = false;
                                            path_compare = query_start - target_start;
                                        } else {
                                            path_compare += 1;
                                        }
                                    }

                                    if same {
                                        matched = route_index;
                                    }
                                }
                                route_index += 1;
                            }

                            var chunk_rejected: bool = false;
                            if request_chunked {
                                chunk_states[slot] = 1;
                                chunk_remaining[slot] = 0;
                                chunk_sizes[slot] = -1;
                                let buffered_body: i64 = total - header_end;
                                if buffered_body > 0 {
                                    let buffered_ok: bool = discard_chunked(
                                        &raw buffers[slot][header_end],
                                        buffered_body,
                                        &raw chunk_states[slot],
                                        &raw chunk_remaining[slot],
                                        &raw chunk_sizes[slot]
                                    );
                                    if !buffered_ok {
                                        chunk_rejected = true;
                                    }
                                }
                            }

                            var sent: i64;
                            var send_error: error?;
                            if chunk_rejected {
                                // Invalid chunk framing is answered with 413
                                // and the connection is closed.
                                sent, send_error = net::send_bytes(
                                    client,
                                    &raw too_large_response[0],
                                    too_large_length
                                );
                            } else if matched >= 0 {
                                sent, send_error = net::send_bytes(
                                    client,
                                    &raw route_responses[matched][0],
                                    response_lengths[matched]
                                );
                            } else {
                                sent, send_error = net::send_bytes(
                                    client,
                                    &raw missing_response[0],
                                    missing_length
                                );
                            }

                            if send_error != null
                                || sent <= 0
                                || chunk_rejected
                                || request_body_length > 0
                            {
                                net::close(client);
                                fds[slot] = -1;
                                counts[slot] = 0;
                            } else if request_chunked {
                                // The buffered part was validated before the
                                // response; the rest is discarded as it arrives.
                                counts[slot] = 0;
                            } else {
                                counts[slot] = 0;
                            }
                        }
                    }
                }
            }
        }
    }

    ret 0, null;
}

// Numeric value of one hexadecimal digit, or -1 when `byte` is not one.
inline fn hex_digit(byte: u8) -> i64 {
    if byte >= 48 && byte <= 57 {
        ret (byte as i64) - 48;
    }
    if byte >= 65 && byte <= 70 {
        ret (byte as i64) - 55;
    }
    if byte >= 97 && byte <= 102 {
        ret (byte as i64) - 87;
    }
    ret -1;
}

// Decode application/x-www-form-urlencoded bytes: `+` becomes a space and
// `%XX` becomes one byte. Invalid escapes stay literal. Bytes are copied
// unchanged, so UTF-8 sequences survive decoding.
fn decode_bytes(source: *u8, start: i64, length: i64) -> String {
    // Decoding appends in chunks, so the result is neither truncated at a
    // fixed buffer size nor open to a stack overflow on a long value.
    var result: String = string::new(length);
    var chunk: u8[512];
    var used: i64 = 0;
    var index: i64 = start;
    let end: i64 = start + length;

    while index < end {
        let byte: i64 = source[index] as i64;
        var produced: i64 = -1;

        if byte == 43 {
            // '+': form-encoded space.
            produced = 32;
            index += 1;
        } else {
            if byte == 37 && index + 2 < end {
                let high: i64 = hex_digit(source[index + 1]);
                let low: i64 = hex_digit(source[index + 2]);
                if high >= 0 && low >= 0 {
                    produced = high * 16 + low;
                    index += 3;
                }
            }
            if produced < 0 {
                produced = byte;
                index += 1;
            }
        }

        chunk[used] = produced as u8;
        used += 1;
        if used == 512 {
            array::append_bytes(result, &raw chunk[0], used);
            used = 0;
        }
    }

    if used > 0 {
        array::append_bytes(result, &raw chunk[0], used);
    }
    ret result;
}

// Decode a whole application/x-www-form-urlencoded string. `+` becomes a
// space and `%XX` escapes become bytes; invalid escapes stay literal and UTF-8
// sequences survive. Because this decodes separators too, an encoded `&` or
// `=` becomes indistinguishable from a real one; use `query_value` to read
// individual parameters.
pub fn decode_query(query: &str) -> String {
    decode_bytes(query.as_ptr() as *u8, 0, query.byte_len())
}

// Return the decoded value stored under `name` in a raw query string.
// Parameters are split on `&` and then at the first `=` before either side is
// decoded, so `%26` and `%3D` inside a value stay part of the value. The name
// is matched literally against the encoded text. The result is empty when the
// name is absent or has an empty value.
pub fn query_value(query: &str, name: &str) -> String {
    let query_ptr: *i8 = query.as_ptr();
    let query_length: i64 = query.byte_len();
    let name_ptr: *i8 = name.as_ptr();
    let name_length: i64 = name.byte_len();

    var pair_start: i64 = 0;
    while pair_start < query_length {
        var pair_end: i64 = pair_start;
        while pair_end < query_length && query_ptr[pair_end] != 38 {
            pair_end += 1;
        }

        var equals: i64 = pair_start;
        while equals < pair_end && query_ptr[equals] != 61 {
            equals += 1;
        }

        var matches: bool = equals - pair_start == name_length;
        if matches {
            var compare: i64 = 0;
            while compare < name_length {
                if query_ptr[pair_start + compare] != name_ptr[compare] {
                    matches = false;
                    compare = name_length;
                } else {
                    compare += 1;
                }
            }
        }

        if matches {
            var value_start: i64 = equals;
            if equals < pair_end {
                value_start = equals + 1;
            }
            // Decode straight out of the query. The old code copied the value
            // into a fixed 2048-byte stack buffer with no bound check, so any
            // value longer than that wrote past it.
            ret decode_bytes(query_ptr as *u8, value_start, pair_end - value_start);
        }

        pair_start = pair_end + 1;
    }

    ret string::new(0);
}

// Whether `name` covers the pattern bytes in `[start, end)`.
fn capture_name_is(
    pattern_ptr: *i8,
    start: i64,
    end: i64,
    name_ptr: *i8,
    name_length: i64
) -> bool {
    if end - start != name_length {
        ret false;
    }
    var index: i64 = 0;
    while index < name_length {
        if pattern_ptr[start + index] != name_ptr[index] {
            ret false;
        }
        index += 1;
    }
    ret true;
}

// Match `pattern` against `path` and report the byte range of the capture
// called `name` inside `path`. An empty `name` asks for the match only.
//
// Returns `(-1, 0)` when the pattern does not match, otherwise the captured
// range; a range with `end <= start` means the requested name was not
// captured (or the capture is empty). `:name` matches exactly one non-empty
// path segment, while `*name` matches the rest of the path, slashes included,
// and may be empty. Literal bytes must compare equal and segment boundaries
// are not otherwise special, so the caller is expected to pass a pattern that
// was already validated.
fn route_match(pattern: &str, path: &str, name: &str) -> (i64, i64) {
    let pattern_ptr: *i8 = pattern.as_ptr();
    let pattern_length: i64 = pattern.byte_len();
    let path_ptr: *i8 = path.as_ptr();
    let path_length: i64 = path.byte_len();
    let name_ptr: *i8 = name.as_ptr();
    let name_length: i64 = name.byte_len();

    var pattern_index: i64 = 0;
    var path_index: i64 = 0;
    var capture_start: i64 = 0;
    var capture_end: i64 = 0;

    while pattern_index < pattern_length {
        let pattern_byte: i64 = pattern_ptr[pattern_index] as i64;
        if pattern_byte == 42 {
            // '*' keeps everything left, including an empty remainder.
            var wildcard_start: i64 = pattern_index + 1;
            var wildcard_end: i64 = wildcard_start;
            while wildcard_end < pattern_length {
                wildcard_end += 1;
            }
            if capture_name_is(
                pattern_ptr,
                wildcard_start,
                wildcard_end,
                name_ptr,
                name_length
            ) {
                capture_start = path_index;
                capture_end = path_length;
            }
            ret capture_start, capture_end;
        }
        if pattern_byte == 58 {
            // ':name' consumes one path segment, which must not be empty.
            var pattern_name_start: i64 = pattern_index + 1;
            var pattern_name_end: i64 = pattern_name_start;
            while pattern_name_end < pattern_length {
                let pattern_name_byte: i64 = pattern_ptr[pattern_name_end] as i64;
                if pattern_name_byte == 47 {
                    break;
                }
                pattern_name_end += 1;
            }
            if path_index >= path_length {
                ret -1, 0;
            }
            let first_path_byte: i64 = path_ptr[path_index] as i64;
            if first_path_byte == 47 {
                ret -1, 0;
            }
            var segment_end: i64 = path_index;
            while segment_end < path_length {
                let segment_byte: i64 = path_ptr[segment_end] as i64;
                if segment_byte == 47 {
                    break;
                }
                segment_end += 1;
            }
            if capture_name_is(
                pattern_ptr,
                pattern_name_start,
                pattern_name_end,
                name_ptr,
                name_length
            ) {
                capture_start = path_index;
                capture_end = segment_end;
            }
            pattern_index = pattern_name_end;
            path_index = segment_end;
            skip;
        }

        if path_index >= path_length {
            ret -1, 0;
        }
        let path_byte: i64 = path_ptr[path_index] as i64;
        if path_byte != pattern_byte {
            ret -1, 0;
        }
        pattern_index += 1;
        path_index += 1;
    }

    if path_index != path_length {
        ret -1, 0;
    }
    ret capture_start, capture_end;
}

// Whether the route `pattern` matches `path`. `:name` matches one non-empty
// segment and `*name` matches the rest of the path, slashes included. Both are
// used by the dispatcher generated for `@route(...)` functions, and can also
// be called directly.
pub fn match_path(pattern: &str, path: &str) -> bool {
    var start: i64;
    var end: i64;
    start, end = route_match(pattern, path, "");
    ret start >= 0;
}

// Return the text captured by `:name` or `*name` when `pattern` matches
// `path`, or an empty string when the pattern does not match or has no such
// capture. The result is an owned copy, so it stays valid after `path` is
// dropped.
pub fn path_param(pattern: &str, path: &str, name: &str) -> String {
    var start: i64;
    var end: i64;
    start, end = route_match(pattern, path, name);
    if start < 0 || end <= start {
        ret string::new(0);
    }

    // Copy in chunks so a capture longer than one staging buffer is returned
    // whole instead of being silently truncated.
    let path_ptr: *i8 = path.as_ptr();
    var result: String = string::new(end - start);
    var staging: u8[512];
    var count: i64 = 0;
    var index: i64 = start;
    while index < end {
        staging[count] = path_ptr[index] as u8;
        count += 1;
        index += 1;
        if count == 512 {
            array::append_bytes(result, &raw staging[0], count);
            count = 0;
        }
    }
    if count > 0 {
        array::append_bytes(result, &raw staging[0], count);
    }
    ret result;
}

// Listen on `port` and answer every request with the response computed by
// `handler`.
//
// The server parses each request line, collects the body, and calls
// `handler(method, path, query, body)`. The four arguments are owned `String`
// values, so a handler inspects them with `.as_str()`; owned values are used
// because four `&str` arguments would need eight System V argument registers.
// `method` and `path` are the request line's tokens, `query` is the
// still-encoded query string (empty when the target has none), and `body` is
// the collected body (empty when the request has none). Content-Length and
// chunked bodies up to MAX_BODY_BYTES are collected; larger bodies get 413
// Payload Too Large and the connection is closed. The handler returns the
// complete response text, built with `res(body)` or `res(status, body)`;
// returning an empty string closes the connection. `query_value(body, name)`
// reads an application/x-www-form-urlencoded form field from the body.
//
// `query_value` extracts and decodes one named parameter from `query`;
// `decode_query` decodes a whole query string.
//
// Like `serve` and `serve_routes`, this multiplexes up to 62 keep-alive
// connections with poll(2). Pipelined requests are not split.
fn serve_loop(port: i64, handler: fn(String, String, String, String) -> String) -> (i64, error?) {
    var listener: i64;
    var listen_error: error?;
    listener, listen_error = net::listen(port);
    if listen_error != null {
        ret -1, listen_error;
    }
    net::set_nodelay(listener);

    var too_large_owner: String = response_status(413, "Payload Too Large");
    let too_large_text: &str = too_large_owner.as_str();

    var fds: i64[63];
    var counts: i64[63];
    var idle_ticks: i64[63];
    @uninit var buffers: u8[63][2048];
    var ready: u8[63];
    var body_active: i64[63];
    var body_expected: i64[63];
    var body_counts: i64[63];
    @uninit var body_buffers: u8[63][8192];
    var chunk_states: i64[63];
    var chunk_values: i64[63];

    fds[0] = listener;
    var clear_handler_slot: i64 = 1;
    while clear_handler_slot < 63 {
        fds[clear_handler_slot] = -1;
        clear_handler_slot += 1;
    }

    while true {
        var ready_count: i64;
        var poll_error: error?;
        ready_count, poll_error = net::poll_fds(&raw fds[0], 63, POLL_TICK_MS, &raw ready[0]);
        if poll_error != null {
            net::close(listener);
            ret -1, poll_error;
        }

        if ready_count == 0 {
            // No client made progress during this tick. A connection that is
            // still holding partial request bytes is a slowloris candidate.
            var idle_slot: i64 = 1;
            while idle_slot < 63 {
                if fds[idle_slot] >= 0
                    && (counts[idle_slot] > 0 || chunk_states[idle_slot] != 0)
                {
                    idle_ticks[idle_slot] += 1;
                    if idle_ticks[idle_slot] > IDLE_LIMIT_TICKS {
                        net::close(fds[idle_slot]);
                        fds[idle_slot] = -1;
                        counts[idle_slot] = 0;
                        chunk_states[idle_slot] = 0;
                    }
                } else {
                    idle_ticks[idle_slot] = 0;
                }
                idle_slot += 1;
            }
        }

        var ready_index: i64 = 0;
        while ready_index < ready_count {
            let slot: i64 = ready[ready_index] as i64;
            ready_index += 1;

            if slot == 0 {
                var accepted_connection: i64;
                var accept_error: error?;
                accepted_connection, accept_error = net::accept(listener);

                if accept_error == null {
                    var free_slot: i64 = -1;
                    var probe: i64 = 1;
                    while probe < 63 {
                        if fds[probe] < 0 {
                            free_slot = probe;
                            probe = 63;
                        } else {
                            probe += 1;
                        }
                    }

                    if free_slot > 0 {
                        fds[free_slot] = accepted_connection;
                        counts[free_slot] = 0;
                        body_active[free_slot] = 0;
                        body_expected[free_slot] = 0;
                        body_counts[free_slot] = 0;
                        chunk_states[free_slot] = 0;
                        chunk_values[free_slot] = 0;
                        idle_ticks[free_slot] = 0;
                    } else {
                        net::close(accepted_connection);
                    }
                }
            } else {
                let client: i64 = fds[slot];
                let used: i64 = counts[slot];
                idle_ticks[slot] = 0;
                var request_ready: bool = false;
                var connection_closed: bool = false;
                var too_large: bool = false;

                if body_active[slot] == 1 {
                    var content_received: i64;
                    var content_error: error?;
                    content_received, content_error = net::recv(
                        client,
                        &raw body_buffers[slot][body_counts[slot]],
                        body_expected[slot] - body_counts[slot]
                    );
                    if content_error != null || content_received <= 0 {
                        connection_closed = true;
                    } else {
                        body_counts[slot] = body_counts[slot] + content_received;
                        if body_counts[slot] >= body_expected[slot] {
                            request_ready = true;
                        }
                    }
                } else if body_active[slot] == 2 {
                    var chunk_bytes: i64;
                    var chunk_error: error?;
                    chunk_bytes, chunk_error = net::recv(
                        client,
                        &raw buffers[slot][used],
                        MAX_REQUEST_BYTES - used
                    );
                    if chunk_error != null || chunk_bytes <= 0 {
                        connection_closed = true;
                    } else {
                        var body_parse: i64 = read_chunked(
                            &raw buffers[slot][used],
                            chunk_bytes,
                            &raw chunk_states[slot],
                            &raw chunk_values[slot],
                            &raw body_buffers[slot][0],
                            &raw body_counts[slot]
                        );
                        if body_parse == -2 {
                            too_large = true;
                        } else if body_parse != 0 {
                            connection_closed = true;
                        } else if chunk_states[slot] == 0 {
                            request_ready = true;
                        }
                    }
                } else if used >= MAX_REQUEST_BYTES {
                    connection_closed = true;
                } else {
                    var header_received: i64;
                    var header_error: error?;
                    header_received, header_error = net::recv(
                        client,
                        &raw buffers[slot][used],
                        MAX_REQUEST_BYTES - used
                    );

                    if header_error != null || header_received <= 0 {
                        connection_closed = true;
                    } else {
                        let total: i64 = used + header_received;
                        var header_end: i64 = -1;
                        var scan: i64 = 0;
                        while scan + 3 < total {
                            if buffers[slot][scan] == 13
                                && buffers[slot][scan + 1] == 10
                                && buffers[slot][scan + 2] == 13
                                && buffers[slot][scan + 3] == 10
                            {
                                header_end = scan + 4;
                                scan = total;
                            } else {
                                scan += 1;
                            }
                        }

                        if header_end > 0 {
                            counts[slot] = header_end;

                            let content_length: i64 = declared_body_length(
                                &raw buffers[slot][0],
                                header_end
                            );
                            let transfer_state: i64 = transfer_encoding_state(
                                &raw buffers[slot][0],
                                header_end
                            );
                            let chunked: bool = transfer_state == 1;

                            if has_malformed_framing_header(&raw buffers[slot][0], header_end)
                                || transfer_state < 0
                            {
                                connection_closed = true;
                            } else if content_length > MAX_BODY_BYTES {
                                too_large = true;
                            } else if content_length >= 0 && chunked {
                                // Content-Length and Transfer-Encoding disagree
                                // about where the body ends. Reject the request
                                // instead of letting an upstream proxy and this
                                // server split the stream differently.
                                connection_closed = true;
                            } else if content_length > 0 {
                                body_active[slot] = 1;
                                body_expected[slot] = content_length;
                                body_counts[slot] = 0;

                                var buffered_copy: i64 = header_end;
                                while buffered_copy < total && body_counts[slot] < content_length {
                                    body_buffers[slot][body_counts[slot]] = buffers[slot][buffered_copy];
                                    body_counts[slot] = body_counts[slot] + 1;
                                    buffered_copy += 1;
                                }

                                if body_counts[slot] >= content_length {
                                    request_ready = true;
                                }
                            } else if chunked {
                                body_active[slot] = 2;
                                body_counts[slot] = 0;
                                chunk_states[slot] = 1;
                                chunk_values[slot] = -1;

                                var buffered_bytes: i64 = total - header_end;
                                var header_parse: i64 = 0;
                                if buffered_bytes > 0 {
                                    header_parse = read_chunked(
                                        &raw buffers[slot][header_end],
                                        buffered_bytes,
                                        &raw chunk_states[slot],
                                        &raw chunk_values[slot],
                                        &raw body_buffers[slot][0],
                                        &raw body_counts[slot]
                                    );
                                }

                                if header_parse == -2 {
                                    too_large = true;
                                } else if header_parse != 0 {
                                    connection_closed = true;
                                } else if chunk_states[slot] == 0 {
                                    request_ready = true;
                                }
                            } else {
                                request_ready = true;
                            }
                        }
                    }
                }

                if too_large {
                    var ignore_count: i64;
                    var ignore_error: error?;
                    ignore_count, ignore_error = net::send(client, too_large_text);
                    net::close(client);
                    fds[slot] = -1;
                    counts[slot] = 0;
                    body_active[slot] = 0;
                    body_expected[slot] = 0;
                    body_counts[slot] = 0;
                    chunk_states[slot] = 0;
                } else if connection_closed {
                    net::close(client);
                    fds[slot] = -1;
                    counts[slot] = 0;
                    body_active[slot] = 0;
                    body_expected[slot] = 0;
                    body_counts[slot] = 0;
                    chunk_states[slot] = 0;
                } else if request_ready {
                    let request_head: i64 = counts[slot];

                    var method_end: i64 = 0;
                    while method_end < request_head
                        && buffers[slot][method_end] != 32
                        && buffers[slot][method_end] != 13
                    {
                        method_end += 1;
                    }

                    var target_start: i64 = method_end + 1;
                    var target_end: i64 = target_start;
                    while target_end < request_head
                        && buffers[slot][target_end] != 32
                        && buffers[slot][target_end] != 13
                    {
                        target_end += 1;
                    }

                    var query_start: i64 = target_start;
                    while query_start < target_end && buffers[slot][query_start] != 63 {
                        query_start += 1;
                    }

                    if method_end == 0 || target_start >= request_head {
                        net::close(client);
                        fds[slot] = -1;
                        counts[slot] = 0;
                        body_active[slot] = 0;
                        body_expected[slot] = 0;
                        body_counts[slot] = 0;
                        chunk_states[slot] = 0;
                    } else {
                        var method_owner: String = string::new(method_end);
                        array::append_bytes(
                            method_owner,
                            &raw buffers[slot][0],
                            method_end
                        );
                        var path_owner: String = string::new(query_start - target_start);
                        array::append_bytes(
                            path_owner,
                            &raw buffers[slot][target_start],
                            query_start - target_start
                        );
                        var query_pointer: *u8 = &raw buffers[slot][0];
                        var query_length: i64 = 0;
                        if query_start < target_end {
                            query_pointer = &raw buffers[slot][query_start + 1];
                            query_length = target_end - query_start - 1;
                        }
                        var query_owner: String = string::new(query_length);
                        array::append_bytes(query_owner, query_pointer, query_length);
                        var body_owner: String = string::new(body_counts[slot]);
                        if body_counts[slot] > 0 {
                            array::append_bytes(
                                body_owner,
                                &raw body_buffers[slot][0],
                                body_counts[slot]
                            );
                        }
                        var response_owner: String = handler(
                            method_owner,
                            path_owner,
                            query_owner,
                            body_owner
                        );
                        let response_text: &str = response_owner.as_str();

                        var sent: i64;
                        var send_error: error?;
                        sent, send_error = net::send(client, response_text);
                        if send_error != null || sent <= 0 {
                            net::close(client);
                            fds[slot] = -1;
                        }
                        counts[slot] = 0;
                        body_active[slot] = 0;
                        body_expected[slot] = 0;
                        body_counts[slot] = 0;
                        chunk_states[slot] = 0;
                    }
                }
            }
        }
    }

    ret 0, null;
}

@unsafe
@thread_entry
fn serve_routes_worker_entry(payload: *u8) -> void {
    let slots: *i64 = payload as *i64;
    let port: i64 = slots[0];
    let routes_ptr: *u8 = slots[1] as *u8;
    let routes_len: i64 = slots[2];
    var routes_owner: String = string::new(routes_len);
    array::append_bytes(routes_owner, routes_ptr, routes_len);
    let routes_str: &str = routes_owner.as_str();
    var _s: i64;
    var _e: error?;
    _s, _e = serve_routes_raw(port, routes_str);
}

pub fn serve_routes(port: i64, routes: &str) -> (i64, error?) {
    let routes_ptr: *u8 = routes.as_ptr() as *u8;
    let routes_len: i64 = routes.byte_len();
    let workers: i64 = runtime::num_cpus();
    if workers <= 1 {
        ret serve_routes_raw(port, routes);
    }

    var payload: u8[24];
    let slots: *i64 = (&raw payload[0]) as *i64;
    slots[0] = port;
    slots[1] = routes_ptr as i64;
    slots[2] = routes_len;

    var handles: i64[64];
    var spawn_index: i64 = 0;
    while spawn_index < workers - 1 {
        let handle: *u8 = thread::spawn_bytes(
            serve_routes_worker_entry,
            &raw payload[0],
            24
        );
        if handle != null {
            handles[spawn_index] = handle as i64;
        } else {
            handles[spawn_index] = 0;
        }
        spawn_index += 1;
    }

    var status: i64;
    var server_error: error?;
    status, server_error = serve_routes_raw(port, routes);

    var join_index: i64 = 0;
    while join_index < workers - 1 {
        if handles[join_index] != 0 {
            thread::join(handles[join_index] as *u8);
        }
        join_index += 1;
    }

    ret status, server_error;
}

@unsafe
@thread_entry
fn serve_worker_entry(payload: *u8) -> void {
    let slots: *i64 = payload as *i64;
    let port: i64 = slots[0];
    let handler_ptr: *u8 = slots[1] as *u8;
    let handler: fn(i8[], i8[], i8[], i8[]) -> i8[] =
        handler_ptr as fn(i8[], i8[], i8[], i8[]) -> i8[];
    var _s: i64;
    var _e: error?;
    _s, _e = serve_loop(port, handler);
}

pub fn serve(port: i64, handler: fn(String, String, String, String) -> String) -> (i64, error?) {
    let workers: i64 = runtime::num_cpus();
    if workers <= 1 {
        ret serve_loop(port, handler);
    }

    var payload: u8[16];
    let slots: *i64 = (&raw payload[0]) as *i64;
    slots[0] = port;
    slots[1] = handler as *u8 as i64;

    var handles: i64[64];
    var spawn_index: i64 = 0;
    while spawn_index < workers - 1 {
        let handle: *u8 = thread::spawn_bytes(
            serve_worker_entry,
            &raw payload[0],
            16
        );
        if handle != null {
            handles[spawn_index] = handle as i64;
        } else {
            handles[spawn_index] = 0;
        }
        spawn_index += 1;
    }

    var status: i64;
    var server_error: error?;
    status, server_error = serve_loop(port, handler);

    var join_index: i64 = 0;
    while join_index < workers - 1 {
        if handles[join_index] != 0 {
            thread::join(handles[join_index] as *u8);
        }
        join_index += 1;
    }

    ret status, server_error;
}
