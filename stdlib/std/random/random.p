// Pseudo-random helpers plus secure kernel entropy.
//
// Import with `use std::random;`. The SplitMix64 generators are fast and
// deterministic; they are not cryptographically secure. The `secure_*`
// functions draw from the kernel CSPRNG through `getrandom(2)`, so they need no
// libc and are suitable for tokens, salts and seeds.

use std::time;

use "random.asm" {
    fn random_getrandom(buffer: *u8, length: i64) -> i64;
}

// Advance a SplitMix64 state and return the next value.
@unsafe
pub fn splitmix64(state: &mut u64) -> u64 {
    *state += 0x9e3779b97f4a7c15;
    var z: u64 = *state;
    z = (z ^ z >> 30) * 0xbf58476d1ce4e5b9;
    z = (z ^ z >> 27) * 0x94d049bb133111b9;
    z ^ z >> 31
}

// Return the next unsigned 64-bit value.
@unsafe
pub fn next_u64(state: &mut u64) -> u64 {
    splitmix64(state)
}

// Return the next signed 64-bit value.
@unsafe
pub fn next_i64(state: &mut u64) -> i64 {
    splitmix64(state) as i64
}

// Return the next value cast to the requested integer type. The type argument
// is explicit because it does not appear in the parameters: `random::next<u32>`.
@unsafe
pub fn next<T>(state: &mut u64) -> T {
    splitmix64(state) as T
}

// Return a value in [0, bound). `bound` must be positive.
@unsafe
pub fn next_range(state: &mut u64, bound: i64) -> i64 {
    if bound <= 0 {
        ret 0
    }
    var value: u64 = splitmix64(state);
    (value % bound as u64) as i64
}

// Build an initial seed from the wall clock. This is not deterministic.
@unsafe
pub fn seed_from_time() -> u64 {
    var {value: i64 = 0, err: error? = null};
    value, err = time::now_ns();
    if err != null {
        ret 0
    }
    value as u64
}

// --- Secure randomness ------------------------------------------------------

// Fill a byte array from the kernel CSPRNG. Returns an error when the kernel
// refuses entropy (for example very early in boot) instead of falling back to a
// predictable source.
pub fn secure_fill(buffer: &mut u8[]) -> error? {
    let count: i64 = len(*buffer);
    if count <= 0 {
        ret null
    }
    var offset: i64 = 0;
    while offset < count {
        let written: i64 = random::random_getrandom(&raw (*buffer)[offset], count - offset);
        if written <= 0 {
            ret error("random: getrandom failed")
        }
        offset += written;
    }
}

// Return an unsigned 64-bit value from the kernel CSPRNG.
@unsafe
pub fn secure_u64() -> (u64, error?) {
    var bytes: u8[8];
    var filled: i64 = 0;
    while filled < 8 {
        let written: i64 = random::random_getrandom(&raw bytes[filled], 8 - filled);
        if written <= 0 {
            ret 0, error("random: getrandom failed")
        }
        filled += written;
    }
    let {
        b0: u64 = bytes[0] as u64,
        b1: u64 = bytes[1] as u64,
        b2: u64 = bytes[2] as u64,
        b3: u64 = bytes[3] as u64,
        b4: u64 = bytes[4] as u64,
        b5: u64 = bytes[5] as u64,
        b6: u64 = bytes[6] as u64,
        b7: u64 = bytes[7] as u64
    };
    b0 | b1 << 8 | b2 << 16 | b3 << 24 | b4 << 32 | b5 << 40 | b6 << 48 | b7 << 56, null
}

// Return a signed 64-bit value from the kernel CSPRNG.
@unsafe
pub fn secure_i64() -> (i64, error?) {
    var {value: u64 = 0, failure: error? = null};
    value, failure = secure_u64();
    if failure != null {
        ret 0, failure
    }
    value as i64, null
}

// Return a value in [0, bound) from the kernel CSPRNG. Uses rejection sampling
// over 63 bits so the result has no modulo bias. `bound` must be positive.
@unsafe
pub fn secure_range(bound: i64) -> (i64, error?) {
    if bound <= 0 {
        ret 0, error("random: bound must be positive")
    }
    let {bound_u: u64 = bound as u64, mask: u64 = 9223372036854775807};
    // 2^63 - 1
    let limit: u64 = mask - mask % bound_u;
    while true {
        var {sample: u64 = 0, failure: error? = null};
        sample, failure = secure_u64();
        if failure != null {
            ret 0, failure
        }
        sample &= mask;
        if sample < limit {
            ret (sample % bound_u) as i64, null
        }
    }
}
