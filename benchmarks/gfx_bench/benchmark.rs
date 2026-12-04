// Rust counterpart of benchmark.p: the same Mandelbrot render, 2x box
// downsample, PNG writer, PPM writer, and ANSI presenter, so the timings
// compare the two languages on identical work.

use std::fs::File;
use std::io::Write;
use std::time::Instant;

const WIDTH: usize = 480;
const HEIGHT: usize = 300;
const MAX_ITERATIONS: u32 = 260;
const REPEATS: usize = 3;

fn rgb(r: i64, g: i64, b: i64) -> u32 {
    ((clamp(r) as u32) << 16) | ((clamp(g) as u32) << 8) | (clamp(b) as u32)
}

fn clamp(value: i64) -> i64 {
    value.max(0).min(255)
}

fn red(color: u32) -> i64 {
    ((color >> 16) & 255) as i64
}

fn green(color: u32) -> i64 {
    ((color >> 8) & 255) as i64
}

fn blue(color: u32) -> i64 {
    (color & 255) as i64
}

fn mix(first: u32, second: u32, weight: f64) -> u32 {
    let t = weight.max(0.0).min(1.0);
    let r = red(first) as f64 * (1.0 - t) + red(second) as f64 * t;
    let g = green(first) as f64 * (1.0 - t) + green(second) as f64 * t;
    let b = blue(first) as f64 * (1.0 - t) + blue(second) as f64 * t;
    rgb(r as i64, g as i64, b as i64)
}

fn palette(value: f64) -> u32 {
    let position = value - value.floor();
    let indigo = rgb(24, 10, 58);
    let blue = rgb(28, 92, 214);
    let cyan = rgb(72, 224, 232);
    let sand = rgb(255, 236, 176);
    let orange = rgb(255, 104, 28);
    if position < 0.2 {
        return mix(indigo, blue, position / 0.2);
    }
    if position < 0.4 {
        return mix(blue, cyan, (position - 0.2) / 0.2);
    }
    if position < 0.6 {
        return mix(cyan, sand, (position - 0.4) / 0.2);
    }
    if position < 0.8 {
        return mix(sand, orange, (position - 0.6) / 0.2);
    }
    mix(orange, indigo, (position - 0.8) / 0.2)
}

fn escape_time(real: f64, imaginary: f64, max_iterations: u32) -> f64 {
    let ln2 = 0.6931471805599453;
    let mut z_real: f64 = 0.0;
    let mut z_imaginary: f64 = 0.0;
    let mut iteration: u32 = 0;
    while iteration < max_iterations {
        let real_squared = z_real * z_real;
        let imaginary_squared = z_imaginary * z_imaginary;
        if real_squared + imaginary_squared > 4.0 {
            let magnitude = (real_squared + imaginary_squared).sqrt();
            let doubled = magnitude.ln() / ln2;
            return iteration as f64 + 1.0 - doubled.ln() / ln2;
        }
        let next_real = real_squared - imaginary_squared + real;
        z_imaginary = 2.0 * z_real * z_imaginary + imaginary;
        z_real = next_real;
        iteration += 1;
    }
    -1.0
}

fn render(width: usize, height: usize) -> Vec<u32> {
    let mut pixels = vec![0u32; width * height];
    let real_min = -2.1;
    let real_max = 0.9;
    let imaginary_span = (real_max - real_min) * height as f64 / width as f64;
    let imaginary_min = -imaginary_span / 2.0;
    let real_step = (real_max - real_min) / (width - 1) as f64;
    let imaginary_step = imaginary_span / (height - 1) as f64;
    for y in 0..height {
        let imaginary = imaginary_min + imaginary_step * y as f64;
        for x in 0..width {
            let real = real_min + real_step * x as f64;
            let smooth = escape_time(real, imaginary, MAX_ITERATIONS);
            pixels[y * width + x] = if smooth < 0.0 {
                0
            } else {
                palette(smooth / 12.0)
            };
        }
    }
    pixels
}

