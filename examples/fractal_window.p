// Show the Mandelbrot set in a real X11 window, with no toolkit dependency.
//
// The window is opened through std::x11, which speaks the X11 protocol over the
// display server's Unix socket. The image is rendered once at 2x resolution
// across the available CPUs, with escape-time samples averaged down 2x2, then
// the palette cycles so the
// window keeps animating without recomputing the fractal.
//
//   ./proteac.py examples/fractal_window.p -O2 -o /tmp/fractal-window
//   /tmp/fractal-window
//
// Close the window with the window manager button, Escape, or by pressing the
// close request the WM sends. Requires DISPLAY and access to $XAUTHORITY.

use std::array;
use std::gfx;
use std::io;
use std::math;
use std::thread;
use std::thread::runtime;
use std::x11;

// Map a smooth iteration count to a cyclic five-stop palette.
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

// Smooth escape time, or -1 for a point inside the set. `log2(log2(|z|))`
// removes the integer iteration bands.
fn escape_time(real: f64, imaginary: f64, max_iterations: i64) -> f64 {
    // Exact membership tests for the main cardioid and the period-2 bulb.
    // Interior points would otherwise burn all `max_iterations` iterations.
    let imaginary_squared_0: f64 = imaginary * imaginary;
    let shifted_real: f64 = real - 0.25;
    let q: f64 = shifted_real * shifted_real + imaginary_squared_0;
    if q * (q + shifted_real) <= 0.25 * imaginary_squared_0 {
        ret -1.0;
    }
    let bulb_real: f64 = real + 1.0;
    if bulb_real * bulb_real + imaginary_squared_0 <= 0.0625 {
        ret -1.0;
    }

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

// Render the set into `escapes` at twice the target resolution, averaging each
// 2x2 block of escaped samples and treating a block with any interior point as
// interior. The average is more useful than averaging colors because the
// palette changes every frame.
@unsafe
fn render_rows(target: *f64, width: i64, height: i64, max_iterations: i64, first_row: i64, last_row: i64) {
    let supersample: i64 = 2;
    let render_width: i64 = width * supersample;
    let render_height: i64 = height * supersample;
    let real_min: f64 = -2.1;
    let real_max: f64 = 0.9;
    let imaginary_span: f64 = (real_max - real_min) * (render_height as f64) / (render_width as f64);
    let imaginary_min: f64 = -imaginary_span / 2.0;
    let real_step: f64 = (real_max - real_min) / ((render_width - 1) as f64);
    let imaginary_step: f64 = imaginary_span / ((render_height - 1) as f64);

    // The sample coordinates do not depend on the pixel loop. Materialize them
    // once so the hot loop only loads instead of converting and multiplying.
    var real_coords: f64[] = array::new<f64>(render_width);
    var column: i64 = 0;
    while column < render_width {
        real_coords.push(real_min + real_step * (column as f64));
        column += 1;
    }
    var imaginary_coords: f64[] = array::new<f64>(render_height);
    var row: i64 = 0;
    while row < render_height {
        imaginary_coords.push(imaginary_min + imaginary_step * (row as f64));
        row += 1;
    }

    var y: i64 = first_row;
    while y < last_row {
        var x: i64 = 0;
        while x < width {
            var total: f64 = 0.0;
            var inside: bool = false;
            var sample_y: i64 = 0;
            // One interior sample makes the whole block interior, so stop
            // sampling as soon as that is known.
            while sample_y < supersample && !inside {
                let imaginary: f64 = imaginary_coords[y * supersample + sample_y];
                var sample_x: i64 = 0;
                while sample_x < supersample && !inside {
                    let real: f64 = real_coords[x * supersample + sample_x];
                    let value: f64 = escape_time(real, imaginary, max_iterations);
                    if value < 0.0 {
                        inside = true;
                    } else {
                        total += value;
                    }
                    sample_x += 1;
                }
                sample_y += 1;
            }
            let samples: f64 = (supersample * supersample) as f64;
            let offset: i64 = (y - first_row) * width + x;
            if inside {
                target[offset] = -1.0;
            } else {
                target[offset] = total / samples;
            }
            x += 1;
        }
        y += 1;
    }
    real_coords.free();
    imaginary_coords.free();
}

@thread_entry
@unsafe
fn render_worker(argument: i64) {
    let params: *i64 = argument as *i64;
    render_rows(params[0] as *f64, params[1], params[2], params[3], params[4], params[5]);
}

// Split the image into row bands across the available CPUs. Every pixel is
// computed exactly as in the serial path, so the escape grid is unchanged.
@unsafe
fn render(width: i64, height: i64, max_iterations: i64, escapes: &mut f64[]) {
    var initialized: i64 = 0;
    while initialized < width * height {
        escapes.push(0.0);
        initialized += 1;
    }

    var workers: i64 = runtime::num_cpus();
    if workers > 8 {
        workers = 8;
    }
    if workers > height {
        workers = height;
    }
    if workers < 1 {
        workers = 1;
    }
    if workers == 1 {
        render_rows(&raw (*escapes)[0], width, height, max_iterations, 0, height);
        ret;
    }

    var params: i64[] = array::new<i64>(workers * 6);
    var worker: i64 = 0;
    while worker < workers {
        let first: i64 = height * worker / workers;
        let last: i64 = height * (worker + 1) / workers;
        params.push((&raw (*escapes)[first * width]) as i64);
        params.push(width);
        params.push(height);
        params.push(max_iterations);
        params.push(first);
        params.push(last);
        worker += 1;
    }

    var handles: i64[] = array::new<i64>(workers);
    worker = 0;
    while worker < workers {
        let slice: *i64 = &raw params[worker * 6];
        let handle: *u8 = thread::spawn(render_worker, slice as i64);
        if handle != null {
            handles.push(handle as i64);
        } else {
            // Thread creation can fail under a tight process limit; render
            // this band here instead of leaving it blank.
            render_rows(slice[0] as *f64, slice[1], slice[2], slice[3], slice[4], slice[5]);
        }
        worker += 1;
    }
    worker = 0;
    while worker < workers {
        thread::join(handles[worker] as *u8);
        worker += 1;
    }
    handles.free();
    params.free();
}

// The repaint loop writes the canvas pointer directly to keep palette lookup
// and indexing in one pass; the canvas reports its dimensions and allocation.
@unsafe
fn main() -> error? {
    let width: i64 = 480;
    let height: i64 = 300;
    let max_iterations: i64 = 260;

    var window: Window = x11::empty_window();
    let open_error: error? = x11::open(&mut window, width, height, "protea fractal");
    if open_error != null {
        ret open_error;
    }

    var escapes: f64[] = array::new<f64>(width * height);
    render(width, height, max_iterations, &mut escapes);

    // The palette is cyclic, so bake one full cycle into a LUT and store each
    // pixel's base position once. Repainting then only shifts the index.
    let palette_steps: i64 = 4096;
    var palette_lut: u32[] = array::new<u32>(palette_steps);
    var step: i64 = 0;
    while step < palette_steps {
        palette_lut.push(palette((step as f64) / (palette_steps as f64)));
        step += 1;
    }
    var shades: i64[] = array::new<i64>(width * height);
    var pixel: i64 = 0;
    while pixel < width * height {
        let value: f64 = escapes[pixel];
        if value < 0.0 {
            shades.push(-1);
        } else {
            shades.push(((value / 12.0 * (palette_steps as f64)) as i64) & (palette_steps - 1));
        }
        pixel += 1;
    }
    escapes.free();

    var canvas: Canvas = gfx::new(width, height);
    if !gfx::ready(&canvas) {
        x11::close(&mut window);
        ret error("fractal: cannot allocate the canvas");
    }

    // Paint pixels from the stored shades; `phase` cycles the palette offset.
    var phase: f64 = 0.0;
    var failure: error? = null;
    var running: bool = true;
    let pixel_count: i64 = width * height;
    while running {
        let offset: i64 = (phase * (palette_steps as f64)) as i64;
        var index: i64 = 0;
        while index < pixel_count {
            let shade: i64 = shades[index];
            unsafe {
                if shade < 0 {
                    canvas.pixels[index] = 0;
                } else {
                    canvas.pixels[index] = palette_lut[(shade + offset) & (palette_steps - 1)];
                }
            }
            index += 1;
        }
        var written: i64 = 0;
        written, failure = x11::put_image(&window, width, height, canvas.pixels);
        if failure != null {
            running = false;
        }

        var event: i64 = 0;
        var event_error: error? = null;
        event, event_error = x11::wait_event(&window, 16);
        if event_error != null || event == x11::EVENT_CLOSE {
            running = false;
        } else if event == x11::EVENT_REPAINT {
            written, failure = x11::put_image(&window, width, height, canvas.pixels);
        }
        phase += 0.012;
        if phase >= 1.0 {
            phase -= 1.0;
        }
    }

    gfx::free(&mut canvas);
    shades.free();
    palette_lut.free();
    x11::close(&mut window);
    io::println("window closed");
    ret null;
}
