// Minimal X11 client for Linux, written against the X11 wire protocol.
//
// The module talks to the display server over its Unix socket
// (`/tmp/.X11-unix/X<display>`) and authenticates with the MIT-MAGIC-COOKIE-1
// entry from `$XAUTHORITY` or `~/.Xauthority`. It needs no libc and no libX11:
// only `std::net` (AF_UNIX sockets) and the standard array/string modules.
//
// It implements the small request subset a frame presenter needs:
//
//   - the connection setup handshake, including cookie authentication;
//   - `CreateWindow` with the root visual, `CreateGC`, `MapWindow`;
//   - `InternAtom`, `ChangeProperty` for the title and WM_DELETE_WINDOW;
//   - `PutImage` of a 24/32-bit BGRX buffer;
//   - the event loop subset Expose, KeyPress (Escape), ClientMessage close
//     requests and DestroyNotify.
//
//   use std::gfx;
//   use std::x11;
//
//   var window: x11::Window = x11::open(640, 400, "hello");
//   var canvas: Canvas = gfx::new(640, 400);
//   // ... draw ...
//   x11::put_image(&window, canvas.width, canvas.height, canvas.pixels);
//   while true {
//       let event: i64 = x11::wait_event(&window, 16);
//       if event == x11::EVENT_CLOSE { break; }
//       if event == x11::EVENT_REPAINT {
//           x11::put_image(&window, canvas.width, canvas.height, canvas.pixels);
//       }
//   }
//   x11::close(&mut window);
//
// Pixel data is sent in the server's ZPixmap format: one 32-bit word per
// pixel with the byte order the server announced in the setup reply (little
// endian on x86-64), which matches the `0xRRGGBB` values stored by `std::gfx`.
//
// Only local displays are supported, and the window does not handle resizes:
// it keeps the size passed to `open`. The backend is deliberately small so the
// graphics stack stays dependency free; for a full toolkit the same protocol
// surface is what Xlib exposes.

use std::array;
use std::buffer;
use std::io;
use std::net;
use std::os;
use std::string;

// Event codes returned by `wait_event`.
pub const EVENT_NONE: i64 = 0;
pub const EVENT_CLOSE: i64 = 1;
pub const EVENT_REPAINT: i64 = 2;

// X11 request opcodes.
const OP_CREATE_WINDOW: i64 = 1;
const OP_DESTROY_WINDOW: i64 = 4;
const OP_MAP_WINDOW: i64 = 8;
const OP_INTERN_ATOM: i64 = 16;
const OP_CHANGE_PROPERTY: i64 = 18;
const OP_CREATE_GC: i64 = 55;
const OP_FREE_GC: i64 = 60;
const OP_PUT_IMAGE: i64 = 72;

// Event codes.
const EVENT_KEY_PRESS: i64 = 2;
const EVENT_EXPOSE: i64 = 12;
const EVENT_DESTROY_NOTIFY: i64 = 17;
const EVENT_CLIENT_MESSAGE: i64 = 33;

// Predefined atoms and property types.
const ATOM_STRING: i64 = 31;
const PROPERTY_MODE_REPLACE: i64 = 0;

// Keycode for Escape on the standard X11 keymap.
const KEY_ESCAPE: i64 = 9;

const NO_EVENT_MASK: i64 = 0;

// A mapped X11 window owned by this client. Every field is a plain integer so
// the value can be copied and stored like any other scalar struct.
pub type Window {
    pub socket: i64,
    pub id: i64,
    pub gc: i64,
    pub root: i64,
    pub screen_width: i64,
    pub screen_height: i64,
    pub width: i64,
    pub height: i64,
    pub depth: i64,
    pub id_base: i64,
    pub next_id: i64,
    pub wm_protocols: i64,
    pub wm_delete: i64,
    pub open: bool,
}

// A closed window value, used as the zero state before `open` succeeds.
pub fn empty_window() -> Window {
    ret Window {
        socket: -1,
        id: 0,
        gc: 0,
        root: 0,
        screen_width: 0,
        screen_height: 0,
        width: 0,
        height: 0,
        depth: 0,
        id_base: 0,
        next_id: 0,
        wm_protocols: 0,
        wm_delete: 0,
        open: false,
    };
}

// --- Wire helpers -----------------------------------------------------------

fn push_byte(out: &mut u8[], value: u8) {
    out.push(value);
}

// X11 requests use the client's declared byte order, little endian here.
fn push_u16(out: &mut u8[], value: i64) {
    push_byte(out, (value & 255) as u8);
    push_byte(out, ((value >> 8) & 255) as u8);
}

