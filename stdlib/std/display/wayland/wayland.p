// Minimal Wayland client for Linux, written against the Wayland wire protocol.
//
// The module connects to `$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY` (defaulting to
// `/tmp/wayland-0` and `wayland-0`), binds `wl_compositor`, `wl_shm`,
// `xdg_wm_base` and, when present, `wl_seat`, and presents frames through a
// memfd-backed shared-memory buffer. It needs no libc and no libwayland: only
// `std::net` (AF_UNIX sockets) and the standard array/string modules.
//
// What it covers:
//
//   - the registry round trip and binding of the core globals;
//   - an xdg-shell toplevel with a title and app id;
//   - XRGB8888 `put_image` presentation through wl_shm;
//   - `xdg_toplevel.close` and compositor errors as EVENT_CLOSE;
//   - pointer enter/leave/motion/button events;
//   - keyboard key events, with evdev codes translated to X11-style keysyms by
//     `key_symbol`;
//   - decorations: server side when the compositor draws them, otherwise a
//     client-drawn titlebar with drag, minimize, maximize and close;
//   - runtime fullscreen toggling and compositor-driven resizes reported as
//     EVENT_RESIZE; the pool and buffer follow the new surface size.
//
// Limitations: the keymap event's file descriptor is consumed but the XKB
// keymap is not parsed, so `key_symbol` maps the common game keys (letters,
// digits, arrows, Space, Enter, Escape, Tab and Backspace) only. Only the first
// seat is used. The client-side titlebar is selected when the compositor
// answers the decoration negotiation with client_side; compositors without
// that protocol are assumed to decorate on their own.
//
//   use std::display::wayland::{WaylandWindow, WaylandEvent, empty_window, empty_event, close};
//
//   var window: WaylandWindow = empty_window();
//   let failure: error? = open(&mut window, 640, 400, "hello");
//   if failure != null { ret failure; }
//   // ... draw into a Canvas ...
//   put_image(&window, canvas.width, canvas.height, canvas.pixels);
//   var event: WaylandEvent = empty_event();
//   let polled: error? = next_event(&mut window, 16, &mut event);
//   if event.kind == EVENT_CLOSE { /* window closed */ }
//   close(&mut window);

use std::{array, net, os, path, string};

use "wayland.asm" {
    fn wl_create_shm_fd(size: i64) -> i64;
    fn wl_pwrite(fd: i64, buffer: *u8, length: i64, offset: i64) -> i64;
    fn wl_send_fd(socket: i64, data: *u8, length: i64, fd: i64) -> i64;
    fn wl_recv(socket: i64, buffer: *u8, length: i64) -> i64;
}

// WaylandEvent kinds, matching the X11 backend so callers can share dispatch code.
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

// Wayland requires client object ids to be densely packed: id N may only be
// used after N-1 has been used. Because the server can report seat capabilities
// before the first configure, fixed ids in creation order would send
// `get_pointer` before the buffer id and get the connection closed, so every
// object gets the next id at the moment it is created.
const {ID_REGISTRY: i64 = 2, ID_CALLBACK: i64 = 3, FIRST_DYNAMIC_ID: i64 = 4};

// Wayland opcodes used by the module.
const {
    DISPLAY_GET_REGISTRY: i64 = 1,
    DISPLAY_SYNC: i64 = 0,
    REGISTRY_BIND: i64 = 0,
    COMPOSITOR_CREATE_SURFACE: i64 = 0,
    SHM_CREATE_POOL: i64 = 0,
    SHM_POOL_CREATE_BUFFER: i64 = 0,
    XDG_WM_BASE_GET_XDG_SURFACE: i64 = 2,
    XDG_WM_BASE_PONG: i64 = 3,
    DECORATION_GET_TOPLEVEL_DECORATION: i64 = 1,
    DECORATION_SET_MODE: i64 = 1,
    DECORATION_MODE_CLIENT_SIDE: i64 = 1,
    DECORATION_MODE_SERVER_SIDE: i64 = 2,
    XDG_SURFACE_GET_TOPLEVEL: i64 = 1,
    XDG_SURFACE_ACK_CONFIGURE: i64 = 4,
    TOPLEVEL_SET_TITLE: i64 = 2,
    TOPLEVEL_SET_APP_ID: i64 = 3,
    TOPLEVEL_MOVE: i64 = 5,
    TOPLEVEL_SET_MAX_SIZE: i64 = 7,
    TOPLEVEL_SET_MIN_SIZE: i64 = 8,
    TOPLEVEL_SET_MAXIMIZED: i64 = 9,
    TOPLEVEL_UNSET_MAXIMIZED: i64 = 10,
    TOPLEVEL_SET_FULLSCREEN: i64 = 11,
    TOPLEVEL_UNSET_FULLSCREEN: i64 = 12,
    TOPLEVEL_SET_MINIMIZED: i64 = 13,
    SURFACE_ATTACH: i64 = 1,
    SURFACE_DAMAGE: i64 = 2,
    SURFACE_COMMIT: i64 = 6,
    BUFFER_DESTROY: i64 = 0,
    SHM_POOL_DESTROY: i64 = 1,
    SEAT_GET_POINTER: i64 = 0,
    SEAT_GET_KEYBOARD: i64 = 1,
    POINTER_SET_CURSOR: i64 = 0,
    VIEWPORTER_GET_VIEWPORT: i64 = 1,
    VIEWPORT_SET_DESTINATION: i64 = 2
};

// wl_shm pixel formats.
const FORMAT_XRGB8888: i64 = 1;

// Client-side decoration geometry. The titlebar is drawn over the top rows of
// the surface, so the content keeps the size the application renders at.
const {CSD_TITLEBAR: i64 = 28, CSD_BUTTON: i64 = 28};

// One persistent backing store for the client-side titlebar pixels. The buffer
// is allocated on first use and reused on every frame.
var {titlebar_pixels: *u32 = null, titlebar_capacity: i64 = 0};

// Setup must finish promptly: the runtime backend selector falls back to X11
// when this socket is stale or belongs to a compositor that lost its display.
const SETUP_TIMEOUT_MS: i64 = 1000;

// A Wayland window plus its presentation and input state.
pub type WaylandWindow {
    pub {
        socket: i64,
        // Content size requested by the application.
        width: i64,
        height: i64,
        // Size to restore when leaving fullscreen.
        windowed_width: i64,
        windowed_height: i64,
        // Size of the surface currently presented. The compositor can resize it
        // through xdg_toplevel.configure.
        surface_width: i64,
        surface_height: i64,
        // Size of the shared-memory buffer. With wp_viewporter it stays at the
        // size given by set_content_size and the viewport scales it to the
        // surface; without a viewport it follows the surface size.
        buffer_width: i64,
        buffer_height: i64,
        content_width: i64,
        content_height: i64,
        viewporter_global: i64,
        viewporter: i64,
        viewport: i64,
        stride: i64,
        fd: i64,
        compositor: i64,
        shm: i64,
        xdg_wm_base: i64,
        decoration_manager: i64,
        decoration: i64,
        seat: i64,
        pointer: i64,
        pointer_serial: i64,
        cursor_hidden: bool,
        cursor_surface: i64,
        cursor_pool: i64,
        cursor_buffer: i64,
        cursor_fd: i64,
        keyboard: i64,
        surface: i64,
        xdg_surface: i64,
        toplevel: i64,
        pool: i64,
        buffer: i64,
        next_id: i64,
        pending_serial: i64,
        configured: bool,
        surface_configured: bool,
        decor_mode_known: bool,
        csd: bool,
        in_titlebar: bool,
        maximized: bool,
        fullscreen: bool,
        unlock_size: bool,
        running: bool,
        open: bool,
        roundtrip_done: bool,
        mouse_x: i64,
        mouse_y: i64,
        inside: bool,
        mouse_down: bool,
        clicked: bool,
        released_click: bool,
        // Registry names reported by wl_registry.global (0 when absent).
        compositor_global: i64,
        shm_global: i64,
        xdg_global: i64,
        decoration_global: i64,
        seat_global: i64,
    },
}

