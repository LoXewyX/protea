use std::thread::task;

// Owning wrapper around a reusable worker pool. Bind one of these to a local to
// free the pool automatically at scope exit; calling `free` early is also
// allowed, and the destructor then does nothing. The handle cannot be copied,
// so a pool is never freed twice.
//
// The raw `task::pool_*` functions remain available for code that needs the
// batch operations or the zero-overhead path.
pub type TaskPool {
    handle: *u8,
}

pub fn open(workers: i64, queue_capacity: i64) -> TaskPool {
    ret TaskPool { handle: task::pool_new(workers, queue_capacity) };
}

pub class TaskPool {
    pub fn is_open(self: &TaskPool) -> bool {
        ret self.handle != null;
    }

    pub fn submit(self: &mut TaskPool, job: fn(i64) -> void, argument: i64) -> bool {
        if self.handle == null {
            ret false;
        }
        ret task::pool_submit(self.handle, job, argument);
    }

    pub fn submit_ptr(self: &mut TaskPool, job: fn(*u8) -> void, argument: *u8) -> bool {
        if self.handle == null {
            ret false;
        }
        ret task::pool_submit_ptr(self.handle, job, argument);
    }

    pub fn wait(self: &mut TaskPool) -> bool {
        if self.handle == null {
            ret false;
        }
        ret task::pool_wait(self.handle);
    }

    pub fn free(self: &mut TaskPool) -> bool {
        if self.handle == null {
            ret false;
        }
        let released: bool = task::pool_free(self.handle);
        self.handle = null;
        ret released;
    }
}

pub class TaskPool: Drop {
    pub fn drop(self: &mut TaskPool) {
        if self.handle != null {
            task::pool_free(self.handle);
            self.handle = null;
        }
    }
}
