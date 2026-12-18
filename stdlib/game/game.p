// A small 2D game engine built on std::display::window (Wayland when
// available, X11 otherwise), std::gfx, std::io and std::time.
//
// This module is deliberately outside `stdlib/std`: it is a library, not part of
// the language runtime, and games import it by path:
//
//     use "../stdlib/game/game.p";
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
// The game loop keeps control of the scene contents. Every function that takes
// an `App` also exists as a method, so games import the pieces they need and
// call through the app value:
//
//     use game::{empty_app, App, SCENE_MENU};
//
//     var app: App = empty_app();
//     app.open(640, 400, "my game");
//     while app.is_running() {
//         app.begin_frame();
//         if app.scene == SCENE_MENU { /* draw and update */ }
//         app.end_frame();
//     }
//     app.close();
//
// Input is action-based. `app.down()` returns the held mask, so
// `(app.down() & ACTION_LEFT) != 0` works for A and the left arrow without the
// game knowing about keycodes or X11.
//
// The free functions (`game::open(&mut app, ...)`, `game::text(...)`, ...) stay
// available for code that prefers them; the methods are thin forwarding
// wrappers.

use std::{array, channel, display::window, font, gfx, io, math, thread, time};

use game::audio::chiptune;


// Extra glyphs the bitmap font draws beyond ASCII 32..126. Pass them straight
// to `glyph`/`App.glyph`; they have no byte spelling in a `&str`.
pub const {
    GLYPH_INFINITY: i64 = 128,
    GLYPH_TIMES: i64 = 129,
    GLYPH_DIVIDE: i64 = 130,
    GLYPH_PLUS_MINUS: i64 = 131,
    GLYPH_ARROW_RIGHT: i64 = 132,
    GLYPH_ARROW_UP: i64 = 133,
    GLYPH_DIAMOND: i64 = 134,
    GLYPH_STAR: i64 = 135
};

// Scene ids owned by the engine; games add their own numeric ids.
pub const {SCENE_MENU: i64 = 0, SCENE_PLAY: i64 = 1, SCENE_PAUSED: i64 = 2, SCENE_OVER: i64 = 3};

// Input actions. Each action is its own bit, so `app.down()` can return the
// whole held mask once and callers test `(held & ACTION_LEFT) != 0`.
pub const {
    ACTION_UP: i64 = 1,
    ACTION_DOWN: i64 = 2,
    ACTION_LEFT: i64 = 4,
    ACTION_RIGHT: i64 = 8,
    ACTION_ACCEPT: i64 = 16,
    ACTION_CANCEL: i64 = 32,
    ACTION_PAUSE: i64 = 64,
    ACTION_RETRY: i64 = 128,
    ACTION_MENU: i64 = 256,
    ACTION_QUIT: i64 = 512
};
// The arrow keys carry fire actions, separate from the WASD movement actions,
// so games can shoot in a direction independent of movement.
pub const {
    ACTION_FIRE_UP: i64 = 1024,
    ACTION_FIRE_DOWN: i64 = 2048,
    ACTION_FIRE_LEFT: i64 = 4096,
    ACTION_FIRE_RIGHT: i64 = 8192
};
// The number row selects a weapon slot; games with fewer slots ignore these.
pub const {
    ACTION_WEAPON_1: i64 = 16384,
    ACTION_WEAPON_2: i64 = 32768,
    ACTION_WEAPON_3: i64 = 65536,
    ACTION_USE: i64 = 131072,
    ACTION_FULLSCREEN: i64 = 262144,
    ACTION_AKIMBO: i64 = 524288,
    ACTION_SPACE: i64 = 1048576,
    ACTION_DELETE: i64 = 2097152,
    ACTION_UNDO: i64 = 4194304,
    ACTION_REDO: i64 = 8388608,
    ACTION_COPY: i64 = 16777216,
    ACTION_CUT: i64 = 33554432,
    ACTION_SELECT_ALL: i64 = 67108864,
    ACTION_DESELECT: i64 = 134217728
};

// Frame/input/font defaults. Games can override window size, title, sample
// rate and button style without editing the engine.
pub const {
    DEFAULT_FPS_CAP: i64 = 60,
    MAX_FPS_CAP: i64 = 1000,
    MAX_FRAME_EVENTS: i64 = 512,
    MAX_FRAME_DT: f64 = 0.1,
    INITIAL_DT: f64 = 0.016,
    FADE_SPEED: f64 = 2.6,
    FADE_HALF: f64 = 0.5,
    FADE_DURATION: f64 = 1.0,
    FADE_COLOR: u32 = 0x00040510,
    OVERLAY_MAX: i64 = 64,
    DEFAULT_TEXT_SCALE: i64 = 2,
    FONT_WIDTH: i64 = 5,
    FONT_HEIGHT: i64 = 7,
    FONT_ADVANCE: i64 = 6,
    FONT_LINE_HEIGHT: i64 = 9,
    WRAP_LINE_STEP: i64 = 10,
    GLYPH_NEWLINE: i64 = 10,
    GLYPH_SPACE: i64 = 32,
    GLYPH_MINUS: i64 = 45,
    GLYPH_DIGIT_ZERO: i64 = 48,
    COLOR_WHITE: u32 = 0xffffff,
    COLOR_BLACK: u32 = 0x000000
};
const {
    NANOS_PER_SECOND: i64 = 1000000000,
    SECONDS_PER_NANO: f64 = 0.000000001,
    MOUSE_LEFT: i64 = 1,
    MOUSE_RIGHT: i64 = 3,
    MOUSE_WHEEL_UP: i64 = 4,
    MOUSE_WHEEL_DOWN: i64 = 5,
    MAX_PERCENT: i64 = 100,
    BUTTON_TEXT_PADDING: i64 = 120,
    BUTTON_BIG_TEXT_PADDING: i64 = 150,
    BUTTON_HEIGHT: i64 = 36,
    BUTTON_BIG_HEIGHT: i64 = 46,
    BUTTON_SHADOW_INSET: i64 = 1,
    BUTTON_SHADOW_THICKNESS: i64 = 2,
    KEY_UPPER_OFFSET: i64 = 32,
    KEY_W: i64 = 119,
    KEY_S: i64 = 115,
    KEY_A: i64 = 97,
    KEY_D: i64 = 100,
    KEY_P: i64 = 112,
    KEY_R: i64 = 114,
    KEY_M: i64 = 109,
    KEY_Q: i64 = 113,
    KEY_E: i64 = 101,
    KEY_F: i64 = 102,
    KEY_SPACE: i64 = 32,
    KEY_1: i64 = 49,
    KEY_2: i64 = 50,
    KEY_3: i64 = 51,
    KEY_V: i64 = 118,
    KEY_C: i64 = 99,
    KEY_X: i64 = 120,
    KEY_SHIFT_L: i64 = 0xffe1,
    KEY_SHIFT_R: i64 = 0xffe2,
    KEY_CONTROL_L: i64 = 0xffe3,
    KEY_CONTROL_R: i64 = 0xffe4,
    KEY_ALT_L: i64 = 0xffe9,
    KEY_ALT_R: i64 = 0xffea
};

