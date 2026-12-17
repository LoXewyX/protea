use std::io;

iface UsernameWidget {
    fn get(self: &Self) -> i64;
}

type Form { name: i64 }

class Form: UsernameWidget {
    fn get(self: &Form) -> i64 {
        self.name
    }
}

fn borrowed(name: &'static str) -> &'static str {
    name
}

iface FromI32 { fn from(value: i32) -> u8; }

class u8: FromI32 {
    fn from(value: i32) -> u8 {
        value as u8
    }
}

iface IntoU8 { fn into(self: i64) -> u8; }

class i64: IntoU8 {
    fn into(self: i64) -> u8 {
        self as u8
    }
}

@derive(PartialEq, Eq)
type Pair { left: i64, right: i64 }

@cfg(test)
fn test_helper() -> i64 {
    40
}

@test
fn pair_equality() {
    let {first: Pair = Pair { left: 1, right: 2 }, second: Pair = Pair { left: 1, right: 2 }};
    if !first.eq(&second) {
        unreachable();
    }
}

mod MyMod {
    fn print() {
        io::println("Hello from MyMod");
    }
}

fn main() {
    var form: Form = Form { name: 7 };

    // Instance, fully qualified, and associated spellings of the same method.
    let {
        direct: i64 = form.get(),
        qualified: i64 = <Form as UsernameWidget>::get(&form),
        associated: i64 = Form::get(&form)
    };

    let text: &'static str = borrowed("static");
    let {widened: u8 = u8::from(300_i32), converted: u8 = 300_i64.into()};

    let {
        first: Pair = Pair { left: 1, right: 2 },
        second: Pair = Pair { left: 1, right: 2 },
        same: bool = first.eq(&second)
    };

    io::{
        println(direct, " ", qualified, " ", associated);
        println(text);
        println(widened, " ", converted, " ", same);
    }

    MyMod::print();
}
