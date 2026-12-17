use std::{bincode, io, string};

@derive(Bincode)
type Item {
    id: u32,
    label: String,
    weight: f64,
    active: bool,
}

fn main() -> error? {
    var item: Item = Item {
        id: 42,
        label: string::from_str("orb"),
        weight: 12.5,
        active: true
    };
    let encoded: u8[] = item.to_bytes();
    io::println(encoded.len());

    var loaded: Item = Item {
        id: 0,
        label: string::new(0),
        weight: 0.0,
        active: false
    };
    let failure: error? = loaded.from_bytes(&encoded);
    if failure != null {
        ret failure
    }
    io::{
        println(loaded.id),
        println(loaded.label.as_str()),
        println(loaded.weight),
        println(loaded.active),
    }
    encoded.free();
}
