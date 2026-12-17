// Filesystem helpers for Linux x86-64.
//
// Import with `use std::fs;`. The module wraps the syscalls in std::fs_native
// and builds owned String values with std::array, so it has no libc dependency.
//
// Fallible operations return `error?` with a static message, or
// `(value, error?)` for `size`. Predicates return false when the path cannot be
// inspected. `read_dir` returns one entry name per line (bare names, not joined
// with the parent path), omits `.` and `..`, appends no trailing newline, and
// returns an empty string when the directory cannot be opened.

use std::{fs_native, string};

const PATH_CAPACITY: i64 = 4096;
const STAT_BUFFER_SIZE: i64 = 144;
const DIR_BUFFER_SIZE: i64 = 8192;
const S_IFMT: i64 = 61440;
const S_IFDIR: i64 = 16384;
const S_IFREG: i64 = 32768;
const DIRECTORY_MODE: i64 = 493;
const DIRECTORY_ENTRY_HEADER: i64 = 19;

fn c_path(path: &str) -> String {
    var buffer: String = string::from_str(path);
    buffer.push(0 as i8);
    buffer
}

fn kind(path: &str) -> i64 {
    let terminated: String = c_path(path);
    var info: i8[144];
    let status: i64 = fs_native::stat(&raw terminated[0], &raw info[0]);
    if status < 0 {
        ret -1
    }
    let mode: i64 = info[24] as i64 & 255 | (info[25] as i64 & 255) << 8 | (info[26] as i64 & 255) << 16 | (info[27] as i64 & 255) << 24;
    mode
}

pub fn exists(path: &str) -> bool {
    kind(path) >= 0
}

pub fn is_dir(path: &str) -> bool {
    kind(path) & S_IFMT == S_IFDIR
}

pub fn is_file(path: &str) -> bool {
    kind(path) & S_IFMT == S_IFREG
}

pub fn size(path: &str) -> (i64, error?) {
    let terminated: String = c_path(path);
    var info: i8[144];
    let status: i64 = fs_native::stat(&raw terminated[0], &raw info[0]);
    if status < 0 {
        ret 0, error("fs: cannot stat path")
    }
    var {value: i64 = 0, index: i64 = 55};
    while index >= 48 {
        value = value << 8 | info[index] as i64 & 255;
        index -= 1;
    }
    value, null
}

pub fn mkdir(path: &str) -> error? {
    if path.byte_len() >= PATH_CAPACITY {
        ret error("fs: path too long")
    }
    let {
        terminated: String = c_path(path),
        status: i64 = fs_native::mkdir(&raw terminated[0], DIRECTORY_MODE)
    };
    if status < 0 {
        ret error("fs: mkdir failed")
    }
}

pub fn create(path: &str) -> error? {
    if path.byte_len() >= PATH_CAPACITY {
        ret error("fs: path too long")
    }
    let {terminated: String = c_path(path), status: i64 = fs_native::create(&raw terminated[0])};
    if status < 0 {
        ret error("fs: create failed")
    }
}

pub fn remove(path: &str) -> error? {
    if path.byte_len() >= PATH_CAPACITY {
        ret error("fs: path too long")
    }
    let {terminated: String = c_path(path), status: i64 = fs_native::unlink(&raw terminated[0])};
    if status < 0 {
        ret error("fs: remove failed")
    }
}

pub fn rmdir(path: &str) -> error? {
    if path.byte_len() >= PATH_CAPACITY {
        ret error("fs: path too long")
    }
    let {terminated: String = c_path(path), status: i64 = fs_native::rmdir(&raw terminated[0])};
    if status < 0 {
        ret error("fs: rmdir failed")
    }
}

pub fn rename(old_path: &str, new_path: &str) -> error? {
    if old_path.byte_len() >= PATH_CAPACITY || new_path.byte_len() >= PATH_CAPACITY {
        ret error("fs: path too long")
    }
    let {
        old_terminated: String = c_path(old_path),
        new_terminated: String = c_path(new_path),
        status: i64 = fs_native::rename(&raw old_terminated[0], &raw new_terminated[0])
    };
    if status < 0 {
        ret error("fs: rename failed")
    }
}

