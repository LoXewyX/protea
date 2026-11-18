// Operating-system helpers for Linux x86-64.
//
// Import with `use std::os;`. The module wraps syscalls in std::os_native and
// builds owned String values with std::array, so it has no libc dependency.
//
// Values that depend on the environment are returned as owned Strings; an
// empty string means "unavailable" for getenv and "unavailable" for the uname
// fields. Fallible queries return (value, error?).

use std::array;
use std::os_native;
use std::string;

const PATH_CAPACITY: i64 = 4096;
const UNAME_CAPACITY: i64 = 257;
const ENVIRON_CAPACITY: i64 = 32768;

pub fn getpid() -> i64 {
    ret os_native::getpid();
}

pub fn getppid() -> i64 {
    ret os_native::getppid();
}

pub fn getcwd() -> String {
    var buffer: u8[4096];
    let length: i64 = os_native::getcwd(&raw buffer[0], 4096);
    if length < 0 {
        ret string::new(0);
    }
    var result: String = string::new(length);
    array::append_bytes(result, &raw buffer[0], length);
    ret result;
}

pub fn chdir(path: &str) -> error? {
    let length: i64 = path.byte_len();
    if length >= PATH_CAPACITY {
        ret error("os: path too long");
    }
    var buffer: u8[4097];
    let pointer: *i8 = path.as_ptr();
    var index: i64 = 0;
    while index < length {
        buffer[index] = pointer[index] as u8;
        index += 1;
    }
    buffer[length] = 0;
    let result: i64 = os_native::chdir(&raw buffer[0]);
    if result < 0 {
        ret error("os: chdir failed");
    }
    ret null;
}

fn uname_text(field: i64) -> String {
    var buffer: u8[257];
    let length: i64 = os_native::uname_field(field, &raw buffer[0], 257);
    if length < 0 {
        ret string::new(0);
    }
    var result: String = string::new(length);
    array::append_bytes(result, &raw buffer[0], length);
    ret result;
}

pub fn sysname() -> String {
    ret uname_text(0);
}

pub fn hostname() -> String {
    ret uname_text(1);
}

pub fn kernel_release() -> String {
    ret uname_text(2);
}

pub fn kernel_version() -> String {
    ret uname_text(3);
}

pub fn machine() -> String {
    ret uname_text(4);
}

pub fn domainname() -> String {
    ret uname_text(5);
}

// Read an environment variable. Returns an empty string when the variable is
// unset, has an empty value, or the environment cannot be read.
pub fn getenv(name: &str) -> String {
    var buffer: u8[32768];
    let length: i64 = os_native::read_environ(&raw buffer[0], 32768);
    if length <= 0 {
        ret string::new(0);
    }

    let name_pointer: *i8 = name.as_ptr();
    let name_length: i64 = name.byte_len();
    var entry_start: i64 = 0;
    while entry_start < length {
        var entry_end: i64 = entry_start;
        while entry_end < length && buffer[entry_end] != 0 {
            entry_end += 1;
        }

        if entry_end - entry_start > name_length
            && buffer[entry_start + name_length] == 61
        {
            var matches: bool = true;
            var offset: i64 = 0;
            while offset < name_length {
                let left: i64 = buffer[entry_start + offset] as i64;
                var right: i64 = name_pointer[offset] as i64;
                if right < 0 {
                    right += 256;
                }
                if left != right {
                    matches = false;
                    offset = name_length;
                } else {
                    offset += 1;
                }
            }

            if matches {
                let value_start: i64 = entry_start + name_length + 1;
                let value_length: i64 = entry_end - value_start;
                var result: String = string::new(value_length);
                array::append_bytes(result, &raw buffer[value_start], value_length);
                ret result;
            }
        }

        entry_start = entry_end + 1;
    }
    ret string::new(0);
}

pub fn home_dir() -> String {
    ret getenv("HOME");
}

pub fn temp_dir() -> String {
    let configured: String = getenv("TMPDIR");
    if configured.byte_len() == 0 {
        ret string::from_str("/tmp");
    }
    ret configured;
}

pub fn platform() -> &str {
    ret "linux";
}

pub fn arch() -> &str {
    ret "x86_64";
}

pub fn exit(status: i64) {
    os_native::exit(status);
}