// One decoded input event. `kinds` use the EVENT_* constants above.
pub type WaylandEvent {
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

pub fn empty_window() -> WaylandWindow {
    ret WaylandWindow {
        socket: -1,
        width: 0,
        height: 0,
        windowed_width: 0,
        windowed_height: 0,
        surface_width: 0,
        surface_height: 0,
        buffer_width: 0,
        buffer_height: 0,
        content_width: 0,
        content_height: 0,
        viewporter_global: 0,
        viewporter: 0,
        viewport: 0,
        stride: 0,
        fd: -1,
        compositor: 0,
        shm: 0,
        xdg_wm_base: 0,
        decoration_manager: 0,
        decoration: 0,
        seat: 0,
        pointer: 0,
        pointer_serial: 0,
        cursor_hidden: false,
        cursor_surface: 0,
        cursor_pool: 0,
        cursor_buffer: 0,
        cursor_fd: -1,
        keyboard: 0,
        surface: 0,
        xdg_surface: 0,
        toplevel: 0,
        pool: 0,
        buffer: 0,
        next_id: FIRST_DYNAMIC_ID,
        pending_serial: 0,
        configured: false,
        surface_configured: false,
        decor_mode_known: false,
        csd: false,
        in_titlebar: false,
        maximized: false,
        fullscreen: false,
        unlock_size: false,
        running: false,
        open: false,
        roundtrip_done: false,
        mouse_x: 0,
        mouse_y: 0,
        inside: false,
        mouse_down: false,
        clicked: false,
        released_click: false,
        compositor_global: 0,
        shm_global: 0,
        xdg_global: 0,
        decoration_global: 0,
        seat_global: 0,
    };
}

pub fn empty_event() -> WaylandEvent {
    ret WaylandEvent {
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

// --- Wire helpers -----------------------------------------------------------

fn push_byte(out: &mut u8[], value: u8) {
    out.push(value);
}

fn push_u32(out: &mut u8[], value: i64) {
    push_byte(out, (value & 255) as u8);
    push_byte(out, (value >> 8 & 255) as u8);
    push_byte(out, (value >> 16 & 255) as u8);
    push_byte(out, (value >> 24 & 255) as u8);
}

fn pad4(out: &mut u8[], length: i64) {
    var padding: i64 = (4 - length % 4) % 4;
    while padding > 0 {
        push_byte(out, 0);
        padding -= 1;
    }
}

// Wayland strings are a u32 length that includes the NUL, then the bytes and
// NUL, padded to a multiple of four.
fn push_string(out: &mut u8[], value: &str) {
    let {text_length: i64 = value.byte_len(), encoded_length: i64 = text_length + 1};
    push_u32(out, encoded_length);
    let source: *u8 = value.as_ptr() as *u8;
    var index: i64 = 0;
    while index < text_length {
        push_byte(out, source[index]);
        index += 1;
    }
    push_byte(out, 0);
    pad4(out, encoded_length);
}

// Start a request: eight header bytes that `finish` patches once the payload is
// complete.
fn begin_request() -> u8[] {
    var {out: u8[] = array::new<u8>(16), index: i64 = 0};
    while index < 8 {
        out.push(0);
        index += 1;
    }
    out
}

// Write the object id and the `(size << 16) | opcode` header word.
fn finish_request(out: &mut u8[], object: i64, opcode: i64) {
    let size: i64 = len(*out);
    (*out)[0] = (object & 255) as u8;
    (*out)[1] = (object >> 8 & 255) as u8;
    (*out)[2] = (object >> 16 & 255) as u8;
    (*out)[3] = (object >> 24 & 255) as u8;
    (*out)[4] = (opcode & 255) as u8;
    (*out)[5] = (opcode >> 8 & 255) as u8;
    (*out)[6] = (size & 255) as u8;
    (*out)[7] = (size >> 8 & 255) as u8;
}

@unsafe
fn u32_at(base: *u8, index: i64) -> i64 {
    (base[index] as i64) | ((base[index + 1] as i64) << 8) | ((base[index + 2] as i64) << 16) | ((base[index + 3] as i64) << 24)
}

@unsafe
fn write_u32_at(base: *u8, offset: i64, value: i64) {
    base[offset] = (value & 255) as u8;
    base[offset + 1] = (value >> 8 & 255) as u8;
    base[offset + 2] = (value >> 16 & 255) as u8;
    base[offset + 3] = (value >> 24 & 255) as u8;
}

@unsafe
fn signed_at(base: *u8, index: i64) -> i64 {
    (u32_at(base, index) as i32) as i64
}

@unsafe
fn string_at(base: *u8, offset: i64) -> String {
    let {encoded: i64 = u32_at(base, offset), text_length: i64 = encoded - 1};
    var {result: String = string::new(text_length), index: i64 = 0};
    while index < text_length {
        result.push(base[offset + 4 + index] as i8);
        index += 1;
    }
    result
}

fn send_request(socket: i64, request: &u8[]) -> error? {
    let length: i64 = len(*request);
    if length <= 0 {
        ret null
    }
    var {written: i64 = 0, failure: error? = null};
    written, failure = net::send_bytes(socket, &raw (*request)[0], length);
    if failure != null {
        ret failure
    }
    if written != length {
        ret error("wayland: short write to the display socket")
    }
}

fn send_message_bytes(socket: i64, base: *u8, length: i64) -> error? {
    if length <= 0 {
        ret null
    }
    var {written: i64 = 0, failure: error? = null};
    written, failure = net::send_bytes(socket, base, length);
    if failure != null {
        ret failure
    }
    if written != length {
        ret error("wayland: short write to the display socket")
    }
}

fn send_request_with_fd(socket: i64, request: &u8[], fd: i64) -> error? {
    let length: i64 = len(*request);
    if length <= 0 {
        ret null
    }
    let written: i64 = wayland::wl_send_fd(socket, &raw (*request)[0], length, fd);
    if written < 0 {
        ret error("wayland: cannot send the shared-memory descriptor")
    }
    if written != length {
        ret error("wayland: short write to the display socket")
    }
}

fn read_exact(socket: i64, base: *u8, count: i64) -> error? {
    var position: i64 = 0;
    while position < count {
        var received: i64 = 0;
        let target: *u8 = (base as i64 + position) as *u8;
        received = wayland::wl_recv(socket, target, count - position);
        if received < 0 {
            ret error("wayland: cannot read the display socket")
        }
        if received == 0 {
            ret error("wayland: the display socket closed")
        }
        position += received;
    }
}

// Read one protocol message into the caller's fixed buffer. The body excludes
// the eight-byte header; returns its length in bytes (0 when empty).
fn read_message(
    socket: i64,
    object: &mut i64,
    opcode: &mut i64,
    base: *u8,
    capacity: i64) -> (i64, error?) {
    var {header: u8[8] = [0; 8], failure: error? = read_exact(socket, &raw header[0], 8)};
    if failure != null {
        ret 0, failure
    }
    let header_base: *u8 = &raw header[0];
    *object = u32_at(header_base, 0);
    let second: i64 = u32_at(header_base, 4);
    *opcode = second & 65535;
    let {size: i64 = second >> 16, body_length: i64 = size - 8};
    if body_length < 0 {
        ret 0, error("wayland: malformed message")
    }
    if body_length > capacity {
        ret 0, error("wayland: event message is too large")
    }
    if body_length > 0 {
        failure = read_exact(socket, base, body_length)
    }
    body_length, failure
}

// --- Session setup ----------------------------------------------------------

fn display_path() -> String {
    var runtime: String = os::getenv("XDG_RUNTIME_DIR");
    if runtime.byte_len() == 0 {
        runtime.free();
        runtime = string::from_str("/tmp");
    }
    var name: String = os::getenv("WAYLAND_DISPLAY");
    if name.byte_len() == 0 {
        name.free();
        name = string::from_str("wayland-0");
    }
    let joined: String = path::join(runtime.as_str(), name.as_str());
    runtime.free();
    name.free();
    joined
}

// Reserve the next client object id. Callers reserve right before sending the
// request that creates the object, so ids always reach the server in order.
fn alloc_id(window: &mut WaylandWindow) -> i64 {
    let id: i64 = window.next_id;
    window.next_id += 1;
    id
}

fn bind(
    window: &WaylandWindow,
    registry_name: i64,
    interface: &str,
    version: i64,
    new_id: i64) -> error? {
    var request: u8[] = begin_request();
    push_u32(&mut request, registry_name);
    push_string(&mut request, interface);
    push_u32(&mut request, version);
    push_u32(&mut request, new_id);
    finish_request(&mut request, ID_REGISTRY, REGISTRY_BIND);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn create_surface(window: &mut WaylandWindow) -> error? {
    let surface_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, surface_id);
    finish_request(&mut request, window.compositor, COMPOSITOR_CREATE_SURFACE);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }
    window.surface = surface_id;
}

fn create_xdg_surface(window: &mut WaylandWindow) -> error? {
    let xdg_surface_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, xdg_surface_id);
    push_u32(&mut request, window.surface);
    finish_request(&mut request, window.xdg_wm_base, XDG_WM_BASE_GET_XDG_SURFACE);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }
    window.xdg_surface = xdg_surface_id;
}

