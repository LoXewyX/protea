// A small 2D game engine built on std::x11, std::gfx, std::io and std::time.
//
// This module is deliberately outside `lib/std`: it is a library, not part of
// the language runtime, and games import it by path:
//
//     use "../lib/game/game.p";
//
// What it provides:
//
//   - a window plus a software canvas presented once per frame;
//   - keyboard and mouse state with per-frame press/release edges;
//   - mouse hover checks and a clickable button widget;
//   - scenes with a fade transition (`go_to`, `scene_changed`);
//   - a 5x7 bitmap font, text and number drawing;
//   - short synthesized sound effects through std::io's PCM output;
//   - a 60 Hz frame clock with delta time.
//
// The game loop keeps control of the scene contents:
//
//     var app: App = game::empty_app();
//     game::open(&mut app, 640, 400, "my game");
//     while game::running(&app) {
//         game::begin_frame(&mut app);
//         if app.scene == game::SCENE_MENU { /* draw and update */ }
//         game::end_frame(&mut app);
//     }
//     game::close(&mut app);
//
// Input is action-based. `down(app, ACTION_LEFT)` works for A and the left
// arrow without the game knowing about keycodes or X11.

use std::array;
use std::gfx;
use std::io;
use std::math;
use std::time;
use std::x11;

use "font.asm" {
    fn game_font_row(code: i64, row: i64) -> i64;
}

// Scene ids owned by the engine; games add their own numeric ids.
pub const SCENE_MENU: i64 = 0;
pub const SCENE_PLAY: i64 = 1;
pub const SCENE_PAUSED: i64 = 2;
pub const SCENE_OVER: i64 = 3;

// Input actions.
pub const ACTION_UP: i64 = 0;
pub const ACTION_DOWN: i64 = 1;
pub const ACTION_LEFT: i64 = 2;
pub const ACTION_RIGHT: i64 = 3;
pub const ACTION_ACCEPT: i64 = 4;
pub const ACTION_CANCEL: i64 = 5;
pub const ACTION_PAUSE: i64 = 6;
pub const ACTION_RETRY: i64 = 7;
pub const ACTION_MENU: i64 = 8;
pub const ACTION_QUIT: i64 = 9;

// Event kind numbers mirrored from std::x11. Module constants are only
// exported at the top level of an import, so a library keeps its own copies.
const X_EVENT_NONE: i64 = 0;
const X_EVENT_CLOSE: i64 = 1;
const X_EVENT_KEY_DOWN: i64 = 3;
const X_EVENT_KEY_UP: i64 = 4;
const X_EVENT_MOUSE_DOWN: i64 = 5;
const X_EVENT_MOUSE_UP: i64 = 6;
const X_EVENT_MOUSE_MOVE: i64 = 7;
const X_EVENT_ENTER: i64 = 8;
const X_EVENT_LEAVE: i64 = 9;

// X11 keysyms used by `action_for`.
const SYM_BACKSPACE: i64 = 0xff08;
const SYM_TAB: i64 = 0xff09;
const SYM_ENTER: i64 = 0xff0d;
const SYM_ESCAPE: i64 = 0xff1b;
const SYM_LEFT: i64 = 0xff51;
const SYM_UP: i64 = 0xff52;
const SYM_RIGHT: i64 = 0xff53;
const SYM_DOWN: i64 = 0xff54;

// Keyboard and mouse state. `held`, `pressed` and `released` are bit sets
// indexed by ACTION_*. Edges last exactly one frame.
pub type Input {
    pub held: i64,
    pub pressed: i64,
    pub released: i64,
    pub mouse_x: i64,
    pub mouse_y: i64,
    pub mouse_down: bool,
    pub clicked: bool,
    pub released_click: bool,
    pub inside: bool,
}

// Everything a frame needs. Plain fields only, so the value is cheap to own.
pub type App {
    pub window: Window,
    pub canvas: Canvas,
    pub keymap: Keymap,
    pub input: Input,
    pub scene: i64,
    pub next_scene: i64,
    pub transition: f64,
    pub scene_changed: bool,
    pub time: f64,
    pub dt: f64,
    pub frame: i64,
    pub last_ns: i64,
    pub frame_started: i64,
    pub audio: i64,
    pub running: bool,
    pub width: i64,
    pub height: i64,
    pub text_scale: i64,
}

