// A display window that picks its backend at runtime.
//
// `open` tries the Wayland backend first, because it is the modern protocol and
// needs no X server. When the Wayland socket is missing, the compositor lacks
// the required globals, or setup fails for any other reason, the same value
// falls back to the X11 backend. Programs use this module exactly like
// `std::display::x11`:
//
//     use std::display::window;
//
//     var surface: Surface = window::empty_window();
//     let failure: error? = window::open(&mut surface, 640, 400, "hello");
//     if failure != null { ret failure; }
//     var keymap: Keyboard = window::load_keymap(&surface);
//     // draw ...
//     window::put_image(&surface, 640, 400, canvas.pixels);
//     var event: InputEvent = window::empty_event();
//     window::next_event(&surface, 16, &mut event);
//     if event.kind == window::EVENT_CLOSE { /* closed */ }
//     window::free_keymap(&mut keymap);
//     window::close(&mut surface);
//
// Event kinds and keysyms are the same on both backends. `key_symbol` returns
// an X11-style keysym for a Wayland evdev keycode too, so key handling does not
// branch on the backend.
//
// A session with `WAYLAND_DISPLAY` unset still tries the default socket under
// `$XDG_RUNTIME_DIR` (or `/tmp`) and then falls back cleanly.

use std::display::wayland as wayland;
use std::display::x11 as x11;

pub const {
    BACKEND_NONE: i64 = 0,
    BACKEND_AUTO: i64 = 0,
    BACKEND_WAYLAND: i64 = 1,
    BACKEND_X11: i64 = 2
};

// Event kinds, shared by both backends.
pub const {
    EVENT_NONE: i64 = 0,
    EVENT_CLOSE: i64 = 1,
    EVENT_REPAINT: i64 = 2,
    EVENT_KEY_DOWN: i64 = 3,
    EVENT_KEY_UP: i64 = 4,
    EVENT_MOUSE_DOWN: i64 = 5,
    EVENT_MOUSE_UP: i64 = 6,
    EVENT_MOUSE_MOVE: i64 = 7,
    EVENT_ENTER: i64 = 8,
    EVENT_LEAVE: i64 = 9,
    EVENT_RESIZE: i64 = 10
};

// X11 keysyms for the keys shared games use. Both backends report these.
pub const {
    KEY_BACKSPACE: i64 = 0xff08,
    KEY_TAB: i64 = 0xff09,
    KEY_ENTER: i64 = 0xff0d,
    KEY_ESCAPE: i64 = 0xff1b,
    KEY_LEFT: i64 = 0xff51,
    KEY_UP: i64 = 0xff52,
    KEY_RIGHT: i64 = 0xff53,
    KEY_DOWN: i64 = 0xff54
};

// Both backends keep their own state; the active one is selected by `backend`.
// The type names are `Surface`, `InputEvent` and `Keyboard` because the
// compiler keeps one global type namespace: `Window`, `Event` and `Keymap`
// already belong to the X11 module this one wraps.
pub type Surface {
    pub { backend: i64, x11_window: Window, wayland_window: WaylandWindow },
}

// One decoded input event, independent of the backend that produced it.
pub type InputEvent {
    pub {
        kind: i64,
        keycode: i64,
        keysym: i64,
        button: i64,
        x: i64,
        y: i64,
        state: i64,
        pressed: bool,
    },
}

// The X11 keycode table, or nothing for Wayland (its events already carry the
// mapped keysym and `key_symbol` translates evdev codes directly).
pub type Keyboard {
    pub { backend: i64, x11_keymap: Keymap },
}

pub fn empty_window() -> Surface {
    ret Surface {
        backend: BACKEND_NONE,
        x11_window: x11::empty_window(),
        wayland_window: wayland::empty_window(),
    };
}

pub fn empty_event() -> InputEvent {
    ret InputEvent {
        kind: EVENT_NONE,
        keycode: 0,
        keysym: 0,
        button: 0,
        x: 0,
        y: 0,
        state: 0,
        pressed: false,
    };
}

