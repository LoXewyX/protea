// Small software raster graphics for Linux.
//
// A `Canvas` is a flat, row-major buffer of RGB pixels stored in a u32 as
// `0xRRGGBB`. Coordinates start at the top-left corner, `x` grows to the right
// and `y` grows downwards. Every drawing primitive clips to the canvas, so a
// program can draw shapes that extend past an edge without checking first.
//
// `new` allocates the pixels from a private bump arena; the caller owns the
// canvas and must hand it back to `free`. A failed allocation returns a canvas
// with a null `pixels` pointer instead of trapping.
//
// Three ways to look at the result are built in: `save_ppm` writes a binary P6
// PPM image, `save_png` writes a valid PNG, and `present` paints the canvas in
// a truecolor terminal with half-block characters (one character cell covers
// two vertical pixels).
//
// For cheap antialiasing, render at twice the final size and hand the result to
// `downsample`, which box-filters factor x factor blocks into one pixel:
//
//       var large: Canvas = gfx::new(320, 200);
//       // ... draw into `large` ...
//       var small: Canvas = gfx::downsample(&large, 2);
//       gfx::save_png(&small, "final.png");
//
//   use std::gfx;
//
//   fn main() -> error? {
//       var canvas: Canvas = gfx::new(160, 100);
//       if !gfx::ready(&canvas) { ret error("canvas allocation failed"); }
//       gfx::clear(&mut canvas, gfx::rgb(10, 20, 40));
//       gfx::fill_circle(&mut canvas, 80, 50, 30, gfx::rgb(255, 120, 40));
//       gfx::save_ppm(&canvas, "circle.ppm");
//       gfx::present(&canvas);
//       gfx::free(&mut canvas);
//       ret null;
//   }
//
// The module has no libc or X11 dependency: it links only the arena allocator
// and the standard I/O syscalls, so it works on any Linux console or terminal.

use std::{arena, array, io, math};

use "gfx.asm" {
    fn gfx_pack_rgb(pixels: *u32, width: i64, target: *u8, offset: i64);
    fn gfx_downsample_2x_bulk(
        source: *u32,
        target: *u32,
        source_width: i64,
        target_width: i64,
        columns: i64,
        rows: i64);
    fn gfx_fill_words(target: *u32, count: i64, color: u32);
    fn gfx_scale_nearest(
        source: *u32,
        target: *u32,
        source_width: i64,
        source_height: i64,
        target_width: i64,
        target_height: i64);
    fn gfx_blit_shifted(
        target: *u32,
        source: *u32,
        width: i64,
        height: i64,
        offset_x: i64,
        offset_y: i64);
}

// An RGB image owned by a private arena.
pub type Canvas {
    pub { width: i64, height: i64, pixels: *u32, arena: *u8 },
}

// Largest supported side, which keeps `width * height * 4` well inside i64 and
// rejects an accidental absurd request before allocating.
const MAX_SIDE: i64 = 65535;

// --- Colors -----------------------------------------------------------------

// Pack three 0..255 channels into a canvas color. Out-of-range channels clamp.
pub fn rgb(r: i64, g: i64, b: i64) -> u32 {
    let {
        red: i64 = math::clamp(r, 0, 255),
        green: i64 = math::clamp(g, 0, 255),
        blue: i64 = math::clamp(b, 0, 255)
    };
    ((red as u32) << 16) | ((green as u32) << 8) | (blue as u32)
}

pub fn red(color: u32) -> i64 {
    (color >> 16 & 255) as i64
}

pub fn green(color: u32) -> i64 {
    (color >> 8 & 255) as i64
}

pub fn blue(color: u32) -> i64 {
    (color & 255) as i64
}

// Linear blend from `first` (weight 0) to `second` (weight 1). The weight
// clamps, so callers can pass unclamped interpolation parameters.
pub fn mix(first: u32, second: u32, weight: f64) -> u32 {
    let {
        t: f64 = math::clamp_f64(weight, 0.0, 1.0),
        r: f64 = (red(first) as f64) * (1.0 - t) + (red(second) as f64) * t,
        g: f64 = (green(first) as f64) * (1.0 - t) + (green(second) as f64) * t,
        b: f64 = (blue(first) as f64) * (1.0 - t) + (blue(second) as f64) * t
    };
    rgb(r as i64, g as i64, b as i64)
}

// --- Lifecycle --------------------------------------------------------------

