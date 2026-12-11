// Deterministic pseudo-random helpers.
//
// Import with `use std::random;`. The generators are intentionally simple and
// are not cryptographically secure.

use std::time;

// Advance a SplitMix64 state and return the next value.
@unsafe
pub fn splitmix64(state: &mut u64) -> u64 {
    *state = *state + 0x9e3779b97f4a7c15;
    var z: u64 = *state;
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9;
    z = (z ^ (z >> 27)) * 0x94d049bb133111b9;
    ret z ^ (z >> 31);
}

// Return the next unsigned 64-bit value.
@unsafe
pub fn next_u64(state: &mut u64) -> u64 {
    ret splitmix64(state);
}

// Return the next signed 64-bit value.
@unsafe
pub fn next_i64(state: &mut u64) -> i64 {
    ret splitmix64(state) as i64;
}

// Return the next value cast to the requested integer type. The type argument
// is explicit because it does not appear in the parameters: `random::next<u32>`.
@unsafe
pub fn next<T>(state: &mut u64) -> T {
    ret splitmix64(state) as T;
}

// Return a value in [0, bound). `bound` must be positive.
@unsafe
pub fn next_range(state: &mut u64, bound: i64) -> i64 {
    if bound <= 0 {
        ret 0;
    }
    var value: u64 = splitmix64(state);
    ret (value % (bound as u64)) as i64;
}

// Build an initial seed from the wall clock. This is not deterministic.
@unsafe
pub fn seed_from_time() -> u64 {
    var value: i64 = 0;
    var err: error? = null;
    value, err = time::now_ns();
    if err != null {
        ret 0;
    }
    ret value as u64;
}
