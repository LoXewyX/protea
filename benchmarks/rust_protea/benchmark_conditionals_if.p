use std::io;
use std::time;
// Eight-way branch chain over a selector drawn from an xorshift64 state. The
// selector is data dependent, so it cannot be folded, hoisted, or rewritten by
// the periodic-branch pass (which only groups selectors shaped like `i & mask`).
noinline fn workload(span: i64, seed: i64) -> i64 {
    var state: i64 = seed;
    var total: i64 = 0;
    var i: i64 = 0;
    while i < span {
        state ^= state << 13;
        state ^= state >>> 7;
        state ^= state << 17;
        let pick: i64 = state & 7;
        let delta: i64 = if pick == 0 {
            3
        } else if pick == 1 {
            0 - 5
        } else if pick == 2 {
            state >> 3
        } else if pick == 3 {
            0 - (state & 1023)
        } else if pick == 4 {
            state << 1
        } else if pick == 5 {
            11
        } else if pick == 6 {
            0 - 13
        } else {
            7
        };
        total = (total * 3) + (delta ^ (total >> 29));
        i += 1;
    }
    total
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error?;

    started, err = time::thread_ns();
    if err != null {
        ret err;
    }

    checksum = workload(20000000, 88172645463325252);

    finished, err = time::thread_ns();
    if err != null {
        ret err;
    }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
