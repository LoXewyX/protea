use std::channel;
use std::thread;

fn drained(queue: *u8) -> bool {
    if queue == null {
        ret true;
    }
    ret channel::is_closed(queue);
}

pub fn wait(first: *u8, second: *u8) -> (i64, i64) {
    var value: i64 = 0;
    var ok: bool = false;
    while true {
        if first != null {
            value, ok = channel::recv_try(first);
            if ok {
                ret 0, value;
            }
        }
        if second != null {
            value, ok = channel::recv_try(second);
            if ok {
                ret 1, value;
            }
        }
        if drained(first) && drained(second) {
            ret -1, 0;
        }
        thread::yield();
    }
    ret -1, 0;
}