pub fn empty_keymap() -> Keyboard {
    ret Keyboard {
        backend: BACKEND_NONE,
        x11_keymap: x11::empty_keymap(),
    };
}

// Open a window on Wayland when possible, otherwise on X11.
pub fn open(window: &mut Surface, width: i64, height: i64, title: &str) -> error? {
    open_backend(window, width, height, title, BACKEND_AUTO)
}

// Open a fullscreen window on Wayland when possible, otherwise on X11. The
// fallback size is used only when the backend cannot report a monitor size.
pub fn open_fullscreen(window: &mut Surface, width: i64, height: i64, title: &str) -> error? {
    let wayland_failure: error? = wayland::open_fullscreen(&mut window.wayland_window,
        width,
        height,
        title);
    if wayland_failure == null {
        window.backend = BACKEND_WAYLAND;
        ret null;
    }
    let x11_failure: error? = x11::open_fullscreen(&mut window.x11_window, width, height, title);
    if x11_failure != null {
        ret x11_failure
    }
    window.backend = BACKEND_X11;
}

// Toggle fullscreen at runtime on the active backend.
pub fn set_fullscreen(window: &mut Surface, enabled: bool) -> error? {
    if window.backend == BACKEND_WAYLAND {
        ret wayland::set_fullscreen(&mut window.wayland_window, enabled)
    }
    if window.backend == BACKEND_X11 {
        ret x11::set_fullscreen(&mut window.x11_window, enabled)
    }
    error("window: the window is not open")
}

// Show or hide the pointer while it is over the window.
pub fn set_cursor_visible(window: &mut Surface, visible: bool) -> error? {
    if window.backend == BACKEND_X11 {
        ret x11::set_cursor_visible(&mut window.x11_window, visible)
    }
    if window.backend == BACKEND_WAYLAND {
        ret wayland::set_cursor_visible(&mut window.wayland_window, visible)
    }
    error("window: the window is not open")
}

// Change the size of the image the application presents when the compositor
// scales it (Wayland viewporter). The buffer is reallocated to the new size;
// put_image must then receive images of that size.
pub fn set_present_size(window: &mut Surface, width: i64, height: i64) -> error? {
    if window.backend == BACKEND_WAYLAND && window.wayland_window.viewport != 0 {
        ret wayland::set_content_size(&mut window.wayland_window, width, height)
    }
    null
}

// Size of the active window surface in pixels.
pub fn window_size(window: &Surface) -> (i64, i64) {
    if window.backend == BACKEND_WAYLAND {
        ret window.wayland_window.surface_width, window.wayland_window.surface_height
    }
    if window.backend == BACKEND_X11 {
        ret window.x11_window.width, window.x11_window.height
    }
    0, 0
}

// Open on a specific backend. `BACKEND_WAYLAND` and `BACKEND_X11` do not fall
// back, so a caller that needs a protocol gets a real error when it is not
// available. `BACKEND_AUTO` (also `BACKEND_NONE`) keeps the default order.
pub fn open_backend(
    window: &mut Surface,
    width: i64,
    height: i64,
    title: &str,
    backend: i64) -> error? {
    if window.backend != BACKEND_NONE {
        ret error("window: the window is already open")
    }

    if backend == BACKEND_WAYLAND {
        let wayland_only_failure: error? = wayland::open(&mut window.wayland_window,
            width,
            height,
            title);
        if wayland_only_failure != null {
            ret wayland_only_failure
        }
        window.backend = BACKEND_WAYLAND;
        ret null;
    }
    if backend == BACKEND_X11 {
        let x11_only_failure: error? = x11::open(&mut window.x11_window, width, height, title);
        if x11_only_failure != null {
            ret x11_only_failure
        }
        window.backend = BACKEND_X11;
        ret null;
    }
    if backend != BACKEND_AUTO {
        ret error("window: unknown display backend")
    }

    // Try the modern backend first. A missing socket or a compositor without
    // xdg_wm_base fails here and leaves nothing allocated.
    let wayland_failure: error? = wayland::open(&mut window.wayland_window, width, height, title);
    if wayland_failure == null {
        window.backend = BACKEND_WAYLAND;
        ret null;
    }

    let x11_failure: error? = x11::open(&mut window.x11_window, width, height, title);
    if x11_failure != null {
        ret x11_failure
    }
    window.backend = BACKEND_X11;
}