fn create_toplevel(window: &mut WaylandWindow, title: &str) -> error? {
    let toplevel_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, toplevel_id);
    finish_request(&mut request, window.xdg_surface, XDG_SURFACE_GET_TOPLEVEL);
    var failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }
    window.toplevel = toplevel_id;

    request = begin_request();
    push_string(&mut request, title);
    finish_request(&mut request, window.toplevel, TOPLEVEL_SET_TITLE);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }

    request = begin_request();
    push_string(&mut request, "protea");
    finish_request(&mut request, window.toplevel, TOPLEVEL_SET_APP_ID);
    failure = send_request(window.socket, &request);
    request.free();
    failure
}

// Ask the compositor to draw the titlebar and the close/minimize/maximize
// buttons. Without this negotiation the toplevel stays undecorated, so there is
// no drag handle and no window buttons. The mode is a request: the compositor
// answers with its configure event and may still choose client-side
// decorations, which this client does not draw.
fn create_toplevel_decoration(window: &mut WaylandWindow) -> error? {
    if window.decoration_manager == 0 {
        ret null
    }
    let decoration_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, decoration_id);
    push_u32(&mut request, window.toplevel);
    finish_request(&mut request, window.decoration_manager, DECORATION_GET_TOPLEVEL_DECORATION);
    var failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }
    window.decoration = decoration_id;

    request = begin_request();
    push_u32(&mut request, DECORATION_MODE_SERVER_SIDE);
    finish_request(&mut request, decoration_id, DECORATION_SET_MODE);
    failure = send_request(window.socket, &request);
    request.free();
    failure
}

fn commit_surface(window: &WaylandWindow) -> error? {
    var request: u8[] = begin_request();
    finish_request(&mut request, window.surface, SURFACE_COMMIT);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn create_shm_pool(window: &mut WaylandWindow) -> error? {
    let {
        size: i64 = window.stride * window.buffer_height,
        fd: i64 = wayland::wl_create_shm_fd(size)
    };
    if fd < 0 {
        ret error("wayland: cannot create the shared-memory buffer")
    }
    window.fd = fd;
    let pool_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, pool_id);
    // A file descriptor has no word on the wire: it travels only in the
    // SCM_RIGHTS control data of this message, so `size` follows `pool_id`
    // directly. Adding a placeholder here shifts the size argument.
    push_u32(&mut request, size);
    finish_request(&mut request, window.shm, SHM_CREATE_POOL);
    let failure: error? = send_request_with_fd(window.socket, &request, fd);
    request.free();
    if failure != null {
        ret failure
    }
    window.pool = pool_id;
}

fn create_buffer(window: &mut WaylandWindow) -> error? {
    let buffer_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, buffer_id);
    push_u32(&mut request, 0);
    // offset
    push_u32(&mut request, window.buffer_width);
    push_u32(&mut request, window.buffer_height);
    push_u32(&mut request, window.stride);
    push_u32(&mut request, FORMAT_XRGB8888);
    finish_request(&mut request, window.pool, SHM_POOL_CREATE_BUFFER);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }
    window.buffer = buffer_id;
}

fn attach_and_commit(window: &WaylandWindow) -> error? {
    // Fixed stack packet: attach + damage + commit concatenated into one socket
    // write, so presenting a frame costs one send syscall instead of three.
    var message: u8[52] = [0; 52];
    let base: *u8 = &raw message[0];
    unsafe {
        write_u32_at(base, 0, window.surface);
        write_u32_at(base, 4, 20 << 16 | SURFACE_ATTACH);
        write_u32_at(base, 8, window.buffer);
        write_u32_at(base, 12, 0);
        write_u32_at(base, 16, 0);
        write_u32_at(base, 20, window.surface);
        write_u32_at(base, 24, 24 << 16 | SURFACE_DAMAGE);
        write_u32_at(base, 28, 0);
        write_u32_at(base, 32, 0);
        write_u32_at(base, 36, window.surface_width);
        write_u32_at(base, 40, window.surface_height);
        write_u32_at(base, 44, window.surface);
        write_u32_at(base, 48, 8 << 16 | SURFACE_COMMIT);
    }
    send_message_bytes(window.socket, base, 52)
}

