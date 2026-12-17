use std::array;

fn main() {
    var signed: i8[] = array::new<i8>(1);
    assert(signed.push(-7));
    assert(signed.push(12));
    // Forces a width-aware growth/copy.
    var signed_copy: i8[] = signed.clone();
    var signed_value: i8;
    var err: error?;
    signed_value, err = signed_copy.get(0);
    assert(err == null);
    assert(signed_value == -7);
    assert(signed_copy.contains(-7));
    assert(signed_copy.insert(1, 3));
    signed_value, err = signed_copy.remove(1);
    assert(err == null);
    assert(signed_value == 3);
    signed_copy.free();
    signed.free();

    var unsigned: u32[] = array::new<u32>(1);
    assert(unsigned.push(4000000000));
    var unsigned_value: u32;
    unsigned_value, err = unsigned.pop();
    assert(err == null);
    assert(unsigned_value == 4000000000);
    unsigned.free();

    var fractions: f32[] = array::new<f32>(1);
    assert(fractions.push(-0.0));
    assert(fractions.contains(0.0));
    // IEEE equality, not bitwise equality.
    var fraction: f32;
    fraction, err = fractions.get(0);
    assert(err == null);
    assert(fraction == 0.0);
    fractions.free();

    var doubles: f64[] = array::new<f64>(1);
    assert(doubles.push(1.5));
    assert(1.5 in doubles);
    doubles.free();

    var flags: bool[] = array::new<bool>(1);
    assert(flags.push(true));
    var enabled: bool;
    enabled, err = flags.pop();
    assert(err == null);
    assert(enabled);
    flags.free();

    var letters: char[] = array::new<char>(1);
    assert(letters.push('P'));
    var letter: char;
    letter, err = letters.get(0);
    assert(err == null);
    assert(letter == 'P');
    letters.free();
}