pub fn empty_app() -> App {
    ret App {
        window: x11::empty_window(),
        canvas: Canvas { width: 0, height: 0, pixels: null, arena: null },
        keymap: x11::empty_keymap(),
        input: Input {
            held: 0,
            pressed: 0,
            released: 0,
            mouse_x: 0,
            mouse_y: 0,
            mouse_down: false,
            clicked: false,
            released_click: false,
            inside: false,
        },
        scene: SCENE_MENU,
        next_scene: SCENE_MENU,
        transition: 0.0,
        scene_changed: false,
        time: 0.0,
        dt: 0.0,
        frame: 0,
        last_ns: 0,
        frame_started: 0,
        audio: -1,
        running: false,
        width: 0,
        height: 0,
        text_scale: 2,
    };
}

// Open the window, allocate the canvas, read the keymap and start audio.
// A missing audio device is not an error: the game simply runs silent.
pub fn open(app: &mut App, width: i64, height: i64, title: &str) -> error? {
    let failure: error? = x11::open(&mut app.window, width, height, title);
    if failure != null {
        ret failure;
    }
    app.canvas = gfx::new(width, height);
    if !gfx::ready(&app.canvas) {
        x11::close(&mut app.window);
        ret error("game: cannot allocate the canvas");
    }
    app.keymap = x11::load_keymap(&app.window);
    app.audio = io::audio_open(48000);
    app.width = width;
    app.height = height;
    app.text_scale = 2;
    app.running = true;
    app.scene = SCENE_MENU;
    app.next_scene = SCENE_MENU;
    app.transition = 0.0;
    app.frame = 0;
    app.time = 0.0;
    app.dt = 0.0;
    var now: i64 = 0;
    var time_error: error? = null;
    now, time_error = time::now_ns();
    app.last_ns = now;
    app.frame_started = now;
    ret null;
}

pub fn close(app: &mut App) {
    gfx::free(&mut app.canvas);
    x11::free_keymap(&mut app.keymap);
    if app.audio >= 0 {
        io::audio_close(app.audio);
    }
    app.audio = -1;
    x11::close(&mut app.window);
    app.running = false;
}

pub fn running(app: &App) -> bool {
    ret app.running;
}

pub fn audio_enabled(app: &App) -> bool {
    ret app.audio >= 0;
}

// Map a keysym to an action. Layout-independent enough for games: letters are
// matched in their lowercase form because X11 reports the unshifted keysym.
fn action_for(symbol: i64) -> i64 {
    if symbol == 119 || symbol == 87 || symbol == SYM_UP {
        ret ACTION_UP; // w / W / Up
    }
    if symbol == 115 || symbol == 83 || symbol == SYM_DOWN {
        ret ACTION_DOWN; // s / S / Down
    }
    if symbol == 97 || symbol == 65 || symbol == SYM_LEFT {
        ret ACTION_LEFT; // a / A / Left
    }
    if symbol == 100 || symbol == 68 || symbol == SYM_RIGHT {
        ret ACTION_RIGHT; // d / D / Right
    }
    if symbol == 32 || symbol == SYM_ENTER {
        ret ACTION_ACCEPT; // Space / Return
    }
    if symbol == SYM_ESCAPE {
        ret ACTION_CANCEL;
    }
    if symbol == 112 || symbol == 80 {
        ret ACTION_PAUSE; // p / P
    }
    if symbol == 114 || symbol == 82 {
        ret ACTION_RETRY; // r / R
    }
    if symbol == 109 || symbol == 77 {
        ret ACTION_MENU; // m / M
    }
    if symbol == 113 || symbol == 81 {
        ret ACTION_QUIT; // q / Q
    }
    ret -1;
}

