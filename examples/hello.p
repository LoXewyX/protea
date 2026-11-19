use std::io;
use "modules/point.p"::{
    Point
};

fn main() {
    var point: Point = Point { x: 3, y: 4 };
    io::println(point);
    point.translate(1, 1);
    io::println(point);
    ret;
}