fn push_u32(out: &mut u8[], value: i64) {
    push_byte(out, (value & 255) as u8);
    push_byte(out, ((value >> 8) & 255) as u8);
    push_byte(out, ((value >> 16) & 255) as u8);
    push_byte(out, ((value >> 24) & 255) as u8);
}

fn pad4(out: &mut u8[], length: i64) {
    var padding: i64 = (4 - length % 4) % 4;
    while padding > 0 {
        push_byte(out, 0);
        padding -= 1;
    }
}

fn zeros(count: i64) -> u8[] {
    var result: u8[] = array::new<u8>(count);
    var index: i64 = 0;
    while index < count {
        result.push(0);
        index += 1;
    }
    ret result;
}

@unsafe
fn byte_at(base: *u8, index: i64) -> i64 {
    ret base[index] as i64;
}

@unsafe
fn u16_at(base: *u8, index: i64) -> i64 {
    ret (base[index] as i64) | ((base[index + 1] as i64) << 8);
}

@unsafe
fn u16_be_at(base: *u8, index: i64) -> i64 {
    ret ((base[index] as i64) << 8) | (base[index + 1] as i64);
}

@unsafe
fn u32_at(base: *u8, index: i64) -> i64 {
    ret (base[index] as i64)
        | ((base[index + 1] as i64) << 8)
        | ((base[index + 2] as i64) << 16)
        | ((base[index + 3] as i64) << 24);
}

fn send_request(socket: i64, request: &u8[]) -> error? {
    let length: i64 = len(*request);
    if length <= 0 {
        ret null;
    }
    var written: i64 = 0;
    var failure: error? = null;
    written, failure = net::send_bytes(socket, &raw (*request)[0], length);
    if failure != null {
        ret failure;
    }
    if written != length {
        ret error("x11: short write to the display socket");
    }
    ret null;
}

fn read_exact(socket: i64, base: *u8, count: i64) -> error? {
    var position: i64 = 0;
    while position < count {
        var received: i64 = 0;
        var failure: error? = null;
        let target: *u8 = (base as i64 + position) as *u8;
        received, failure = net::recv(socket, target, count - position);
        if failure != null {
            ret failure;
        }
        if received <= 0 {
            ret error("x11: display connection closed");
        }
        position += received;
    }
    ret null;
}

// --- Authentication ---------------------------------------------------------

@unsafe
fn region_equals(data: &i8[], start: i64, length: i64, text: &str) -> bool {
    if length != text.byte_len() {
        ret false;
    }
    let other: *u8 = text.as_ptr() as *u8;
    var index: i64 = 0;
    while index < length {
        let left: u8 = (*data)[start + index] as u8;
        if left != other[index] {
            ret false;
        }
        index += 1;
    }
    ret true;
}

@unsafe
fn be16(data: &i8[], index: i64) -> i64 {
    ret (((((*data)[index] as u8) as i64) << 8)) | (((*data)[index + 1] as u8) as i64);
}

// Copy the MIT-MAGIC-COOKIE-1 data for `display_number` from an Xauthority
// file into `cookie`. Returns 0 when there is no matching entry, which is fine
// for servers started with `-ac` (no access control).
fn read_cookie(path: &str, display_number: &str, cookie: &mut u8[]) -> i64 {
    let data: i8[] = io::read_file(path);
    let total: i64 = data.len();
    if total <= 0 {
        ret 0;
    }
    var offset: i64 = 0;
    while offset + 2 <= total {
        let family: i64 = be16(&data, offset);
        offset += 2;
        var fields: i64 = 0;
        var address_start: i64 = 0;
        var number_start: i64 = 0;
        var number_length: i64 = 0;
        var name_start: i64 = 0;
        var name_length: i64 = 0;
        var value_start: i64 = 0;
        var value_length: i64 = 0;
        while fields < 4 {
            if offset + 2 > total {
                offset = total;
                break;
            }
            let field_length: i64 = be16(&data, offset);
            let field_start: i64 = offset + 2;
            if field_length < 0 || field_start + field_length > total {
                offset = total;
                break;
            }
            if fields == 0 {
                address_start = field_start;
            } else if fields == 1 {
                number_start = field_start;
                number_length = field_length;
            } else if fields == 2 {
                name_start = field_start;
                name_length = field_length;
            } else {
                value_start = field_start;
                value_length = field_length;
            }
            offset = field_start + field_length;
            fields += 1;
        }
        if fields < 4 {
            break;
        }
        if family != 256 && family != 65535 {
            skip;
        }
        let name_matches: bool = region_equals(&data, name_start, name_length, "MIT-MAGIC-COOKIE-1");
        let number_matches: bool = region_equals(&data, number_start, number_length, display_number);
        if !name_matches || !number_matches || value_length <= 0 || value_length > 64 {
            skip;
        }
        var index: i64 = 0;
        while index < value_length {
            cookie.push(data[value_start + index] as u8);
            index += 1;
        }
        ret value_length;
    }
    ret 0;
}

