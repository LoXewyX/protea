use std::net;
use std::string;

// Helper: skip a (possibly compressed) DNS name. Returns the position just
// after it, or -1 on failure.
fn skip_name(buffer: *i8, length: i64, start: i64) -> (i64, error?) {
    var position: i64 = start;
    var return_position: i64 = -1;
    var guard: i64 = 0;
    while guard < 128 {
        guard += 1;
        if position >= length {
            ret -1, error("net: truncated name");
        }
        var byte: i64 = buffer[position] as i64;
        if byte < 0 {
            byte += 256;
        }
        if byte == 0 {
            position += 1;
            if return_position < 0 {
                return_position = position;
            }
            ret return_position, null;
        }
        if byte >= 192 {
            if position + 1 >= length {
                ret -1, error("net: truncated pointer");
            }
            if return_position < 0 {
                return_position = position + 2;
            }
            var offset: i64 = ((byte & 63) << 8)
                | (buffer[position + 1] as i64 & 255);
            if offset < 0 || offset >= length {
                ret -1, error("net: bad pointer");
            }
            position = offset;
            skip;
        }
        position += 1 + byte;
        if position > length {
            ret -1, error("net: truncated label");
        }
    }
    ret -1, error("net: name loop");
}

@unsafe
pub fn resolve(host: &str) -> (i64, error?) {
    let socket, bind_error = net::udp_bind(0);
    if bind_error != null {
        ret -1, bind_error;
    }

    // Build the DNS query.
    var query: String = string::new(64);
    query.push(0 as i8);
    query.push(1 as i8);
    query.push(1 as i8);
    query.push(0 as i8);
    query.push(0 as i8);
    query.push(1 as i8);
    var zero_index: i64 = 0;
    while zero_index < 6 {
        query.push(0 as i8);
        zero_index += 1;
    }

    let host_ptr: *i8 = host.as_ptr();
    let host_len: i64 = host.byte_len();
    var cursor: i64 = 0;
    while cursor < host_len {
        var start: i64 = cursor;
        while cursor < host_len && host_ptr[cursor] as i64 != 46 {
            cursor += 1;
        }
        let label_len: i64 = cursor - start;
        if label_len == 0 || label_len > 63 {
            net::close(socket);
            ret -1, error("net: invalid host");
        }
        query.push(label_len as i8);
        var label_cursor: i64 = start;
        while label_cursor < cursor {
            query.push(host_ptr[label_cursor]);
            label_cursor += 1;
        }
        if cursor < host_len {
            cursor += 1;
        }
    }
    query.push(0 as i8);
    query.push(0 as i8);
    query.push(1 as i8);
    query.push(0 as i8);
    query.push(1 as i8);

    let destination: i64 = 134744072;
    let sent, send_error = net::udp_send(socket, destination, 53, query.as_str());
    if send_error != null {
        net::close(socket);
        ret -1, send_error;
    }

    var buffer: String = string::new(512);
    let received, recv_error = net::udp_recv(
        socket, buffer.as_ptr() as *u8, 512
    );
    if recv_error != null {
        net::close(socket);
        ret -1, recv_error;
    }
    if received < 12 {
        net::close(socket);
        ret -1, error("net: short response");
    }

    let response_ptr: *i8 = buffer.as_ptr();
    var response_length: i64 = received;
    if response_length > 512 {
        response_length = 512;
    }

    var response_code: i64 = response_ptr[3] as i64;
    if response_code < 0 {
        response_code += 256;
    }
    response_code = response_code & 15;
    if response_code != 0 {
        net::close(socket);
        ret -1, error("net: dns failure");
    }

    var answer_count: i64 = (response_ptr[6] as i64 & 255) * 256
        + (response_ptr[7] as i64 & 255);
    if answer_count <= 0 {
        net::close(socket);
        ret -1, error("net: no answers");
    }

    var position: i64 = 12;
    let question_name, question_error = skip_name(
        response_ptr, response_length, position
    );
    if question_error != null {
        net::close(socket);
        ret -1, question_error;
    }
    position = question_name + 4;

    var answer_index: i64 = 0;
    while answer_index < answer_count {
        let name_end, name_error = skip_name(
            response_ptr, response_length, position
        );
        if name_error != null {
            net::close(socket);
            ret -1, name_error;
        }
        position = name_end;
        if position + 10 > response_length {
            net::close(socket);
            ret -1, error("net: truncated answer");
        }
        var record_type: i64 = (response_ptr[position] as i64 & 255) * 256
            + (response_ptr[position + 1] as i64 & 255);
        var record_class: i64 = (response_ptr[position + 2] as i64 & 255) * 256
            + (response_ptr[position + 3] as i64 & 255);
        var data_length: i64 = (response_ptr[position + 8] as i64 & 255) * 256
            + (response_ptr[position + 9] as i64 & 255);
        position += 10;
        if record_type == 1 && record_class == 1 && data_length == 4 {
            if position + 4 > response_length {
                net::close(socket);
                ret -1, error("net: truncated address");
            }
            var octet0: i64 = response_ptr[position] as i64 & 255;
            var octet1: i64 = response_ptr[position + 1] as i64 & 255;
            var octet2: i64 = response_ptr[position + 2] as i64 & 255;
            var octet3: i64 = response_ptr[position + 3] as i64 & 255;
            var address: i64 = (octet0 << 24)
                | (octet1 << 16) | (octet2 << 8) | octet3;
            net::close(socket);
            ret address, null;
        }
        position += data_length;
        answer_index += 1;
    }

    net::close(socket);
    ret -1, error("net: no A record");
}