fn destroy_object(window: &WaylandWindow, object: i64, opcode: i64) -> error? {
    var request: u8[] = begin_request();
    finish_request(&mut request, object, opcode);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn set_viewport_destination(window: &WaylandWindow) -> error? {
    if window.viewport == 0 {
        ret null
    }
    var request: u8[] = begin_request();
    push_u32(&mut request, window.surface_width);
    push_u32(&mut request, window.surface_height);
    finish_request(&mut request, window.viewport, VIEWPORT_SET_DESTINATION);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

// Allocate a fresh pool and buffer at buffer_width x buffer_height, attach it
// and release the previous buffer after the commit that replaces it.
fn replace_buffer(window: &mut WaylandWindow) -> error? {
    let {old_buffer: i64 = window.buffer, old_pool: i64 = window.pool, old_fd: i64 = window.fd};
    window.stride = window.buffer_width * 4;
    var failure: error? = create_shm_pool(window);
    if failure != null {
        ret failure
    }
    failure = create_buffer(window);
    if failure != null {
        ret failure
    }
    if window.viewport != 0 {
        failure = set_viewport_destination(window);
        if failure != null {
            ret failure
        }
    }
    failure = attach_and_commit(window);
    if failure != null {
        ret failure
    }
    if old_buffer != 0 {
        failure = destroy_object(window, old_buffer, BUFFER_DESTROY);
        if failure != null {
            ret failure
        }
    }
    if old_pool != 0 {
        failure = destroy_object(window, old_pool, SHM_POOL_DESTROY);
        if failure != null {
            ret failure
        }
    }
    if old_fd >= 0 {
        net::close(old_fd);
    }
}

// Set the client image size for the viewport path. The buffer is reallocated
// when the size changes and the compositor scales it to the surface.
pub fn set_content_size(window: &mut WaylandWindow, width: i64, height: i64) -> error? {
    if !window.open || window.fd < 0 || !window.configured {
        ret error("wayland: window is not ready")
    }
    var {new_width: i64 = width, new_height: i64 = height};
    if new_width < 1 {
        new_width = 1
    }
    if new_height < 1 {
        new_height = 1
    }
    if window.content_width == new_width && window.content_height == new_height && window.buffer_width == new_width && window.buffer_height == new_height {
        ret null
    }
    window.content_width = new_width;
    window.content_height = new_height;
    window.buffer_width = new_width;
    window.buffer_height = new_height;
    replace_buffer(window)
}

// Follow a surface resize. With wp_viewporter the buffer stays at its content
// size and only the destination size changes, so the compositor scales the
// frame. Without it, allocate a fresh pool and buffer at the surface size and
// present them; the previous buffer is released once the new one is committed.
fn resize_surface(window: &mut WaylandWindow, width: i64, height: i64) -> error? {
    var {new_width: i64 = width, new_height: i64 = height};
    if new_width < 1 {
        new_width = 1
    }
    if new_height < 1 {
        new_height = 1
    }

    window.surface_width = new_width;
    window.surface_height = new_height;

    if window.viewport != 0 && window.buffer != 0 {
        var destination_failure: error? = set_viewport_destination(window);
        if destination_failure != null {
            ret destination_failure
        }
        ret attach_and_commit(window)
    }

    if window.viewport != 0 {
        window.buffer_width = window.content_width;
        window.buffer_height = window.content_height;
    } else {
        window.buffer_width = new_width;
        window.buffer_height = new_height;
    }
    replace_buffer(window)
}

fn toplevel_size_limit(window: &WaylandWindow, opcode: i64, width: i64, height: i64) -> error? {
    var request: u8[] = begin_request();
    push_u32(&mut request, width);
    push_u32(&mut request, height);
    finish_request(&mut request, window.toplevel, opcode);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn toplevel_move(window: &WaylandWindow, serial: i64) -> error? {
    if window.seat == 0 || serial == 0 {
        ret null
    }
    var request: u8[] = begin_request();
    push_u32(&mut request, window.seat);
    push_u32(&mut request, serial);
    finish_request(&mut request, window.toplevel, TOPLEVEL_MOVE);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn toplevel_set_maximized(window: &WaylandWindow) -> error? {
    destroy_object(window, window.toplevel, TOPLEVEL_SET_MAXIMIZED)
}

fn toplevel_set_fullscreen(window: &WaylandWindow, enabled: bool) -> error? {
    var request: u8[] = begin_request();
    if enabled {
        push_u32(&mut request, 0);
        finish_request(&mut request, window.toplevel, TOPLEVEL_SET_FULLSCREEN);
    } else {
        finish_request(&mut request, window.toplevel, TOPLEVEL_UNSET_FULLSCREEN);
    }
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn toplevel_unset_maximized(window: &WaylandWindow) -> error? {
    destroy_object(window, window.toplevel, TOPLEVEL_UNSET_MAXIMIZED)
}

fn toplevel_set_minimized(window: &WaylandWindow) -> error? {
    destroy_object(window, window.toplevel, TOPLEVEL_SET_MINIMIZED)
}

fn ack_configure(window: &mut WaylandWindow, serial: i64) -> error? {
    var request: u8[] = begin_request();
    push_u32(&mut request, serial);
    finish_request(&mut request, window.xdg_surface, XDG_SURFACE_ACK_CONFIGURE);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn pong(window: &mut WaylandWindow, serial: i64) -> error? {
    var request: u8[] = begin_request();
    push_u32(&mut request, serial);
    finish_request(&mut request, window.xdg_wm_base, XDG_WM_BASE_PONG);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

fn get_pointer(window: &mut WaylandWindow) -> error? {
    let pointer_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, pointer_id);
    finish_request(&mut request, window.seat, SEAT_GET_POINTER);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }
    window.pointer = pointer_id;
}

fn get_keyboard(window: &mut WaylandWindow) -> error? {
    let keyboard_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, keyboard_id);
    finish_request(&mut request, window.seat, SEAT_GET_KEYBOARD);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure
    }
    window.keyboard = keyboard_id;
}

fn pointer_set_cursor(
    window: &WaylandWindow,
    surface: i64,
    hotspot_x: i64,
    hotspot_y: i64) -> error? {
    if window.pointer == 0 || window.pointer_serial == 0 {
        ret null
    }
    var request: u8[] = begin_request();
    push_u32(&mut request, window.pointer_serial);
    push_u32(&mut request, surface);
    push_u32(&mut request, hotspot_x);
    push_u32(&mut request, hotspot_y);
    finish_request(&mut request, window.pointer, POINTER_SET_CURSOR);
    let failure: error? = send_request(window.socket, &request);
    request.free();
    failure
}

// Build a small arrow cursor surface with its own shm pool. The buffer is
// ARGB8888: transparent outside, a white arrow with a dark outline.
fn ensure_cursor_surface(window: &mut WaylandWindow) -> error? {
    if window.cursor_surface != 0 {
        ret null
    }
    let {size: i64 = 24, stride: i64 = 96, byte_count: i64 = 2304};
    let fd: i64 = wayland::wl_create_shm_fd(byte_count);
    if fd < 0 {
        ret error("wayland: cannot create the cursor shared-memory buffer")
    }
    var pixels: u32[576] = [0; 576];
    var row: i64 = 0;
    while row < size {
        var col: i64 = 0;
        while col < size {
            var color: u32 = 0;
            if row < 12 {
                if col <= row {
                    if row == 0 || col == 0 || col == row {
                        color = 0xFF181818
                    } else {
                        color = 0xFFF6F6F6
                    }
                }
            } else if row < 20 {
                if col >= 5 && col <= 9 {
                    if col == 5 || col == 9 || row == 19 {
                        color = 0xFF181818
                    } else {
                        color = 0xFFF6F6F6
                    }
                }
            }
            pixels[row * size + col] = color;
            col += 1;
        }
        row += 1;
    }
    let pixel_address: *u32 = &raw pixels[0];
    let written: i64 = wayland::wl_pwrite(fd, pixel_address as *u8, byte_count, 0);
    if written != byte_count {
        net::close(fd);
        ret error("wayland: cannot write the cursor shared-memory buffer")
    }

    let pool_id: i64 = alloc_id(window);
    var request: u8[] = begin_request();
    push_u32(&mut request, pool_id);
    push_u32(&mut request, byte_count);
    finish_request(&mut request, window.shm, SHM_CREATE_POOL);
    var failure: error? = send_request_with_fd(window.socket, &request, fd);
    request.free();
    if failure != null {
        net::close(fd);
        ret failure
    }

    let buffer_id: i64 = alloc_id(window);
    request = begin_request();
    push_u32(&mut request, buffer_id);
    push_u32(&mut request, 0);
    push_u32(&mut request, size);
    push_u32(&mut request, size);
    push_u32(&mut request, stride);
    // ARGB8888
    push_u32(&mut request, 0);
    finish_request(&mut request, pool_id, SHM_POOL_CREATE_BUFFER);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        net::close(fd);
        ret failure
    }

    let surface_id: i64 = alloc_id(window);
    request = begin_request();
    push_u32(&mut request, surface_id);
    finish_request(&mut request, window.compositor, COMPOSITOR_CREATE_SURFACE);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        net::close(fd);
        ret failure
    }

    request = begin_request();
    push_u32(&mut request, buffer_id);
    push_u32(&mut request, 0);
    push_u32(&mut request, 0);
    finish_request(&mut request, surface_id, SURFACE_ATTACH);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        net::close(fd);
        ret failure
    }

    request = begin_request();
    push_u32(&mut request, 0);
    push_u32(&mut request, 0);
    push_u32(&mut request, size);
    push_u32(&mut request, size);
    finish_request(&mut request, surface_id, SURFACE_DAMAGE);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        net::close(fd);
        ret failure
    }

    request = begin_request();
    finish_request(&mut request, surface_id, SURFACE_COMMIT);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        net::close(fd);
        ret failure
    }

    window.cursor_fd = fd;
    window.cursor_pool = pool_id;
    window.cursor_buffer = buffer_id;
    window.cursor_surface = surface_id;
}