// Drain pending X11 events, update input edges and the frame clock.
pub fn begin_frame(app: &mut App) {
    app.input.pressed = 0;
    app.input.released = 0;
    app.input.clicked = false;
    app.input.released_click = false;
    app.scene_changed = false;

    var event: Event = x11::empty_event();
    var drained: i64 = 0;
    while drained < 512 {
        let failure: error? = x11::next_event(&app.window, 0, &mut event);
        if failure != null {
            app.running = false;
            break;
        }
        if event.kind == X_EVENT_NONE {
            break;
        }
        if event.kind == X_EVENT_CLOSE {
            app.running = false;
            break;
        }
        if event.kind == X_EVENT_ENTER {
            app.input.inside = true;
            app.input.mouse_x = event.x;
            app.input.mouse_y = event.y;
        } else if event.kind == X_EVENT_LEAVE {
            app.input.inside = false;
        } else if event.kind == X_EVENT_MOUSE_MOVE {
            app.input.inside = true;
            app.input.mouse_x = event.x;
            app.input.mouse_y = event.y;
        } else if event.kind == X_EVENT_MOUSE_DOWN {
            app.input.mouse_x = event.x;
            app.input.mouse_y = event.y;
            if event.button == 1 {
                app.input.mouse_down = true;
                app.input.clicked = true;
            }
        } else if event.kind == X_EVENT_MOUSE_UP {
            app.input.mouse_x = event.x;
            app.input.mouse_y = event.y;
            if event.button == 1 {
                app.input.mouse_down = false;
                app.input.released_click = true;
            }
        } else if event.kind == X_EVENT_KEY_DOWN {
            let symbol: i64 = x11::key_symbol(&app.keymap, event.keycode);
            let action: i64 = action_for(symbol);
            if action >= 0 {
                let bit: i64 = (1 as i64) << action;
                let current: i64 = app.input.held & bit;
                if current == 0 {
                    app.input.held = app.input.held | bit;
                    app.input.pressed = app.input.pressed | bit;
                }
            }
        } else if event.kind == X_EVENT_KEY_UP {
            let released_symbol: i64 = x11::key_symbol(&app.keymap, event.keycode);
            let released_action: i64 = action_for(released_symbol);
            if released_action >= 0 {
                let released_bit: i64 = (1 as i64) << released_action;
                app.input.held = app.input.held & (0 - 1 - released_bit);
                app.input.released = app.input.released | released_bit;
            }
        }
        drained += 1;
    }

    var now: i64 = 0;
    var time_error: error? = null;
    now, time_error = time::now_ns();
    if time_error != null {
        app.running = false;
        ret;
    }
    app.frame_started = now;
    if app.last_ns == 0 {
        app.dt = 0.016;
    } else {
        var elapsed: f64 = ((now - app.last_ns) as f64) / 1000000000.0;
        if elapsed < 0.0 {
            elapsed = 0.0;
        }
        if elapsed > 0.1 {
            elapsed = 0.1;
        }
        app.dt = elapsed;
    }
    app.last_ns = now;
    app.time += app.dt;

    if app.transition > 0.0 {
        app.transition -= app.dt * 2.6;
        if app.transition <= 0.5 && app.next_scene != app.scene {
            app.scene = app.next_scene;
            app.scene_changed = true;
        }
        if app.transition < 0.0 {
            app.transition = 0.0;
        }
    }
}

// Switch scene through a short fade. Calling it with the current scene is a
// no-op, so retry buttons can reuse the same code path.
pub fn go_to(app: &mut App, scene: i64) {
    if scene == app.scene && app.transition == 0.0 {
        ret;
    }
    // A collision can stay true for several frames; do not restart the fade
    // it already requested, or the scene would never switch.
    if scene == app.next_scene && app.transition > 0.0 {
        ret;
    }
    app.next_scene = scene;
    app.transition = 1.0;
}

pub fn down(app: &App, action: i64) -> bool {
    let bit: i64 = (1 as i64) << action;
    let set: i64 = app.input.held & bit;
    ret set != 0;
}

pub fn just_pressed(app: &App, action: i64) -> bool {
    let bit: i64 = (1 as i64) << action;
    let set: i64 = app.input.pressed & bit;
    ret set != 0;
}

pub fn just_released(app: &App, action: i64) -> bool {
    let bit: i64 = (1 as i64) << action;
    let set: i64 = app.input.released & bit;
    ret set != 0;
}

// --- Drawing ----------------------------------------------------------------

pub fn clear(app: &mut App, color: u32) {
    gfx::clear(&mut app.canvas, color);
}

pub fn fill_rect(app: &mut App, x: i64, y: i64, width: i64, height: i64, color: u32) {
    gfx::fill_rect(&mut app.canvas, x, y, width, height, color);
}

pub fn rect(app: &mut App, x: i64, y: i64, width: i64, height: i64, color: u32) {
    gfx::rect(&mut app.canvas, x, y, width, height, color);
}

pub fn line(app: &mut App, x0: i64, y0: i64, x1: i64, y1: i64, color: u32) {
    gfx::line(&mut app.canvas, x0, y0, x1, y1, color);
}

pub fn fill_circle(app: &mut App, x: i64, y: i64, radius: i64, color: u32) {
    gfx::fill_circle(&mut app.canvas, x, y, radius, color);
}

pub fn circle(app: &mut App, x: i64, y: i64, radius: i64, color: u32) {
    gfx::circle(&mut app.canvas, x, y, radius, color);
}

pub fn gradient(app: &mut App, top: u32, bottom: u32) {
    gfx::gradient(&mut app.canvas, top, bottom);
}