fn downsample(source: &[u32], width: usize, height: usize, factor: usize) -> Vec<u32> {
    let target_width = (width + factor - 1) / factor;
    let target_height = (height + factor - 1) / factor;
    let mut target = vec![0u32; target_width * target_height];
    for y in 0..target_height {
        let start_y = y * factor;
        let end_y = (start_y + factor).min(height);
        for x in 0..target_width {
            let start_x = x * factor;
            let end_x = (start_x + factor).min(width);
            let mut sum_red = 0i64;
            let mut sum_green = 0i64;
            let mut sum_blue = 0i64;
            let mut count = 0i64;
            for row in start_y..end_y {
                for column in start_x..end_x {
                    let color = source[row * width + column];
                    sum_red += red(color);
                    sum_green += green(color);
                    sum_blue += blue(color);
                    count += 1;
                }
            }
            let half = count / 2;
            target[y * target_width + x] = rgb(
                (sum_red + half) / count,
                (sum_green + half) / count,
                (sum_blue + half) / count,
            );
        }
    }
    target
}

fn push_u32_be(out: &mut Vec<u8>, value: u32) {
    out.push((value >> 24) as u8);
    out.push((value >> 16) as u8);
    out.push((value >> 8) as u8);
    out.push(value as u8);
}

fn crc_table() -> [u32; 256] {
    let mut table = [0u32; 256];
    for (index, entry) in table.iter_mut().enumerate() {
        let mut value = index as u32;
        for _ in 0..8 {
            if value & 1 != 0 {
                value = (value >> 1) ^ 0xEDB8_8320;
            } else {
                value >>= 1;
            }
        }
        *entry = value;
    }
    table
}

fn png_crc(value: u32, byte: u8, table: &[u32; 256]) -> u32 {
    (value >> 8) ^ table[((value ^ byte as u32) & 255) as usize]
}

fn push_chunk(out: &mut Vec<u8>, kind: [u8; 4], body: &[u8], table: &[u32; 256]) {
    push_u32_be(out, body.len() as u32);
    let mut crc = 0xFFFF_FFFFu32;
    for byte in kind {
        crc = png_crc(crc, byte, table);
        out.push(byte);
    }
    for &byte in body {
        crc = png_crc(crc, byte, table);
    }
    out.extend_from_slice(body);
    push_u32_be(out, crc ^ 0xFFFF_FFFF);
}

fn adler32(data: &[u8]) -> u32 {
    let modulus = 65521u32;
    let mut low = 1u32;
    let mut high = 0u32;
    for &byte in data {
        low += byte as u32;
        if low >= modulus {
            low -= modulus;
        }
        high += low;
        if high >= modulus {
            high -= modulus;
        }
    }
    (high << 16) | low
}

fn png_bytes(pixels: &[u32], width: usize, height: usize) -> Vec<u8> {
    let mut scanlines = Vec::with_capacity((width * 3 + 1) * height);
    for row in 0..height {
        scanlines.push(0);
        for column in 0..width {
            let color = pixels[row * width + column];
            scanlines.push(red(color) as u8);
            scanlines.push(green(color) as u8);
            scanlines.push(blue(color) as u8);
        }
    }
    let mut compressed = Vec::with_capacity(scanlines.len() + scanlines.len() / 65535 * 5 + 16);
    compressed.push(0x78);
    compressed.push(0x01);
    let mut offset = 0;
    while offset < scanlines.len() {
        let chunk = (scanlines.len() - offset).min(65535);
        let last = offset + chunk >= scanlines.len();
        compressed.push(if last { 1 } else { 0 });
        compressed.push((chunk & 255) as u8);
        compressed.push(((chunk >> 8) & 255) as u8);
        let inverse = chunk ^ 0xFFFF;
        compressed.push((inverse & 255) as u8);
        compressed.push(((inverse >> 8) & 255) as u8);
        compressed.extend_from_slice(&scanlines[offset..offset + chunk]);
        offset += chunk;
    }
    push_u32_be(&mut compressed, adler32(&scanlines));

    let mut out = Vec::with_capacity(compressed.len() + 96);
    out.extend_from_slice(&[137, 80, 78, 71, 13, 10, 26, 10]);
    let mut header = Vec::with_capacity(13);
    push_u32_be(&mut header, width as u32);
    push_u32_be(&mut header, height as u32);
    header.extend_from_slice(&[8, 2, 0, 0, 0]);
    let table = crc_table();
    push_chunk(&mut out, *b"IHDR", &header, &table);
    push_chunk(&mut out, *b"IDAT", &compressed, &table);
    push_chunk(&mut out, *b"IEND", &[], &table);
    out
}

