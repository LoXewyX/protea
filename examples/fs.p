// Filesystem example: create a directory, add a file, list it, and clean up.
// Run with: ./proteac.py examples/fs.p -o /tmp/protea-fs && /tmp/protea-fs

use std::{fs, io, string};

fn main() -> error? {
    let {
        directory: String = string::from_str("protea-fs-example"),
        dir_path: &str = directory.as_str()
    };

    let made: error? = fs::mkdir(dir_path);
    if made != null {
        if !fs::is_dir(dir_path) {
            ret made
        }
    }

    let {
        file_path: String = string::fmt("{}/note.txt", dir_path),
        created: error? = fs::create(file_path.as_str())
    };
    if created != null {
        ret created
    }

    io::{
        println(fs::exists(file_path.as_str()));
        println(fs::is_file(file_path.as_str()));
        println(fs::is_dir(dir_path));
    }

    var bytes: i64;
    var size_error: error?;
    bytes, size_error = fs::size(file_path.as_str());
    if size_error != null {
        ret size_error
    }
    io::println(bytes);

    let entries: String = fs::read_dir(dir_path);
    io::println(entries.as_str());

    let removed: error? = fs::remove(file_path.as_str());
    if removed != null {
        ret removed
    }
    let gone: error? = fs::rmdir(dir_path);
    if gone != null {
        ret gone
    }
    io::println("fs example complete");
}