// Show or hide the pointer over the window. Hiding sets a null cursor surface;
// showing restores a small arrow cursor surface built by this client.
pub fn set_cursor_visible(window: &mut WaylandWindow, visible: bool) -> error? {
    if !window.open {
        ret error("wayland: the window is closed")
    }
    window.cursor_hidden = !visible;
    if !visible {
        ret pointer_set_cursor(window, 0, 0, 0)
    }
    let failure: error? = ensure_cursor_surface(window);
    if failure != null {
        ret failure
    }
    pointer_set_cursor(window, window.cursor_surface, 0, 0)
}

// Translate a Linux evdev keycode (what Wayland delivers) into the X11 keysym
// the shared backend API returns. Only the keys the engine and examples use
// are mapped; everything else reports 0.
pub fn key_symbol(keycode: i64) -> i64 {
    if keycode == 29 || keycode == 97 {
        if keycode == 29 { ret 0xffe3 }
        ret 0xffe4
        // Control
    }
    if keycode == 42 || keycode == 54 {
        if keycode == 42 { ret 0xffe1 }
        ret 0xffe2
        // Shift
    }
    if keycode == 1 {
        ret 0xff1b
        // Escape
    }
    if keycode == 14 {
        ret 0xff08
        // Backspace
    }
    if keycode == 111 {
        ret 0xffff
        // Delete
    }
    if keycode == 15 {
        ret 0xff09
        // Tab
    }
    if keycode == 28 {
        ret 0xff0d
        // Return
    }
    if keycode == 57 {
        ret 32
        // Space
    }
    if keycode == 103 {
        ret 0xff52
        // Up
    }
    if keycode == 105 {
        ret 0xff51
        // Left
    }
    if keycode == 106 {
        ret 0xff53
        // Right
    }
    if keycode == 108 {
        ret 0xff54
        // Down
    }
    if keycode == 16 {
        ret 113
        // q
    }
    if keycode == 17 {
        ret 119
        // w
    }
    if keycode == 18 {
        ret 101
        // e
    }
    if keycode == 19 {
        ret 114
        // r
    }
    if keycode == 20 {
        ret 116
        // t
    }
    if keycode == 21 {
        ret 121
        // y
    }
    if keycode == 22 {
        ret 117
        // u
    }
    if keycode == 23 {
        ret 105
        // i
    }
    if keycode == 24 {
        ret 111
        // o
    }
    if keycode == 25 {
        ret 112
        // p
    }
    if keycode == 30 {
        ret 97
        // a
    }
    if keycode == 31 {
        ret 115
        // s
    }
    if keycode == 32 {
        ret 100
        // d
    }
    if keycode == 33 {
        ret 102
        // f
    }
    if keycode == 34 {
        ret 103
        // g
    }
    if keycode == 35 {
        ret 104
        // h
    }
    if keycode == 36 {
        ret 106
        // j
    }
    if keycode == 37 {
        ret 107
        // k
    }
    if keycode == 38 {
        ret 108
        // l
    }
    if keycode == 44 {
        ret 122
        // z
    }
    if keycode == 45 {
        ret 120
        // x
    }
    if keycode == 46 {
        ret 99
        // c
    }
    if keycode == 47 {
        ret 118
        // v
    }
    if keycode == 48 {
        ret 98
        // b
    }
    if keycode == 49 {
        ret 110
        // n
    }
    if keycode == 50 {
        ret 109
        // m
    }
    if keycode >= 2 && keycode <= 10 {
        ret 48 + keycode - 1
        // 1..9
    }
    if keycode == 11 {
        ret 48
        // 0
    }
    0
}

// --- Client-side decorations ------------------------------------------------

fn rgb(red: i64, green: i64, blue: i64) -> u32 {
    ((red & 255) << 16 | (green & 255) << 8 | blue & 255) as u32
}

type CsdRect {
    pub { x: i64, y: i64, w: i64, h: i64 },
}

@unsafe
fn chrome_fill(chrome: *u32, width: i64, area: CsdRect, color: u32) {
    var row: i64 = area.y;
    while row < area.y + area.h {
        var column: i64 = area.x;
        while column < area.x + area.w {
            chrome[row * width + column] = color;
            column += 1;
        }
        row += 1;
    }
}

// Return 1 for minimize, 2 for maximize and 3 for close, or 0 for the rest of
// the titlebar. Coordinates are relative to the surface.
fn csd_button_at(window: &WaylandWindow, x: i64, y: i64) -> i64 {
    if !window.csd || y < 0 || y >= CSD_TITLEBAR {
        ret 0
    }
    if window.surface_width < CSD_BUTTON * 3 {
        ret 0
    }
    let {
        close_x: i64 = window.surface_width - CSD_BUTTON,
        maximize_x: i64 = close_x - CSD_BUTTON,
        minimize_x: i64 = maximize_x - CSD_BUTTON
    };
    if x >= close_x && x < window.surface_width {
        ret 3
    }
    if x >= maximize_x && x < close_x {
        ret 2
    }
    if x >= minimize_x && x < maximize_x {
        ret 1
    }
    0
}

@unsafe
fn draw_titlebar(width: i64, chrome: *u32, hover: i64) {
    let {
        background: u32 = rgb(32, 36, 46),
        border: u32 = rgb(58, 64, 80),
        hover_color: u32 = rgb(52, 58, 72),
        close_hover: u32 = rgb(190, 55, 55),
        symbol: u32 = rgb(220, 226, 238)
    };

    var row: i64 = 0;
    while row < CSD_TITLEBAR {
        var column: i64 = 0;
        while column < width {
            var color: u32 = background;
            if row == CSD_TITLEBAR - 1 {
                color = border
            }
            chrome[row * width + column] = color;
            column += 1;
        }
        row += 1;
    }

    if width < CSD_BUTTON * 3 {
        ret
    }
    let {
        close_x: i64 = width - CSD_BUTTON,
        maximize_x: i64 = close_x - CSD_BUTTON,
        minimize_x: i64 = maximize_x - CSD_BUTTON
    };

    if hover == 3 {
        chrome_fill(chrome,
            width,
            CsdRect { x: close_x, y: 0, w: CSD_BUTTON, h: CSD_TITLEBAR - 1 },
            close_hover);
    } else if hover == 2 {
        chrome_fill(chrome,
            width,
            CsdRect { x: maximize_x, y: 0, w: CSD_BUTTON, h: CSD_TITLEBAR - 1 },
            hover_color);
    } else if hover == 1 {
        chrome_fill(chrome,
            width,
            CsdRect { x: minimize_x, y: 0, w: CSD_BUTTON, h: CSD_TITLEBAR - 1 },
            hover_color);
    }

    // minimize: a short underline
    chrome_fill(chrome, width, CsdRect { x: minimize_x + 9, y: 18, w: 10, h: 2 }, symbol);
    // maximize: a square outline
    chrome_fill(chrome, width, CsdRect { x: maximize_x + 9, y: 9, w: 10, h: 2 }, symbol);
    chrome_fill(chrome, width, CsdRect { x: maximize_x + 9, y: 17, w: 10, h: 2 }, symbol);
    chrome_fill(chrome, width, CsdRect { x: maximize_x + 9, y: 9, w: 2, h: 10 }, symbol);
    chrome_fill(chrome, width, CsdRect { x: maximize_x + 17, y: 9, w: 2, h: 10 }, symbol);
    // close: two diagonals
    var step: i64 = 0;
    while step < 10 {
        chrome_fill(chrome,
            width,
            CsdRect { x: close_x + 9 + step, y: 9 + step, w: 2, h: 2 },
            symbol);
        chrome_fill(chrome,
            width,
            CsdRect { x: close_x + 18 - step, y: 9 + step, w: 2, h: 2 },
            symbol);
        step += 1;
    }
}