// --- Connection setup -------------------------------------------------------

fn parse_number(display: &str, colon: i64) -> (i64, i64) {
    let base: *u8 = display.as_ptr() as *u8;
    let length: i64 = display.byte_len();
    var start: i64 = colon + 1;
    var end: i64 = start;
    while end < length {
        let digit: i64 = byte_at(base, end);
        if digit < 48 || digit > 57 {
            break;
        }
        end += 1;
    }
    ret start, end;
}

// Send the setup request and return the additional-data body plus the fields
// the window needs.
fn setup(socket: i64, cookie: &u8[], state: &mut Window) -> error? {
    var request: u8[] = array::new<u8>(64);
    push_byte(&mut request, 108); // 'l': little endian requests
    push_byte(&mut request, 0);
    push_u16(&mut request, 11);
    push_u16(&mut request, 0);
    push_u16(&mut request, 18); // "MIT-MAGIC-COOKIE-1"
    push_u16(&mut request, len(*cookie));
    push_u16(&mut request, 0);
    request.push(77); // M
    request.push(73); // I
    request.push(84); // T
    request.push(45); // -
    request.push(77); // M
    request.push(65); // A
    request.push(71); // G
    request.push(73); // I
    request.push(67); // C
    request.push(45); // -
    request.push(67); // C
    request.push(79); // O
    request.push(79); // O
    request.push(75); // K
    request.push(73); // I
    request.push(69); // E
    request.push(45); // -
    request.push(49); // 1
    pad4(&mut request, 18);
    var index: i64 = 0;
    while index < len(*cookie) {
        request.push((*cookie)[index]);
        index += 1;
    }
    pad4(&mut request, len(*cookie));

    var failure: error? = send_request(socket, &request);
    request.free();
    if failure != null {
        ret failure;
    }

    var header: u8[] = zeros(8);
    failure = read_exact(socket, &raw header[0], 8);
    if failure != null {
        ret failure;
    }
    let header_base: *u8 = &raw header[0];
    let status: i64 = byte_at(header_base, 0);
    let extra: i64 = u16_at(header_base, 6);
    header.free();
    if status != 1 {
        ret error("x11: the display server rejected the connection");
    }

    var body: u8[] = zeros(extra * 4);
    failure = read_exact(socket, &raw body[0], extra * 4);
    if failure != null {
        ret failure;
    }
    let base: *u8 = &raw body[0];
    let vendor_length: i64 = u16_at(base, 16);
    let screen_count: i64 = byte_at(base, 20);
    let format_count: i64 = byte_at(base, 21);
    let byte_order: i64 = byte_at(base, 22);
    if screen_count < 1 {
        ret error("x11: the display has no screens");
    }
    if byte_order != 0 {
        ret error("x11: only little-endian displays are supported");
    }

    state.id_base = u32_at(base, 4);
    let formats_start: i64 = 32 + vendor_length;
    let screen_start: i64 = formats_start + format_count * 8;
    state.root = u32_at(base, screen_start);
    state.screen_width = u16_at(base, screen_start + 20);
    state.screen_height = u16_at(base, screen_start + 22);
    let root_depth: i64 = byte_at(base, screen_start + 38);
    var depth_index: i64 = 0;
    var bits_per_pixel: i64 = 0;
    while depth_index < format_count {
        let format_depth: i64 = byte_at(base, formats_start + depth_index * 8);
        if format_depth == root_depth {
            bits_per_pixel = byte_at(base, formats_start + depth_index * 8 + 1);
            break;
        }
        depth_index += 1;
    }
    body.free();
    if bits_per_pixel != 32 {
        ret error("x11: the root visual is not 32 bits per pixel");
    }
    state.depth = root_depth;
    ret null;
}

// --- Requests ---------------------------------------------------------------

fn allocate_id(window: &mut Window) -> i64 {
    let id: i64 = window.id_base + window.next_id;
    window.next_id += 1;
    ret id;
}

