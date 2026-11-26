"""End-to-end tests for the std::http query helpers."""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.errors import ProteaError

ROOT = Path(__file__).resolve().parents[1]


def string_bytes(text: str) -> str:
    """Return the NASM .rodata byte sequence codegen emits for a string."""
    return "db " + ", ".join(str(byte) for byte in text.encode("utf-8"))


class HttpModuleCompileTests(unittest.TestCase):
    def test_handler_example_compiles_and_resolves_net_and_io(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "http_handler_server.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("net.asm", names)
        self.assertIn("io.asm", names)
        self.assertIn("__protea_mod_std__http__serve", assembly)

    def test_routing_example_compiles_and_resolves_routes(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "http_server.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("net.asm", names)
        self.assertIn("io.asm", names)
        self.assertIn("__protea_mod_std__http__serve_routes", assembly)

    def test_res_is_an_arity_overload(self):
        with tempfile.TemporaryDirectory(prefix="protea-http-res-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                """
                use std::http;
                use std::io;

                fn main() {
                    var ok: String = http::res("hi");
                    var missing: String = http::res(404, "gone");
                    io::println(ok);
                    io::println(missing);
                }
                """,
                encoding="utf-8",
            )
            assembly, _imports, _ir = compile_source(source, optimize_level=2)
        self.assertIn("__protea_mod_std__http__res__a1", assembly)
        self.assertIn("__protea_mod_std__http__res__a2", assembly)


class HttpFramingHardeningTests(unittest.TestCase):
    """Ambiguous or overflowing body framing must be rejected, not parsed."""

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    @staticmethod
    def _probe(port: int, request: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.sendall(request)
            sock.settimeout(2)
            chunks: list[bytes] = []
            while True:
                try:
                    data = sock.recv(65536)
                except TimeoutError:
                    break
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks)

    def test_oversized_and_ambiguous_framing_is_rejected(self):
        port = self._free_port()
        source_text = f"""
            use std::http;

            @route("/")
            fn index() -> String {{ ret http::res("ok"); }}

            fn main() -> error? {{
                let (status, server_error) = http::serve({port}, routes);
                if status < 0 {{ ret server_error; }}
                ret server_error;
            }}
        """
        with tempfile.TemporaryDirectory(prefix="protea-http-framing-") as temp:
            tempdir = Path(temp)
            source = tempdir / "server.p"
            executable = tempdir / "server"
            source.write_text(source_text, encoding="utf-8")
            build = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT, check=False, text=True, capture_output=True,
            )
            if build.returncode:
                raise AssertionError(build.stderr)
            server = subprocess.Popen(
                [str(executable)], cwd=ROOT,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                deadline = time.time() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        if time.time() > deadline:
                            raise AssertionError("server did not start") from None
                        time.sleep(0.05)

                huge_cl = (
                    b"GET / HTTP/1.1\r\nHost: x\r\nContent-Length: "
                    + b"9" * 40 + b"\r\n\r\n"
                )
                self.assertTrue(
                    self._probe(port, huge_cl).startswith(b"HTTP/1.1 413")
                )

                huge_chunk = (
                    b"POST / HTTP/1.1\r\nHost: x\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    + b"F" * 40 + b"\r\n"
                )
                self.assertTrue(
                    self._probe(port, huge_chunk).startswith(b"HTTP/1.1 413")
                )

                ambiguous = (
                    b"POST / HTTP/1.1\r\nHost: x\r\n"
                    b"Content-Length: 5, 5\r\n\r\nhello"
                )
                self.assertTrue(
                    self._probe(port, ambiguous).startswith(b"HTTP/1.1 413")
                )

                conflict = (
                    b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\nhello"
                )
                self.assertEqual(self._probe(port, conflict), b"")
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


class HttpRouteAttributeTests(unittest.TestCase):
    def compile_text(self, source_text: str) -> str:
        with tempfile.TemporaryDirectory(prefix="protea-http-route-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(source_text, encoding="utf-8")
            assembly, _imports, _ir = compile_source(source, optimize_level=2)
            return assembly

    def test_route_attributes_generate_a_static_dispatcher(self):
        assembly = self.compile_text("""
            use std::http;

            @route(method: "GET", path: "/hello")
            fn hello() -> String {
                ret http::res("hi");
            }

            @route(method: "POST", path: "/items")
            fn create(query: &str, body: &str) -> String {
                ret http::res(body);
            }

            fn main() -> error? {
                let (status, server_error) = http::serve(9000, routes);
                if status < 0 { ret server_error; }
                ret server_error;
            }
        """)
        self.assertIn("routes:", assembly)
        self.assertIn(string_bytes("/hello"), assembly)
        self.assertIn(string_bytes("/items"), assembly)
        self.assertIn("__protea_mod_std__http__response_status", assembly)

    def test_route_accepts_positional_path_and_method(self):
        assembly = self.compile_text("""
            use std::http;

            @route("/hello/:name")
            fn hello(name: &str) -> String {
                ret http::res(name);
            }

            @route("POST", "/items")
            fn create() -> String {
                ret http::res("created");
            }

            fn main() -> error? {
                let (status, server_error) = http::serve(9005, routes);
                if status < 0 { ret server_error; }
                ret server_error;
            }
        """)
        self.assertIn(string_bytes("GET"), assembly)
        self.assertIn(string_bytes("POST"), assembly)
        self.assertIn(string_bytes("/hello/:name"), assembly)
        self.assertIn(string_bytes("/items"), assembly)

    def test_route_attributes_from_imported_protea_modules_are_registered(self):
        with tempfile.TemporaryDirectory(prefix="protea-http-route-import-") as temp:
            directory = Path(temp)
            (directory / "routes.p").write_text(
                """
                use std::http;

                @route(method: "GET", path: "/imported")
                pub fn imported() -> String {
                    ret http::res("imported");
                }
                """,
                encoding="utf-8",
            )
            source = directory / "main.p"
            source.write_text(
                """
                use "routes.p";
                use std::http;

                fn main() -> error? {
                    let (status, server_error) = http::serve(9001, routes);
                    if status < 0 { ret server_error; }
                    ret server_error;
                }
                """,
                encoding="utf-8",
            )
            assembly, _imports, _ir = compile_source(source, optimize_level=2)
        self.assertIn(string_bytes("/imported"), assembly)

    def test_duplicate_method_and_path_are_rejected(self):
        with self.assertRaisesRegex(ProteaError, r"duplicate @route"):
            self.compile_text("""
                use std::http;

                @route(method: "GET", path: "/same")
                fn first() -> String { ret http::res("one"); }

                @route(method: "GET", path: "/same")
                fn second() -> String { ret http::res("two"); }

                fn main() {
                    let (status, server_error) = http::serve(9002, routes);
                    if status < 0 { let _ = server_error; }
                }
            """)

    def test_route_handlers_accept_at_most_two_parameters(self):
        with self.assertRaisesRegex(ProteaError, "at most two parameters"):
            self.compile_text("""
                use std::http;

                @route(method: "GET", path: "/bad")
                fn bad(method: &str, query: &str, body: &str) -> String {
                    ret http::res(method);
                }

                fn main() {
                    let (status, server_error) = http::serve(9003, routes);
                    if status < 0 { let _ = server_error; }
                }
            """)

    def test_route_requires_std_http(self):
        with self.assertRaisesRegex(ProteaError, "requires `use std::http;`"):
            self.compile_text("""
                @route(method: "GET", path: "/plain")
                fn plain() -> String { ret "plain"; }

                fn main() {}
            """)

    def test_route_capture_and_wildcard_paths_generate_matchers(self):
        assembly = self.compile_text("""
            use std::http;
            use std::string;

            @route(method: "GET", path: "/users/:id")
            fn user(query: &str, id: &str) -> String {
                ret http::res(string::fmt("{} {}", id, query));
            }

            @route(method: "GET", path: "/files/*path")
            fn file(path: &str) -> String {
                ret http::res(path);
            }

            fn main() -> error? {
                let (status, server_error) = http::serve(9004, routes);
                if status < 0 { ret server_error; }
                ret server_error;
            }
        """)
        self.assertIn("__protea_mod_std__http__match_path", assembly)
        self.assertIn("__protea_mod_std__http__path_param", assembly)
        self.assertIn(string_bytes("/users/:id"), assembly)
        self.assertIn(string_bytes("/files/*path"), assembly)

    def test_capture_handler_arity_is_validated(self):
        with self.assertRaisesRegex(ProteaError, "captures 1 path parameter"):
            self.compile_text("""
                use std::http;
                use std::string;

                @route(method: "GET", path: "/users/:id")
                fn user(a: &str, b: &str, c: &str, d: &str) -> String {
                    ret http::res(string::fmt("{} {} {} {}", a, b, c, d));
                }

                fn main() {}
            """)

    def test_wildcard_must_be_the_last_segment(self):
        with self.assertRaisesRegex(ProteaError, "must be the last segment"):
            self.compile_text("""
                use std::http;

                @route(method: "GET", path: "/files/*rest/edit")
                fn bad(rest: &str) -> String { ret http::res(rest); }

                fn main() {}
            """)

    def test_capture_names_must_be_identifiers(self):
        with self.assertRaisesRegex(ProteaError, "invalid parameter name"):
            self.compile_text("""
                use std::http;

                @route(method: "GET", path: "/users/:1id")
                fn bad(id: &str) -> String { ret http::res(id); }

                fn main() {}
            """)

    def test_same_shape_capture_patterns_are_duplicates(self):
        with self.assertRaisesRegex(ProteaError, r"duplicate @route"):
            self.compile_text("""
                use std::http;

                @route(method: "GET", path: "/users/:id")
                fn by_id(id: &str) -> String { ret http::res(id); }

                @route(method: "GET", path: "/users/:name")
                fn by_name(name: &str) -> String { ret http::res(name); }

                fn main() {}
            """)

    def test_route_keys_and_values_are_validated(self):
        with self.assertRaisesRegex(ProteaError, "method must be a string literal"):
            self.compile_text("""
                @route(method: GET, path: "/bad")
                fn bad() -> String { ret "bad"; }

                fn main() {}
            """)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeHttpQueryTests(unittest.TestCase):
    def compile_and_run(self, source_text: str) -> str:
        with tempfile.TemporaryDirectory(prefix="protea-http-query-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(source_text, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            result = subprocess.run(
                [str(executable)],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            return result.stdout

    def test_res_overloads_build_200_and_explicit_status(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var ok: String = http::res("hi");
                io::println(ok);
                var missing: String = http::res(404, "gone");
                io::println(missing);
            }
        """)
        self.assertIn("HTTP/1.1 200 OK", output)
        self.assertIn("Content-Length: 2", output)
        self.assertIn("HTTP/1.1 404 Not Found", output)
        self.assertIn("gone", output)

    def test_query_value_splits_before_decoding(self):
        # Encoded '&' and '=' must stay inside the value instead of
        # terminating the parameter they appear in.
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var first: String = http::query_value("name=a%26b&lang=protea", "name");
                io::println(first);
                var second: String = http::query_value("name=a%3Db", "name");
                io::println(second);
                var third: String = http::query_value("name=a%26b%3Dc&lang=protea", "name");
                io::println(third);
                var fourth: String = http::query_value("x=1&name=a%26b&y=2", "name");
                io::println(fourth);
                var fifth: String = http::query_value("a=x%26y=z", "a");
                io::println(fifth);
            }
        """)
        self.assertEqual(output, "a&b\na=b\na&b=c\na&b\nx&y=z\n")

    def test_query_value_decodes_spaces_utf8_and_invalid_escapes(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var plus: String = http::query_value("name=Ada+Lovelace", "name");
                io::println(plus);
                var escaped_space: String = http::query_value("name=Ada%20Lovelace", "name");
                io::println(escaped_space);
                var utf8: String = http::query_value("name=J%C3%BCrgen", "name");
                io::println(utf8);
                var invalid: String = http::query_value("name=%zz", "name");
                io::println(invalid);
                var truncated: String = http::query_value("name=%4", "name");
                io::println(truncated);
            }
        """)
        self.assertEqual(output, "Ada Lovelace\nAda Lovelace\nJürgen\n%zz\n%4\n")

    def test_query_value_returns_empty_for_missing_and_empty_values(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var missing: String = http::query_value("other=1", "name");
                io::println(missing);
                var empty_value: String = http::query_value("name=&x=1", "name");
                io::println(empty_value);
                var no_equals: String = http::query_value("name", "name");
                io::println(no_equals);
                var empty_query: String = http::query_value("", "name");
                io::println(empty_query);
            }
        """)
        self.assertEqual(output, "\n\n\n\n")

    def test_route_dispatcher_matches_method_path_and_argument_shapes(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;
            use std::string;

            @route(method: "GET", path: "/hello")
            fn hello() -> String {
                ret http::res("hi");
            }

            @route(method: "POST", path: "/echo")
            fn echo(query: &str, body: &str) -> String {
                ret http::res(string::fmt("q={} b={}", query, body));
            }

            fn main() {
                let get: String = routes(
                    string::from_str("GET"),
                    string::from_str("/hello"),
                    string::new(0),
                    string::new(0)
                );
                io::println(get);
                let post: String = routes(
                    string::from_str("POST"),
                    string::from_str("/echo"),
                    string::from_str("x=1"),
                    string::from_str("body")
                );
                io::println(post);
                let missing: String = routes(
                    string::from_str("GET"),
                    string::from_str("/missing"),
                    string::new(0),
                    string::new(0)
                );
                io::println(missing);
            }
        """)
        self.assertIn("HTTP/1.1 200 OK", output)
        self.assertIn("q=x=1 b=body", output)
        self.assertIn("HTTP/1.1 404 Not Found", output)

    def test_route_dispatcher_captures_segments_and_wildcards(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;
            use std::string;

            @route(method: "GET", path: "/users/me")
            fn me() -> String {
                ret http::res("me");
            }

            @route(method: "GET", path: "/users/:id")
            fn user(query: &str, id: &str) -> String {
                ret http::res(string::fmt("user={} q={}", id, query));
            }

            @route(method: "GET", path: "/files/*rest")
            fn files(rest: &str) -> String {
                ret http::res(string::fmt("files={}", rest));
            }

            fn main() {
                let exact: String = routes(
                    string::from_str("GET"),
                    string::from_str("/users/me"),
                    string::new(0),
                    string::new(0)
                );
                io::println(exact);
                let captured: String = routes(
                    string::from_str("GET"),
                    string::from_str("/users/42"),
                    string::from_str("page=2"),
                    string::new(0)
                );
                io::println(captured);
                let deep: String = routes(
                    string::from_str("GET"),
                    string::from_str("/files/a/b/c.txt"),
                    string::new(0),
                    string::new(0)
                );
                io::println(deep);
                let empty: String = routes(
                    string::from_str("GET"),
                    string::from_str("/files/"),
                    string::new(0),
                    string::new(0)
                );
                io::println(empty);
                let extra: String = routes(
                    string::from_str("GET"),
                    string::from_str("/users/42/extra"),
                    string::new(0),
                    string::new(0)
                );
                io::println(extra);
            }
        """)
        self.assertIn("HTTP/1.1 200 OK", output)
        self.assertIn("user=42 q=page=2", output)
        self.assertIn("files=a/b/c.txt", output)
        self.assertIn("files=", output)
        self.assertIn("HTTP/1.1 404 Not Found", output)
        # `/users/me` must win over the `/users/:id` pattern.
        self.assertEqual(output.count("\nme"), 1)

    def test_positional_routes_default_to_get_and_accept_post(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;
            use std::string;

            @route("/hello/:name")
            fn hello(name: &str) -> String {
                ret http::res("hi {}".fmt(name));
            }

            @route("POST", "/items")
            fn create() -> String {
                ret http::res("created");
            }

            fn main() {
                let get: String = routes(
                    string::from_str("GET"),
                    string::from_str("/hello/Ada"),
                    string::new(0),
                    string::new(0)
                );
                io::println(get);
                let post: String = routes(
                    string::from_str("POST"),
                    string::from_str("/items"),
                    string::new(0),
                    string::new(0)
                );
                io::println(post);
                let wrong: String = routes(
                    string::from_str("GET"),
                    string::from_str("/items"),
                    string::new(0),
                    string::new(0)
                );
                io::println(wrong);
            }
        """)
        self.assertIn("hi Ada", output)
        self.assertIn("created", output)
        self.assertIn("HTTP/1.1 404 Not Found", output)

    def test_decode_query_decodes_a_whole_string(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var separators: String = http::decode_query("q=a%26b&x=1+2");
                io::println(separators);
                var utf8: String = http::decode_query("name=J%C3%BCrgen");
                io::println(utf8);
                var invalid: String = http::decode_query("%zz%4");
                io::println(invalid);
                var empty: String = http::decode_query("");
                io::println(empty);
            }
        """)
        self.assertEqual(output, "q=a&b&x=1 2\nname=Jürgen\n%zz%4\n\n")


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeHttpLongInputTests(unittest.TestCase):
    def compile_and_run(self, source_text: str) -> str:
        with tempfile.TemporaryDirectory(prefix="protea-http-long-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(source_text, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            result = subprocess.run(
                [str(executable)],
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )
            return result.stdout

    def test_query_value_handles_values_longer_than_the_old_staging_buffer(self):
        # The old implementation copied each value into a fixed 2048-byte stack
        # buffer with no bound check, so this input overwrote the frame.
        payload = "a" * 5000
        output = self.compile_and_run(f"""
            use std::http;
            use std::io;

            fn main() {{
                var value: String = http::query_value("name={payload}", "name");
                io::println(len(value));
            }}
        """)
        self.assertEqual(output.strip(), "5000")

    def test_decode_query_and_path_param_return_long_values_whole(self):
        payload = "b" * 3000
        output = self.compile_and_run(f"""
            use std::http;
            use std::io;

            fn main() {{
                var decoded: String = http::decode_query("{payload}");
                io::println(len(decoded));
                var captured: String = http::path_param(
                    "/files/*rest",
                    "/files/{payload}",
                    "rest"
                );
                io::println(len(captured));
            }}
        """)
        self.assertEqual(output, "3000\n3000\n")


class HttpSmugglingHardeningTests(unittest.TestCase):
    """Framing another parser could read differently must be rejected."""

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    @staticmethod
    def _probe(port: int, request: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            try:
                sock.sendall(request)
            except OSError:
                return b""
            sock.settimeout(1.5)
            chunks: list[bytes] = []
            while True:
                try:
                    data = sock.recv(65536)
                except (TimeoutError, OSError):
                    break
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks)

    def _run_server(self, port: int):
        source_text = f"""
            use std::http;

            @route("/")
            fn index() -> String {{ ret http::res("ok"); }}

            fn main() -> error? {{
                let (status, server_error) = http::serve({port}, routes);
                if status < 0 {{ ret server_error; }}
                ret server_error;
            }}
        """
        temp = tempfile.TemporaryDirectory(prefix="protea-http-smuggling-")
        tempdir = Path(temp.name)
        source = tempdir / "server.p"
        executable = tempdir / "server"
        source.write_text(source_text, encoding="utf-8")
        build = subprocess.run(
            [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
            cwd=ROOT, check=False, text=True, capture_output=True,
        )
        if build.returncode:
            temp.cleanup()
            raise AssertionError(build.stderr)
        server = subprocess.Popen(
            [str(executable)], cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.time() + 5
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if time.time() > deadline:
                    server.kill()
                    server.wait()
                    temp.cleanup()
                    raise AssertionError("server did not start") from None
                time.sleep(0.05)
        return server, temp

    def test_ambiguous_framing_is_rejected(self):
        port = self._free_port()
        server, temp = self._run_server(port)
        try:
            rejected = [
                # Any coding other than chunked changes where the body ends.
                b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: gzip\r\n\r\n",
                # chunked must be the only coding, not merely present.
                b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked, gzip\r\n\r\n0\r\n\r\n",
                # Repeated framing fields are ambiguous between parsers.
                b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
                b"Transfer-Encoding: gzip\r\n\r\n0\r\n\r\n",
                # Whitespace before the colon hides the field from this parser.
                b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length : 5\r\n\r\nhello",
                # obs-fold continuation lines are forbidden by RFC 7230.
                b"POST / HTTP/1.1\r\nHost: x\r\nX: y\r\n folded\r\n\r\n",
            ]
            for request in rejected:
                self.assertEqual(self._probe(port, request), b"", request)

            # Chunk data must be followed by exactly CRLF; anything else is
            # malformed framing and the connection is closed without a body.
            self.assertEqual(
                self._probe(
                    port,
                    b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
                    b"5\r\nhelloX0\r\n\r\n",
                ),
                b"",
            )

            rejected_with_status = [
                # A second Content-Length value inside the same field.
                b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 5 5\r\n\r\nhello",
            ]
            for request in rejected_with_status:
                self.assertTrue(
                    self._probe(port, request).startswith(b"HTTP/1.1 413"), request
                )
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            temp.cleanup()

    def test_keep_alive_survives_an_idle_poll_tick(self):
        port = self._free_port()
        server, temp = self._run_server(port)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
                sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                sock.settimeout(1.5)
                first = sock.recv(65536)
                self.assertTrue(first.startswith(b"HTTP/1.1 200"), first)
                # The loop now wakes every POLL_TICK_MS; an idle keep-alive
                # connection must not be dropped by that timeout path.
                time.sleep(2.2)
                sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                second = sock.recv(65536)
                self.assertTrue(second.startswith(b"HTTP/1.1 200"), second)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            temp.cleanup()