// Allocate a `width` x `height` canvas filled with black. A width or height
// outside `1..=65535` yields an empty canvas whose `pixels` is null.
// Allocate canvas storage without touching the pixels. Callers must fill every
// pixel before exposing the canvas.
fn allocate_canvas(width: i64, height: i64) -> Canvas {
    if width <= 0 || height <= 0 || width > MAX_SIDE || height > MAX_SIDE {
        ret Canvas { width: 0, height: 0, pixels: null, arena: null }
    }
    let {bytes: i64 = width * height * 4, arena_pointer: *u8 = arena::new(bytes + 64)};
    if arena_pointer == null {
        ret Canvas { width: 0, height: 0, pixels: null, arena: null }
    }
    let raw: *u8 = arena::alloc(arena_pointer, bytes, 4);
    if raw == null {
        arena::free(arena_pointer);
        ret Canvas { width: 0, height: 0, pixels: null, arena: null };
    }
    ret Canvas {
        width: width,
        height: height,
        pixels: raw as *u32,
        arena: arena_pointer,
    };
}

pub fn new(width: i64, height: i64) -> Canvas {
    var canvas: Canvas = allocate_canvas(width, height);
    if ready(&canvas) {
        clear(&mut canvas, 0);
    }
    canvas
}

// Release the canvas storage and reset its fields. Calling this twice is safe;
// `pixels` is null after the first call and every primitive then no-ops.
pub fn free(canvas: &mut Canvas) {
    if canvas.arena != null {
        arena::free(canvas.arena);
    }
    canvas.arena = null;
    canvas.pixels = null;
    canvas.width = 0;
    canvas.height = 0;
}

// True when the canvas has storage to draw into.
pub fn ready(canvas: &Canvas) -> bool {
    canvas.pixels != null && canvas.width > 0 && canvas.height > 0
}

// Scale `source` to fill `target` with nearest-neighbor sampling. The two
// canvases must already be allocated; this is used to present a fixed logical
// resolution into a fullscreen window.
pub fn scale_nearest(source: &Canvas, target: &mut Canvas) {
    if source.pixels == null || target.pixels == null {
        ret
    }
    if source.width <= 0 || source.height <= 0 || target.width <= 0 || target.height <= 0 {
        ret
    }
    gfx::gfx_scale_nearest(source.pixels,
        target.pixels,
        source.width,
        source.height,
        target.width,
        target.height);
}

// Copy `source` into `target` shifted by (offset_x, offset_y), clipping at the
// destination edges. Both canvases must have the same size.
pub fn blit_shifted(target: &mut Canvas, source: &Canvas, offset_x: i64, offset_y: i64) {
    if !ready(target) || !ready(source) {
        ret
    }
    if target.width != source.width || target.height != source.height {
        ret
    }
    gfx::gfx_blit_shifted(target.pixels,
        source.pixels,
        target.width,
        target.height,
        offset_x,
        offset_y);
}

// --- Pixels -----------------------------------------------------------------

@unsafe
fn read_pixel(canvas: &Canvas, index: i64) -> u32 {
    canvas.pixels[index]
}

@unsafe
fn write_pixel(canvas: &mut Canvas, index: i64, color: u32) {
    canvas.pixels[index] = color;
}

// Read one pixel, or black when the coordinate is outside the canvas.
pub fn pixel(canvas: &Canvas, x: i64, y: i64) -> u32 {
    if !ready(canvas) || x < 0 || y < 0 || x >= canvas.width || y >= canvas.height {
        ret 0
    }
    read_pixel(canvas, y * canvas.width + x)
}

// Paint one pixel. Out-of-range coordinates are ignored.
pub fn plot(canvas: &mut Canvas, x: i64, y: i64, color: u32) {
    if !ready(canvas) || x < 0 || y < 0 || x >= canvas.width || y >= canvas.height {
        ret
    }
    write_pixel(canvas, y * canvas.width + x, color);
}

// Paint one pixel with `alpha` (0..255) coverage over the existing color.
pub fn blend(canvas: &mut Canvas, x: i64, y: i64, color: u32, alpha: i64) {
    if !ready(canvas) || x < 0 || y < 0 || x >= canvas.width || y >= canvas.height {
        ret
    }
    let coverage: u32 = math::clamp(alpha, 0, 255) as u32;
    if coverage == 0 {
        ret
    }
    let {
        index: i64 = y * canvas.width + x,
        below: u32 = read_pixel(canvas, index),
        inverse: u32 = 255 - coverage,
        r: u32 = (((red(color) as u32) * coverage + (red(below) as u32) * inverse) / 255) as u32,
        g: u32 = (((green(color) as u32) * coverage + (green(below) as u32) * inverse) / 255) as u32,
        b: u32 = (((blue(color) as u32) * coverage + (blue(below) as u32) * inverse) / 255) as u32
    };
    write_pixel(canvas, index, rgb(r as i64, g as i64, b as i64));
}