fn create_window(window: &mut Window, x: i64, y: i64, title: &str) -> error? {
    var request: u8[] = array::new<u8>(40);
    push_byte(&mut request, OP_CREATE_WINDOW as u8);
    push_byte(&mut request, 0); // CopyFromParent depth
    push_u16(&mut request, 9);
    push_u32(&mut request, window.id);
    push_u32(&mut request, window.root);
    push_u16(&mut request, x);
    push_u16(&mut request, y);
    push_u16(&mut request, window.width);
    push_u16(&mut request, window.height);
    push_u16(&mut request, 0); // border width
    push_u16(&mut request, 1); // InputOutput
    push_u32(&mut request, 0); // CopyFromParent visual
    push_u32(&mut request, 2); // value mask: background pixel
    push_u32(&mut request, 0); // black background
    var failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure;
    }

    var gc_request: u8[] = array::new<u8>(16);
    push_byte(&mut gc_request, OP_CREATE_GC as u8);
    push_byte(&mut gc_request, 0);
    push_u16(&mut gc_request, 4);
    push_u32(&mut gc_request, window.gc);
    push_u32(&mut gc_request, window.id);
    push_u32(&mut gc_request, 0);
    failure = send_request(window.socket, &gc_request);
    gc_request.free();
    if failure != null {
        ret failure;
    }

    var map_request: u8[] = array::new<u8>(8);
    push_byte(&mut map_request, OP_MAP_WINDOW as u8);
    push_byte(&mut map_request, 0);
    push_u16(&mut map_request, 2);
    push_u32(&mut map_request, window.id);
    failure = send_request(window.socket, &map_request);
    map_request.free();
    if failure != null {
        ret failure;
    }

    failure = set_property(window, 39, ATOM_STRING, 8, title.as_ptr() as *u8, title.byte_len());
    if failure != null {
        ret failure;
    }
    ret null;
}

// `ChangeProperty` with a raw byte payload. Format 8 is STRING/WM_NAME.
fn set_property(window: &Window, property: i64, kind: i64, format: i64, data: *u8, count: i64) -> error? {
    var request: u8[] = array::new<u8>(32 + count);
    push_byte(&mut request, OP_CHANGE_PROPERTY as u8);
    push_byte(&mut request, PROPERTY_MODE_REPLACE as u8);
    let words: i64 = 6 + (count * format / 8 + 3) / 4;
    push_u16(&mut request, words);
    push_u32(&mut request, window.id);
    push_u32(&mut request, property);
    push_u32(&mut request, kind);
    push_byte(&mut request, format as u8);
    push_byte(&mut request, 0);
    push_byte(&mut request, 0);
    push_byte(&mut request, 0);
    push_u32(&mut request, count);
    var index: i64 = 0;
    while index < count {
        request.push(data[index]);
        index += 1;
    }
    while request.len() % 4 != 0 {
        request.push(0);
    }
    var failure: error? = send_request(window.socket, &request);
    request.free();
    ret failure;
}

fn intern_atom(window: &Window, name: &str, result: &mut i64) -> error? {
    var request: u8[] = array::new<u8>(32);
    let length: i64 = name.byte_len();
    push_byte(&mut request, OP_INTERN_ATOM as u8);
    push_byte(&mut request, 0); // create if it does not exist
    push_u16(&mut request, 2 + (length + 3) / 4);
    push_u16(&mut request, length);
    push_u16(&mut request, 0);
    let source: *u8 = name.as_ptr() as *u8;
    var index: i64 = 0;
    while index < length {
        request.push(source[index]);
        index += 1;
    }
    pad4(&mut request, length);
    var failure: error? = send_request(window.socket, &request);
    request.free();
    if failure != null {
        ret failure;
    }

    var reply: u8[] = zeros(32);
    failure = read_exact(window.socket, &raw reply[0], 32);
    if failure != null {
        ret failure;
    }
    *result = u32_at(&raw reply[0], 8);
    reply.free();
    ret null;
}

// Ask the window manager to send ClientMessage when the user closes the
// window, so the program can shut down cleanly instead of losing the socket.
fn set_close_protocol(window: &mut Window) -> error? {
    var protocols: i64 = 0;
    var failure: error? = intern_atom(window, "WM_PROTOCOLS", &mut protocols);
    if failure != null {
        ret failure;
    }
    var delete_atom: i64 = 0;
    failure = intern_atom(window, "WM_DELETE_WINDOW", &mut delete_atom);
    if failure != null {
        ret failure;
    }
    window.wm_protocols = protocols;
    window.wm_delete = delete_atom;
    var atom: u32[1] = [0];
    atom[0] = window.wm_delete as u32;
    let atom_address: *u32 = &raw atom[0];
    ret set_property(window, window.wm_protocols, 4, 32, atom_address as *u8, 1);
}

