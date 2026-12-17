use std::io;

type distance = i64;

type Point {
    pub x: distance,
    pub y: distance,
}

enum Axis {
    Horizontal,
    Vertical,
}

iface Magnitude {
    fn squared_length(self: &Self) -> distance;
}

class Point: Magnitude {
    fn squared_length(self: &Point) -> distance {
        self.x * self.x + self.y * self.y
    }
}

class Point {
    fn translate(self: &mut Point, dx: distance, dy: distance) {
        self.x += dx;
        self.y += dy;
    }
}

fn apply(function: fn(distance) -> distance, value: distance) -> distance {
    function(value)
}

fn increment(value: distance) -> distance {
    value + 1
}

fn axis_code(axis: Axis) -> distance {
    match axis {
        Axis::Horizontal => 0,
        Axis::Vertical => 1,
    }
}

fn main() {
    var point: Point = Point { x: 3, y: 4 };
    point.translate(2, -1);

    let {
        length_squared: distance = point.squared_length(),
        double: fn(distance) -> distance = |value: distance| -> distance { value * 2 },
        doubled_x: distance = apply(double, point.x),
        next_y: distance = apply(increment, point.y),
        orientation: distance = axis_code(Axis::Vertical)
    };

    io::{
        println("length squared: ", length_squared);
        println("doubled x: ", doubled_x);
        println("next y: ", next_y);
        println("axis code: ", orientation);
    }
}