// Fill the whole canvas.
pub fn clear(canvas: &mut Canvas, color: u32) {
    if !ready(canvas) {
        ret
    }
    let count: i64 = canvas.width * canvas.height;
    gfx::gfx_fill_words(canvas.pixels, count, color);
}

// --- Shapes -----------------------------------------------------------------

// Fill an axis-aligned rectangle. Negative widths and heights are normalized.
pub fn fill_rect(canvas: &mut Canvas, x: i64, y: i64, width: i64, height: i64, color: u32) {
    if !ready(canvas) || width == 0 || height == 0 {
        ret
    }
    let {
        left: i64 = if width < 0 { x + width } else { x },
        top: i64 = if height < 0 { y + height } else { y },
        right: i64 = left + math::abs(width),
        bottom: i64 = top + math::abs(height),
        start_y: i64 = math::max(top, 0),
        end_y: i64 = math::min(bottom, canvas.height),
        start_x: i64 = math::max(left, 0),
        end_x: i64 = math::min(right, canvas.width)
    };
    if start_x >= end_x || start_y >= end_y {
        ret
    }
    let row_pixels: i64 = end_x - start_x;
    var row: i64 = start_y;
    while row < end_y {
        let base: i64 = row * canvas.width + start_x;
        if row_pixels >= 8 {
            gfx::gfx_fill_words(&raw canvas.pixels[base], row_pixels, color);
        } else {
            var column: i64 = 0;
            while column < row_pixels {
                write_pixel(canvas, base + column, color);
                column += 1;
            }
        }
        row += 1;
    }
}

// Draw a one-pixel rectangle outline. Coordinates are clamped to the canvas.
pub fn rect(canvas: &mut Canvas, x: i64, y: i64, width: i64, height: i64, color: u32) {
    if width == 0 || height == 0 {
        ret
    }
    let {
        left: i64 = if width < 0 { x + width } else { x },
        top: i64 = if height < 0 { y + height } else { y },
        right: i64 = left + math::abs(width) - 1,
        bottom: i64 = top + math::abs(height) - 1
    };
    line(canvas, left, top, right, top, color);
    line(canvas, left, bottom, right, bottom, color);
    line(canvas, left, top, left, bottom, color);
    line(canvas, right, top, right, bottom, color);
}

// Draw a line with Bresenham's integer algorithm, clipping every pixel.
pub fn line(canvas: &mut Canvas, x0: i64, y0: i64, x1: i64, y1: i64, color: u32) {
    if !ready(canvas) {
        ret
    }
    var {x: i64 = x0, y: i64 = y0};
    let {
        dx: i64 = math::abs(x1 - x0),
        dy: i64 = -math::abs(y1 - y0),
        step_x: i64 = if x0 < x1 { 1 } else { -1 },
        step_y: i64 = if y0 < y1 { 1 } else { -1 }
    };
    var error: i64 = dx + dy;
    while true {
        plot(canvas, x, y, color);
        if x == x1 && y == y1 {
            break
        }
        let doubled: i64 = error * 2;
        if doubled >= dy {
            error += dy;
            x += step_x;
        }
        if doubled <= dx {
            error += dx;
            y += step_y;
        }
    }
}

// Draw a filled circle using one horizontal span per row.
pub fn fill_circle(canvas: &mut Canvas, center_x: i64, center_y: i64, radius: i64, color: u32) {
    if !ready(canvas) || radius < 0 {
        ret
    }
    let squared: i64 = radius * radius;
    var offset_y: i64 = -radius;
    while offset_y <= radius {
        let {
            half: i64 = math::isqrt(squared - offset_y * offset_y),
            row: i64 = center_y + offset_y
        };
        if row >= 0 && row < canvas.height {
            let {
                start_x: i64 = math::max(center_x - half, 0),
                end_x: i64 = math::min(center_x + half, canvas.width - 1)
            };
            var x: i64 = start_x;
            while x <= end_x {
                write_pixel(canvas, row * canvas.width + x, color);
                x += 1;
            }
        }
        offset_y += 1;
    }
}

