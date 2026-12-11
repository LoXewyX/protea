use "c_float.s" {
    extern "C" fn c_scale(value: f64, factor: f64) -> f64;
}

@unsafe
fn main() {
    let result: f64 = c_float::c_scale(1.5, 2.0);
    std::io::println(result);
}
