use std::thread;

pub fn join_all(tasks: &i64[]) -> i64 {
    var completed: i64 = 0;
    var i: i64 = 0;
    while i < (*tasks).len() {
        let task: *u8 = (*tasks)[i] as *u8;
        if task != null {
            if thread::join(task) {
                completed += 1;
            }
        }
        i += 1;
    }
    ret completed;
}
