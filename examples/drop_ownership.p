use std::io;

type Guard {
    id: i64
}

class Guard: Drop {
    fn drop(self: &mut Self) {
        io::print(self.id);
    }
}

fn main() {
    var source: Guard = Guard { id: 1 };
    var destination: Guard = Guard { id: 2 };

    // Assignment drops the old destination (2), then moves source into it.
    destination = source;
    // At function exit, destination prints 1. source is not dropped twice.
}