// --- Public API -------------------------------------------------------------

// Open a `width` x `height` window centered on the first screen. The caller
// starts with `empty_window()` and passes it mutably; on failure the window is
// left closed and an error is returned. The title is stored as WM_NAME.
pub fn open(window: &mut Window, width: i64, height: i64, title: &str) -> error? {
    if width <= 0 || height <= 0 || width > 65535 || height > 65535 {
        ret error("x11: invalid window size");
    }
    let display: String = os::getenv("DISPLAY");
    if display.as_str().is_empty() {
        ret error("x11: DISPLAY is not set");
    }
    let display_text: &str = display.as_str();
    let display_length: i64 = display_text.byte_len();
    let display_bytes: *u8 = display_text.as_ptr() as *u8;
    var colon: i64 = -1;
    var index: i64 = 0;
    while index < display_length {
        if byte_at(display_bytes, index) == 58 { // ':'
            colon = index;
            break;
        }
        index += 1;
    }
    if colon < 0 {
        ret error("x11: DISPLAY has no screen number");
    }
    var number_start: i64 = 0;
    var number_end: i64 = 0;
    number_start, number_end = parse_number(display_text, colon);
    if number_end == number_start {
        ret error("x11: DISPLAY has no screen number");
    }

    var socket_path: i8[] = string::new(32);
    socket_path.append_str("/tmp/.X11-unix/X");
    socket_path.append_range(display_text, number_start, number_end);

    var socket: i64 = 0;
    var failure: error? = null;
    socket, failure = net::unix_connect(socket_path.as_str());
    socket_path.free();
    if failure != null {
        ret failure;
    }

    // The cookie lookup needs the display number as text.
    var number_text: i8[] = string::new(4);
    number_text.append_range(display_text, number_start, number_end);
    var auth_path: i8[] = string::new(64);
    let configured: String = os::getenv("XAUTHORITY");
    if configured.as_str().is_empty() {
        auth_path.append_str(os::home_dir().as_str());
        auth_path.append_str("/.Xauthority");
    } else {
        auth_path.append_str(configured.as_str());
    }
    var cookie: u8[] = array::new<u8>(64);
    @unused
    let cookie_length: i64 = read_cookie(auth_path.as_str(), number_text.as_str(), &mut cookie);
    auth_path.free();
    number_text.free();

    window.socket = socket;
    failure = setup(socket, &cookie, window);
    cookie.free();
    if failure != null {
        net::close(socket);
        window.socket = -1;
        ret failure;
    }

    window.width = width;
    window.height = height;
    window.id = allocate_id(window);
    window.gc = allocate_id(window);
    window.open = true;

    let x: i64 = (window.screen_width - width) / 2;
    let y: i64 = (window.screen_height - height) / 2;
    failure = create_window(window, x, y, title);
    if failure != null {
        close(window);
        ret failure;
    }
    failure = set_close_protocol(window);
    if failure != null {
        close(window);
        ret failure;
    }
    ret null;
}