@unsafe
fn upload_titlebar(window: &WaylandWindow, hover: i64) -> error? {
    let width: i64 = window.surface_width;
    if width <= 0 || window.surface_height < CSD_TITLEBAR {
        ret null
    }
    let count: i64 = width * CSD_TITLEBAR;
    if count > titlebar_capacity {
        // Allocate the reusable titlebar pixels once (or when the window grows):
        // the bump heap never reclaims an array, so allocating per frame would
        // leak for as long as the window is presented.
        var buffer: u32[] = array::new<u32>(count);
        titlebar_pixels = buffer.as_ptr();
        titlebar_capacity = count;
    }
    let data: *u32 = titlebar_pixels;
    draw_titlebar(width, data, hover);
    let {
        first: *u8 = data as *u8,
        written: i64 = wayland::wl_pwrite(window.fd, first, count * 4, 0)
    };
    if written < 0 {
        ret error("wayland: cannot draw the titlebar")
    }
    if written != count * 4 {
        ret error("wayland: short write to the titlebar")
    }
}

// Ack a configure and resize the pool and buffer to the proposed size.
// Later configures are acknowledged and applied whenever the size changes.
fn apply_configure(window: &mut WaylandWindow, event: &mut WaylandEvent) -> error? {
    let {
        serial: i64 = window.pending_serial,
        target_width: i64 = window.width,
        target_height: i64 = window.height,
        failure: error? = ack_configure(window, serial)
    };
    if failure != null {
        ret failure
    }
    var resized_now: bool = false;
    if !window.configured || target_width != window.surface_width || target_height != window.surface_height {
        let resized: error? = resize_surface(window, target_width, target_height);
        if resized != null {
            ret resized
        }
        window.configured = true;
        resized_now = true;
        event.x = target_width;
        event.y = target_height;
    }
    if window.unlock_size && !window.fullscreen {
        window.unlock_size = false;
        let unlock_min: error? = toplevel_size_limit(window, TOPLEVEL_SET_MIN_SIZE, 0, 0);
        if unlock_min != null {
            ret unlock_min
        }
        let unlock_max: error? = toplevel_size_limit(window, TOPLEVEL_SET_MAX_SIZE, 0, 0);
        if unlock_max != null {
            ret unlock_max
        }
    }
    event.kind = if resized_now { EVENT_RESIZE } else { EVENT_REPAINT };
}

// --- WaylandEvent dispatch ---------------------------------------------------------

// Handle one protocol message. Side effects (acks, pongs, pointer setup) are
// sent immediately; `event` is filled when the message maps to a public event.
fn dispatch(
    window: &mut WaylandWindow,
    object: i64,
    opcode: i64,
    base: *u8,
    body_length: i64,
    event: &mut WaylandEvent) -> error? {
    // xdg_toplevel.close carries no arguments, so it is handled before the
    // empty-body guard below.
    if object == window.toplevel && opcode == 1 {
        window.running = false;
        event.kind = EVENT_CLOSE;
        ret null;
    }
    if body_length <= 0 {
        ret null
    }

    if object == 1 && opcode == 0 {
        // wl_display.error
        window.running = false;
        event.kind = EVENT_CLOSE;
        ret null;
    }
    if object == ID_REGISTRY && opcode == 0 {
        let {name: i64 = u32_at(base, 0), iface: String = string_at(base, 4)};
        if iface.as_str() == "wl_compositor" {
            window.compositor_global = name
        } else if iface.as_str() == "wl_shm" {
            window.shm_global = name
        } else if iface.as_str() == "xdg_wm_base" {
            window.xdg_global = name
        } else if iface.as_str() == "zxdg_decoration_manager_v1" {
            window.decoration_global = name
        } else if iface.as_str() == "wl_seat" {
            window.seat_global = name
        } else if iface.as_str() == "wp_viewporter" {
            window.viewporter_global = name
        }
        iface.free();
        ret null;
    }
    if object == ID_CALLBACK && opcode == 0 {
        window.roundtrip_done = true;
        ret null;
    }
    if object == window.xdg_wm_base && opcode == 0 {
        ret pong(window, u32_at(base, 0))
    }
    if object == window.decoration && opcode == 0 {
        // The compositor picked a decoration mode. Client side means it will
        // not draw a titlebar, so this client draws its own.
        let mode: i64 = u32_at(base, 0);
        window.csd = mode == DECORATION_MODE_CLIENT_SIDE;
        window.decor_mode_known = true;
        if window.surface_configured && !window.configured {
            ret apply_configure(window, event)
        }
        ret null;
    }
    if object == window.seat && opcode == 0 {
        let {capabilities: i64 = u32_at(base, 0), pointer_available: i64 = capabilities & 1};
        if pointer_available != 0 && window.pointer == 0 {
            let pointer_failure: error? = get_pointer(window);
            if pointer_failure != null {
                ret pointer_failure
            }
        }
        let keyboard_available: i64 = capabilities & 2;
        if keyboard_available != 0 && window.keyboard == 0 {
            ret get_keyboard(window)
        }
        ret null;
    }
    if object == window.xdg_surface && opcode == 0 {
        window.pending_serial = u32_at(base, 0);
        window.surface_configured = true;
        if window.decor_mode_known {
            ret apply_configure(window, event)
        }
        ret null;
    }
    if object == window.toplevel && opcode == 0 {
        // Follow the size suggested by the compositor, both for fullscreen
        // outputs and for user or window-manager resizes. The paired
        // xdg_surface.configure event acks the new serial and resizes.
        let {proposed_width: i64 = u32_at(base, 0), proposed_height: i64 = u32_at(base, 4)};
        if proposed_width > 0 && proposed_height > 0 {
            window.width = proposed_width;
            window.height = proposed_height;
        }
        ret null;
    }
    if object == window.keyboard {
        if opcode == 3 {
            // key: serial, time, key (evdev code), state (1 pressed, 0 released)
            let {key_code: i64 = u32_at(base, 8), key_state: i64 = u32_at(base, 12)};
            event.keycode = key_code;
            event.keysym = key_symbol(key_code);
            if key_state == 1 {
                event.kind = EVENT_KEY_DOWN;
                event.pressed = true;
            } else {
                event.kind = EVENT_KEY_UP
            }
            ret null;
        }
        // enter, leave, keymap and modifiers carry no state the engine needs.
        ret null;
    }
    if object == window.pointer {
        if opcode == 0 {
            // enter: serial, surface, surface_x, surface_y
            window.pointer_serial = u32_at(base, 0);
            window.inside = true;
            window.mouse_x = signed_at(base, 12) / 256;
            window.mouse_y = signed_at(base, 16) / 256;
            if window.csd && !window.fullscreen && window.mouse_y < CSD_TITLEBAR {
                // The client-drawn titlebar is not application content.
                window.in_titlebar = true;
                event.kind = EVENT_LEAVE;
                ret null;
            }
            window.in_titlebar = false;
            event.kind = EVENT_ENTER;
            event.x = window.mouse_x;
            event.y = window.mouse_y;
            if window.cursor_hidden {
                let hide_failure: error? = pointer_set_cursor(window, 0, 0, 0);
                if hide_failure != null {
                    ret hide_failure
                }
            } else if window.cursor_surface != 0 {
                let show_failure: error? = pointer_set_cursor(window,
                    window.cursor_surface,
                    0,
                    0);
                if show_failure != null {
                    ret show_failure
                }
            }
            ret null;
        }
        if opcode == 1 {
            window.inside = false;
            window.in_titlebar = false;
            event.kind = EVENT_LEAVE;
            ret null;
        }
        if opcode == 2 {
            // motion: time, surface_x, surface_y
            window.mouse_x = signed_at(base, 4) / 256;
            window.mouse_y = signed_at(base, 8) / 256;
            if window.csd && !window.fullscreen && window.mouse_y < CSD_TITLEBAR {
                if !window.in_titlebar {
                    window.in_titlebar = true;
                    event.kind = EVENT_LEAVE;
                }
                ret null;
            }
            if window.in_titlebar {
                window.in_titlebar = false;
                event.kind = EVENT_ENTER;
            } else {
                event.kind = EVENT_MOUSE_MOVE
            }
            event.x = window.mouse_x;
            event.y = window.mouse_y;
            ret null;
        }
        if opcode == 3 {
            // button: serial, time, button, state. Button events carry no
            // coordinates, so reuse the last motion position; callers would
            // otherwise see the click at (0, 0).
            let {
                serial: i64 = u32_at(base, 0),
                button: i64 = u32_at(base, 8),
                state: i64 = u32_at(base, 12)
            };
            if window.csd && !window.fullscreen && window.mouse_y < CSD_TITLEBAR && window.mouse_y >= 0 {
                if state == 1 && button == 272 {
                    let hit: i64 = csd_button_at(window, window.mouse_x, window.mouse_y);
                    if hit == 3 {
                        window.running = false;
                        event.kind = EVENT_CLOSE;
                        ret null;
                    }
                    if hit == 2 {
                        if window.maximized {
                            window.maximized = false;
                            ret toplevel_unset_maximized(window);
                        }
                        window.maximized = true;
                        ret toplevel_set_maximized(window);
                    }
                    if hit == 1 {
                        ret toplevel_set_minimized(window)
                    }
                    ret toplevel_move(window, serial);
                }
                ret null;
            }
            event.x = window.mouse_x;
            event.y = window.mouse_y;
            if button == 272 {
                if state == 1 {
                    window.mouse_down = true;
                    window.clicked = true;
                    event.kind = EVENT_MOUSE_DOWN;
                    event.pressed = true;
                } else {
                    window.mouse_down = false;
                    window.released_click = true;
                    event.kind = EVENT_MOUSE_UP;
                }
                event.button = 1;
            } else if button == 273 {
                // Right button: the game layer decides what it means (sonar,
                // alternate action), so only the edge is reported here.
                if state == 1 {
                    event.kind = EVENT_MOUSE_DOWN;
                    event.pressed = true;
                } else {
                    event.kind = EVENT_MOUSE_UP
                }
                event.button = 3;
            }
            ret null;
        }
        if opcode == 4 {
            // axis: time, axis (0 vertical, 1 horizontal), fixed value.
            // Any nonzero raw value counts, so smooth or fractional wheel
            // steps are not truncated to zero.
            let {axis: i64 = u32_at(base, 4), value: i64 = signed_at(base, 8)};
            if axis == 0 && value != 0 && !window.in_titlebar {
                event.kind = EVENT_MOUSE_DOWN;
                event.pressed = true;
                event.button = if value < 0 { 4 } else { 5 };
                event.x = window.mouse_x;
                event.y = window.mouse_y;
            }
            ret null;
        }
    }
}

