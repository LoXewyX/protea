use std::array;
use std::thread;

@unsafe
@thread_entry
fn __spawn_trampoline<T>(payload: *u8) -> void {
    let task_slot: *i64 = payload as *i64;
    let task_i64: i64 = task_slot[0];
    let task_ptr: *u8 = task_i64 as *u8;
    let task: fn(T) -> void = task_ptr as fn(T) -> void;
    let value_ptr: *T = (payload as i64 + 8) as *T;
    let value: T = value_ptr[0];
    task(value);
}

pub fn spawn<T>(task: fn(T) -> void, value: T) -> *u8 {
    let size: i64 = 8 + size_of(value);
    var buf: u8[] = array::new_u8(size);
    let task_slot: *i64 = buf.as_ptr() as *i64;
    task_slot[0] = (task as *u8) as i64;
    let value_slot: *T = (buf.as_ptr() as i64 + 8) as *T;
    value_slot[0] = value;
    let handle: *u8 = thread::spawn_bytes(__spawn_trampoline::<T>, buf.as_ptr(), size);
    buf.free();
    ret handle;
}
