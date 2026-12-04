// Protea counterpart of benchmark.rs: identical Mandelbrot render, 2x box
// downsample, PNG writer, PPM writer, and ANSI presenter.

use std::gfx;
use std::io;
use std::math;
use std::string;
use std::time;

fn palette(value: f64) -> u32 {
    let position: f64 = value - math::floor(value);
    let indigo: u32 = gfx::rgb(24, 10, 58);
    let blue: u32 = gfx::rgb(28, 92, 214);
    let cyan: u32 = gfx::rgb(72, 224, 232);
    let sand: u32 = gfx::rgb(255, 236, 176);
    let orange: u32 = gfx::rgb(255, 104, 28);
    if position < 0.2 {
        ret gfx::mix(indigo, blue, position / 0.2);
    }
    if position < 0.4 {
        ret gfx::mix(blue, cyan, (position - 0.2) / 0.2);
    }
    if position < 0.6 {
        ret gfx::mix(cyan, sand, (position - 0.4) / 0.2);
    }
    if position < 0.8 {
        ret gfx::mix(sand, orange, (position - 0.6) / 0.2);
    }
    ret gfx::mix(orange, indigo, (position - 0.8) / 0.2);
}

fn escape_time(real: f64, imaginary: f64, max_iterations: i64) -> f64 {
    let ln2: f64 = 0.6931471805599453;
    var z_real: f64 = 0.0;
    var z_imaginary: f64 = 0.0;
    var iteration: i64 = 0;
    while iteration < max_iterations {
        let real_squared: f64 = z_real * z_real;
        let imaginary_squared: f64 = z_imaginary * z_imaginary;
        if real_squared + imaginary_squared > 4.0 {
            let magnitude: f64 = math::sqrt(real_squared + imaginary_squared);
            let doubled: f64 = math::ln(magnitude) / ln2;
            ret (iteration as f64) + 1.0 - math::ln(doubled) / ln2;
        }
        let next_real: f64 = real_squared - imaginary_squared + real;
        z_imaginary = 2.0 * z_real * z_imaginary + imaginary;
        z_real = next_real;
        iteration += 1;
    }
    ret -1.0;
}

fn render(canvas: &mut Canvas, width: i64, height: i64, max_iterations: i64) {
    let real_min: f64 = -2.1;
    let real_max: f64 = 0.9;
    let imaginary_span: f64 = (real_max - real_min) * (height as f64) / (width as f64);
    let imaginary_min: f64 = -imaginary_span / 2.0;
    let real_step: f64 = (real_max - real_min) / ((width - 1) as f64);
    let imaginary_step: f64 = imaginary_span / ((height - 1) as f64);
    var y: i64 = 0;
    while y < height {
        let imaginary: f64 = imaginary_min + imaginary_step * (y as f64);
        var x: i64 = 0;
        while x < width {
            let real: f64 = real_min + real_step * (x as f64);
            let smooth: f64 = escape_time(real, imaginary, max_iterations);
            if smooth < 0.0 {
                gfx::plot(canvas, x, y, 0);
            } else {
                gfx::plot(canvas, x, y, palette(smooth / 12.0));
            }
            x += 1;
        }
        y += 1;
    }
}

fn report_line(report: &mut String, label: &str, value: i64) {
    var line: String = string::fmt("{}\n", value);
    report.append_str(label);
    report.append_str(line.as_str());
    line.free();
}

fn main() -> error? {
    let width: i64 = 480;
    let height: i64 = 300;
    let max_iterations: i64 = 260;
    let repeats: i64 = 3;
    var canvas: Canvas = gfx::new(width, height);
    if !gfx::ready(&canvas) {
        ret error("benchmark: cannot allocate the canvas");
    }
    var report: String = string::new(0);
    var start: i64 = 0;
    var end: i64 = 0;
    var failure: error? = null;
    var written: i64 = 0;

    var render_best: i64 = 0;
    var repeat: i64 = 0;
    while repeat < repeats {
        start, failure = time::now_ns();
        render(&mut canvas, width, height, max_iterations);
        end, failure = time::now_ns();
        let render_elapsed: i64 = end - start;
        if repeat == 0 || render_elapsed < render_best {
            render_best = render_elapsed;
        }
        repeat += 1;
    }
    report_line(&mut report, "protea render_us ", render_best / 1000);

    var downsample_best: i64 = 0;
    repeat = 0;
    while repeat < repeats {
        start, failure = time::now_ns();
        var small: Canvas = gfx::downsample(&canvas, 2);
        end, failure = time::now_ns();
        let downsample_elapsed: i64 = end - start;
        if repeat == 0 || downsample_elapsed < downsample_best {
            downsample_best = downsample_elapsed;
        }
        gfx::free(&mut small);
        repeat += 1;
    }
    report_line(&mut report, "protea downsample_us ", downsample_best / 1000);

    var png_best: i64 = 0;
    repeat = 0;
    while repeat < repeats {
        start, failure = time::now_ns();
        written, failure = gfx::save_png(&canvas, "bench.p.png");
        end, failure = time::now_ns();
        let png_elapsed: i64 = end - start;
        if repeat == 0 || png_elapsed < png_best {
            png_best = png_elapsed;
        }
        repeat += 1;
    }
    let png_bytes: i64 = written;
    report_line(&mut report, "protea png_us ", png_best / 1000);
    report_line(&mut report, "protea png_bytes ", png_bytes);

    var ppm_best: i64 = 0;
    repeat = 0;
    while repeat < repeats {
        start, failure = time::now_ns();
        written, failure = gfx::save_ppm(&canvas, "bench.p.ppm");
        end, failure = time::now_ns();
        let ppm_elapsed: i64 = end - start;
        if repeat == 0 || ppm_elapsed < ppm_best {
            ppm_best = ppm_elapsed;
        }
        repeat += 1;
    }
    let ppm_bytes: i64 = written;
    report_line(&mut report, "protea ppm_us ", ppm_best / 1000);
    report_line(&mut report, "protea ppm_bytes ", ppm_bytes);

    var present_best: i64 = 0;
    repeat = 0;
    while repeat < repeats {
        start, failure = time::now_ns();
        written, failure = gfx::present(&canvas);
        end, failure = time::now_ns();
        let present_elapsed: i64 = end - start;
        if repeat == 0 || present_elapsed < present_best {
            present_best = present_elapsed;
        }
        repeat += 1;
    }
    let ansi_bytes: i64 = written;
    report_line(&mut report, "protea present_us ", present_best / 1000);
    report_line(&mut report, "protea ansi_bytes ", ansi_bytes);

    var checksum: i64 = 0;
    var index: i64 = 0;
    while index < width * height {
        checksum += gfx::pixel(&canvas, index % width, index / width) as i64;
        index += 1;
    }
    var small_check: Canvas = gfx::downsample(&canvas, 2);
    index = 0;
    while index < small_check.width * small_check.height {
        checksum += gfx::pixel(&small_check, index % small_check.width, index / small_check.width) as i64;
        index += 1;
    }
    gfx::free(&mut small_check);
    gfx::free(&mut canvas);

    report_line(&mut report, "protea checksum ", checksum);
    var report_failure: error? = null;
    var report_written: i64 = 0;
    report_written, report_failure = io::write_file("bench.p.txt", report.as_str());
    report.free();
    if report_failure != null {
        ret report_failure;
    }
    if failure != null {
        ret failure;
    }
    ret null;
}
