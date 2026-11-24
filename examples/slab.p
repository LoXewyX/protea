use std::array;
use std::io;
use std::slab;

fn main() -> error? {
    // The unit supplies the slot capacity, so a known peak avoids all growth.
    let table: *u8 = slab::new(4);
    if table == null {
        ret error("slab: out of static memory");
    }

    var handles: i64[] = array::new<i64>(8);
    var i: i64 = 0;
    while i < 6 {
        let handle: i64 = slab::insert(table, i * 100 + 7);
        if handle == 0 {
            ret error("slab: insert failed");
        }
        handles.push(handle);
        i += 1;
    }
    io::println(slab::len(table));
    io::println(slab::capacity(table));

    // Handles stay valid while other slots are removed: they name the slot and
    // the generation, so a stale handle is rejected instead of aliasing.
    let dropped, drop_err = slab::remove(table, handles[3]);
    if drop_err != null {
        ret drop_err;
    }
    io::println(dropped);
    io::println(slab::contains(table, handles[3]));
    io::println(slab::len(table));

    let survivor, survivor_err = slab::get(table, handles[4]);
    if survivor_err != null {
        ret survivor_err;
    }
    io::println(survivor);

    // Removal pushes the slot on the free list, so the next insertion reuses it
    // without growing the table.
    let slots_before: i64 = slab::slot_count(table);
    let recycled: i64 = slab::insert(table, 4242);
    io::println(recycled != handles[3]);
    io::println(slab::slot_count(table) == slots_before);

    // Dense iteration visits the touched slots and skips the free ones.
    var total: i64 = 0;
    var slot: i64 = 0;
    while slot < slots_before {
        let value, value_err = slab::value_at(table, slot);
        if value_err == null {
            total += value;
        }
        slot += 1;
    }
    io::println(total);

    slab::clear(table);
    io::println(slab::len(table));
    slab::free(table);
    ret null;
}
