// Safe byte-buffer wrappers over APIs that take a raw pointer and length.
//
// A dynamic array already carries its length, so these wrappers derive the
// count instead of trusting a caller-supplied value. For fixed arrays and
// explicit views, prefer the slice-taking net/io entry points.

use std::io;
use std::net;

inline fn byte_count(values: &u8[]) -> i64 {
    ret len(*values);
}

pub fn recv(connection: i64, buffer: &mut u8[]) -> (i64, error?) {
    let count: i64 = byte_count(buffer);
    if count <= 0 {
        ret 0, error("buffer: receive buffer is empty");
    }
    ret net::recv(connection, &raw (*buffer)[0], count);
}

pub fn send(connection: i64, buffer: &u8[]) -> (i64, error?) {
    let count: i64 = byte_count(buffer);
    if count <= 0 {
        ret 0, null;
    }
    ret net::send_bytes(connection, &raw (*buffer)[0], count);
}

pub fn write_file(path: &str, buffer: &u8[]) -> (i64, error?) {
    let count: i64 = byte_count(buffer);
    if count <= 0 {
        ret 0, null;
    }
    ret io::write_file_bytes_u8(path, &raw (*buffer)[0], count);
}

pub fn recv_slice(connection: i64, buffer: &mut [u8]) -> (i64, error?) {
    if len(buffer) <= 0 {
        ret 0, error("buffer: receive buffer is empty");
    }
    ret net::recv_slice(connection, buffer);
}

pub fn send_slice(connection: i64, buffer: &[u8]) -> (i64, error?) {
    if len(buffer) <= 0 {
        ret 0, null;
    }
    ret net::send_slice(connection, buffer);
}

pub fn write_file_slice(path: &str, buffer: &[u8]) -> (i64, error?) {
    if len(buffer) <= 0 {
        ret 0, null;
    }
    ret io::write_file_slice(path, buffer);
}

pub fn poll_fds(fds: &mut i64[], ready: &mut u8[], timeout_ms: i64) -> (i64, error?) {
    let count: i64 = len(*fds);
    if count <= 0 {
        ret 0, error("buffer: poll needs at least one descriptor");
    }
    if len(*ready) < count {
        ret 0, error("buffer: ready buffer is smaller than the descriptor list");
    }
    ret net::poll_fds(&raw (*fds)[0], count, timeout_ms, &raw (*ready)[0]);
}