// Read and dispatch exactly one message. The body lives on the stack so the
// per-frame event loop does not allocate from the bump-only array heap.
fn read_one(window: &mut WaylandWindow, event: &mut WaylandEvent) -> error? {
    var {object: i64 = 0, opcode: i64 = 0, body: u8[2048] = [0; 2048]};
    let base: *u8 = &raw body[0];
    var {body_length: i64 = 0, failure: error? = null};
    body_length, failure = read_message(window.socket, &mut object, &mut opcode, base, 2048);
    if failure != null {
        ret failure
    }
    dispatch(window, object, opcode, base, body_length, event)
}

// Return 1 when the display socket has a message ready, 0 on timeout.
fn readable(window: &WaylandWindow, timeout_ms: i64) -> (i64, error?) {
    var descriptors: i64[1] = [0; 1];
    descriptors[0] = window.socket;
    var {ready: u8[1] = [0; 1], count: i64 = 0, failure: error? = null};
    unsafe {
        count, failure = net::poll_fds(&raw descriptors[0], 1, timeout_ms, &raw ready[0]);
    }
    count, failure
}

// --- Public API -------------------------------------------------------------

pub fn open(window: &mut WaylandWindow, width: i64, height: i64, title: &str) -> error? {
    open_mode(window, width, height, title, false)
}

pub fn open_fullscreen(window: &mut WaylandWindow, width: i64, height: i64, title: &str) -> error? {
    open_mode(window, width, height, title, true)
}

fn open_mode(
    window: &mut WaylandWindow,
    width: i64,
    height: i64,
    title: &str,
    fullscreen: bool) -> error? {
    if width <= 0 || height <= 0 {
        ret error("wayland: window size must be positive")
    }
    if window.open {
        ret error("wayland: window is already open")
    }
    window.fullscreen = fullscreen;
    window.width = width;
    window.height = height;
    window.windowed_width = width;
    window.windowed_height = height;
    window.unlock_size = false;
    window.surface_width = width;
    window.surface_height = height;
    window.buffer_width = width;
    window.buffer_height = height;
    window.content_width = width;
    window.content_height = height;
    window.stride = width * 4;

    let socket_path: String = display_path();
    var {socket: i64 = 0, failure: error? = null};
    socket, failure = net::unix_connect(socket_path.as_str());
    socket_path.free();
    if failure != null {
        ret failure
    }
    window.socket = socket;

    // Ask for the registry and a callback that marks the end of the round trip.
    var request: u8[] = begin_request();
    push_u32(&mut request, ID_REGISTRY);
    finish_request(&mut request, 1, DISPLAY_GET_REGISTRY);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        close(window);
        ret failure;
    }
    request = begin_request();
    push_u32(&mut request, ID_CALLBACK);
    finish_request(&mut request, 1, DISPLAY_SYNC);
    failure = send_request(window.socket, &request);
    request.free();
    if failure != null {
        close(window);
        ret failure;
    }

    // Process events until the sync callback reports the registry is complete.
    var event: WaylandEvent = empty_event();
    while !window.roundtrip_done {
        var count: i64 = 0;
        count, failure = readable(window, SETUP_TIMEOUT_MS);
        if failure != null || count <= 0 {
            close(window);
            if failure != null {
                ret failure
            }
            ret error("wayland: the display socket timed out during setup");
        }
        failure = read_one(window, &mut event);
        if failure != null {
            close(window);
            ret failure;
        }
    }
    if window.compositor_global == 0 || window.shm_global == 0 || window.xdg_global == 0 {
        close(window);
        ret error("wayland: the compositor is missing wl_compositor, wl_shm or xdg_wm_base");
    }

    let compositor_id: i64 = alloc_id(window);
    failure = bind(window, window.compositor_global, "wl_compositor", 1, compositor_id);
    if failure != null {
        close(window);
        ret failure;
    }
    window.compositor = compositor_id;
    let shm_id: i64 = alloc_id(window);
    failure = bind(window, window.shm_global, "wl_shm", 1, shm_id);
    if failure != null {
        close(window);
        ret failure;
    }
    window.shm = shm_id;
    let xdg_wm_base_id: i64 = alloc_id(window);
    failure = bind(window, window.xdg_global, "xdg_wm_base", 1, xdg_wm_base_id);
    if failure != null {
        close(window);
        ret failure;
    }
    window.xdg_wm_base = xdg_wm_base_id;
    if window.decoration_global != 0 {
        let decoration_manager_id: i64 = alloc_id(window);
        failure = bind(window,
            window.decoration_global,
            "zxdg_decoration_manager_v1",
            1,
            decoration_manager_id);
        if failure != null {
            close(window);
            ret failure;
        }
        window.decoration_manager = decoration_manager_id;
    }
    if window.seat_global != 0 {
        let seat_id: i64 = alloc_id(window);
        failure = bind(window, window.seat_global, "wl_seat", 1, seat_id);
        if failure != null {
            close(window);
            ret failure;
        }
        window.seat = seat_id;
    }

    if window.viewporter_global != 0 {
        let viewporter_id: i64 = alloc_id(window);
        failure = bind(window, window.viewporter_global, "wp_viewporter", 1, viewporter_id);
        if failure != null {
            close(window);
            ret failure;
        }
        window.viewporter = viewporter_id;
    }

    failure = create_surface(window);
    if failure != null {
        close(window);
        ret failure;
    }
    if window.viewporter != 0 {
        let viewport_id: i64 = alloc_id(window);
        var viewport_request: u8[] = begin_request();
        push_u32(&mut viewport_request, viewport_id);
        push_u32(&mut viewport_request, window.surface);
        finish_request(&mut viewport_request, window.viewporter, VIEWPORTER_GET_VIEWPORT);
        failure = send_request(window.socket, &viewport_request);
        viewport_request.free();
        if failure != null {
            close(window);
            ret failure;
        }
        window.viewport = viewport_id;
    }
    failure = create_xdg_surface(window);
    if failure != null {
        close(window);
        ret failure;
    }
    failure = create_toplevel(window, title);
    if failure != null {
        close(window);
        ret failure;
    }
    if fullscreen {
        failure = toplevel_set_fullscreen(window, true)
    }
    if failure != null {
        close(window);
        ret failure;
    }
    failure = create_toplevel_decoration(window);
    if failure != null {
        close(window);
        ret failure;
    }
    // Without the decoration protocol there is nobody to tell this client to
    // draw decorations, so assume the compositor does. When the global exists,
    // wait for its configure before creating the buffer: its mode decides
    // whether a titlebar must be part of the surface.
    window.decor_mode_known = window.decoration_manager == 0;
    failure = commit_surface(window);
    if failure != null {
        close(window);
        ret failure;
    }

    // Wait for the first configure so the toplevel is ready to map.
    while !window.configured {
        var ready_count: i64 = 0;
        ready_count, failure = readable(window, SETUP_TIMEOUT_MS);
        if failure != null || ready_count <= 0 {
            close(window);
            if failure != null {
                ret failure
            }
            ret error("wayland: the display socket timed out before configure");
        }
        failure = read_one(window, &mut event);
        if failure != null {
            close(window);
            ret failure;
        }
    }

    window.running = true;
    window.open = true;
}

