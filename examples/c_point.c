struct Point {
    int x;
    double y;
};

int point_is_right_of_origin(const struct Point *point) {
    return point->x > 0 && point->y > 0.0;
}