pub fn read_dir(path: &str) -> String {
    if path.byte_len() >= PATH_CAPACITY {
        ret string::new(0)
    }
    let {terminated: String = c_path(path), fd: i64 = fs_native::open_dir(&raw terminated[0])};
    if fd < 0 {
        ret string::new(0)
    }

    var result: String = string::new(0);
    var buffer: i8[8192];
    var {first: bool = true, running: bool = true};
    while running {
        let count: i64 = fs_native::getdents(fd, &raw buffer[0], DIR_BUFFER_SIZE);
        if count <= 0 {
            running = false
        } else {
            var offset: i64 = 0;
            while offset < count {
                let record: i64 = buffer[offset + 16] as i64 & 255 | (buffer[offset + 17] as i64 & 255) << 8;
                if record <= 0 {
                    offset = count
                } else {
                    let {
                        record_end: i64 = offset + record,
                        name_start: i64 = offset + DIRECTORY_ENTRY_HEADER
                    };
                    var name_end: i64 = name_start;
                    while name_end < record_end && buffer[name_end] != 0 as i8 {
                        name_end += 1;
                    }
                    let name_length: i64 = name_end - name_start;
                    var skip_entry: bool = false;
                    if name_length == 1 && buffer[name_start] == 46 as i8 {
                        skip_entry = true
                    }
                    if name_length == 2 && buffer[name_start] == 46 as i8 && buffer[name_start + 1] == 46 as i8;
                    {
                        skip_entry = true;
                    }
                    if !skip_entry {
                        if !first {
                            result.push(10 as i8);
                        }
                        var index: i64 = 0;
                        while index < name_length {
                            result.push(buffer[name_start + index]);
                            index += 1;
                        }
                        first = false;
                    }
                    offset = record_end;
                }
            }
        }
    }

    fs_native::close(fd);
    result
}

use std::{io, path};

const S_IFLNK: i64 = 40960;

@unsafe
inline fn mode_from_stat(info: *i8) -> i64 {
    info[24] as i64 & 255 | (info[25] as i64 & 255) << 8 | (info[26] as i64 & 255) << 16 | (info[27] as i64 & 255) << 24
}

@unsafe
inline fn size_from_stat(info: *i8) -> i64 {
    var {value: i64 = 0, index: i64 = 55};
    while index >= 48 {
        value = value << 8 | info[index] as i64 & 255;
        index -= 1;
    }
    value
}

@unsafe
inline fn mtime_from_stat(info: *i8) -> i64 {
    var {value: i64 = 0, index: i64 = 95};
    while index >= 88 {
        value = value << 8 | info[index] as i64 & 255;
        index -= 1;
    }
    value
}

pub fn mode(path: &str) -> (i64, error?) {
    let terminated: String = c_path(path);
    var info: i8[144];
    let status: i64 = fs_native::stat(&raw terminated[0], &raw info[0]);
    if status < 0 {
        ret -1, error("fs: cannot stat path")
    }
    mode_from_stat(&raw info[0]), null
}

pub fn mtime(path: &str) -> (i64, error?) {
    let terminated: String = c_path(path);
    var info: i8[144];
    let status: i64 = fs_native::stat(&raw terminated[0], &raw info[0]);
    if status < 0 {
        ret 0, error("fs: cannot stat path")
    }
    mtime_from_stat(&raw info[0]), null
}

pub fn chmod(path: &str, new_mode: i64) -> error? {
    if path.byte_len() >= PATH_CAPACITY {
        ret error("fs: path too long")
    }
    let {
        terminated: String = c_path(path),
        status: i64 = fs_native::chmod(&raw terminated[0], new_mode)
    };
    if status < 0 {
        ret error("fs: chmod failed")
    }
}

pub fn is_symlink(path: &str) -> bool {
    let terminated: String = c_path(path);
    var info: i8[144];
    let status: i64 = fs_native::lstat(&raw terminated[0], &raw info[0]);
    if status < 0 {
        ret false
    }
    mode_from_stat(&raw info[0]) & S_IFMT == S_IFLNK
}

pub fn symlink(target: &str, link_path: &str) -> error? {
    if target.byte_len() >= PATH_CAPACITY || link_path.byte_len() >= PATH_CAPACITY {
        ret error("fs: path too long")
    }
    let {
        target_terminated: String = c_path(target),
        link_terminated: String = c_path(link_path),
        status: i64 = fs_native::symlink(&raw target_terminated[0], &raw link_terminated[0])
    };
    if status < 0 {
        ret error("fs: symlink failed")
    }
}