pub fn close(window: &mut Surface) {
    if window.backend == BACKEND_WAYLAND {
        wayland::close(&mut window.wayland_window);
    } else if window.backend == BACKEND_X11 {
        x11::close(&mut window.x11_window);
    }
    window.backend = BACKEND_NONE;
}

// Upload one BGRX/XRGB canvas to the active backend.
pub fn put_image(window: &Surface, width: i64, height: i64, pixels: *u32) -> (i64, error?) {
    if window.backend == BACKEND_WAYLAND {
        ret wayland::put_image(&window.wayland_window, width, height, pixels)
    }
    if window.backend == BACKEND_X11 {
        ret x11::put_image(&window.x11_window, width, height, pixels)
    }
    0, error("window: the window is not open")
}

fn copy_x11_event(source: &Event, target: &mut InputEvent) {
    target.kind = source.kind;
    target.keycode = source.keycode;
    target.keysym = source.keysym;
    target.button = source.button;
    target.x = source.x;
    target.y = source.y;
    target.state = source.state;
    target.pressed = source.pressed;
}

fn copy_wayland_event(source: &WaylandEvent, target: &mut InputEvent) {
    target.kind = source.kind;
    target.keycode = source.keycode;
    target.keysym = source.keysym;
    target.button = source.button;
    target.x = source.x;
    target.y = source.y;
    target.state = source.state;
    target.pressed = source.pressed;
}

// Wait up to `timeout_ms` for one event. Returns EVENT_NONE on timeout.
pub fn next_event(window: &mut Surface, timeout_ms: i64, event: &mut InputEvent) -> error? {
    event.kind = EVENT_NONE;
    event.keycode = 0;
    event.keysym = 0;
    event.button = 0;
    event.x = 0;
    event.y = 0;
    event.state = 0;
    event.pressed = false;

    if window.backend == BACKEND_WAYLAND {
        var wayland_source: WaylandEvent = wayland::empty_event();
        let wayland_failure: error? = wayland::next_event(&mut window.wayland_window,
            timeout_ms,
            &mut wayland_source);
        copy_wayland_event(&wayland_source, event);
        ret wayland_failure;
    }
    if window.backend == BACKEND_X11 {
        var x11_source: Event = x11::empty_event();
        let x11_failure: error? = x11::next_event(&mut window.x11_window,
            timeout_ms,
            &mut x11_source);
        copy_x11_event(&x11_source, event);
        ret x11_failure;
    }
    event.kind = EVENT_CLOSE;
}

// Wait up to `timeout_ms` for one event and return only its kind.
pub fn wait_event(window: &mut Surface, timeout_ms: i64) -> (i64, error?) {
    var event: InputEvent = empty_event();
    let failure: error? = next_event(window, timeout_ms, &mut event);
    event.kind, failure
}

// Load the keycode table for the active backend. Wayland needs no table.
pub fn load_keymap(window: &Surface) -> Keyboard {
    var result: Keyboard = empty_keymap();
    if window.backend == BACKEND_X11 {
        result.backend = BACKEND_X11;
        result.x11_keymap = x11::load_keymap(&window.x11_window);
    } else if window.backend == BACKEND_WAYLAND {
        result.backend = BACKEND_WAYLAND
    }
    result
}

// Translate a keycode to an X11 keysym on either backend.
pub fn key_symbol(keymap: &Keyboard, keycode: i64) -> i64 {
    if keymap.backend == BACKEND_X11 {
        ret x11::key_symbol(&keymap.x11_keymap, keycode)
    }
    if keymap.backend == BACKEND_WAYLAND {
        ret wayland::key_symbol(keycode)
    }
    0
}

pub fn free_keymap(keymap: &mut Keyboard) {
    if keymap.backend == BACKEND_X11 {
        x11::free_keymap(&mut keymap.x11_keymap);
    }
    keymap.backend = BACKEND_NONE;
}
