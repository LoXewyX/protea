"""Tests for std::gfx and the fractal example."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
import zlib
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class _FakeX11Server:
    """Minimal X11 server: accepts the setup handshake and InternAtom.

    Only the setup reply and the two InternAtom round trips of a window open
    are implemented; every other request is drained without a reply, which is
    exactly how the asynchronous X11 request stream behaves.
    """

    def __init__(self, socket_path: Path):
        self.socket_path = socket_path
        self.atoms: list[str] = []
        self.errors: list[str] = []
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(socket_path))
        self._listener.listen(1)
        self._listener.settimeout(120)
        self._thread = threading.Thread(target=self._accept, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self._listener.close()
        self._thread.join(timeout=5)
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

    def _accept(self) -> None:
        try:
            connection, _address = self._listener.accept()
            with connection:
                connection.settimeout(30)
                self._serve(connection)
        except Exception as exc:  # surfaced by the test as a failure
            self.errors.append(repr(exc))

    @staticmethod
    def _recv_exact(connection: socket.socket, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = connection.recv(count - len(data))
            if not chunk:
                raise ConnectionError("client closed the display connection")
            data += chunk
        return data

    def _serve(self, connection: socket.socket) -> None:
        header = self._recv_exact(connection, 12)
        name_length, data_length = struct.unpack("<HH", header[6:10])
        self._recv_exact(connection, (name_length + 3) // 4 * 4)
        if data_length:
            self._recv_exact(connection, (data_length + 3) // 4 * 4)

        # Keep the vendor length a multiple of four: the client locates the
        # format list right after `vendor_length`, without skipping padding.
        vendor = b"FakeXOrg"
        pixel_format = bytes([24, 32, 32, 0, 0, 0, 0, 0])
        screen = struct.pack(
            "<IIIIIHHHHHHIBBBB",
            0x42,
            0x20,
            0xFFFFFF,
            0,
            0,
            640,
            480,
            300,
            200,
            1,
            1,
            0x21,
            0,
            0,
            24,
            0,
        )
        body = (
            struct.pack(
                "<IIIIHHBBBBBBBB",
                1,
                0x200000,
                0x1FFFFF,
                0,
                len(vendor),
                65535,
                1,
                1,
                0,
                0,
                32,
                32,
                8,
                255,
            )
            + b"\0" * 4
            + vendor
            + b"\0" * ((-len(vendor)) % 4)
            + pixel_format
            + screen
        )
        connection.sendall(struct.pack("<BBHHH", 1, 0, 11, 0, len(body) // 4) + body)

        while True:
            request_header = connection.recv(4)
            if not request_header:
                return
            while len(request_header) < 4:
                request_header += connection.recv(4 - len(request_header))
            opcode = request_header[0]
            length = struct.unpack("<H", request_header[2:4])[0]
            payload = self._recv_exact(connection, (length - 1) * 4) if length > 1 else b""
            if opcode != 16:  # InternAtom is the only synchronous request here
                continue
            name_length = struct.unpack("<H", payload[:2])[0]
            self.atoms.append(payload[4 : 4 + name_length].decode("ascii", "replace"))
            atom = 100 + len(self.atoms)
            connection.sendall(struct.pack("<BBHI", 1, 0, 0, 0) + struct.pack("<I", atom) + b"\0" * 20)


class GfxCompileTests(unittest.TestCase):
    def test_fractal_example_compiles_through_the_gfx_module(self):
        assembly, _imports, _ir = compile_source(ROOT / "examples" / "fractal.p", optimize_level=2)
        self.assertIn("gfx__plot", assembly)
        self.assertIn("gfx__downsample", assembly)
        self.assertIn("gfx__save_ppm", assembly)
        self.assertIn("gfx__save_png", assembly)
        self.assertIn("gfx__present", assembly)

    def test_fractal_window_example_compiles_through_display_backends(self):
        assembly, _imports, _ir = compile_source(ROOT / "examples" / "fractal_window.p", optimize_level=2)
        # The example goes through the runtime backend selector and links
        # both clients, so either session works from one binary.
        self.assertIn("display__window__wait_event", assembly)
        self.assertIn("display__window__put_image", assembly)
        self.assertIn("x11__open", assembly)
        self.assertIn("wayland__open", assembly)
        self.assertIn("wl_recv", assembly)
        self.assertIn("net_unix_connect", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class WaylandKeySymbolTests(unittest.TestCase):
    def test_evdev_keysyms_match_x11_values(self):
        program = """
            use std::display::wayland;
            use std::io;

            fn main() {
                io::println(wayland::key_symbol(17));  // w
                io::println(wayland::key_symbol(30));  // a
                io::println(wayland::key_symbol(31));  // s
                io::println(wayland::key_symbol(32));  // d
                io::println(wayland::key_symbol(50));  // m
                io::println(wayland::key_symbol(25));  // p
                io::println(wayland::key_symbol(1));   // Escape
                io::println(wayland::key_symbol(28));  // Return
                io::println(wayland::key_symbol(57));  // Space
                io::println(wayland::key_symbol(103)); // Up
                io::println(wayland::key_symbol(105)); // Left
                io::println(wayland::key_symbol(106)); // Right
                io::println(wayland::key_symbol(108)); // Down
                io::println(wayland::key_symbol(2));   // 1
                io::println(wayland::key_symbol(10));  // 9
                io::println(wayland::key_symbol(11));  // 0
                io::println(wayland::key_symbol(999)); // unmapped
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-wayland-keys-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(program, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O1", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run(
                [str(executable)],
                cwd=directory,
                check=False,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            expected = [
                119,
                97,
                115,
                100,
                109,
                112,
                0xFF1B,
                0xFF0D,
                32,
                0xFF52,
                0xFF51,
                0xFF53,
                0xFF54,
                49,
                57,
                48,
                0,
            ]
            self.assertEqual(ran.stdout.strip(), "\n".join(str(value) for value in expected))


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class DisplayBackendSelectionTests(unittest.TestCase):
    def test_forced_backends_report_missing_display(self):
        # Point both protocols at sockets that do not exist. An explicit
        # backend must report its own failure instead of silently trying the
        # other one; automatic selection fails too when neither is available.
        program = """
            use std::display::window;
            use std::io;

            fn main() {
                var wayland_surface: Surface = window::empty_window();
                let wayland_error: error? = window::open_backend(
                    &mut wayland_surface, 64, 48, "test", window::BACKEND_WAYLAND
                );
                io::println(wayland_error != null);
                window::close(&mut wayland_surface);

                var x11_surface: Surface = window::empty_window();
                let x11_error: error? = window::open_backend(
                    &mut x11_surface, 64, 48, "test", window::BACKEND_X11
                );
                io::println(x11_error != null);
                window::close(&mut x11_surface);

                var auto_surface: Surface = window::empty_window();
                let auto_error: error? = window::open(
                    &mut auto_surface, 64, 48, "test"
                );
                io::println(auto_error != null);
                window::close(&mut auto_surface);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-backend-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(program, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O1", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            environment = dict(os.environ)
            environment["XDG_RUNTIME_DIR"] = str(directory)
            environment["WAYLAND_DISPLAY"] = "missing-wayland"
            environment["DISPLAY"] = ":999"
            environment.pop("XAUTHORITY", None)
            ran = subprocess.run(
                [str(executable)],
                cwd=directory,
                env=environment,
                check=False,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertEqual(ran.stdout.strip(), "true\ntrue\ntrue")

    def test_forced_x11_backend_opens_against_test_server(self):
        socket_directory = Path("/tmp/.X11-unix")
        try:
            socket_directory.mkdir(exist_ok=True)
        except OSError as exc:
            self.skipTest(f"cannot create {socket_directory}: {exc}")
        display = 300 + os.getpid() % 500
        socket_path = socket_directory / f"X{display}"
        while socket_path.exists():
            display += 1
            socket_path = socket_directory / f"X{display}"
        server = _FakeX11Server(socket_path)
        server.start()
        try:
            program = """
                use std::display::window;
                use std::io;

                fn main() {
                    var surface: Surface = window::empty_window();
                    let failure: error? = window::open_backend(
                        &mut surface, 64, 48, "test", window::BACKEND_X11
                    );
                    io::println(failure == null);
                    window::close(&mut surface);
                }
            """
            with tempfile.TemporaryDirectory(prefix="protea-x11-") as temp:
                directory = Path(temp)
                source = directory / "main.p"
                executable = directory / "main"
                source.write_text(program, encoding="utf-8")
                built = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O1", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=120,
                )
                self.assertEqual(built.returncode, 0, built.stderr)
                environment = dict(os.environ)
                environment["DISPLAY"] = f":{display}"
                environment["XAUTHORITY"] = str(directory / "missing-Xauthority")
                environment.pop("WAYLAND_DISPLAY", None)
                environment.pop("XDG_RUNTIME_DIR", None)
                ran = subprocess.run(
                    [str(executable)],
                    cwd=directory,
                    env=environment,
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=60,
                )
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(ran.stdout.strip(), "true", ran.stderr)
                self.assertEqual(server.atoms, ["WM_PROTOCOLS", "WM_DELETE_WINDOW"])
                self.assertEqual(server.errors, [])
        finally:
            server.stop()


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeGfxTests(unittest.TestCase):
    PROGRAM = """
        use std::gfx;
        use std::io;

        fn main() -> error? {
            var empty: Canvas = gfx::new(0, 5);
            io::println(gfx::ready(&empty));
            gfx::free(&mut empty);

            var canvas: Canvas = gfx::new(4, 3);
            if !gfx::ready(&canvas) { ret error("canvas allocation failed"); }
            gfx::clear(&mut canvas, gfx::rgb(1, 2, 3));
            gfx::plot(&mut canvas, 0, 0, gfx::rgb(255, 0, 0));
            // Clipping: both of these are outside the canvas and must be dropped.
            gfx::plot(&mut canvas, -5, 0, gfx::rgb(0, 255, 0));
            gfx::plot(&mut canvas, 4, 0, gfx::rgb(0, 255, 0));
            gfx::blend(&mut canvas, 1, 0, gfx::rgb(255, 255, 255), 128);
            gfx::fill_rect(&mut canvas, 0, 2, 4, 1, gfx::rgb(0, 0, 255));
            gfx::line(&mut canvas, 0, 1, 3, 1, gfx::rgb(9, 8, 7));
            io::println(gfx::pixel(&canvas, 0, 0));
            io::println(gfx::pixel(&canvas, 1, 0));
            io::println(gfx::pixel(&canvas, 0, 9));

            // 2x2 box filter over the 4x3 image: 2x2 pixels, averaging
            // partial blocks at the right and bottom edges.
            var small: Canvas = gfx::downsample(&canvas, 2);
            io::println(gfx::pixel(&small, 0, 0));
            io::println(gfx::pixel(&small, 1, 0));

            var written: i64 = 0;
            var failure: error? = null;
            written, failure = gfx::save_png(&canvas, "out.png");
            if failure != null {
                gfx::free(&mut small);
                gfx::free(&mut canvas);
                ret failure;
            }
            io::println(written);
            written, failure = gfx::save_png(&small, "small.png");
            if failure != null {
                gfx::free(&mut small);
                gfx::free(&mut canvas);
                ret failure;
            }
            written, failure = gfx::save_ppm(&canvas, "out.ppm");
            if failure != null {
                gfx::free(&mut small);
                gfx::free(&mut canvas);
                ret failure;
            }
            written, failure = gfx::save_ppm(&small, "small.ppm");
            if failure != null {
                gfx::free(&mut small);
                gfx::free(&mut canvas);
                ret failure;
            }
            gfx::free(&mut small);
            written, failure = gfx::present(&canvas);
            gfx::free(&mut canvas);
            if failure != null { ret failure; }
            ret null;
        }
    """

    def test_primitives_ppm_and_terminal_output(self):
        with tempfile.TemporaryDirectory(prefix="protea-gfx-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(self.PROGRAM, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run(
                [str(executable)],
                cwd=directory,
                check=False,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)

            lines = ran.stdout.splitlines()
            self.assertEqual(lines[0], "false")
            self.assertEqual(lines[1], str(0xFF0000))
            # background (1,2,3) blended with white at 128/255
            self.assertEqual(lines[2], str((128 << 16) | (128 << 8) | 129))
            self.assertEqual(lines[3], "0")
            # (255,0,0) + (128,128,129) + two rows of (9,8,7), averaged
            self.assertEqual(lines[4], str((100 << 16) | (36 << 8) | 36))
            self.assertEqual(lines[5], str((5 << 16) | (5 << 8) | 5))
            header = b"P6\n4 3\n255\n"
            self.assertEqual(lines[6], str((directory / "out.png").stat().st_size))
            self.assertIn("\x1b[38;2;255;0;0m", ran.stdout)
            self.assertIn("\x1b[38;2;0;0;255m", ran.stdout)
            self.assertIn("\x1b[48;2;0;0;0m", ran.stdout)
            self.assertEqual(ran.stdout.count("\x1b[0m"), 2)

            image = (directory / "out.ppm").read_bytes()
            self.assertTrue(image.startswith(header))
            self.assertEqual(len(image), len(header) + 4 * 3 * 3)
            pixels = image[len(header) :]
            rows = [pixels[index * 12 : (index + 1) * 12] for index in range(3)]
            self.assertEqual(
                rows[0],
                bytes([255, 0, 0, 128, 128, 129, 1, 2, 3, 1, 2, 3]),
            )
            self.assertEqual(rows[1], bytes([9, 8, 7] * 4))
            self.assertEqual(rows[2], bytes([0, 0, 255] * 4))

            self.assertEqual(png_pixels(directory / "out.png"), (4, 3, pixels))
            small_pixels = (directory / "small.ppm").read_bytes()
            small_header = b"P6\n2 2\n255\n"
            self.assertTrue(small_pixels.startswith(small_header))
            self.assertEqual(png_pixels(directory / "small.png"), (2, 2, small_pixels[len(small_header) :]))

    def test_bulk_downsample_and_fill_cover_edges_and_tails(self):
        program = """
            use std::gfx;
            use std::io;

            fn main() -> error? {
                var canvas: Canvas = gfx::new(11, 7);
                if !gfx::ready(&canvas) { ret error("canvas allocation failed"); }
                var y: i64 = 0;
                while y < 7 {
                    var x: i64 = 0;
                    while x < 11 {
                        gfx::plot(&mut canvas, x, y, gfx::rgb((x * 20) % 256, (y * 30) % 256, (x * 7 + y * 11) % 256));
                        x += 1;
                    }
                    y += 1;
                }
                var small: Canvas = gfx::downsample(&canvas, 2);
                y = 0;
                while y < 4 {
                    var sx: i64 = 0;
                    while sx < 6 {
                        io::println(gfx::pixel(&small, sx, y) as i64);
                        sx += 1;
                    }
                    y += 1;
                }
                var filled: Canvas = gfx::new(20, 5);
                if !gfx::ready(&filled) { ret error("canvas allocation failed"); }
                gfx::fill_rect(&mut filled, 0, 0, 20, 5, gfx::rgb(18, 52, 86));
                var sum: i64 = 0;
                y = 0;
                while y < 5 {
                    var fx: i64 = 0;
                    while fx < 20 {
                        sum += gfx::pixel(&filled, fx, y) as i64;
                        fx += 1;
                    }
                    y += 1;
                }
                io::println(sum);
                io::println(gfx::pixel(&filled, 19, 4) as i64);
                gfx::free(&mut filled);
                gfx::free(&mut small);
                gfx::free(&mut canvas);
                ret null;
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-gfx-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(program, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run(
                [str(executable)],
                cwd=directory,
                check=False,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)

            colors = [
                [(((x * 20) % 256) << 16) | (((y * 30) % 256) << 8) | ((x * 7 + y * 11) % 256) for x in range(11)]
                for y in range(7)
            ]
            expected: list[int] = []
            for oy in range(4):
                for ox in range(6):
                    start_x, start_y = ox * 2, oy * 2
                    end_x, end_y = min(start_x + 2, 11), min(start_y + 2, 7)
                    sums = [0, 0, 0]
                    for y in range(start_y, end_y):
                        for x in range(start_x, end_x):
                            color = colors[y][x]
                            sums[0] += (color >> 16) & 255
                            sums[1] += (color >> 8) & 255
                            sums[2] += color & 255
                    count = (end_x - start_x) * (end_y - start_y)
                    channels = [(total + count // 2) // count for total in sums]
                    expected.append((channels[0] << 16) | (channels[1] << 8) | channels[2])
            lines = ran.stdout.splitlines()
            self.assertEqual(lines[:24], [str(value) for value in expected])
            fill_color = (18 << 16) | (52 << 8) | 86
            self.assertEqual(lines[24], str(fill_color * 100))
            self.assertEqual(lines[25], str(fill_color))


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativePresentTests(unittest.TestCase):
    def test_flat_canvas_uses_one_escape_and_full_blocks(self):
        program = """
            use std::gfx;
            fn main() -> error? {
                var canvas: Canvas = gfx::new(2, 2);
                if !gfx::ready(&canvas) { ret error("canvas allocation failed"); }
                gfx::clear(&mut canvas, gfx::rgb(5, 6, 7));
                var written: i64 = 0;
                var failure: error? = null;
                written, failure = gfx::present(&canvas);
                gfx::free(&mut canvas);
                ret failure;
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-gfx-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(program, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run(
                [str(executable)],
                cwd=directory,
                check=False,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            # One color change and the row reset; both cells are full blocks.
            self.assertEqual(ran.stdout, "\x1b[38;2;5;6;7m\u2588\u2588\x1b[0m\n")
            self.assertNotIn("\u2580", ran.stdout)


@unittest.skipUnless(
    __import__("os").environ.get("PROTEA_X11_TESTS") == "1" and Path("/tmp/.X11-unix").exists(),
    "set PROTEA_X11_TESTS=1 on a machine with a local X server",
)
class X11WindowTests(unittest.TestCase):
    PROGRAM = """
        use std::gfx;
        use std::io;
        use std::display::x11;

        fn main() -> error? {
            var window: Window = x11::empty_window();
            let open_error: error? = x11::open(&mut window, 64, 48, "protea test");
            if open_error != null { ret open_error; }
            var canvas: Canvas = gfx::new(64, 48);
            if !gfx::ready(&canvas) {
                x11::close(&mut window);
                ret error("canvas allocation failed");
            }
            gfx::clear(&mut canvas, gfx::rgb(10, 20, 30));
            var written: i64 = 0;
            var failure: error? = null;
            written, failure = x11::put_image(&window, 64, 48, canvas.pixels);
            if failure != null {
                gfx::free(&mut canvas);
                x11::close(&mut window);
                ret failure;
            }
            io::println(written);
            var attempt: i64 = 0;
            while attempt < 4 {
                var event: i64 = 0;
                var event_error: error? = null;
                event, event_error = x11::wait_event(&window, 10);
                if event_error != null { break; }
                if event == x11::EVENT_REPAINT {
                    written, failure = x11::put_image(&window, 64, 48, canvas.pixels);
                }
                attempt += 1;
            }
            gfx::free(&mut canvas);
            x11::close(&mut window);
            io::println("ok");
            ret null;
        }
    """

    def test_large_window_upload_is_split_into_requests(self):
        program = """
            use std::gfx;
            use std::io;
            use std::display::x11;

            fn main() -> error? {
                var window: Window = x11::empty_window();
                let open_error: error? = x11::open(&mut window, 480, 300, "protea large test");
                if open_error != null { ret open_error; }
                var canvas: Canvas = gfx::new(480, 300);
                if !gfx::ready(&canvas) {
                    x11::close(&mut window);
                    ret error("canvas allocation failed");
                }
                gfx::clear(&mut canvas, gfx::rgb(10, 20, 30));
                var written: i64 = 0;
                var failure: error? = null;
                written, failure = x11::put_image(&window, 480, 300, canvas.pixels);
                gfx::free(&mut canvas);
                x11::close(&mut window);
                if failure != null { ret failure; }
                io::println(written);
                ret null;
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-x11-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(program, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run(
                [str(executable)],
                cwd=directory,
                check=False,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            # 300 rows split as 136 + 136 + 28, each with a 24-byte header.
            self.assertEqual(ran.stdout.strip(), str(3 * 24 + 480 * 300 * 4))

    def test_window_round_trip(self):
        with tempfile.TemporaryDirectory(prefix="protea-x11-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(self.PROGRAM, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run(
                [str(executable)],
                cwd=directory,
                check=False,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            lines = ran.stdout.splitlines()
            self.assertEqual(lines[0], str(24 + 64 * 48 * 4))
            self.assertEqual(lines[-1], "ok")


def png_pixels(path: Path) -> tuple[int, int, bytes]:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", data[:8]
    position = 8
    chunks: list[tuple[bytes, bytes]] = []
    while position < len(data):
        length = struct.unpack(">I", data[position : position + 4])[0]
        kind = data[position + 4 : position + 8]
        body = data[position + 8 : position + 8 + length]
        stored = struct.unpack(">I", data[position + 8 + length : position + 12 + length])[0]
        assert zlib.crc32(data[position + 4 : position + 8 + length]) & 0xFFFFFFFF == stored, kind
        chunks.append((kind, body))
        position += 12 + length
    assert [kind for kind, _body in chunks] == [b"IHDR", b"IDAT", b"IEND"], chunks
    width, height, depth, color, compression, filter_method, interlace = struct.unpack(">IIBBBBB", chunks[0][1])
    assert (depth, color, compression, filter_method, interlace) == (8, 2, 0, 0, 0)
    raw = zlib.decompress(chunks[1][1])
    stride = width * 3 + 1
    assert len(raw) == stride * height
    rows = [raw[row * stride : (row + 1) * stride] for row in range(height)]
    assert all(row[0] == 0 for row in rows), "unexpected PNG filter"
    return width, height, b"".join(row[1:] for row in rows)


if __name__ == "__main__":
    unittest.main()
