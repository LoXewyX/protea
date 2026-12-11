use std::channel;

// Owning wrapper around a raw channel handle. Bind one of these to a local to
// release the ring automatically at scope exit; calling `free` early is also
// allowed, and the destructor then does nothing. The handle cannot be copied,
// so a channel is never freed twice.
//
// The raw `channel::*` functions remain available for code that needs the
// zero-overhead path or the batch operations; this wrapper dispatches on the
// channel mode once per operation so one type covers MPMC, SPSC and MPSC.
pub type Channel {
    handle: *u8,
    mode: i64,
}

pub fn open(capacity: i64) -> Channel {
    ret Channel { handle: channel::new(capacity), mode: 0 };
}

pub fn open_spsc(capacity: i64) -> Channel {
    ret Channel { handle: channel::spsc_new(capacity), mode: 1 };
}

pub fn open_mpsc(capacity: i64) -> Channel {
    ret Channel { handle: channel::mpsc_new(capacity), mode: 2 };
}

pub class Channel {
    pub fn is_open(self: &Channel) -> bool {
        if self.handle == null {
            ret false;
        }
        ret not channel::is_closed(self.handle);
    }

    pub fn send(self: &mut Channel, value: i64) -> bool {
        if self.handle == null {
            ret false;
        }
        if self.mode == 1 {
            ret channel::spsc_send(self.handle, value);
        }
        if self.mode == 2 {
            ret channel::mpsc_send(self.handle, value);
        }
        ret channel::send(self.handle, value);
    }

    pub fn try_send(self: &mut Channel, value: i64) -> bool {
        if self.handle == null {
            ret false;
        }
        if self.mode == 1 {
            ret channel::spsc_try_send(self.handle, value);
        }
        if self.mode == 2 {
            ret channel::mpsc_send(self.handle, value);
        }
        ret channel::send_try(self.handle, value);
    }

    pub fn recv(self: &mut Channel) -> (i64, bool) {
        if self.handle == null {
            ret 0, false;
        }
        if self.mode == 1 {
            ret channel::spsc_recv(self.handle);
        }
        if self.mode == 2 {
            ret channel::mpsc_recv(self.handle);
        }
        ret channel::recv(self.handle);
    }

    pub fn try_recv(self: &mut Channel) -> (i64, bool) {
        if self.handle == null {
            ret 0, false;
        }
        if self.mode == 1 {
            ret channel::spsc_try_recv(self.handle);
        }
        if self.mode == 2 {
            ret channel::mpsc_recv(self.handle);
        }
        ret channel::recv_try(self.handle);
    }

    pub fn close(self: &mut Channel) {
        if self.handle != null {
            channel::close(self.handle);
        }
    }

    pub fn free(self: &mut Channel) {
        if self.handle != null {
            channel::free(self.handle);
            self.handle = null;
        }
    }
}

pub class Channel: Drop {
    pub fn drop(self: &mut Channel) {
        if self.handle != null {
            channel::free(self.handle);
            self.handle = null;
        }
    }
}