// Draw a one-pixel circle outline using the midpoint algorithm.
pub fn circle(canvas: &mut Canvas, center_x: i64, center_y: i64, radius: i64, color: u32) {
    if !ready(canvas) || radius < 0 {
        ret
    }
    var {x: i64 = radius, y: i64 = 0, error: i64 = 1 - radius};
    while x >= y {
        plot(canvas, center_x + x, center_y + y, color);
        plot(canvas, center_x + y, center_y + x, color);
        plot(canvas, center_x - y, center_y + x, color);
        plot(canvas, center_x - x, center_y + y, color);
        plot(canvas, center_x - x, center_y - y, color);
        plot(canvas, center_x - y, center_y - x, color);
        plot(canvas, center_x + y, center_y - x, color);
        plot(canvas, center_x + x, center_y - y, color);
        y += 1;
        if error < 0 {
            error += 2 * y + 1
        } else {
            x -= 1;
            error += 2 * (y - x) + 1;
        }
    }
}

// Average one source block. Decoding the packed color inline keeps the hot
// loop free of per-channel helper calls.
@unsafe
fn average_block(source: &Canvas, start_x: i64, end_x: i64, start_y: i64, end_y: i64) -> u32 {
    let {pixels: *u32 = source.pixels, width: i64 = source.width};
    var {sum_red: i64 = 0, sum_green: i64 = 0, sum_blue: i64 = 0, row: i64 = start_y};
    while row < end_y {
        let base: i64 = row * width;
        var column: i64 = start_x;
        while column < end_x {
            let color: u32 = pixels[base + column];
            sum_red += (color >> 16 & 255) as i64;
            sum_green += (color >> 8 & 255) as i64;
            sum_blue += (color & 255) as i64;
            column += 1;
        }
        row += 1;
    }
    let {count: i64 = (end_x - start_x) * (end_y - start_y), half: i64 = count / 2};
    ((((sum_red + half) / count) as u32) << 16) | ((((sum_green + half) / count) as u32) << 8) | (((sum_blue + half) / count) as u32)
}

// Filter one output row. Averaging and storing inline keeps the hot 2x2 path
// free of per-block helper calls; only partial edge blocks take the generic
// path.
@unsafe
fn downsample_row(source: &Canvas, target: &mut Canvas, y: i64, width: i64, factor: i64) {
    let start_y: i64 = y * factor;
    var end_y: i64 = start_y + factor;
    if end_y > source.height {
        end_y = source.height
    }
    let {target_base: i64 = y * width, source_width: i64 = source.width};
    var x: i64 = 0;
    while x < width {
        let start_x: i64 = x * factor;
        var end_x: i64 = start_x + factor;
        if end_x > source.width {
            end_x = source.width
        }
        if factor == 2 && end_x - start_x == 2 && end_y - start_y == 2 {
            let {
                index: i64 = start_y * source_width + start_x,
                first: u32 = source.pixels[index],
                second: u32 = source.pixels[index + 1],
                third: u32 = source.pixels[index + source_width],
                fourth: u32 = source.pixels[index + source_width + 1],
                sum_red: i64 = (first >> 16 & 255) as i64 + (second >> 16 & 255) as i64 + (third >> 16 & 255) as i64 + (fourth >> 16 & 255) as i64,
                sum_green: i64 = (first >> 8 & 255) as i64 + (second >> 8 & 255) as i64 + (third >> 8 & 255) as i64 + (fourth >> 8 & 255) as i64,
                sum_blue: i64 = (first & 255) as i64 + (second & 255) as i64 + (third & 255) as i64 + (fourth & 255) as i64
            };
            target.pixels[target_base + x] = (((sum_red + 2 >> 2) as u32) << 16) | (((sum_green + 2 >> 2) as u32) << 8) | ((sum_blue + 2 >> 2) as u32);
        } else {
            target.pixels[target_base + x] = average_block(source, start_x, end_x, start_y, end_y)
        }
        x += 1;
    }
}

