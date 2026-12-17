// Compact binary serialization inspired by Rust's bincode.
//
// The wire format is fixed and little-endian: integers use their natural
// width, floats use IEEE-754 bits, bools are one byte, strings and byte
// arrays are a u64 length followed by their bytes. Named-field types derive
// `to_bytes`, `write_to`, `from_bytes` and `read_from`; nested structs are
// written inline with no length prefix, matching bincode's default layout.
//
//   use std::bincode;
//
//   @derive(Bincode)
//   type Save { version: u32, best: f64 }
//
//   var save: Save = Save { version: 1, best: 12.5 };
//   var bytes: u8[] = save.to_bytes();
//   let load_error: error? = save.from_bytes(&bytes);

use std::{array, string};

const MAX_STRING_BYTES: i64 = 16777216;

pub type Reader {
    pub { data: *u8, length: i64, pos: i64 },
}

pub fn new_bytes() -> u8[] {
    array::new<u8>(32)
}

pub fn new_reader(data: &u8[]) -> Reader {
    ret Reader {
        data: data.as_ptr(),
        length: data.len(),
        pos: 0,
    };
}

pub fn remaining(reader: &Reader) -> i64 {
    reader.length - reader.pos
}

pub fn ensure_consumed(reader: &Reader) -> error? {
    if reader.pos != reader.length {
        let consumed_error: error? = error("bincode: trailing bytes");
        ret consumed_error;
    }
}

fn push_byte(output: &mut u8[], value: u8) {
    let _ = output.push(value);
}

pub fn write_u8(output: &mut u8[], value: u8) {
    push_byte(output, value);
}

pub fn write_u16(output: &mut u8[], value: u16) {
    var {raw: i64 = value as i64, index: i64 = 0};
    while index < 2 {
        push_byte(output, (raw >> index * 8 & 255) as u8);
        index += 1;
    }
}

pub fn write_u32(output: &mut u8[], value: u32) {
    var {raw: i64 = value as i64, index: i64 = 0};
    while index < 4 {
        push_byte(output, (raw >> index * 8 & 255) as u8);
        index += 1;
    }
}

pub fn write_u64(output: &mut u8[], value: u64) {
    var index: i64 = 0;
    while index < 8 {
        let shift: u64 = (index * 8) as u64;
        push_byte(output, (value >> shift & 255) as u8);
        index += 1;
    }
}

pub fn write_i8(output: &mut u8[], value: i8) {
    write_u8(output, value as u8);
}

pub fn write_i16(output: &mut u8[], value: i16) {
    write_u16(output, value as u16);
}

pub fn write_i32(output: &mut u8[], value: i32) {
    write_u32(output, value as u32);
}

pub fn write_i64(output: &mut u8[], value: i64) {
    write_u64(output, value as u64);
}

pub fn write_f32(output: &mut u8[], value: f32) {
    write_u32(output, to_bits_f32(value));
}

pub fn write_f64(output: &mut u8[], value: f64) {
    write_u64(output, to_bits_f64(value));
}

pub fn write_bool(output: &mut u8[], value: bool) {
    if value {
        write_u8(output, 1);
    } else {
        write_u8(output, 0);
    }
}

pub fn write_string(output: &mut u8[], value: &str) {
    let {count: i64 = value.byte_len(), source: *u8 = value.as_ptr() as *u8};
    write_u64(output, count as u64);
    var index: i64 = 0;
    while index < count {
        push_byte(output, source[index]);
        index += 1;
    }
}

pub fn write_bytes(output: &mut u8[], data: &u8[]) {
    let count: i64 = data.len();
    write_u64(output, count as u64);
    var index: i64 = 0;
    while index < count {
        push_byte(output, data[index]);
        index += 1;
    }
}

fn need(reader: &mut Reader, count: i64) -> error? {
    if count < 0 || reader.pos + count > reader.length {
        let bounds_error: error? = error("bincode: unexpected end of input");
        ret bounds_error;
    }
}

