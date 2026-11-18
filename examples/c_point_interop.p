@repr(C)
type Point {
    x: i32,
    y: f64,
}

@unused
use "c_point.s" {
    extern "C" fn point_is_right_of_origin(point: *Point) -> i32;
}

fn main() {
    // C struct pointer signature is imported in the same module namespace.
}
