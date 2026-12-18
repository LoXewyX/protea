// 5x7 bitmap font used by text renderers.
//
// One glyph per ASCII code 32..126 plus eight extra HUD glyphs 128..135,
// seven rows of five bits, top row first. Bit 4 is the leftmost pixel.
// Lowercase letters reuse their uppercase glyph.

use "font.asm" {
    fn std_font_row(code: i64, row: i64) -> i64;
}

// Return the five-bit row mask for a glyph and row (0..6), or 0 outside the table.
pub fn row(code: i64, index: i64) -> i64 {
    unsafe {
        ret font::std_font_row(code, index);
    }
}
