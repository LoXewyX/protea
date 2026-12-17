use std::{async, io, sync, thread::runtime};

@thread_entry
fn complete_one(group: *u8) {
    sync::waitgroup_done(group);
}

fn main() {
    let {
        cpu_count: i64 = runtime::num_cpus(),
        task_count: i64 = if cpu_count > 1 { 2 } else { 1 },
        previous_limit: i64 = runtime::maxprocs(task_count),
        current_limit: i64 = runtime::maxprocs(0)
    };

    var group: *u8 = sync::waitgroup_new();
    if group == null {
        runtime::maxprocs(previous_limit);
        ret;
    }
    sync::waitgroup_add(group, task_count);
    var first: *u8 = async::spawn_ptr(complete_one, group);
    if first == null {
        sync::{
            waitgroup_add(group, -task_count);
            waitgroup_free(group);
        }
        runtime::maxprocs(previous_limit);
        ret;
    }
    if task_count > 1 {
        var second: *u8 = async::spawn_ptr(complete_one, group);
        if second == null {
            sync::waitgroup_done(group);
        } else {
            sync::waitgroup_wait(group);
            await second;
        }
    }
    sync::waitgroup_wait(group);
    await first;
    sync::waitgroup_free(group);
    runtime::maxprocs(previous_limit);

    io::println("cpus=",
        cpu_count,
        " previous parallelism=",
        previous_limit,
        " current parallelism=",
        current_limit);
}