fn read_raw_byte(reader: &mut Reader) -> (i64, error?) {
    let failure: error? = need(reader, 1);
    if failure != null {
        ret 0, failure
    }
    let byte: i64 = reader.data[reader.pos] as i64;
    reader.pos += 1;
    byte, null
}

pub fn read_u8(reader: &mut Reader) -> (u8, error?) {
    let value, failure = read_raw_byte(reader);
    if failure != null {
        ret 0 as u8, failure
    }
    value as u8, null
}

pub fn read_u16(reader: &mut Reader) -> (u16, error?) {
    let failure: error? = need(reader, 2);
    if failure != null {
        ret 0 as u16, failure
    }
    var {value: i64 = 0, index: i64 = 0};
    while index < 2 {
        value |= (reader.data[reader.pos + index] as i64) << index * 8;
        index += 1;
    }
    reader.pos += 2;
    value as u16, null
}

pub fn read_u32(reader: &mut Reader) -> (u32, error?) {
    let failure: error? = need(reader, 4);
    if failure != null {
        ret 0 as u32, failure
    }
    var {value: i64 = 0, index: i64 = 0};
    while index < 4 {
        value |= (reader.data[reader.pos + index] as i64) << index * 8;
        index += 1;
    }
    reader.pos += 4;
    value as u32, null
}

pub fn read_u64(reader: &mut Reader) -> (u64, error?) {
    let failure: error? = need(reader, 8);
    if failure != null {
        ret 0 as u64, failure
    }
    var {value: u64 = 0, index: i64 = 0};
    while index < 8 {
        let shift: u64 = (index * 8) as u64;
        value |= (reader.data[reader.pos + index] as u64) << shift;
        index += 1;
    }
    reader.pos += 8;
    value, null
}

pub fn read_i8(reader: &mut Reader) -> (i8, error?) {
    let value, failure = read_u8(reader);
    if failure != null {
        ret 0 as i8, failure
    }
    value as i8, null
}

pub fn read_i16(reader: &mut Reader) -> (i16, error?) {
    let value, failure = read_u16(reader);
    if failure != null {
        ret 0 as i16, failure
    }
    value as i16, null
}

pub fn read_i32(reader: &mut Reader) -> (i32, error?) {
    let value, failure = read_u32(reader);
    if failure != null {
        ret 0 as i32, failure
    }
    value as i32, null
}

pub fn read_i64(reader: &mut Reader) -> (i64, error?) {
    let value, failure = read_u64(reader);
    if failure != null {
        ret 0 as i64, failure
    }
    value as i64, null
}

pub fn read_f32(reader: &mut Reader) -> (f32, error?) {
    let value, failure = read_u32(reader);
    if failure != null {
        ret 0.0 as f32, failure
    }
    from_bits_f32(value), null
}

pub fn read_f64(reader: &mut Reader) -> (f64, error?) {
    let value, failure = read_u64(reader);
    if failure != null {
        ret 0.0, failure
    }
    from_bits_f64(value), null
}

pub fn read_bool(reader: &mut Reader) -> (bool, error?) {
    let value, failure = read_u8(reader);
    if failure != null {
        ret false, failure
    }
    if value > 1 {
        ret false, error("bincode: invalid bool byte")
    }
    value == 1, null
}

pub fn read_string(reader: &mut Reader, output: &mut String) -> error? {
    let count, failure = read_u64(reader);
    if failure != null {
        ret failure
    }
    let left: i64 = remaining(reader);
    if count > MAX_STRING_BYTES as u64 || count > left as u64 {
        let range_error: error? = error("bincode: string length out of range");
        ret range_error;
    }
    let size: i64 = count as i64;
    output.clear();
    var index: i64 = 0;
    while index < size {
        var signed: i64 = reader.data[reader.pos + index] as i64;
        if signed >= 128 {
            signed -= 256
        }
        let _ = output.push(signed as i8);
        index += 1;
    }
    reader.pos += size;
}