// Upload a pixel buffer with `PutImage` (ZPixmap, depth of the window). The
// buffer holds one `0x00RRGGBB` word per pixel, which is exactly the BGRX byte
// layout the server expects on a little-endian display.
pub fn put_image(window: &Window, width: i64, height: i64, pixels: *u32) -> (i64, error?) {
    if !window.open || window.socket < 0 {
        ret 0, error("x11: the window is closed");
    }
    if width <= 0 || height <= 0 || width > window.width || height > window.height {
        ret 0, error("x11: image does not fit the window");
    }
    if pixels == null {
        ret 0, error("x11: null pixel buffer");
    }
    // One request can hold at most 65535 words (24 bytes of header plus four
    // bytes per pixel), so upload in horizontal bands. A single 480x300 image
    // already exceeds the 16-bit request length and would otherwise truncate.
    let max_pixels: i64 = 65529; // 65535 words minus the six header words
    if width > max_pixels {
        ret 0, error("x11: image row is wider than one PutImage request");
    }
    var band_height: i64 = max_pixels / width;
    if band_height < 1 {
        band_height = 1;
    }
    if band_height > height {
        band_height = height;
    }

    var written: i64 = 0;
    var top: i64 = 0;
    while top < height {
        var rows: i64 = height - top;
        if rows > band_height {
            rows = band_height;
        }
        var request: u8[] = array::new<u8>(24 + width * rows * 4);
        push_byte(&mut request, OP_PUT_IMAGE as u8);
        push_byte(&mut request, 2); // ZPixmap
        push_u16(&mut request, 6 + width * rows);
        push_u32(&mut request, window.id);
        push_u32(&mut request, window.gc);
        push_u16(&mut request, width);
        push_u16(&mut request, rows);
        push_u16(&mut request, 0);
        push_u16(&mut request, top);
        push_byte(&mut request, 0); // left pad
        push_byte(&mut request, window.depth as u8);
        push_u16(&mut request, 0);

        // A 0x00RRGGBB word is already B, G, R, 0 in little-endian memory, so
        // append the band's pixels in one bulk copy instead of four byte pushes
        // per pixel.
        array::append_bytes_u8(
            request,
            (&raw pixels[top * width]) as *u8,
            width * rows * 4
        );
        var failure: error? = send_request(window.socket, &request);
        written += request.len();
        request.free();
        if failure != null {
            ret 0, failure;
        }
        top += rows;
    }
    ret written, null;
}

// Wait up to `timeout_ms` for one event. Returns EVENT_NONE on timeout,
// EVENT_REPAINT after an Expose, and EVENT_CLOSE after Escape, a window-manager
// close message, or DestroyNotify. A negative timeout waits indefinitely.
pub fn wait_event(window: &Window, timeout_ms: i64) -> (i64, error?) {
    if !window.open || window.socket < 0 {
        ret EVENT_CLOSE, null;
    }
    var descriptors: i64[] = array::new<i64>(1);
    descriptors.push(window.socket);
    var ready: u8[] = array::new<u8>(1);
    ready.push(0);
    var count: i64 = 0;
    var failure: error? = null;
    count, failure = buffer::poll_fds(&mut descriptors, &mut ready, timeout_ms);
    descriptors.free();
    if failure != null {
        ready.free();
        ret EVENT_NONE, failure;
    }
    if count <= 0 {
        ready.free();
        ret EVENT_NONE, null;
    }
    ready.free();

    var event: u8[] = zeros(32);
    failure = read_exact(window.socket, &raw event[0], 32);
    if failure != null {
        event.free();
        ret EVENT_CLOSE, failure;
    }
    let event_base: *u8 = &raw event[0];
    let code: i64 = byte_at(event_base, 0);
    var result: i64 = EVENT_NONE;
    if code == EVENT_EXPOSE {
        result = EVENT_REPAINT;
    } else if code == EVENT_KEY_PRESS {
        if byte_at(event_base, 1) == KEY_ESCAPE {
            result = EVENT_CLOSE;
        }
    } else if code == EVENT_DESTROY_NOTIFY {
        result = EVENT_CLOSE;
    } else if code == EVENT_CLIENT_MESSAGE {
        let message_type: i64 = u32_at(event_base, 8);
        let message: i64 = u32_at(event_base, 12);
        if window.wm_protocols != 0 && message_type == window.wm_protocols && message == window.wm_delete {
            result = EVENT_CLOSE;
        }
    }
    event.free();
    ret result, null;
}

// Destroy the window, free its GC, and close the display socket. Calling this
// twice is safe.
pub fn close(window: &mut Window) {
    if window.socket >= 0 {
        if window.open {
            var destroy: u8[] = array::new<u8>(8);
            push_byte(&mut destroy, OP_DESTROY_WINDOW as u8);
            push_byte(&mut destroy, 0);
            push_u16(&mut destroy, 2);
            push_u32(&mut destroy, window.id);
            let destroy_failure: error? = send_request(window.socket, &destroy);
            if destroy_failure != null {
                // The server may already be gone; closing the socket is enough.
            }
            destroy.free();

            var free_gc: u8[] = array::new<u8>(8);
            push_byte(&mut free_gc, OP_FREE_GC as u8);
            push_byte(&mut free_gc, 0);
            push_u16(&mut free_gc, 2);
            push_u32(&mut free_gc, window.gc);
            let free_failure: error? = send_request(window.socket, &free_gc);
            if free_failure != null {
                // Same as above: nothing useful left to do.
            }
            free_gc.free();
        }
        net::close(window.socket);
    }
    window.socket = -1;
    window.open = false;
    window.id = 0;
    window.gc = 0;
}