// Filter a 2x2 supersampled canvas. Rows and columns are hoisted out of the
// inner loop, so a full block costs four loads and a store with no per-pixel
// bounds math. The right column and the bottom row fall back to the generic
// path, which averages partial blocks.
@unsafe
fn downsample_2x(source: &Canvas, target: &mut Canvas, width: i64, height: i64) {
    let {
        pixels: *u32 = source.pixels,
        target_pixels: *u32 = target.pixels,
        source_width: i64 = source.width,
        full_columns: i64 = source_width / 2,
        full_rows: i64 = source.height / 2,
        vector_columns: i64 = full_columns & -4
    };
    if vector_columns > 0 && full_rows > 0 {
        gfx::gfx_downsample_2x_bulk(pixels,
            target_pixels,
            source_width,
            width,
            vector_columns,
            full_rows);
    }
    var y: i64 = 0;
    while y < full_rows {
        let {
            top_index: i64 = y * 2 * source_width,
            bottom_index: i64 = top_index + source_width,
            target_base: i64 = y * width
        };
        var {
            x: i64 = vector_columns,
            source_index: i64 = top_index + vector_columns * 2,
            lower_index: i64 = bottom_index + vector_columns * 2,
            target_index: i64 = target_base + vector_columns
        };
        while x < full_columns {
            let {
                first: u32 = pixels[source_index],
                second: u32 = pixels[source_index + 1],
                third: u32 = pixels[lower_index],
                fourth: u32 = pixels[lower_index + 1],
                sum_red: i64 = (first >> 16 & 255) as i64 + (second >> 16 & 255) as i64 + (third >> 16 & 255) as i64 + (fourth >> 16 & 255) as i64,
                sum_green: i64 = (first >> 8 & 255) as i64 + (second >> 8 & 255) as i64 + (third >> 8 & 255) as i64 + (fourth >> 8 & 255) as i64,
                sum_blue: i64 = (first & 255) as i64 + (second & 255) as i64 + (third & 255) as i64 + (fourth & 255) as i64
            };
            target_pixels[target_index] = (((sum_red + 2 >> 2) as u32) << 16) | (((sum_green + 2 >> 2) as u32) << 8) | ((sum_blue + 2 >> 2) as u32);
            source_index += 2;
            lower_index += 2;
            target_index += 1;
            x += 1;
        }
        while x < width {
            target_pixels[target_base + x] = average_block(source,
                x * 2,
                source_width,
                y * 2,
                y * 2 + 2);
            x += 1;
        }
        y += 1;
    }
    while y < height {
        downsample_row(source, target, y, width, 2);
        y += 1;
    }
}

// Box-filter the canvas into a smaller one by averaging every `factor` x
// `factor` block. This is a simple supersampling pass: draw at `factor` times
// the target size, then reduce. The source is left untouched and the returned
// canvas has its own storage, so the caller frees both. A factor of 1 copies
// the image; an empty source or a factor below 1 returns an empty canvas.
pub fn downsample(source: &Canvas, factor: i64) -> Canvas {
    if !ready(source) || factor < 1 {
        ret Canvas { width: 0, height: 0, pixels: null, arena: null }
    }
    let {
        width: i64 = (source.width + factor - 1) / factor,
        height: i64 = (source.height + factor - 1) / factor
    };
    // Every target pixel is written below, so skip the zero fill that `new`
    // would perform over the whole destination.
    var target: Canvas = allocate_canvas(width, height);
    if !ready(&target) {
        ret target
    }
    if factor == 2 {
        downsample_2x(source, &mut target, width, height);
        ret target;
    }
    var y: i64 = 0;
    while y < height {
        downsample_row(source, &mut target, y, width, factor);
        y += 1;
    }
    target
}

// Fill the canvas with a vertical gradient from `top` to `bottom`.
pub fn gradient(canvas: &mut Canvas, top: u32, bottom: u32) {
    if !ready(canvas) {
        ret
    }
    let last_row: i64 = canvas.height - 1;
    var row: i64 = 0;
    while row < canvas.height {
        let {
            t: f64 = if last_row == 0 { 0.0 } else { (row as f64) / (last_row as f64) },
            color: u32 = mix(top, bottom, t)
        };
        fill_rect(canvas, 0, row, canvas.width, 1, color);
        row += 1;
    }
}

// --- Output -----------------------------------------------------------------

fn push_byte(out: &mut u8[], value: u8) {
    if !out.push(value) {
        // Out of memory: the buffer stops growing and the caller's write
        // reports a shorter length instead of trapping.
        ret
    }
}

fn push_uint(out: &mut u8[], value: i64) {
    if value == 0 {
        push_byte(out, 48);
        ret;
    }
    var divisor: i64 = 1;
    while divisor <= value / 10 {
        divisor *= 10;
    }
    var rest: i64 = value;
    while divisor > 0 {
        push_byte(out, (48 + rest / divisor) as u8);
        rest %= divisor;
        divisor /= 10;
    }
}

// Pack one canvas row into three bytes per pixel. The row loop calls this once
// so the conversion is not a call per pixel. The native routine stores one
// 32-bit word per pixel, so `target` must have three extra bytes of padding
// after the last pixel.
@unsafe
fn pack_row_rgb(source: &Canvas, row: i64, target: *u8, offset: i64) {
    let pixels: *u32 = (source.pixels as i64 + row * source.width * 4) as *u32;
    gfx::gfx_pack_rgb(pixels, source.width, target, offset);
}