fn ppm_bytes(pixels: &[u32], width: usize, height: usize) -> Vec<u8> {
    let mut out = format!("P6\n{} {}\n255\n", width, height).into_bytes();
    for &color in pixels {
        out.push(red(color) as u8);
        out.push(green(color) as u8);
        out.push(blue(color) as u8);
    }
    out
}

fn append_escape(out: &mut Vec<u8>, color: u32, background: bool) {
    let selector = if background { 48 } else { 38 };
    out.extend_from_slice(format!("\x1b[{};2;{};{};{}m", selector, red(color), green(color), blue(color)).as_bytes());
}

fn present_bytes(pixels: &[u32], width: usize, height: usize) -> Vec<u8> {
    let rows = (height + 1) / 2;
    let mut out = Vec::with_capacity(rows * width * 48 + 64);
    for row in 0..rows {
        let top_row = row * 2;
        let bottom_row = top_row + 1;
        let mut last_foreground: i64 = -1;
        let mut last_background: i64 = -1;
        for column in 0..width {
            let top = pixels[top_row * width + column];
            let bottom = if bottom_row < height {
                pixels[bottom_row * width + column]
            } else {
                0
            };
            if top == bottom {
                if last_foreground != top as i64 {
                    append_escape(&mut out, top, false);
                    last_foreground = top as i64;
                }
                out.extend_from_slice("\u{2588}".as_bytes());
            } else {
                if last_foreground != top as i64 {
                    append_escape(&mut out, top, false);
                    last_foreground = top as i64;
                }
                if last_background != bottom as i64 {
                    append_escape(&mut out, bottom, true);
                    last_background = bottom as i64;
                }
                out.extend_from_slice("\u{2580}".as_bytes());
            }
        }
        out.extend_from_slice(b"\x1b[0m\n");
    }
    out
}

fn main() {
    let mut render_best = u128::MAX;
    let mut pixels = Vec::new();
    for _ in 0..REPEATS {
        let start = Instant::now();
        pixels = render(WIDTH, HEIGHT);
        render_best = render_best.min(start.elapsed().as_micros());
    }

    let mut downsample_best = u128::MAX;
    let mut small = Vec::new();
    for _ in 0..REPEATS {
        let start = Instant::now();
        small = downsample(&pixels, WIDTH, HEIGHT, 2);
        downsample_best = downsample_best.min(start.elapsed().as_micros());
    }

    let mut png_best = u128::MAX;
    let mut png_len = 0;
    for _ in 0..REPEATS {
        let start = Instant::now();
        let bytes = png_bytes(&pixels, WIDTH, HEIGHT);
        png_best = png_best.min(start.elapsed().as_micros());
        png_len = bytes.len();
        File::create("bench.rs.png").and_then(|mut file| file.write_all(&bytes)).unwrap();
    }

    let mut ppm_best = u128::MAX;
    let mut ppm_len = 0;
    for _ in 0..REPEATS {
        let start = Instant::now();
        let bytes = ppm_bytes(&pixels, WIDTH, HEIGHT);
        ppm_best = ppm_best.min(start.elapsed().as_micros());
        ppm_len = bytes.len();
        File::create("bench.rs.ppm").and_then(|mut file| file.write_all(&bytes)).unwrap();
    }

    let mut present_best = u128::MAX;
    let mut ansi_len = 0;
    for _ in 0..REPEATS {
        let start = Instant::now();
        let bytes = present_bytes(&pixels, WIDTH, HEIGHT);
        let mut stdout = std::io::stdout().lock();
        stdout.write_all(&bytes).unwrap();
        present_best = present_best.min(start.elapsed().as_micros());
        ansi_len = bytes.len();
    }

    let mut checksum = 0u64;
    for &color in &pixels {
        checksum = checksum.wrapping_add(color as u64);
    }
    for &color in &small {
        checksum = checksum.wrapping_add(color as u64);
    }
    eprintln!("rust render_us {}", render_best);
    eprintln!("rust downsample_us {}", downsample_best);
    eprintln!("rust png_us {}", png_best);
    eprintln!("rust png_bytes {}", png_len);
    eprintln!("rust ppm_us {}", ppm_best);
    eprintln!("rust ppm_bytes {}", ppm_len);
    eprintln!("rust present_us {}", present_best);
    eprintln!("rust ansi_bytes {}", ansi_len);
    eprintln!("rust checksum {}", checksum);
}
