use std::array;
use std::io;
use std::slab;
use std::time;

// Entity-table churn: fill a fixed pool of 512 slots, read every live entity,
// then empty it, over and over. The pool never grows because removal pushes the
// slot back on the free list, so the whole loop touches one contiguous block.
fn workload(rounds: i64) -> i64 {
    let entities: i64 = 512;
    let table: *u8 = slab::new(entities);
    var handles: i64[] = array::new<i64>(entities);

    var seed: i64 = 0;
    while seed < entities {
        handles.push(0);
        seed += 1;
    }

    var total: i64 = 0;
    var round: i64 = 0;
    while round < rounds {
        var i: i64 = 0;
        while i < entities {
            let value: i64 = ((i * 131 + round) % 65521) ^ 0x5f5f;
            handles[i] = slab::insert(table, value);
            i += 1;
        }

        i = 0;
        while i < entities {
            let read, get_err = slab::get(table, handles[i]);
            if get_err == null {
                total += read ^ round;
            }
            i += 1;
        }

        i = 0;
        while i < entities {
            let _removed, remove_err = slab::remove(table, handles[i]);
            if remove_err != null { }
            i += 1;
        }
        round += 1;
    }
    total
}

fn main() -> error? {
    var started: i64;
    var finished: i64;
    var checksum: i64;
    var err: error?;

    started, err = time::thread_ns();
    if err != null { ret err; }
    checksum = workload(20_000);
    finished, err = time::thread_ns();
    if err != null { ret err; }

    io::println(finished - started);
    io::println(checksum);
    ret null;
}