// Write a binary P6 PPM image. The buffer is allocated at its exact final size
// and filled through a raw pointer, so a pixel costs three stores instead of
// three bounds-checked pushes. Returns the number of bytes written, or a system
// error when the path cannot be created.
pub fn save_ppm(canvas: &Canvas, path: &str) -> (i64, error?) {
    if !ready(canvas) {
        ret 0, error("gfx: canvas is not allocated")
    }
    var header: u8[] = array::new<u8>(32);
    push_byte(&mut header, 80);
    // P
    push_byte(&mut header, 54);
    // 6
    push_byte(&mut header, 10);
    push_uint(&mut header, canvas.width);
    push_byte(&mut header, 32);
    push_uint(&mut header, canvas.height);
    push_byte(&mut header, 10);
    push_byte(&mut header, 50);
    // 2
    push_byte(&mut header, 53);
    // 5
    push_byte(&mut header, 53);
    // 5
    push_byte(&mut header, 10);
    let header_length: i64 = header.len();

    let row_bytes: i64 = canvas.width * 3;
    var out: u8[] = array::new<u8>(header_length + row_bytes * canvas.height);
    array::append_bytes_u8(out, &raw header[0], header_length);
    header.free();

    // Pack one row into a small reusable buffer, then append it in one block,
    // so the image is written once instead of zero-filled and patched.
    var {row_buffer: u8[] = array::new<u8>(row_bytes + 4), index: i64 = 0};
    while index < row_bytes {
        row_buffer.push(0);
        index += 1;
    }
    let base: *u8 = &raw row_buffer[0];
    var row: i64 = 0;
    while row < canvas.height {
        pack_row_rgb(canvas, row, base, 0);
        array::append_bytes_u8(out, base, row_bytes);
        row += 1;
    }
    row_buffer.free();

    var {written: i64 = 0, failure: error? = null};
    written, failure = io::write_file_slice(path, as_slice(&out));
    out.free();
    written, failure
}

fn push_u32_be(out: &mut u8[], value: i64) {
    push_byte(out, (value >> 24 & 255) as u8);
    push_byte(out, (value >> 16 & 255) as u8);
    push_byte(out, (value >> 8 & 255) as u8);
    push_byte(out, (value & 255) as u8);
}

@inline
@unsafe
fn crc_step(value: i64, byte: u8, table: *i64) -> i64 {
    value >> 8 ^ table[((value ^ (byte as i64)) & 255)]
}

// Slicing-by-8 CRC-32. `tables` holds eight consecutive 256-entry tables; the
// first is the classic reflected table. Eight input bytes collapse to eight
// lookups and XORs instead of eight dependent table steps.
fn crc32_bytes(value: i64, data: *u8, length: i64, tables: *i64) -> i64 {
    var {crc: i64 = value, index: i64 = 0};
    while index + 8 <= length {
        let pointer: *u32 = (data as i64 + index) as *u32;
        crc ^= (pointer[0] as i64);
        let {
            first: i64 = tables[7 * 256 + (crc & 255)],
            second: i64 = tables[6 * 256 + (crc >> 8 & 255)],
            third: i64 = tables[5 * 256 + (crc >> 16 & 255)],
            fourth: i64 = tables[4 * 256 + (crc >> 24 & 255)]
        };
        crc = first ^ second ^ third ^ fourth ^ tables[3 * 256 + (data[index + 4] as i64)] ^ tables[2 * 256 + (data[index + 5] as i64)] ^ tables[1 * 256 + (data[index + 6] as i64)] ^ tables[data[index + 7] as i64];
        index += 8;
    }
    while index < length {
        crc = crc >> 8 ^ tables[((crc ^ (data[index] as i64)) & 255)];
        index += 1;
    }
    crc
}

// Append a PNG chunk. The CRC covers the four type bytes and the body; the body
// is copied in one block instead of one push per byte.
fn push_chunk(out: &mut u8[], table: *i64, kind: i64, body: &u8[]) {
    push_u32_be(out, len(*body));
    var {crc: i64 = 0xFFFFFFFF, letter: i64 = 24};
    while letter >= 0 {
        let byte: u8 = (kind >> letter & 255) as u8;
        crc = crc_step(crc, byte, table);
        push_byte(out, byte);
        letter -= 8;
    }
    if len(*body) > 0 {
        crc = crc32_bytes(crc, &raw (*body)[0], len(*body), table)
    }
    if len(*body) > 0 {
        array::append_bytes_u8(*out, &raw (*body)[0], len(*body));
    }
    push_u32_be(out, crc ^ 0xFFFFFFFF);
}