// Button colors and proportions. Modify `app.button_style` before drawing to
// skin every button in the game.
pub type ButtonStyle {
    pub {
        normal: u32,
        hot: u32,
        text: u32,
        border_mix: f64,
        hot_border_mix: f64,
        shadow_mix: f64,
        text_scale: i64,
    },
}

pub fn default_button_style() -> ButtonStyle {
    ret ButtonStyle {
        normal: gfx::rgb(24, 52, 96),
        hot: gfx::rgb(40, 150, 210),
        text: gfx::rgb(236, 248, 255),
        border_mix: 0.25,
        hot_border_mix: 0.55,
        shadow_mix: 0.18,
        text_scale: DEFAULT_TEXT_SCALE,
    };
}

// Keyboard and mouse state. `held`, `pressed` and `released` use the ACTION_*
// bits directly. Edges last exactly one frame.
pub type Input {
    pub {
        held: i64,
        pressed: i64,
        released: i64,
        mouse_x: i64,
        mouse_y: i64,
        // True on frames where the pointer actually moved, used to tell mouse aim
        // from keyboard aim.
        mouse_moved: bool,
        mouse_down: bool,
        clicked: bool,
        released_click: bool,
        // Right button, used by games that bind an action to it (sonar, aim...).
        right_down: bool,
        right_clicked: bool,
        // Mouse wheel steps accumulated this frame: negative up, positive down.
        wheel: i64,
        inside: bool,
        ctrl_down: bool,
        alt_down: bool,
        shift_down: bool,
    },
}

// Everything a frame needs. Plain fields only, so the value is cheap to own.
pub type App {
    pub {
        window: Surface,
        canvas: Canvas,
        // Last presented frame and a scratch buffer for camera slides.
        snapshot: Canvas,
        scratch: Canvas,
        keymap: Keyboard,
        input: Input,
        scene: i64,
        next_scene: i64,
        transition: f64,
        scene_changed: bool,
        time: f64,
        dt: f64,
        frame: i64,
        last_ns: i64,
        frame_started: i64,
        audio: i64,
        running: bool,
        fullscreen: bool,
        resize_pending: bool,
        resize_frames: i64,
        width: i64,
        height: i64,
        window_width: i64,
        window_height: i64,
        // Physical pixels per logical coordinate, 16.16 fixed point.
        scale_x: i64,
        scale_y: i64,
        text_scale: i64,
        // 0 presents frames as fast as the display accepts them; any other value
        // paces the loop at that many frames per second.
        fps_cap: i64,
        sample_rate: i64,
        button_style: ButtonStyle,
        cursor_visible: bool,
    },
}