// Draw one glyph. Coordinates are the top-left corner of the 5x7 cell.
pub fn glyph(app: &mut App, x: i64, y: i64, code: i64, color: u32, scale: i64) {
    if scale < 1 {
        ret;
    }
    var row: i64 = 0;
    while row < 7 {
        var bits: i64 = 0;
        unsafe {
            bits = font::game_font_row(code, row);
        }
        var column: i64 = 0;
        while column < 5 {
            let mask: i64 = (1 as i64) << (4 - column);
            let set: i64 = bits & mask;
            if set != 0 {
                if scale == 1 {
                    gfx::plot(&mut app.canvas, x + column, y + row, color);
                } else {
                    gfx::fill_rect(
                        &mut app.canvas,
                        x + column * scale,
                        y + row * scale,
                        scale,
                        scale,
                        color
                    );
                }
            }
            column += 1;
        }
        row += 1;
    }
}

pub fn text_width(value: &str, scale: i64) -> i64 {
    let length: i64 = value.byte_len();
    if length <= 0 {
        ret 0;
    }
    ret length * 6 * scale - scale;
}

// Select the font scale used by `text` and `text_centered`.
pub fn text_size(app: &mut App, scale: i64) {
    if scale >= 1 {
        app.text_scale = scale;
    }
}

// Draw text with the built-in font. Lowercase letters render as uppercase.
// A newline advances to the next line instead of drawing a missing glyph.
pub fn text(app: &mut App, x: i64, y: i64, value: &str, color: u32) {
    let scale: i64 = app.text_scale;
    let length: i64 = value.byte_len();
    let bytes: *u8 = value.as_ptr() as *u8;
    var index: i64 = 0;
    var pen_x: i64 = x;
    var pen_y: i64 = y;
    while index < length {
        var code: i64 = 0;
        unsafe {
            code = bytes[index] as i64;
        }
        if code == 10 {
            pen_x = x;
            pen_y += 9 * scale;
        } else {
            glyph(app, pen_x, pen_y, code, color, scale);
            pen_x += 6 * scale;
        }
        index += 1;
    }
}

// Draw text centered horizontally around `center_x`.
pub fn text_centered(app: &mut App, center_x: i64, y: i64, value: &str, color: u32) {
    let scale: i64 = app.text_scale;
    let width: i64 = text_width(value, scale);
    text(app, center_x - width / 2, y, value, color);
}

pub fn number_width(value: i64, scale: i64) -> i64 {
    var magnitude: i64 = value;
    if magnitude < 0 {
        magnitude = -magnitude;
    }
    var digits: i64 = 1;
    while magnitude >= 10 {
        magnitude = magnitude / 10;
        digits += 1;
    }
    if value < 0 {
        digits += 1;
    }
    ret digits * 6 * scale - scale;
}

// Draw a signed integer without building a string.
pub fn number(app: &mut App, x: i64, y: i64, value: i64, color: u32, scale: i64) {
    var magnitude: i64 = value;
    var pen_x: i64 = x;
    if magnitude < 0 {
        glyph(app, pen_x, y, 45, color, scale); // '-'
        pen_x += 6 * scale;
        magnitude = -magnitude;
    }
    var divisor: i64 = 1;
    while magnitude / divisor >= 10 {
        divisor *= 10;
    }
    while divisor > 0 {
        let digit: i64 = (magnitude / divisor) % 10;
        glyph(app, pen_x, y, 48 + digit, color, scale);
        pen_x += 6 * scale;
        divisor /= 10;
    }
}

// Mix the whole canvas towards `color`; `strength` is 0..64. Used for fades
// and full-screen flashes.
@unsafe
pub fn overlay(app: &mut App, color: u32, strength: i64) {
    if strength <= 0 || app.canvas.pixels == null {
        ret;
    }
    var amount: i64 = strength;
    if amount > 64 {
        amount = 64;
    }
    let keep: i64 = 64 - amount;
    let target_r: i64 = ((color >> 16) & 255) as i64;
    let target_g: i64 = ((color >> 8) & 255) as i64;
    let target_b: i64 = (color & 255) as i64;
    let count: i64 = app.canvas.width * app.canvas.height;
    var index: i64 = 0;
    while index < count {
        let value: u32 = app.canvas.pixels[index];
        let red: i64 = ((((value >> 16) & 255) as i64) * keep + target_r * amount) >> 6;
        let green: i64 = ((((value >> 8) & 255) as i64) * keep + target_g * amount) >> 6;
        let blue: i64 = (((value & 255) as i64) * keep + target_b * amount) >> 6;
        app.canvas.pixels[index] = ((red as u32) << 16) | ((green as u32) << 8) | (blue as u32);
        index += 1;
    }
}

