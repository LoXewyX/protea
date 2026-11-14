// Exported API: the module's importer can call this as math::parse.
fn parse_sign(value: i64) -> i64 {
    if value < 0 { ret -1; }
    if value > 0 { ret 1; }
    ret 0;
}

pub fn parse(value: i64) -> i64 {
    parse_sign(value) * value
}
