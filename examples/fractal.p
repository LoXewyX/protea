// Render the Mandelbrot set in color and show it without any display server.
//
// The image is drawn at twice the final resolution into a std::gfx canvas,
// box-filtered down to 160x100 with `gfx::downsample`, written as `fractal.png`
// and `fractal.ppm`, and then painted on the terminal with truecolor half
// blocks. Run it from a terminal that supports 24-bit color (most modern
// terminal emulators do):
//
//   ./proteac.py examples/fractal.p -O2 -o /tmp/fractal
//   /tmp/fractal
//
// The saved images open with any image viewer. Escape-time values are smoothed
// so the color bands do not show the integer iteration steps, and the palette
// wraps every twelve iterations, which turns the outer filaments into
// repeating colored bands instead of a single blue gradient. The 2x2
// supersampling pass averages the four samples of every pixel, which softens
// the thin filaments and the boundary of the black interior.
//
// The PNG uses stored (uncompressed) deflate blocks so the module stays free of
// compression code; it is larger than the PPM but supported everywhere.

use std::{gfx, io, math};

// Map a smooth iteration count to a cyclic five-stop palette.
fn palette(value: f64) -> u32 {
    let {
        position: f64 = value - math::floor(value),
        indigo: u32 = gfx::rgb(24, 10, 58),
        blue: u32 = gfx::rgb(28, 92, 214),
        cyan: u32 = gfx::rgb(72, 224, 232),
        sand: u32 = gfx::rgb(255, 236, 176),
        orange: u32 = gfx::rgb(255, 104, 28)
    };
    if position < 0.2 {
        ret gfx::mix(indigo, blue, position / 0.2)
    }
    if position < 0.4 {
        ret gfx::mix(blue, cyan, (position - 0.2) / 0.2)
    }
    if position < 0.6 {
        ret gfx::mix(cyan, sand, (position - 0.4) / 0.2)
    }
    if position < 0.8 {
        ret gfx::mix(sand, orange, (position - 0.6) / 0.2)
    }
    gfx::mix(orange, indigo, (position - 0.8) / 0.2)
}

// Smooth escape time, or -1 for a point inside the set. `log2(log2(|z|))`
// removes the visible iteration bands; |z| is above 2 here, so both logarithms
// are positive.
fn escape_time(real: f64, imaginary: f64, max_iterations: i64) -> f64 {
    let ln2: f64 = 0.6931471805599453;
    var {z_real: f64 = 0.0, z_imaginary: f64 = 0.0, iteration: i64 = 0};
    while iteration < max_iterations {
        let {
            real_squared: f64 = z_real * z_real,
            imaginary_squared: f64 = z_imaginary * z_imaginary
        };
        if real_squared + imaginary_squared > 4.0 {
            let {
                magnitude: f64 = math::sqrt(real_squared + imaginary_squared),
                doubled: f64 = math::ln(magnitude) / ln2
            };
            ret (iteration as f64) + 1.0 - math::ln(doubled) / ln2;
        }
        let next_real: f64 = real_squared - imaginary_squared + real;
        z_imaginary = 2.0 * z_real * z_imaginary + imaginary;
        z_real = next_real;
        iteration += 1;
    }
    -1.0
}

fn main() -> error? {
    let {
        width: i64 = 160,
        height: i64 = 100,
        supersample: i64 = 2,
        max_iterations: i64 = 260,
        render_width: i64 = width * supersample,
        render_height: i64 = height * supersample
    };
    var large: Canvas = gfx::new(render_width, render_height);
    if !gfx::ready(&large) {
        ret error("fractal: cannot allocate the canvas")
    }

    // Keep the complex plane square in pixels: the canvas is wider than tall,
    // so the imaginary span is narrower than the real span.
    let {
        real_min: f64 = -2.1,
        real_max: f64 = 0.9,
        imaginary_span: f64 = (real_max - real_min) * (render_height as f64) / (render_width as f64),
        imaginary_min: f64 = -imaginary_span / 2.0,
        real_step: f64 = (real_max - real_min) / ((render_width - 1) as f64),
        imaginary_step: f64 = imaginary_span / ((render_height - 1) as f64)
    };

    var y: i64 = 0;
    while y < render_height {
        let imaginary: f64 = imaginary_min + imaginary_step * (y as f64);
        var x: i64 = 0;
        while x < render_width {
            let {
                real: f64 = real_min + real_step * (x as f64),
                smooth: f64 = escape_time(real, imaginary, max_iterations)
            };
            if smooth < 0.0 {
                gfx::plot(&mut large, x, y, 0);
            } else {
                gfx::plot(&mut large, x, y, palette(smooth / 12.0));
            }
            x += 1;
        }
        y += 1;
    }

    // Average every 2x2 block back to the display resolution.
    var canvas: Canvas = gfx::downsample(&large, supersample);
    gfx::free(&mut large);
    if !gfx::ready(&canvas) {
        ret error("fractal: cannot allocate the downsampled canvas")
    }

    var {written: i64 = 0, failure: error? = null};
    written, failure = gfx::save_png(&canvas, "fractal.png");
    if failure != null {
        gfx::free(&mut canvas);
        ret failure;
    }
    io::{
        print("wrote fractal.png: ");
        print(written);
        println(" bytes");
    }

    written, failure = gfx::save_ppm(&canvas, "fractal.ppm");
    if failure != null {
        gfx::free(&mut canvas);
        ret failure;
    }
    io::{
        print("wrote fractal.ppm: ");
        print(written);
        println(" bytes");
    }

    var painted: i64 = 0;
    painted, failure = gfx::present(&canvas);
    gfx::free(&mut canvas);
    if failure != null {
        ret failure
    }
}