fn adler32(data: &u8[]) -> i64 {
    let modulus: i64 = 65521;
    // 5552 is the largest block whose sums stay below 2^32, so the modulus is
    // only reduced once per block instead of once per byte.
    let {nmax: i64 = 5552, total: i64 = len(*data)};
    var {low: i64 = 1, high: i64 = 0, index: i64 = 0};
    while index < total {
        var end: i64 = index + nmax;
        if end > total {
            end = total
        }
        while index < end {
            low += (*data)[index] as i64;
            high += low;
            index += 1;
        }
        low %= modulus;
        high %= modulus;
    }
    high << 16 | low
}

// Write a PNG image (8-bit RGB, no interlacing). The pixel data uses stored
// deflate blocks, so the file is valid and lossless but not compressed; it is
// typically a few hundred bytes larger than the PPM. Scanlines and the zlib
// stream are built once at their exact size and copied in blocks. Returns the
// number of bytes written, or a system error when the path cannot be created.
pub fn save_png(canvas: &Canvas, path: &str) -> (i64, error?) {
    if !ready(canvas) {
        ret 0, error("gfx: canvas is not allocated")
    }
    let {stride: i64 = canvas.width * 3 + 1, scanline_bytes: i64 = stride * canvas.height};
    var scanlines: u8[] = array::new<u8>(scanline_bytes);
    // The filter byte stays zero from the initial fill; only the packed RGB
    // bytes are rewritten per row before the single append.
    var {row_buffer: u8[] = array::new<u8>(stride + 4), index: i64 = 0};
    while index < stride {
        row_buffer.push(0);
        index += 1;
    }
    let row_base: *u8 = &raw row_buffer[0];
    var row: i64 = 0;
    while row < canvas.height {
        pack_row_rgb(canvas, row, row_base, 1);
        array::append_bytes_u8(scanlines, row_base, stride);
        row += 1;
    }
    row_buffer.free();

    let scanline_base: *u8 = &raw scanlines[0];

    let block_count: i64 = (scanline_bytes + 65534) / 65535;
    var compressed: u8[] = array::new<u8>(2 + block_count * 5 + scanline_bytes + 4);
    push_byte(&mut compressed, 0x78);
    // CMF: deflate, 32 KiB window
    push_byte(&mut compressed, 0x01);
    // FLG: fastest, check bits valid
    var offset: i64 = 0;
    while offset < scanline_bytes {
        let {
            chunk: i64 = math::min(65535, scanline_bytes - offset),
            last: bool = offset + chunk >= scanline_bytes,
            inverse: i64 = chunk ^ 65535
        };
        var block_header: u8[] = array::new<u8>(5);
        block_header.{
            push(if last { 1 } else { 0 } as u8),
            push((chunk & 255) as u8),
            push((chunk >> 8 & 255) as u8),
            push((inverse & 255) as u8),
            push((inverse >> 8 & 255) as u8),
        }
        array::append_bytes_u8(compressed, &raw block_header[0], 5);
        block_header.free();
        let source: *u8 = (scanline_base as i64 + offset) as *u8;
        array::append_bytes_u8(compressed, source, chunk);
        offset += chunk;
    }
    push_u32_be(&mut compressed, adler32(&scanlines));
    let compressed_length: i64 = compressed.len();
    scanlines.free();

    var header: u8[] = array::new<u8>(13);
    push_u32_be(&mut header, canvas.width);
    push_u32_be(&mut header, canvas.height);
    push_byte(&mut header, 8);
    // bit depth
    push_byte(&mut header, 2);
    // color type: RGB
    push_byte(&mut header, 0);
    // compression: deflate
    push_byte(&mut header, 0);
    // filter method: adaptive
    push_byte(&mut header, 0);
    // interlace: none

    var table: i64[2048];
    var table_index: i64 = 0;
    while table_index < 256 {
        var {table_value: i64 = table_index, table_bit: i64 = 0};
        while table_bit < 8 {
            let table_odd: bool = table_value & 1 != 0;
            if table_odd {
                table_value = table_value >> 1 ^ 0xEDB88320
            } else {
                table_value >>= 1
            }
            table_bit += 1;
        }
        table[table_index] = table_value;
        table_index += 1;
    }
    var slice: i64 = 1;
    while slice < 8 {
        table_index = 0;
        while table_index < 256 {
            let previous: i64 = table[(slice - 1) * 256 + table_index];
            table[slice * 256 + table_index] = previous >> 8 ^ table[previous & 255];
            table_index += 1;
        }
        slice += 1;
    }
    let table_pointer: *i64 = &raw table[0];
    var {empty: u8[] = array::new<u8>(1), out: u8[] = array::new<u8>(compressed_length + 96)};
    push_byte(&mut out, 137);
    push_byte(&mut out, 80);
    push_byte(&mut out, 78);
    push_byte(&mut out, 71);
    push_byte(&mut out, 13);
    push_byte(&mut out, 10);
    push_byte(&mut out, 26);
    push_byte(&mut out, 10);
    push_chunk(&mut out, table_pointer, 0x49484452, &header);
    // IHDR
    push_chunk(&mut out, table_pointer, 0x49444154, &compressed);
    // IDAT
    push_chunk(&mut out, table_pointer, 0x49454E44, &empty);
    // IEND
    header.free();
    compressed.free();
    empty.free();

    var {written: i64 = 0, failure: error? = null};
    written, failure = io::write_file_slice(path, as_slice(&out));
    out.free();
    written, failure
}

