// Cost of a `Display` body: the shape `examples/display.p` uses, plus a body
// that appends a run of literal text.
//
// `User__fmt` interleaves the literals with `append_i64`, so its four appends
// cannot merge. `Banner__fmt` appends five literals in a row, which the
// optimizer folds into one call: one capacity check, one copy, one `.rodata`
// blob instead of five.
//
// Build:
//   ./proteac.py benchmarks/format/display.p -O2 -o /tmp/display_bench
// Run:
//   taskset -c 0 /tmp/display_bench

use std::io;
use std::string;
use std::time;

iface Display {
    fn fmt(self: &Self, out: &mut String);
}

type User { name: String, age: i64 }

class User: Display {
    fn fmt(self: &User, out: &mut String) {
        out.append_str(self.name.as_str());
        out.append_str(" (");
        out.append_i64(self.age);
        out.append_str(" years old)");
    }
}

type Banner { count: i64 }

class Banner: Display {
    fn fmt(self: &Banner, out: &mut String) {
        out.append_str("[");
        out.append_str("report");
        out.append_str(" ");
        out.append_str("for ");
        out.append_str("row ");
        out.append_i64(self.count);
        out.append_str("]");
    }
}

fn main() {
    let rounds: i64 = 200000;
    let user: User = User { name: string::from_str("Alice"), age: 30 };
    let banner: Banner = Banner { count: 12345 };
    var out: String = string::new(96);
    var err: error?;
    var started: i64;
    var finished: i64;

    var i: i64 = 0;
    while i < 16 {
        user.fmt(&mut out);
        banner.fmt(&mut out);
        out.truncate(0);
        i += 1;
    }

    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        user.fmt(&mut out);
        out.truncate(0);
        i += 1;
    }
    finished, err = time::now_ns();
    io::println("Display with an integer: ", (finished - started) / rounds, " ns");

    started, err = time::now_ns();
    i = 0;
    while i < rounds {
        banner.fmt(&mut out);
        out.truncate(0);
        i += 1;
    }
    finished, err = time::now_ns();
    io::println("Display literal run:    ", (finished - started) / rounds, " ns");

    user.fmt(&mut out);
    io::println(out.as_str());
}
