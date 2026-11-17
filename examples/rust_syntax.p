// Rust-style spellings that Protea lowers onto its static-dispatch model:
//
//   #[derive(PartialEq, Eq)]              field-wise `eq` method
//   &'static                              explicit lifetime annotation
//   <Form as UsernameWidget>::get(&form)  fully qualified method call
//   Form::get(&form)                      associated-function call
//   #[cfg(test)] / #[test]                functions compiled with --cfg test
//   From/Into                             trait methods and `.into()`
//
// `Box<dyn Trait>` is not available: Protea has no heap Box, generic type
// parameters, or vtables. Use `iface` plus `trait` static dispatch instead.

use std::io;

iface UsernameWidget {
    fn get(self: &Self) -> i64;
}

type Form { name: i64 }

trait Form: UsernameWidget {
    fn get(self: &Form) -> i64 { self.name }
}

fn borrowed(name: &'static str) -> &'static str { name }

iface FromI32 { fn from(value: i32) -> u8; }

trait u8: FromI32 {
    fn from(value: i32) -> u8 { value as u8 }
}

iface IntoU8 { fn into(self: i64) -> u8; }

trait i64: IntoU8 {
    fn into(self: i64) -> u8 { self as u8 }
}

#[derive(PartialEq, Eq)]
type Pair { left: i64, right: i64 }

#[cfg(test)]
fn test_helper() -> i64 { 40 }

#[test]
fn pair_equality() {
    let first: Pair = Pair { left: 1, right: 2 };
    let second: Pair = Pair { left: 1, right: 2 };
    if !first.eq(&second) {
        unreachable();
    }
}

fn main() {
    var form: Form = Form { name: 7 };

    // Instance, fully qualified, and associated spellings of the same method.
    let direct: i64 = form.get();
    let qualified: i64 = <Form as UsernameWidget>::get(&form);
    let associated: i64 = Form::get(&form);

    let text: &'static str = borrowed("static");
    let widened: u8 = u8::from(300_i32);
    let converted: u8 = 300_i64.into();

    let first: Pair = Pair { left: 1, right: 2 };
    let second: Pair = Pair { left: 1, right: 2 };
    let same: bool = first.eq(&second);

    io::println(direct, " ", qualified, " ", associated);
    io::println(text);
    io::println(widened, " ", converted, " ", same);
}