// --- Widgets ----------------------------------------------------------------

pub fn hovered(app: &App, x: i64, y: i64, width: i64, height: i64) -> bool {
    if !app.input.inside {
        ret false;
    }
    ret app.input.mouse_x >= x && app.input.mouse_x < x + width
        && app.input.mouse_y >= y && app.input.mouse_y < y + height;
}

// Draw a flat button and return true on the frame it is clicked.
pub fn button(app: &mut App, x: i64, y: i64, width: i64, label: &str) -> bool {
    let height: i64 = 36;
    let base_color: u32 = gfx::rgb(24, 52, 96);
    let hot_color: u32 = gfx::rgb(40, 150, 210);
    let text_color: u32 = gfx::rgb(236, 248, 255);
    let hot: bool = hovered(app, x, y, width, height);
    var face: u32 = base_color;
    var edge: u32 = gfx::mix(base_color, gfx::rgb(255, 255, 255), 0.25);
    if hot {
        face = hot_color;
        edge = gfx::mix(hot_color, gfx::rgb(255, 255, 255), 0.55);
    }
    fill_rect(app, x, y, width, height, face);
    rect(app, x, y, width, height, edge);
    rect(app, x + 1, y + 1, width - 2, height - 2, gfx::mix(face, gfx::rgb(0, 0, 0), 0.18));
    let saved_scale: i64 = app.text_scale;
    app.text_scale = 2;
    let label_width: i64 = text_width(label, 2);
    text(app, x + (width - label_width) / 2, y + (height - 14) / 2, label, text_color);
    app.text_scale = saved_scale;
    ret hot && app.input.clicked;
}

// --- Audio ------------------------------------------------------------------

// Play a short synthesized note. Frequencies are in Hz and `milliseconds`
// controls the duration. A missing audio device makes this a no-op.
pub fn beep(app: &mut App, frequency: f64, milliseconds: i64, volume: i64) {
    if app.audio < 0 || milliseconds <= 0 {
        ret;
    }
    var frames: i64 = milliseconds * 48; // 48000 frames per second
    if frames > 8192 {
        frames = 8192;
    }
    if frames < 32 {
        frames = 32;
    }
    // Fixed storage: a beep must not consume the bump pool, and the audio
    // backend only needs the buffer for the duration of the write.
    var samples: i16[16384] = [0; 16384];
    var attack: i64 = frames / 12;
    if attack < 1 {
        attack = 1;
    }
    let release: i64 = frames / 3;
    var index: i64 = 0;
    while index < frames {
        let phase: f64 = 6.283185307179586 * frequency * (index as f64) / 48000.0;
        var envelope: f64 = 1.0;
        if index < attack {
            envelope = (index as f64) / (attack as f64);
        }
        let remaining: i64 = frames - index;
        if remaining < release {
            envelope = (remaining as f64) / (release as f64);
        }
        let mixed: f64 = math::sin(phase) + 0.3 * math::sin(phase * 2.0);
        let amplitude: f64 = (volume as f64) * envelope / 1.3;
        let sample: i16 = (mixed * amplitude) as i16;
        samples[index * 2] = sample;
        samples[index * 2 + 1] = sample;
        index += 1;
    }
    unsafe {
        // Short writes are expected on a non-blocking ALSA device.
        let _ = io::audio_write(app.audio, &raw samples[0], frames);
    }
}

// --- Frame presentation -----------------------------------------------------

// Draw the scene fade, upload the canvas and pace the loop at 60 Hz.
pub fn end_frame(app: &mut App) {
    if app.transition > 0.0 {
        var distance: f64 = app.transition - 0.5;
        if distance < 0.0 {
            distance = -distance;
        }
        var amount: i64 = ((1.0 - distance * 2.0) * 64.0) as i64;
        if amount < 0 {
            amount = 0;
        }
        if amount > 64 {
            amount = 64;
        }
        unsafe {
            overlay(app, gfx::rgb(4, 5, 16), amount);
        }
    }
    var written: i64 = 0;
    var failure: error? = null;
    written, failure = x11::put_image(&app.window, app.width, app.height, app.canvas.pixels);
    if failure != null {
        app.running = false;
    }
    app.frame += 1;

    var now: i64 = 0;
    var time_error: error? = null;
    now, time_error = time::now_ns();
    if time_error == null {
        let target: i64 = 16666666;
        let elapsed: i64 = now - app.frame_started;
        if elapsed < target {
            var slept: i64 = 0;
            var sleep_error: error? = null;
            slept, sleep_error = time::sleep_ns(target - elapsed);
        }
    }
}