pub fn read_link(path: &str) -> String {
    if path.byte_len() >= PATH_CAPACITY {
        ret string::new(0)
    }
    let terminated: String = c_path(path);
    var buffer: i8[4096];
    let count: i64 = fs_native::readlink(&raw terminated[0], &raw buffer[0], 4095);
    if count < 0 {
        ret string::new(0)
    }
    var {result: String = string::new(0), index: i64 = 0};
    while index < count {
        result.push(buffer[index]);
        index += 1;
    }
    result
}

pub fn copy(src: &str, dst: &str) -> error? {
    if !is_file(src) {
        ret error("fs: source is not a regular file")
    }
    let created: error? = create(dst);
    if created != null {
        ret created
    }
    let {data: i8[] = io::read_file(src), data_len: i64 = data.len()};
    if data_len > 0 {
        var written: i64;
        var write_error: error?;
        written, write_error = io::write_file_bytes(dst, &raw data[0], data_len);
        data.free();
        if write_error != null {
            ret write_error
        }
        if written != data_len {
            ret error("fs: short write")
        }
    } else {
        data.free();
    }
}

@unsafe
fn resolve_absolute(path: &str) -> String {
    let length: i64 = path.byte_len();
    if length == 0 {
        ret string::from_str("/")
    }
    if length == 1 {
        let source: *u8 = path.as_ptr() as *u8;
        if source[0] == 47 {
            ret string::from_str("/")
        }
    }

    let {parent_string: String = path::dirname(path), name_string: String = path::basename(path)};

    var parent_canonical: String = resolve_absolute(parent_string.as_str());
    if parent_canonical.byte_len() == 0 {
        parent_string.free();
        name_string.free();
        parent_canonical.free();
        ret string::new(0);
    }

    let {name_len: i64 = name_string.byte_len(), name_source: *u8 = name_string.as_ptr() as *u8};
    if name_len == 0 || name_len == 1 && name_source[0] == 46 {
        parent_string.free();
        name_string.free();
        ret parent_canonical;
    }
    if name_len == 2 && name_source[0] == 46 && name_source[1] == 46 {
        let pc_len: i64 = parent_canonical.byte_len();
        if pc_len > 1 {
            var {last_slash: i64 = -1, idx: i64 = 0};
            let pc_source: *u8 = parent_canonical.as_ptr() as *u8;
            while idx < pc_len {
                if pc_source[idx] == 47 {
                    last_slash = idx
                }
                idx += 1;
            }
            if last_slash <= 0 {
                parent_canonical.truncate(1);
            } else {
                parent_canonical.truncate(last_slash);
            }
        }
        parent_string.free();
        name_string.free();
        ret parent_canonical;
    }

    var candidate: String = path::join(parent_canonical.as_str(), name_string.as_str());
    if is_symlink(candidate.as_str()) {
        var link: String = read_link(candidate.as_str());
        let link_source: *u8 = link.as_ptr() as *u8;
        var target: String = link;
        if target.byte_len() > 0 && link_source[0] != 47 {
            var joined: String = path::join(parent_canonical.as_str(), target.as_str());
            target.free();
            target = joined;
        }
        var resolved_target: String = resolve_absolute(target.as_str());
        target.free();
        candidate.free();
        parent_string.free();
        name_string.free();
        parent_canonical.free();
        if resolved_target.byte_len() == 0 {
            resolved_target.free();
            ret string::new(0);
        }
        ret resolved_target;
    }

    parent_string.free();
    name_string.free();
    parent_canonical.free();
    candidate
}

pub fn canonicalize(path: &str) -> String {
    let {source: *u8 = path.as_ptr() as *u8, length: i64 = path.byte_len()};
    var absolute: String = string::new(0);
    if length == 0 || source[0] != 47 {
        var cwd_buffer: i8[4096];
        let cwd_result: i64 = fs_native::getcwd(&raw cwd_buffer[0], 4096);
        if cwd_result <= 0 {
            absolute.free();
            ret string::new(0);
        }
        var ci: i64 = 0;
        while ci < cwd_result && cwd_buffer[ci] != 0 as i8 {
            absolute.push(cwd_buffer[ci]);
            ci += 1;
        }
        if length > 0 {
            let abs_len: i64 = absolute.byte_len();
            if abs_len > 0 {
                let abs_source: *u8 = absolute.as_ptr() as *u8;
                if abs_source[abs_len - 1] != 47 {
                    absolute.append_str("/");
                }
            }
            absolute.append_str(path);
        }
    } else {
        absolute.append_str(path);
    }

    var result: String = resolve_absolute(absolute.as_str());
    absolute.free();
    result
}

