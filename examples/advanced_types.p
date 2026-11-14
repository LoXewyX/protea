use std::io;

type Point {
    x: i64,
    y: i64,
}

enum Axis {
    Horizontal,
    Vertical,
}

iface Magnitude {
    fn squared_length(self: &Self) -> i64;
}

trait Point: Magnitude {
    fn squared_length(self: &Point) -> i64 {
        self.x * self.x + self.y * self.y
    }
}

trait Point {
    fn translate(self: &mut Point, dx: i64, dy: i64) {
        self.x = self.x + dx;
        self.y = self.y + dy;
    }
}

fn apply(function: fn(i64) -> i64, value: i64) -> i64 {
    function(value)
}

fn increment(value: i64) -> i64 {
    value + 1
}

fn axis_code(axis: Axis) -> i64 {
    match axis {
        Axis::Horizontal => 0,
        Axis::Vertical => 1,
    }
}

fn main() {
    var point: Point = Point { x: 3, y: 4 };
    point.translate(2, -1);

    let length_squared: i64 = point.squared_length();
    let double: fn(i64) -> i64 = |value: i64| -> i64 { value * 2 };
    let doubled_x: i64 = apply(double, point.x);
    let next_y: i64 = apply(increment, point.y);
    let orientation: i64 = axis_code(Axis::Vertical);

    io::println("length squared: ", length_squared);
    io::println("doubled x: ", doubled_x);
    io::println("next y: ", next_y);
    io::println("axis code: ", orientation);
}
