use std::math;

fn main() {
    let squared: i64 = math::square(12);
    #[unused] let smaller: i64 = math::min(squared, 100);
}