// Toggle fullscreen at runtime. Leaving fullscreen restores the windowed size
// first, then releases the size limits so the user can resize the window again.
pub fn set_fullscreen(window: &mut WaylandWindow, enabled: bool) -> error? {
    if !window.open {
        ret error("wayland: the window is closed")
    }
    if window.fullscreen == enabled {
        ret null
    }
    var failure: error? = null;
    if enabled {
        window.fullscreen = true;
        failure = toplevel_size_limit(window, TOPLEVEL_SET_MIN_SIZE, 0, 0);
        if failure != null {
            ret failure
        }
        failure = toplevel_size_limit(window, TOPLEVEL_SET_MAX_SIZE, 0, 0);
        if failure != null {
            ret failure
        }
        failure = toplevel_set_fullscreen(window, true);
        if failure != null {
            ret failure
        }
        ret null;
    }
    window.fullscreen = false;
    window.width = window.windowed_width;
    window.height = window.windowed_height;
    window.unlock_size = true;
    failure = toplevel_size_limit(window,
        TOPLEVEL_SET_MIN_SIZE,
        window.windowed_width,
        window.windowed_height);
    if failure != null {
        ret failure
    }
    failure = toplevel_size_limit(window,
        TOPLEVEL_SET_MAX_SIZE,
        window.windowed_width,
        window.windowed_height);
    if failure != null {
        ret failure
    }
    toplevel_set_fullscreen(window, false)
}

// Upload a BGRX/XRGB canvas into the shared-memory buffer and present it.
pub fn put_image(window: &WaylandWindow, width: i64, height: i64, pixels: *u32) -> (i64, error?) {
    if !window.open || window.fd < 0 || !window.configured {
        ret 0, error("wayland: window is not ready")
    }
    if width != window.buffer_width || height != window.buffer_height {
        ret 0, error("wayland: image size does not match the buffer")
    }
    // The compositor may have resized the surface. Copy the application image
    // clipped to the buffer size, row by row when the strides differ, so
    // resizing never presents a buffer that disagrees with its pool.
    var copy_width: i64 = width;
    if copy_width > window.buffer_width {
        copy_width = window.buffer_width
    }
    var copy_height: i64 = height;
    if copy_height > window.buffer_height {
        copy_height = window.buffer_height
    }
    var written: i64 = 0;
    if copy_width == width && window.stride == width * 4 {
        let size: i64 = copy_height * window.stride;
        if size > 0 {
            written = wayland::wl_pwrite(window.fd, pixels as *u8, size, 0);
            if written < 0 {
                ret 0, error("wayland: cannot write the shared-memory buffer")
            }
            if written != size {
                ret written, error("wayland: short write to the shared-memory buffer")
            }
        }
    } else {
        let source: *u8 = pixels as *u8;
        var row: i64 = 0;
        while row < copy_height {
            let {
                row_bytes: i64 = copy_width * 4,
                source_offset: i64 = row * width * 4,
                target_offset: i64 = row * window.stride
            };
            let part: i64 = wayland::wl_pwrite(window.fd,
                (source as i64 + source_offset) as *u8,
                row_bytes,
                target_offset);
            if part < 0 {
                ret 0, error("wayland: cannot write the shared-memory buffer")
            }
            if part != row_bytes {
                ret written + part, error("wayland: short write to the shared-memory buffer")
            }
            written += part;
            row += 1;
        }
    }
    if window.csd && !window.fullscreen {
        var hover: i64 = 0;
        if window.inside {
            hover = csd_button_at(window, window.mouse_x, window.mouse_y)
        }
        let chrome_failure: error? = upload_titlebar(window, hover);
        if chrome_failure != null {
            ret written, chrome_failure
        }
    }
    let failure: error? = attach_and_commit(window);
    if failure != null {
        ret 0, failure
    }
    written, null
}

// Wait up to `timeout_ms` for one event. Returns EVENT_NONE on timeout. A
// negative timeout waits indefinitely.
pub fn next_event(window: &mut WaylandWindow, timeout_ms: i64, event: &mut WaylandEvent) -> error? {
    event.kind = EVENT_NONE;
    event.keycode = 0;
    event.keysym = 0;
    event.button = 0;
    event.x = 0;
    event.y = 0;
    event.state = 0;
    event.pressed = false;
    if !window.open || window.socket < 0 {
        event.kind = EVENT_CLOSE;
        ret null;
    }
    var {count: i64 = 0, failure: error? = null};
    count, failure = readable(window, timeout_ms);
    if failure != null {
        ret failure
    }
    if count <= 0 {
        ret null
    }
    // Dispatch messages until one maps to a public event. Remaining messages
    // are left for the next call.
    while true {
        failure = read_one(window, event);
        if failure != null {
            window.running = false;
            event.kind = EVENT_CLOSE;
            ret failure;
        }
        if event.kind != EVENT_NONE {
            ret null
        }
        count, failure = readable(window, 0);
        if failure != null {
            ret failure
        }
        if count <= 0 {
            ret null
        }
    }
}

// Wait up to `timeout_ms` for one event and return only its kind.
pub fn wait_event(window: &mut WaylandWindow, timeout_ms: i64) -> (i64, error?) {
    var event: WaylandEvent = empty_event();
    let failure: error? = next_event(window, timeout_ms, &mut event);
    event.kind, failure
}

pub fn close(window: &mut WaylandWindow) {
    if window.socket >= 0 {
        net::close(window.socket);
    }
    if window.fd >= 0 {
        net::close(window.fd);
    }
    if window.cursor_fd >= 0 {
        net::close(window.cursor_fd);
    }
    window.socket = -1;
    window.fd = -1;
    window.cursor_fd = -1;
    window.open = false;
    window.running = false;
    window.configured = false;
}
