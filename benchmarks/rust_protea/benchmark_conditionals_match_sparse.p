use std::io;
use std::time;
// Same arm values as `conditionals-match-dense`, but the keys are spaced 12,500
// apart so the range cannot collapse into a small jump table; the lowering has
// to compare or binary-search the eight alternatives.
noinline fn workload(span: i64, seed: i64) -> i64 {
    var state: i64 = seed;
    var total: i64 = 0;
    var i: i64 = 0;
    while i < span {
        state ^= state << 13;
        state ^= state >>> 7;
        state ^= state << 17;
        let pick: i64 = (state & 7) * 12500;
        let delta: i64 = match pick {
            0 => 3,
            12500 => 0 - 5,
            25000 => state >> 3,
            37500 => 0 - (state & 1023),
            50000 => state << 1,
            62500 => 11,
            75000 => 0 - 13,
            _ => 7,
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