@unsafe
fn walk_dir(root: &str, current: &str, prefix: &str) -> String {
    var result: String = string::new(0);
    let {
        entries: String = read_dir(current),
        entries_source: *u8 = entries.as_ptr() as *u8,
        entries_len: i64 = entries.byte_len()
    };
    var {start: i64 = 0, i: i64 = 0};
    while i <= entries_len {
        if i == entries_len || entries_source[i] == 10 {
            let name_len: i64 = i - start;
            if name_len > 0 {
                var {name: String = string::new(0), k: i64 = start};
                while k < i {
                    name.push(entries_source[k] as i8);
                    k += 1;
                }

                var {
                    full: String = path::join(current, name.as_str()),
                    rel: String = string::new(0)
                };
                if prefix.byte_len() == 0 {
                    rel.append_str(name.as_str());
                } else {
                    rel.{
                        append_str(prefix);
                        append_str("/");
                        append_str(name.as_str());
                    }
                }

                if result.byte_len() > 0 {
                    result.push(10 as i8);
                }
                result.append_str(rel.as_str());

                if is_dir(full.as_str()) && !is_symlink(full.as_str()) {
                    var sub: String = walk_dir(root, full.as_str(), rel.as_str());
                    if sub.byte_len() > 0 {
                        if result.byte_len() > 0 {
                            result.push(10 as i8);
                        }
                        result.append_str(sub.as_str());
                    }
                    sub.free();
                }

                full.free();
                rel.free();
                name.free();
            }
            start = i + 1;
        }
        i += 1;
    }
    entries.free();
    result
}

pub fn walk(path: &str) -> String {
    if !is_dir(path) || is_symlink(path) {
        ret string::new(0)
    }
    walk_dir(path, path, "")
}

pub fn mkdir_all(path: &str) -> error? {
    let {source: *u8 = path.as_ptr() as *u8, length: i64 = path.byte_len()};
    if length == 0 {
        ret null
    }
    var {absolute: bool = source[0] == 47, start: i64 = 0};
    if absolute {
        start = 1
    }
    var index: i64 = start;
    while index <= length {
        if index == length || source[index] == 47 {
            if index > start {
                var part: String = string::new(0);
                part.append_range(path, 0, index);
                if !exists(part.as_str()) {
                    let err: error? = mkdir(part.as_str());
                    if err != null {
                        part.free();
                        ret err;
                    }
                }
                part.free();
            }
            start = index + 1;
        }
        index += 1;
    }
    if start < length {
        var tail_part: String = string::new(0);
        tail_part.append_range(path, 0, length);
        if !exists(tail_part.as_str()) {
            let err2: error? = mkdir(tail_part.as_str());
            tail_part.free();
            ret err2;
        }
        tail_part.free();
    }
}

pub fn remove_all(path: &str) -> error? {
    // Check for a symlink first: exists/is_file/is_dir follow links, so a
    // dangling link (for example one whose target was already removed earlier
    // in this walk) would otherwise be skipped and left behind, making the
    // final rmdir fail with ENOTEMPTY. is_symlink uses lstat and does not
    // follow.
    if is_symlink(path) {
        ret remove(path)
    }
    if !exists(path) {
        ret null
    }
    if is_file(path) {
        ret remove(path)
    }
    if is_dir(path) {
        let {
            entries: String = read_dir(path),
            entries_source: *u8 = entries.as_ptr() as *u8,
            entries_len: i64 = entries.byte_len()
        };
        var {start: i64 = 0, i: i64 = 0};
        while i <= entries_len {
            if i == entries_len || entries_source[i] == 10 {
                let name_len: i64 = i - start;
                if name_len > 0 {
                    var {name: String = string::new(0), k: i64 = start};
                    while k < i {
                        name.push(entries_source[k] as i8);
                        k += 1;
                    }
                    var child: String = path::join(path, name.as_str());
                    let err: error? = remove_all(child.as_str());
                    child.free();
                    name.free();
                    if err != null {
                        entries.free();
                        ret err;
                    }
                }
                start = i + 1;
            }
            i += 1;
        }
        entries.free();
        ret rmdir(path);
    }
    remove(path)
}
