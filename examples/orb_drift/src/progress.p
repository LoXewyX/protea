// Persistent progress for Orb Drift, stored with std::bincode.
//
// The file is a small binary record: version, best survival time, total runs
// and victories. Missing or incompatible files load as a fresh profile.

use std::{array, bincode, fs, io};

pub const PROGRESS_VERSION: u32 = 1;

@derive(Bincode)
pub type Progress {
    pub { version: u32, best_time: f64, runs: u64, victories: u64 },
}

pub fn progress_path() -> &str {
    "orb_drift_progress.bin"
}

pub fn default_progress() -> Progress {
    ret Progress {
        version: PROGRESS_VERSION,
        best_time: 0.0,
        runs: 0,
        victories: 0,
    };
}

pub fn progress_record(best_time: f64, runs: u64, victories: u64) -> Progress {
    ret Progress {
        version: PROGRESS_VERSION,
        best_time: best_time,
        runs: runs,
        victories: victories,
    };
}

pub fn load_progress() -> Progress {
    let path: &str = progress_path();
    if !fs::exists(path) {
        ret default_progress()
    }
    let raw: i8[] = path |> io::read_file();
    if raw.len() <= 0 {
        raw.free();
        ret default_progress();
    }
    var {bytes: u8[] = array::new<u8>(raw.len()), index: i64 = 0};
    while index < raw.len() {
        var byte: i64 = raw[index] as i64;
        if byte < 0 {
            byte += 256
        }
        let _ = bytes.push(byte as u8);
        index += 1;
    }
    raw.free();
    var loaded: Progress = default_progress();
    let failure: error? = loaded.from_bytes(&bytes);
    bytes.free();
    if failure != null || loaded.version != PROGRESS_VERSION {
        ret default_progress()
    }
    loaded
}

pub fn save_progress(value: &Progress) -> error? {
    let {bytes: u8[] = value.to_bytes(), path: &str = progress_path()};
    let written, failure = path |> io::write_file_slice(&bytes |> as_slice());
    bytes.free();
    if failure != null {
        ret failure
    }
    if written < 0 {
        ret "progress: write failed" |> error()
    }
}