pub fn empty_app() -> App {
    ret App {
        window: window::empty_window(),
        canvas: Canvas { width: 0, height: 0, pixels: null, arena: null },
        snapshot: Canvas { width: 0, height: 0, pixels: null, arena: null },
        scratch: Canvas { width: 0, height: 0, pixels: null, arena: null },
        keymap: window::empty_keymap(),
        input: Input {
            held: 0,
            pressed: 0,
            released: 0,
            mouse_x: 0,
            mouse_y: 0,
            mouse_moved: false,
            mouse_down: false,
            clicked: false,
            released_click: false,
            right_down: false,
            right_clicked: false,
            wheel: 0,
            inside: false,
            ctrl_down: false,
            alt_down: false,
            shift_down: false,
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
        fullscreen: false,
        resize_pending: false,
        resize_frames: 0,
        width: 0,
        height: 0,
        window_width: 0,
        window_height: 0,
        scale_x: 65536,
        scale_y: 65536,
        text_scale: DEFAULT_TEXT_SCALE,
        fps_cap: DEFAULT_FPS_CAP,
        sample_rate: chiptune::AUDIO_RATE,
        button_style: default_button_style(),
        cursor_visible: true,
    };
}

// Open the window, allocate the canvas, read the keymap and start audio.
// A missing audio device is not an error: the game simply runs silent.
pub fn open(app: &mut App, width: i64, height: i64, title: &str) -> error? {
    app |> open_mode(width, height, title, false)
}

// Open a fullscreen window while keeping the game's logical coordinate space
// fixed. The canvas is allocated at the real window size; drawing and mouse
// input are mapped between logical and physical pixels.
pub fn open_fullscreen(app: &mut App, width: i64, height: i64, title: &str) -> error? {
    app |> open_mode(width, height, title, true)
}

fn open_mode(app: &mut App, width: i64, height: i64, title: &str, fullscreen: bool) -> error? {
    var failure: error? = null;
    if fullscreen {
        failure = &mut app.window |> window::open_fullscreen(width, height, title);
    } else {
        failure = &mut app.window |> window::open(width, height, title);
    }
    if failure != null {
        ret failure
    }
    var {surface_width: i64 = width, surface_height: i64 = height};
    surface_width, surface_height = &app.window |> window::window_size();
    if surface_width <= 0 {
        surface_width = width
    }
    if surface_height <= 0 {
        surface_height = height
    }
    app.window_width = surface_width;
    app.window_height = surface_height;
    app.width = width;
    app.height = height;
    let present_failure: error? = app |> setup_canvas();
    if present_failure != null {
        window::close(&mut app.window);
        ret present_failure
    }
    app.keymap = &app.window |> window::load_keymap();
    if app.sample_rate <= 0 {
        app.sample_rate = chiptune::AUDIO_RATE
    }
    app.audio = app.sample_rate |> io::audio_open();
    if app.audio >= 0 {
        app |> start_audio_worker(app.audio);
    }
    app.fullscreen = fullscreen;
    app.resize_pending = false;
    app.resize_frames = 0;
    app.text_scale = DEFAULT_TEXT_SCALE;
    app.running = true;
    app.scene = SCENE_MENU;
    app.next_scene = SCENE_MENU;
    app.transition = 0.0;
    app.frame = 0;
    app.time = 0.0;
    app.dt = 0.0;
    var {now: i64 = 0, time_error: error? = null};
    now, time_error = time::now_ns();
    app.last_ns = now;
    app.frame_started = now;
}

pub fn close(app: &mut App) {
    gfx::{
        free(&mut app.canvas),
        free(&mut app.snapshot),
        free(&mut app.scratch),
    }
    window::free_keymap(&mut app.keymap);
    app |> stop_audio_worker();
    if app.audio >= 0 {
        io::audio_close(app.audio);
    }
    app.audio = -1;
    window::close(&mut app.window);
    app.running = false;
}

pub fn running(app: &App) -> bool {
    app.running
}

pub fn audio_enabled(app: &App) -> bool {
    app.audio >= 0
}

// Map a keysym to an action. Layout-independent enough for games: letters are
// matched in their lowercase form because both backends report the unshifted
// keysym.
fn action_for(symbol: i64) -> i64 {
    // WASD moves; the arrow keys only fire, so shooting stays independent of
    // the direction the character is moving. Letter keysyms are compared by
    // their lower and upper case ASCII values.
    if symbol == KEY_W || symbol == KEY_W - KEY_UPPER_OFFSET {
        ret ACTION_UP
    }
    if symbol == window::KEY_UP {
        ret ACTION_FIRE_UP
    }
    if symbol == KEY_S || symbol == KEY_S - KEY_UPPER_OFFSET {
        ret ACTION_DOWN
    }
    if symbol == window::KEY_DOWN {
        ret ACTION_FIRE_DOWN
    }
    if symbol == KEY_A || symbol == KEY_A - KEY_UPPER_OFFSET {
        ret ACTION_LEFT
    }
    if symbol == window::KEY_LEFT {
        ret ACTION_FIRE_LEFT
    }
    if symbol == KEY_D || symbol == KEY_D - KEY_UPPER_OFFSET {
        ret ACTION_RIGHT
    }
    if symbol == window::KEY_RIGHT {
        ret ACTION_FIRE_RIGHT
    }
    if symbol == KEY_SPACE {
        ret ACTION_ACCEPT | ACTION_SPACE
    }
    if symbol == window::KEY_ENTER {
        ret ACTION_ACCEPT
    }
    if symbol == window::KEY_ESCAPE {
        ret ACTION_CANCEL
    }
    if symbol == KEY_P || symbol == KEY_P - KEY_UPPER_OFFSET {
        ret ACTION_PAUSE
    }
    if symbol == KEY_R || symbol == KEY_R - KEY_UPPER_OFFSET {
        ret ACTION_RETRY
    }
    if symbol == KEY_M || symbol == KEY_M - KEY_UPPER_OFFSET {
        ret ACTION_MENU
    }
    if symbol == KEY_Q || symbol == KEY_Q - KEY_UPPER_OFFSET {
        ret ACTION_QUIT
    }
    if symbol == KEY_E || symbol == KEY_E - KEY_UPPER_OFFSET {
        ret ACTION_USE
    }
    if symbol == KEY_F || symbol == KEY_F - KEY_UPPER_OFFSET {
        ret ACTION_FULLSCREEN
    }
    if symbol == KEY_1 {
        ret ACTION_WEAPON_1
    }
    if symbol == KEY_2 {
        ret ACTION_WEAPON_2
    }
    if symbol == KEY_3 {
        ret ACTION_WEAPON_3
    }
    if symbol == KEY_V || symbol == KEY_V - KEY_UPPER_OFFSET {
        ret ACTION_AKIMBO
    }
    if symbol == KEY_C || symbol == KEY_C - KEY_UPPER_OFFSET {
        ret ACTION_COPY
    }
    if symbol == KEY_X || symbol == KEY_X - KEY_UPPER_OFFSET {
        ret ACTION_CUT
    }
    if symbol == 0xff08 || symbol == 0xffff || symbol == 0xff9f {
        ret ACTION_DELETE
    }
    if symbol == 122 || symbol == 90 {
        ret ACTION_UNDO
    }
    if symbol == 121 || symbol == 89 {
        ret ACTION_REDO
    }
    0
}
// Drain pending display events, update input edges and the frame clock.
pub fn begin_frame(app: &mut App) {
    app.input.pressed = 0;
    app.input.released = 0;
    app.input.clicked = false;
    app.input.released_click = false;
    app.input.mouse_moved = false;
    app.input.right_clicked = false;
    app.input.wheel = 0;
    app.scene_changed = false;

    var {event: InputEvent = window::empty_event(), drained: i64 = 0};
    while drained < MAX_FRAME_EVENTS {
        let failure: error? = &mut app.window |> window::next_event(0, &mut event);
        if failure != null {
            app.running = false;
            break;
        }
        if event.kind == window::EVENT_NONE {
            break
        }
        if event.kind == window::EVENT_CLOSE {
            app.running = false;
            break;
        }
        var {mouse_x: i64 = event.x, mouse_y: i64 = event.y};
        if app.window_width > 0 && app.window_height > 0 && (app.window_width != app.width || app.window_height != app.height) {
            // The canvas fills the whole window; map the pointer back to
            // logical coordinates.
            mouse_x = event.x * app.width / app.window_width;
            mouse_y = event.y * app.height / app.window_height;
        }
        if event.kind == window::EVENT_ENTER {
            app.input.inside = true;
            app.input.mouse_x = mouse_x;
            app.input.mouse_y = mouse_y;
        } else if event.kind == window::EVENT_LEAVE {
            app.input.inside = false
        } else if event.kind == window::EVENT_MOUSE_MOVE {
            app.input.inside = true;
            app.input.mouse_x = mouse_x;
            app.input.mouse_y = mouse_y;
            app.input.mouse_moved = true;
        } else if event.kind == window::EVENT_MOUSE_DOWN {
            app.input.mouse_x = mouse_x;
            app.input.mouse_y = mouse_y;
            if event.button == MOUSE_LEFT {
                app.input.mouse_down = true;
                app.input.clicked = true;
            } else if event.button == MOUSE_RIGHT {
                app.input.right_down = true;
                app.input.right_clicked = true;
            } else if event.button == MOUSE_WHEEL_UP {
                app.input.wheel -= 1;
            } else if event.button == MOUSE_WHEEL_DOWN {
                app.input.wheel += 1;
            }
        } else if event.kind == window::EVENT_MOUSE_UP {
            app.input.mouse_x = mouse_x;
            app.input.mouse_y = mouse_y;
            if event.button == MOUSE_LEFT {
                app.input.mouse_down = false;
                app.input.released_click = true;
            } else if event.button == MOUSE_RIGHT {
                app.input.right_down = false
            }
        } else if event.kind == window::EVENT_KEY_DOWN {
            let symbol: i64 = window::key_symbol(&app.keymap, event.keycode);
            if symbol == KEY_SHIFT_L || symbol == KEY_SHIFT_R {
                app.input.shift_down = true;
            }
            if symbol == KEY_CONTROL_L || symbol == KEY_CONTROL_R {
                app.input.ctrl_down = true;
            }
            if symbol == KEY_ALT_L || symbol == KEY_ALT_R {
                app.input.alt_down = true;
            }
            var action: i64 = action_for(symbol);
            let wasd: bool = symbol == KEY_W || symbol == KEY_W - KEY_UPPER_OFFSET || symbol == KEY_A || symbol == KEY_A - KEY_UPPER_OFFSET || symbol == KEY_S || symbol == KEY_S - KEY_UPPER_OFFSET || symbol == KEY_D || symbol == KEY_D - KEY_UPPER_OFFSET;
            if wasd && (app.input.ctrl_down || app.input.alt_down) {
                // Ctrl/Alt + WASD are not movement shortcuts. Ctrl+A/D select
                // all notes or clear the selection in the editors.
                if app.input.ctrl_down && !app.input.alt_down && (symbol == KEY_A || symbol == KEY_A - KEY_UPPER_OFFSET) {
                    action = ACTION_SELECT_ALL
                } else if app.input.ctrl_down && !app.input.alt_down && (symbol == KEY_D || symbol == KEY_D - KEY_UPPER_OFFSET) {
                    action = ACTION_DESELECT
                } else {
                    action = 0
                }
            }
            if action != 0 {
                if action == ACTION_SELECT_ALL || action == ACTION_DESELECT {
                    // Selection commands are one-shot: never keep their bits held.
                    app.input.pressed |= action;
                } else {
                    let {bit: i64 = action, current: i64 = app.input.held & bit};
                    if current == 0 {
                        app.input.held |= bit;
                        app.input.pressed |= bit;
                    }
                }
            }
        } else if event.kind == window::EVENT_KEY_UP {
            let released_symbol: i64 = window::key_symbol(&app.keymap, event.keycode);
            if released_symbol == KEY_SHIFT_L || released_symbol == KEY_SHIFT_R {
                app.input.shift_down = false;
            }
            if released_symbol == KEY_CONTROL_L || released_symbol == KEY_CONTROL_R {
                app.input.ctrl_down = false;
            }
            if released_symbol == KEY_ALT_L || released_symbol == KEY_ALT_R {
                app.input.alt_down = false;
            }
            var released_action: i64 = action_for(released_symbol);
            let released_wasd: bool = released_symbol == KEY_W || released_symbol == KEY_W - KEY_UPPER_OFFSET || released_symbol == KEY_A || released_symbol == KEY_A - KEY_UPPER_OFFSET || released_symbol == KEY_S || released_symbol == KEY_S - KEY_UPPER_OFFSET || released_symbol == KEY_D || released_symbol == KEY_D - KEY_UPPER_OFFSET;
            if released_wasd && (app.input.ctrl_down || app.input.alt_down) {
                released_action = 0
            }
            if released_action != 0 {
                let released_bit: i64 = released_action;
                app.input.held &= 0 - 1 - released_bit;
                app.input.released |= released_bit;
            }
        }
        drained += 1;
    }

    if app.input.pressed & ACTION_FULLSCREEN != 0 {
        app |> toggle_fullscreen();
    }
    app |> sync_window();
    if app.resize_pending {
        app.resize_frames += 1;
        if app.resize_frames > 120 {
            app.resize_pending = false;
            app.resize_frames = 0;
        }
    }

    var {now: i64 = 0, time_error: error? = null};
    now, time_error = time::now_ns();
    if time_error != null {
        app.running = false;
        ret;
    }
    app.frame_started = now;
    if app.last_ns == 0 {
        app.dt = INITIAL_DT
    } else {
        var elapsed: f64 = ((now - app.last_ns) as f64) / (NANOS_PER_SECOND as f64);
        if elapsed < 0.0 {
            elapsed = 0.0
        }
        if elapsed > MAX_FRAME_DT {
            elapsed = MAX_FRAME_DT
        }
        app.dt = elapsed;
    }
    app.last_ns = now;
    app.time += app.dt;

    if app.transition > 0.0 {
        app.transition -= app.dt * FADE_SPEED;
        if app.transition <= FADE_HALF && app.next_scene != app.scene {
            app.scene = app.next_scene;
            app.scene_changed = true;
        }
        if app.transition < 0.0 {
            app.transition = 0.0
        }
    }
}

// Switch scene through a short fade. Calling it with the current scene is a
// no-op, so retry buttons can reuse the same code path.
pub fn go_to(app: &mut App, scene: i64) {
    if scene == app.scene && app.transition == 0.0 {
        ret
    }
    // A collision can stay true for several frames; do not restart the fade
    // it already requested, or the scene would never switch.
    if scene == app.next_scene && app.transition > 0.0 {
        ret
    }
    app.next_scene = scene;
    app.transition = FADE_DURATION;
}

pub fn down(app: &App, action: i64) -> bool {
    app.input.held & action != 0
}

pub fn just_pressed(app: &App, action: i64) -> bool {
    app.input.pressed & action != 0
}

pub fn just_released(app: &App, action: i64) -> bool {
    app.input.released & action != 0
}

// --- Drawing ----------------------------------------------------------------

pub fn clear(app: &mut App, color: u32) {
    gfx::clear(&mut app.canvas, color);
}

// Map logical coordinates to physical canvas pixels. The canvas is allocated at
// the window size, so the game is rendered at native resolution and fills the
// whole window.
@inline
fn map_x(app: &App, x: i64) -> i64 {
    (x * app.scale_x) >> 16
}

@inline
fn map_y(app: &App, y: i64) -> i64 {
    (y * app.scale_y) >> 16
}

pub fn fill_rect(app: &mut App, x: i64, y: i64, width: i64, height: i64, color: u32) {
    let {
        left: i64 = map_x(app, x),
        top: i64 = map_y(app, y),
        right: i64 = map_x(app, x + width),
        bottom: i64 = map_y(app, y + height)
    };
    gfx::fill_rect(&mut app.canvas, left, top, right - left, bottom - top, color);
}

pub fn rect(app: &mut App, x: i64, y: i64, width: i64, height: i64, color: u32) {
    let {
        left: i64 = map_x(app, x),
        top: i64 = map_y(app, y),
        right: i64 = map_x(app, x + width),
        bottom: i64 = map_y(app, y + height)
    };
    gfx::rect(&mut app.canvas, left, top, right - left, bottom - top, color);
}

pub fn line(app: &mut App, x0: i64, y0: i64, x1: i64, y1: i64, color: u32) {
    let {
        left: i64 = map_x(app, x0),
        top: i64 = map_y(app, y0),
        right: i64 = map_x(app, x1),
        bottom: i64 = map_y(app, y1)
    };
    gfx::line(&mut app.canvas, left, top, right, bottom, color);
}

pub fn fill_circle(app: &mut App, x: i64, y: i64, radius: i64, color: u32) {
    let {
        cx: i64 = map_x(app, x),
        cy: i64 = map_y(app, y),
        r: i64 = (radius * ((app.scale_x + app.scale_y) / 2)) >> 16
    };
    gfx::fill_circle(&mut app.canvas, cx, cy, r, color);
}

pub fn circle(app: &mut App, x: i64, y: i64, radius: i64, color: u32) {
    let {
        cx: i64 = map_x(app, x),
        cy: i64 = map_y(app, y),
        r: i64 = (radius * ((app.scale_x + app.scale_y) / 2)) >> 16
    };
    gfx::circle(&mut app.canvas, cx, cy, r, color);
}

pub fn gradient(app: &mut App, top: u32, bottom: u32) {
    gfx::gradient(&mut app.canvas, top, bottom);
}

// Draw one glyph. Coordinates are the top-left corner of the 5x7 cell.
pub fn glyph(app: &mut App, x: i64, y: i64, code: i64, color: u32, scale: i64) {
    if scale < 1 {
        ret
    }
    // Font cells use a uniform integer pixel size so strokes stay crisp.
    var {step_x: i64 = (app.scale_x + 32768) >> 16, step_y: i64 = (app.scale_y + 32768) >> 16};
    if step_x < 1 {
        step_x = 1
    }
    if step_y < 1 {
        step_y = 1
    }
    var row: i64 = 0;
    while row < FONT_HEIGHT {
        let bits: i64 = font::row(code, row);
        var column: i64 = 0;
        while column < FONT_WIDTH {
            let {mask: i64 = (1 as i64) << FONT_WIDTH - 1 - column, set: i64 = bits & mask};
            if set != 0 {
                let {left: i64 = map_x(app, x + column * scale), top: i64 = map_y(app, y + row * scale)};
                gfx::fill_rect(&mut app.canvas, left, top, step_x * scale, step_y * scale, color);
            }
            column += 1;
        }
        row += 1;
    }
}

pub fn text_width(value: &str, scale: i64) -> i64 {
    let length: i64 = value.byte_len();
    if length <= 0 {
        ret 0
    }
    length * FONT_ADVANCE * scale - scale
}

// Select the font scale used by `text` and `text_centered`.
pub fn text_size(app: &mut App, scale: i64) {
    if scale >= 1 {
        app.text_scale = scale
    }
}

// Draw text with the built-in font. Lowercase letters render as uppercase.
// A newline advances to the next line instead of drawing a missing glyph.
pub fn text(app: &mut App, x: i64, y: i64, value: &str, color: u32) {
    let {
        scale: i64 = app.text_scale,
        length: i64 = value.byte_len(),
        bytes: *u8 = value.as_ptr() as *u8
    };
    var {index: i64 = 0, pen_x: i64 = x, pen_y: i64 = y};
    while index < length {
        var code: i64 = 0;
        unsafe {
            code = bytes[index] as i64;
        }
        if code == GLYPH_NEWLINE {
            pen_x = x;
            pen_y += FONT_LINE_HEIGHT * scale;
        } else {
            app |> glyph(pen_x, pen_y, code, color, scale);
            pen_x += FONT_ADVANCE * scale;
        }
        index += 1;
    }
}

// Draw text centered horizontally around `center_x`.
pub fn text_centered(app: &mut App, center_x: i64, y: i64, value: &str, color: u32) {
    let {scale: i64 = app.text_scale, width: i64 = text_width(value, scale)};
    app |> text(center_x - width / 2, y, value, color);
}

// Draw centered text, wrapping at spaces so each line fits within `max_width`.
// Returns the vertical space used, so callers can place content below it.
pub fn text_wrapped_centered(
    app: &mut App,
    center_x: i64,
    y: i64,
    value: &str,
    max_width: f64,
    color: u32) -> i64 {
    let {
        scale: i64 = app.text_scale,
        advance: i64 = FONT_ADVANCE * scale,
        line_step: i64 = WRAP_LINE_STEP * scale,
        length: i64 = value.byte_len(),
        bytes: *u8 = value.as_ptr() as *u8
    };
    var {pen_y: i64 = y, lines: i64 = 0, search: i64 = 0};
    while search < length {
        // Skip the spaces that separate lines.
        var skipping: bool = true;
        while skipping {
            if search >= length {
                skipping = false
            } else {
                var space_code: i64 = 0;
                unsafe {
                    space_code = bytes[search] as i64;
                }
                if space_code == GLYPH_SPACE {
                    search += 1
                } else {
                    skipping = false
                }
            }
        }
        if search >= length {
            break
        }
        let line_start: i64 = search;
        var {last_fit: i64 = search, scan: i64 = search};
        while scan < length {
            // Find the end of this word, then test the whole line against the
            // available width before committing it.
            var {word_end: i64 = scan, in_word: bool = true};
            while in_word && word_end < length {
                var code: i64 = 0;
                unsafe {
                    code = bytes[word_end] as i64;
                }
                if code == GLYPH_SPACE {
                    in_word = false
                } else {
                    word_end += 1
                }
            }
            let line_width: i64 = (word_end - line_start) * advance - scale;
            if (((line_width as f64) > max_width) && last_fit > line_start) {
                break
            }
            last_fit = word_end;
            scan = word_end;
            // Move past the gap before the next word.
            var gap: bool = true;
            while gap && scan < length {
                var gap_code: i64 = 0;
                unsafe {
                    gap_code = bytes[scan] as i64;
                }
                if gap_code == GLYPH_SPACE {
                    scan += 1
                } else {
                    gap = false
                }
            }
        }
        let {line_len: i64 = last_fit - line_start, draw_width: i64 = line_len * advance - scale};
        var {pen_x: i64 = center_x - draw_width / 2, draw_index: i64 = 0};
        while draw_index < line_len {
            var glyph_code: i64 = 0;
            unsafe {
                glyph_code = bytes[line_start + draw_index] as i64;
            }
            app |> glyph(pen_x, pen_y, glyph_code, color, scale);
            pen_x += advance;
            draw_index += 1;
        }
        pen_y += line_step;
        lines += 1;
        search = last_fit;
    }
    lines * line_step
}

pub fn number_width(value: i64, scale: i64) -> i64 {
    var magnitude: i64 = value;
    if magnitude < 0 {
        magnitude = -magnitude
    }
    var digits: i64 = 1;
    while magnitude >= 10 {
        magnitude /= 10;
        digits += 1;
    }
    if value < 0 {
        digits += 1
    }
    digits * FONT_ADVANCE * scale - scale
}

// Draw a signed integer without building a string.
pub fn number(app: &mut App, x: i64, y: i64, value: i64, color: u32, scale: i64) {
    var {magnitude: i64 = value, pen_x: i64 = x};
    if magnitude < 0 {
        app |> glyph(pen_x, y, GLYPH_MINUS, color, scale);
        pen_x += FONT_ADVANCE * scale;
        magnitude = -magnitude;
    }
    var divisor: i64 = 1;
    while magnitude / divisor >= 10 {
        divisor *= 10;
    }
    while divisor > 0 {
        let digit: i64 = magnitude / divisor % 10;
        app |> glyph(pen_x, y, GLYPH_DIGIT_ZERO + digit, color, scale);
        pen_x += FONT_ADVANCE * scale;
        divisor /= 10;
    }
}

// Mix the whole canvas towards `color`; `strength` is 0..64. Used for fades
// and full-screen flashes.
@unsafe
pub fn overlay(app: &mut App, color: u32, strength: i64) {
    if strength <= 0 || app.canvas.pixels == null {
        ret
    }
    var amount: i64 = strength;
    if amount > OVERLAY_MAX {
        amount = OVERLAY_MAX
    }
    let {
        keep: i64 = OVERLAY_MAX - amount,
        target_r: i64 = (color >> 16 & 255) as i64,
        target_g: i64 = (color >> 8 & 255) as i64,
        target_b: i64 = (color & 255) as i64,
        count: i64 = app.canvas.width * app.canvas.height
    };
    var index: i64 = 0;
    while index < count {
        let {
            value: u32 = app.canvas.pixels[index],
            red: i64 = (((value >> 16 & 255) as i64) * keep + target_r * amount) / OVERLAY_MAX,
            green: i64 = (((value >> 8 & 255) as i64) * keep + target_g * amount) / OVERLAY_MAX,
            blue: i64 = (((value & 255) as i64) * keep + target_b * amount) / OVERLAY_MAX
        };
        app.canvas.pixels[index] = ((red as u32) << 16) | ((green as u32) << 8) | (blue as u32);
        index += 1;
    }
}

// --- Widgets ----------------------------------------------------------------

pub fn hovered(app: &App, x: i64, y: i64, width: i64, height: i64) -> bool {
    if !app.input.inside {
        ret false
    }
    app.input.mouse_x >= x && app.input.mouse_x < x + width && app.input.mouse_y >= y && app.input.mouse_y < y + height
}

// The result of drawing a button. `hovered` mirrors the hit test used to
// highlight it, so callers do not need a second `app.hovered(...)` call.
pub type Button {
    pub { hovered: bool, clicked: bool },
}

// Shared button renderer; the public wrappers only choose metrics.
fn draw_button(
    app: &mut App,
    center_x: i64,
    y: i64,
    label: &str,
    padding: i64,
    height: i64) -> Button {
    let {
        style: ButtonStyle = app.button_style,
        label_width: i64 = text_width(label, style.text_scale),
        width: i64 = label_width + padding,
        x: i64 = center_x - width / 2,
        hot: bool = hovered(app, x, y, width, height)
    };
    var {
        face: u32 = style.normal,
        edge: u32 = gfx::mix(style.normal, COLOR_WHITE, style.border_mix)
    };
    if hot {
        face = style.hot;
        edge = style.hot |> gfx::mix(COLOR_WHITE, style.hot_border_mix);
    }
    app |> fill_rect(x, y, width, height, face);
    app |> rect(x, y, width, height, edge);
    let shadow_color: u32 = face |> gfx::mix(COLOR_BLACK, style.shadow_mix);
    app |> rect(x + BUTTON_SHADOW_INSET,
        y + BUTTON_SHADOW_INSET,
        width - BUTTON_SHADOW_THICKNESS,
        height - BUTTON_SHADOW_THICKNESS,
        shadow_color);
    let saved_scale: i64 = app.text_scale;
    app.text_scale = style.text_scale;
    app |> text(x + (width - label_width) / 2,
        y + (height - FONT_HEIGHT * style.text_scale) / 2,
        label,
        style.text);
    app.text_scale = saved_scale;
    ret Button { hovered: hot, clicked: hot && app.input.clicked };
}

// Draw a slightly larger flat button centred on `center_x`.
pub fn button_big(app: &mut App, center_x: i64, y: i64, label: &str) -> Button {
    app |> draw_button(center_x, y, label, BUTTON_BIG_TEXT_PADDING, BUTTON_BIG_HEIGHT)
}

// Draw a flat button centred on `center_x`; `clicked` is true on the frame
// it is clicked. The width follows the label so the result fits in registers.
pub fn button(app: &mut App, center_x: i64, y: i64, label: &str) -> Button {
    app |> draw_button(center_x, y, label, BUTTON_TEXT_PADDING, BUTTON_HEIGHT)
}

// Move a 2D point using the held movement actions. Reads the input mask once
// and is marked inline so the per-frame update has no call overhead.
@inline
pub fn move_with_input(app: &App, x: &mut f64, y: &mut f64, speed: f64) {
    let {held: i64 = app.input.held, step: f64 = speed * app.dt};
    if held & ACTION_LEFT != 0 {
        *x -= step
    }
    if held & ACTION_RIGHT != 0 {
        *x += step
    }
    if held & ACTION_UP != 0 {
        *y -= step
    }
    if held & ACTION_DOWN != 0 {
        *y += step
    }
}

// --- Audio ------------------------------------------------------------------
//
// Writing raw samples to ALSA can block for tens of milliseconds on some
// devices, which is far longer than a frame. The main thread therefore only
// pushes a compact note into a single-producer/single-consumer ring, and one
// background thread synthesizes the tones and writes them out. When the queue
// is full the newest note is dropped: dropping a sound is cheaper than a
// stutter.

const AUDIO_QUEUE: i64 = 64;

// The note queue is a raw single-producer/single-consumer channel: its handle
// is a plain value, so it can live next to the worker without App owning any
// storage. A full channel makes the newest note disappear instead of blocking.
var {audio_channel: *u8 = null, audio_fd: i64 = -1, audio_handle: *u8 = null};

fn start_audio_worker(app: &mut App, fd: i64) {
    if audio_handle != null {
        ret
    }
    audio_channel = AUDIO_QUEUE |> channel::spsc_new();
    if audio_channel == null {
        ret
    }
    audio_fd = fd;
    chiptune::start_engine_at(fd, audio_channel, app.sample_rate);
    audio_handle = chiptune::spawn_engine();
}

fn stop_audio_worker(app: &mut App) {
    if audio_handle != null {
        chiptune::stop_engine();
        let _ = audio_handle |> thread::join();
        audio_handle = null;
        audio_fd = -1;
    }
    if audio_channel != null {
        channel::free(audio_channel);
        audio_channel = null;
    }
}

// Queue a short synthesized note. Frequencies are in Hz and `milliseconds`
// controls the duration. A missing audio device makes this a no-op.
pub fn beep(app: &mut App, frequency: f64, milliseconds: i64, volume: i64) {
    if app.audio < 0 || milliseconds <= 0 || audio_handle == null {
        ret
    }
    let _ = frequency |> chiptune::queue_sfx(milliseconds, volume);
}

// Ask the audio worker for a looping score slot (0..chiptune::TRACK_CAPACITY).
// The game registers that slot with chiptune::request_score. Calling it with
// the current track is cheap and does not restart the song.
pub fn set_music(app: &mut App, track: i64) {
    if app.audio < 0 || audio_handle == null {
        ret
    }
    chiptune::request_track(track);
}

pub fn stop_music(app: &mut App) {
    app |> set_music(-1);
}

// Start (or restart) the requested track from a step, for the music editor.
pub fn set_music_from(app: &mut App, track: i64, step: i64) {
    if app.audio < 0 || audio_handle == null {
        ret
    }
    chiptune::request_track_from(track, step);
}

// Token of the last from-step request. The music editor compares it with the
// started token to align its playhead with the sound.
pub fn music_request_token() -> i64 {
    chiptune::request_sequence()
}

pub fn music_started_token() -> i64 {
    chiptune::started_sequence()
}

// Seconds on the same monotonic clock as the audio anchor, or -1 while no
// from-step playback is running.
pub fn music_anchor_seconds() -> f64 {
    let ns: i64 = chiptune::anchor_ns();
    if ns <= 0 {
        ret -1.0
    }
    (ns as f64) * SECONDS_PER_NANO
}

pub fn clock_seconds() -> f64 {
    var now: i64 = 0;
    var failure: error? = null;
    now, failure = time::now_ns();
    if failure != null {
        ret 0.0
    }
    (now as f64) * SECONDS_PER_NANO
}

// Music and effect levels are percentages, independent of each other.
pub fn set_music_volume(percent: i64) {
    chiptune::set_music_volume(percent);
}

pub fn set_sfx_volume(percent: i64) {
    chiptune::set_sfx_volume(percent);
}

// Set how many frames per second the loop targets; 0 leaves it uncapped.
pub fn set_fps_cap(app: &mut App, cap: i64) {
    var value: i64 = cap;
    if value < 0 {
        value = 0
    }
    if value > MAX_FPS_CAP {
        value = MAX_FPS_CAP
    }
    app.fps_cap = value;
}

// --- Runtime window and frame helpers ---------------------------------------

// Follow a window resize or fullscreen change: reallocate the drawing canvas
// at the window size and recompute the logical-to-physical scale.
fn setup_canvas(app: &mut App) -> error? {
    var {width: i64 = app.window_width, height: i64 = app.window_height};
    if width <= 0 {
        width = app.width
    }
    if height <= 0 {
        height = app.height
    }
    if gfx::ready(&app.canvas) && app.canvas.width == width && app.canvas.height == height {
        app.scale_x = width * 65536 / app.width;
        app.scale_y = height * 65536 / app.height;
        ret null
    }
    let present_failure: error? = &mut app.window |> window::set_present_size(width, height);
    if present_failure != null {
        ret present_failure
    }
    var canvas: Canvas = width |> gfx::new(height);
    if !gfx::ready(&canvas) {
        ret error("game: cannot allocate the canvas")
    }
    gfx::free(&mut app.canvas);
    app.canvas = canvas;
    app.scale_x = width * 65536 / app.width;
    app.scale_y = height * 65536 / app.height;
    null
}

fn sync_window(app: &mut App) {
    if !app.running {
        ret
    }
    var {width: i64 = 0, height: i64 = 0};
    width, height = &app.window |> window::window_size();
    if width <= 0 || height <= 0 {
        ret
    }
    if width == app.window_width && height == app.window_height {
        ret
    }
    app.window_width = width;
    app.window_height = height;
    let failure: error? = app |> setup_canvas();
    if failure != null {
        app.running = false;
        ret
    }
    app.resize_pending = false;
    app.resize_frames = 0;
}

// Show or hide the pointer over the game window. The backend is only told
// when the requested state changes.
pub fn set_cursor_visible(app: &mut App, visible: bool) {
    if app.cursor_visible == visible {
        ret
    }
    app.cursor_visible = visible;
    let failure: error? = window::set_cursor_visible(&mut app.window, visible);
    if failure != null {
        // Cursor visibility is cosmetic; keep running if the backend refuses.
    }
}

// Switch between fullscreen and the windowed size. The new size arrives through
// a resize event from the backend; presenting is paused until it does.
pub fn toggle_fullscreen(app: &mut App) {
    if !app.running {
        ret
    }
    let {
        next_fullscreen: bool = !app.fullscreen,
        failure: error? = window::set_fullscreen(&mut app.window, next_fullscreen)
    };
    if failure != null {
        ret
    }
    app.fullscreen = next_fullscreen;
    app.resize_pending = true;
    app.resize_frames = 0;
}

// Save the current canvas so a camera slide can draw it next to the new scene.
pub fn capture_frame(app: &mut App) {
    if !gfx::ready(&app.canvas) {
        ret
    }
    let {width: i64 = app.canvas.width, height: i64 = app.canvas.height};
    if !gfx::ready(&app.snapshot) || app.snapshot.width != width || app.snapshot.height != height {
        gfx::free(&mut app.snapshot);
        app.snapshot = width |> gfx::new(height);
        if !gfx::ready(&app.snapshot) {
            ret
        }
    }
    var snapshot_canvas: Canvas = app.snapshot;
    let current_canvas: Canvas = app.canvas;
    gfx::blit_shifted(&mut snapshot_canvas, &current_canvas, 0, 0);
    app.snapshot = snapshot_canvas;
}

// Compose the saved frame (old room) and the current canvas (new room) at their
// slide offsets into the final canvas. The background fills the gap between.
pub fn slide_frame(app: &mut App, old_x: i64, old_y: i64, new_x: i64, new_y: i64, background: u32) {
    if !gfx::ready(&app.canvas) || !gfx::ready(&app.snapshot) {
        ret
    }
    let {width: i64 = app.canvas.width, height: i64 = app.canvas.height};
    if !gfx::ready(&app.scratch) || app.scratch.width != width || app.scratch.height != height {
        gfx::free(&mut app.scratch);
        app.scratch = width |> gfx::new(height);
        if !gfx::ready(&app.scratch) {
            ret
        }
    }
    var composed: Canvas = app.scratch;
    let {old_frame: Canvas = app.snapshot, new_frame: Canvas = app.canvas};
    gfx::{
        clear(&mut composed, background),
        blit_shifted(&mut composed, &old_frame, old_x, old_y),
        blit_shifted(&mut composed, &new_frame, new_x, new_y),
    }
    app.canvas = composed;
    app.scratch = new_frame;
}

// --- Frame presentation -----------------------------------------------------

// Draw the scene fade, upload the canvas and pace the loop at 60 Hz.
pub fn end_frame(app: &mut App) {
    if app.transition > 0.0 {
        var distance: f64 = app.transition - FADE_HALF;
        if distance < 0.0 {
            distance = -distance
        }
        var amount: i64 = ((1.0 - distance * 2.0) * (OVERLAY_MAX as f64)) as i64;
        if amount < 0 {
            amount = 0
        }
        if amount > OVERLAY_MAX {
            amount = OVERLAY_MAX
        }
        unsafe {
            app |> overlay(FADE_COLOR, amount);
        }
    }
    if !app.resize_pending {
        var {written: i64 = 0, failure: error? = null};
        written,
        failure = &app.window |> window::put_image(app.canvas.width,
            app.canvas.height,
            app.canvas.pixels);
        if failure != null {
            app.running = false
        }
    }
    app.frame += 1;

    if app.fps_cap > 0 {
        var {now: i64 = 0, time_error: error? = null};
        now, time_error = time::now_ns();
        if time_error == null {
            let {
                target: i64 = NANOS_PER_SECOND / app.fps_cap,
                elapsed: i64 = now - app.frame_started
            };
            if elapsed < target {
                var {slept: i64 = 0, sleep_error: error? = null};
                slept, sleep_error = target - elapsed |> time::sleep_ns();
            }
        }
    }
}

// --- App methods ------------------------------------------------------------
//
// Thin forwarding wrappers so a game can write `app.text(...)` and
// `app.just_pressed(ACTION_ACCEPT)` instead of passing `&mut app` to every
// free function. The free functions remain the implementation; the window
// backend (Wayland or X11) is chosen once inside `empty_app`/`open`.

pub class App {
    pub fn open(self: &mut App, width: i64, height: i64, title: &str) -> error? {
        self |> open(width, height, title)
    }

    pub fn open_fullscreen(self: &mut App, width: i64, height: i64, title: &str) -> error? {
        self |> open_fullscreen(width, height, title)
    }

    pub fn close(self: &mut App) {
        self |> close();
    }

    pub fn is_running(self: &App) -> bool {
        self |> running()
    }

    pub fn audio_enabled(self: &App) -> bool {
        self |> audio_enabled()
    }

    pub fn begin_frame(self: &mut App) {
        self |> begin_frame();
    }

    pub fn end_frame(self: &mut App) {
        self |> end_frame();
    }

    pub fn go_to(self: &mut App, scene: i64) {
        self |> go_to(scene);
    }

    // Read the held mask once and test it against ACTION_* bits locally:
    // `if app.down() & ACTION_LEFT != 0 { ... }` avoids one call per action.
    pub fn down(self: &App) -> i64 {
        self.input.held
    }

    pub fn just_pressed(self: &App, action: i64) -> bool {
        self |> just_pressed(action)
    }

    pub fn just_released(self: &App, action: i64) -> bool {
        self |> just_released(action)
    }

    pub fn clear(self: &mut App, color: u32) {
        self |> clear(color);
    }

    pub fn fill_rect(self: &mut App, x: i64, y: i64, width: i64, height: i64, color: u32) {
        self |> fill_rect(x, y, width, height, color);
    }

    pub fn rect(self: &mut App, x: i64, y: i64, width: i64, height: i64, color: u32) {
        self |> rect(x, y, width, height, color);
    }

    pub fn line(self: &mut App, x0: i64, y0: i64, x1: i64, y1: i64, color: u32) {
        self |> line(x0, y0, x1, y1, color);
    }

    pub fn fill_circle(self: &mut App, x: i64, y: i64, radius: i64, color: u32) {
        self |> fill_circle(x, y, radius, color);
    }

    pub fn circle(self: &mut App, x: i64, y: i64, radius: i64, color: u32) {
        self |> circle(x, y, radius, color);
    }

    pub fn gradient(self: &mut App, top: u32, bottom: u32) {
        self |> gradient(top, bottom);
    }

    pub fn glyph(self: &mut App, x: i64, y: i64, code: i64, color: u32, scale: i64) {
        self |> glyph(x, y, code, color, scale);
    }

    pub fn text_size(self: &mut App, scale: i64) {
        self |> text_size(scale);
    }

    pub fn text(self: &mut App, x: i64, y: i64, value: &str, color: u32) {
        self |> text(x, y, value, color);
    }

    pub fn text_centered(self: &mut App, center_x: i64, y: i64, value: &str, color: u32) {
        self |> text_centered(center_x, y, value, color);
    }

    pub fn text_wrapped_centered(
        self: &mut App,
        center_x: i64,
        y: i64,
        value: &str,
        max_width: f64,
        color: u32) -> i64 {
        self |> text_wrapped_centered(center_x, y, value, max_width, color)
    }

    pub fn number(self: &mut App, x: i64, y: i64, value: i64, color: u32, scale: i64) {
        self |> number(x, y, value, color, scale);
    }

    pub fn overlay(self: &mut App, color: u32, strength: i64) {
        self |> overlay(color, strength);
    }

    pub fn hovered(self: &App, x: i64, y: i64, width: i64, height: i64) -> bool {
        if !self.input.inside {
            ret false
        }
        self.input.mouse_x >= x && self.input.mouse_x < x + width && self.input.mouse_y >= y && self.input.mouse_y < y + height
    }

    pub fn button(self: &mut App, center_x: i64, y: i64, label: &str) -> Button {
        self |> button(center_x, y, label)
    }

    pub fn button_big(self: &mut App, center_x: i64, y: i64, label: &str) -> Button {
        self |> button_big(center_x, y, label)
    }

    pub fn beep(self: &mut App, frequency: f64, milliseconds: i64, volume: i64) {
        self |> beep(frequency, milliseconds, volume);
    }

    pub fn set_fps_cap(self: &mut App, cap: i64) {
        self |> set_fps_cap(cap);
    }

    pub fn set_cursor_visible(self: &mut App, visible: bool) {
        self |> set_cursor_visible(visible);
    }

    pub fn move_with_input(self: &App, x: &mut f64, y: &mut f64, speed: f64) {
        self |> move_with_input(x, y, speed);
    }

    pub fn set_music(self: &mut App, track: i64) {
        self |> set_music(track);
    }

    pub fn stop_music(self: &mut App) {
        self |> stop_music();
    }

    pub fn set_music_from(self: &mut App, track: i64, step: i64) {
        self |> set_music_from(track, step);
    }

    pub fn set_music_volume(self: &App, percent: i64) {
        percent |> set_music_volume();
    }

    pub fn set_sfx_volume(self: &App, percent: i64) {
        percent |> set_sfx_volume();
    }
}
