mod foo {
    mod bar {
        type MyType = (u8, u8);
        fn baz() {
        }
    }
};

fn main() {
    foo::bar::baz();
}