// Append one 0..255 channel as decimal. Present calls this three times per
// color change, so avoid the generic digit-count loop and its divisions.
fn push_channel(out: &mut u8[], value: i64) {
    if value >= 100 {
        push_byte(out, (48 + value / 100) as u8);
        let rest: i64 = value % 100;
        push_byte(out, (48 + rest / 10) as u8);
        push_byte(out, (48 + rest % 10) as u8);
    } else if value >= 10 {
        push_byte(out, (48 + value / 10) as u8);
        push_byte(out, (48 + value % 10) as u8);
    } else {
        push_byte(out, (48 + value) as u8);
    }
}

fn append_escape(out: &mut u8[], color: u32, background: bool) {
    // ESC [ 38;2;R;G;Bm     (foreground)
    // ESC [ 48;2;R;G;Bm     (background)
    let selector: u8 = if background { 52 } else { 51 } as u8;
    push_byte(out, 27);
    push_byte(out, 91);
    push_byte(out, selector);
    push_byte(out, 56);
    push_byte(out, 59);
    push_byte(out, 50);
    push_byte(out, 59);
    push_channel(out, red(color));
    push_byte(out, 59);
    push_channel(out, green(color));
    push_byte(out, 59);
    push_channel(out, blue(color));
    push_byte(out, 109);
}

// Paint the canvas on the terminal with truecolor escapes, two pixel rows per
// character row. The image is clipped to its own size; the terminal may still
// wrap it, so render a narrow canvas for small windows.
//
// Escape sequences are only emitted when the color changes. Cells whose top and
// bottom pixels match use a full block and need one sequence instead of two, so
// flat regions cost a single color change and one glyph each.
pub fn present(canvas: &Canvas) -> (i64, error?) {
    if !ready(canvas) {
        ret 0, error("gfx: canvas is not allocated")
    }
    let {
        pixels: *u32 = canvas.pixels,
        width: i64 = canvas.width,
        height: i64 = canvas.height,
        rows: i64 = (height + 1) / 2
    };
    // Worst case per cell: two 19-byte SGR sequences and the 3-byte block
    // glyph; the array still grows if the estimate is short.
    var {out: u8[] = array::new<u8>(rows * width * 48 + 64), row: i64 = 0};
    while row < rows {
        let {
            top_row: i64 = row * 2,
            bottom_row: i64 = top_row + 1,
            top_base: i64 = top_row * width,
            bottom_base: i64 = bottom_row * width
        };
        var {last_foreground: i64 = -1, last_background: i64 = -1, column: i64 = 0};
        while column < width {
            let top: u32 = pixels[top_base + column];
            var bottom: u32 = 0;
            if bottom_row < height {
                bottom = pixels[bottom_base + column]
            }
            if top == bottom {
                if last_foreground != (top as i64) {
                    append_escape(&mut out, top, false);
                    last_foreground = top as i64;
                }
                // U+2588 FULL BLOCK: the background color does not matter.
                push_byte(&mut out, 226);
                push_byte(&mut out, 150);
                push_byte(&mut out, 136);
            } else {
                if last_foreground != (top as i64) {
                    append_escape(&mut out, top, false);
                    last_foreground = top as i64;
                }
                if last_background != (bottom as i64) {
                    append_escape(&mut out, bottom, true);
                    last_background = bottom as i64;
                }
                // U+2580 UPPER HALF BLOCK
                push_byte(&mut out, 226);
                push_byte(&mut out, 150);
                push_byte(&mut out, 128);
            }
            column += 1;
        }
        push_byte(&mut out, 27);
        push_byte(&mut out, 91);
        push_byte(&mut out, 48);
        push_byte(&mut out, 109);
        push_byte(&mut out, 10);
        row += 1;
    }
    var {written: i64 = 0, failure: error? = null};
    written, failure = io::write_all(as_slice(&out));
    out.free();
    written, failure
}
