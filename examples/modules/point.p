pub type distance = i64;

pub type Point {
    pub x: distance,
    pub y: distance,
}

pub iface Magnitude {
    fn squared_length(self: &Self) -> distance;
}

pub class Point: Magnitude {
    pub fn squared_length(self: &Point) -> distance {
        self.x * self.x + self.y * self.y
    }
}

pub class Point {
    pub fn translate(self: &mut Point, dx: distance, dy: distance) {
        self.x = self.x + dx;
        self.y = self.y + dy;
    }
}
