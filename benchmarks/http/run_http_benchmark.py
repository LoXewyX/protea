#!/usr/bin/env python3
"""Compare the Protea HTTP servers with actix-web and ntex on requests per second.

Every server answers `GET /` with "Hello, World!" over HTTP/1.1 keep-alive
connections, and the same Rust load generator drives each one. The runner
builds everything, starts each server, warms it up, measures several runs, and
reports medians.

The Protea contender uses a `#[route(method: "GET", path: "/")]` handler, so
the server parses the request line and matches the method and path against the
generated static dispatcher, like the frameworks do.

`ntex` is included as the fastest Rust HTTP framework contender: it leads
actix-web on HttpArena's HTTP/1.1 composite ranking, and may-minihttp, which
tops TechEmpower's plaintext run, is a coroutine runtime rather than a
mainstream framework.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TARGET = HERE / "target"
CARGO_TARGET = TARGET / "cargo"
PROTEA_ROUTES_BIN = TARGET / "http_routes"
ACTIX_BIN = CARGO_TARGET / "release" / "actix_hello"
NTEX_BIN = CARGO_TARGET / "release" / "ntex_hello"
LOADGEN_BIN = CARGO_TARGET / "release" / "loadgen"

SERVERS = {
    "protea-routes": 8082,
    "actix": 8081,
    "ntex": 8083,
}
CPU_COUNT = os.cpu_count() or 1


def run(command: list[str], env: dict[str, str] | None = None) -> None:
    print("+ " + " ".join(command), flush=True)
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def build() -> None:
    TARGET.mkdir(parents=True, exist_ok=True)
    for source, binary in (
        (HERE / "http_routes.p", PROTEA_ROUTES_BIN),
    ):
        run([sys.executable, str(ROOT / "proteac.py"), str(source), "-O3", "-o", str(binary)])
    for manifest in ("actix_hello", "ntex_hello", "loadgen"):
        run(
            [
                "cargo",
                "build",
                "--release",
                "--manifest-path",
                str(HERE / manifest / "Cargo.toml"),
                "--target-dir",
                str(CARGO_TARGET),
            ]
        )


def pinned(cpus: list[int]) -> list[str]:
    """Pin a process to CPUs when taskset is available."""
    if not cpus or not shutil.which("taskset"):
        return []
    return ["taskset", "-c", ",".join(str(cpu) for cpu in cpus)]


def can_bind(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def wait_ready(port: int, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"server on port {port} did not become ready")


def stop(processes: list[subprocess.Popen]) -> None:
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def start_protea(binary: Path, workers: int, log: Path) -> list[subprocess.Popen]:
    handle = log.open("ab")
    processes = []
    for index in range(workers):
        command = pinned([index % CPU_COUNT]) + [str(binary)]
        processes.append(subprocess.Popen(command, cwd=ROOT, stdout=handle, stderr=handle))
    return processes


def start_framework(
    binary: Path, workers: int, port: int, prefix: str, log: Path
) -> list[subprocess.Popen]:
    environment = dict(os.environ)
    environment[f"{prefix}_WORKERS"] = str(workers)
    environment[f"{prefix}_PORT"] = str(port)
    handle = log.open("ab")
    command = pinned(list(range(workers))) + [str(binary)]
    return [
        subprocess.Popen(
            command, cwd=ROOT, env=environment, stdout=handle, stderr=handle
        )
    ]


def starter(name: str):
    if name == "protea-routes":
        return lambda workers, log: start_protea(PROTEA_ROUTES_BIN, workers, log)
    if name == "actix":
        return lambda workers, log: start_framework(
            ACTIX_BIN, workers, SERVERS["actix"], "ACTIX", log
        )
    if name == "ntex":
        return lambda workers, log: start_framework(
            NTEX_BIN, workers, SERVERS["ntex"], "NTEX", log
        )
    raise KeyError(name)


def measure(
    port: int, workers: int, threads: int, connections: int, seconds: float, warmup: float
) -> dict:
    client_cpus = list(range(workers, CPU_COUNT))
    if not client_cpus:
        client_cpus = list(range(CPU_COUNT))
    prefix = pinned(client_cpus)

    def once(duration: float) -> dict:
        output = subprocess.run(
            prefix
            + [
                str(LOADGEN_BIN),
                f"127.0.0.1:{port}",
                str(threads),
                str(connections),
                str(duration),
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        match = re.search(r"rps=(\d+)", output)
        if not match:
            raise RuntimeError(f"could not parse load generator output: {output!r}")
        return {"rps": int(match.group(1)), "output": output.strip()}

    if warmup > 0:
        once(warmup)
    return once(seconds)


def run_case(
    name: str, workers: int, args: argparse.Namespace, log: Path
) -> dict:
    port = SERVERS[name]
    samples = []
    for index in range(args.runs):
        if not can_bind(port):
            time.sleep(0.5)
        processes = starter(name)(workers, log)
        try:
            wait_ready(port, timeout=20)
            result = measure(
                port, workers, args.threads, args.connections, args.seconds, args.warmup
            )
            samples.append(result["rps"])
            print(
                f"  {name} workers={workers} run {index + 1}/{args.runs}: "
                f"{result['rps']:,} req/s",
                flush=True,
            )
        finally:
            stop(processes)
        time.sleep(0.4)
    return {
        "label": name,
        "workers": workers,
        "samples": samples,
        "median": int(statistics.median(samples)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--warmup", type=float, default=1.0)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--connections", type=int, default=12, help="connections per load thread")
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 7])
    parser.add_argument(
        "--servers",
        nargs="+",
        choices=sorted(SERVERS),
        default=sorted(SERVERS),
        help="servers to measure",
    )
    parser.add_argument("--no-build", action="store_true")
    args = parser.parse_args()

    if not args.no_build:
        build()
    binaries = {
        "protea-routes": PROTEA_ROUTES_BIN,
        "actix": ACTIX_BIN,
        "ntex": NTEX_BIN,
        "loadgen": LOADGEN_BIN,
    }
    for name, binary in binaries.items():
        if not binary.exists():
            print(f"missing binary: {binary}", file=sys.stderr)
            return 1

    TARGET.mkdir(parents=True, exist_ok=True)
    log = TARGET / "servers.log"
    log.write_bytes(b"")

    results = []
    for workers in args.workers:
        print(f"\n== {workers} server worker(s) ==", flush=True)
        for name in args.servers:
            results.append(run_case(name, workers, args, log))

    groups: dict[int, dict[str, dict]] = {}
    for result in results:
        groups.setdefault(result["workers"], {})[result["label"]] = result

    labels = list(args.servers)
    header = "| Workers | " + " | ".join(f"{label} req/s" for label in labels) + " |"
    divider = "|---:|" + "---:|" * len(labels)
    print("\n" + header)
    print(divider)
    lines = [header, divider]
    for workers in sorted(groups):
        pair = groups[workers]
        cells = [
            f"{pair[label]['median']:,}" if label in pair else "n/a"
            for label in labels
        ]
        row = f"| {workers} | " + " | ".join(cells) + " |"
        print(row)
        lines.append(row)

    report = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cpu": platform.processor() or platform.machine(),
        "logical_cpus": os.cpu_count(),
        "load_threads": args.threads,
        "connections_per_thread": args.connections,
        "seconds": args.seconds,
        "runs": args.runs,
        "results": results,
    }
    (TARGET / "results.json").write_text(json.dumps(report, indent=2) + "\n")

    document = [
        "# Protea std::http vs actix-web and ntex",
        "",
        "Hello-world HTTP/1.1 benchmark: every server answers `GET /` with the",
        "same `Hello, World!` body over keep-alive connections.",
        "",
        f"- Date: {report['date']}",
        f"- CPU: {report['cpu']} ({report['logical_cpus']} logical CPUs)",
        f"- Load: {args.threads * args.connections} concurrent keep-alive connections "
        f"({args.threads} threads x {args.connections}), {args.seconds:g}s per run, "
        f"median of {args.runs} runs",
        "- Protea runs one process per worker; actix-web and ntex run one process",
        "  with one worker per CPU. All are pinned to CPUs `0..W-1`; the load",
        "  generator uses the remaining CPUs.",
        "",
        *lines,
        "",
        "## Contenders",
        "",
        "- `protea-routes`: `#[route(method: \"GET\", path: \"/\")]` plus",
        "  `http::serve`, so the server parses the request line and matches",
        "  method and path against the compiler-generated static dispatcher.",
        "- `actix-web` 4: the standard `web::get().to(hello)` router.",
        "- `ntex` 3: the other leading Rust HTTP/1.1 framework. Leaderboards",
        "  disagree about which one is fastest: ntex sits above actix-web on",
        "  HttpArena's composite ranking, while may-minihttp tops TechEmpower's",
        "  plaintext run but is a coroutine runtime without the async ecosystem.",
        "  Both contenders are measured here instead of trusting either list.",
        "",
        "## Method",
        "",
        "- `loadgen` gives every client thread one keep-alive connection, sends",
        "  `GET /`, and reads exactly the response length probed at startup, so",
        "  per-request client work is one write and one read. The same client and",
        "  configuration measure every server.",
        "- Each run starts the server, warms it up, then measures. Reported values",
        "  are medians of the per-run requests-per-second counts.",
        "- The same host, kernel, load generator, connection count, and pinning are",
        "  used for every contender in a given row.",
        "",
        "## Scope",
        "",
        "This compares HTTP request/response paths, not feature parity. The Protea",
        "`routes` dispatcher supports exact paths and `:name`/`*name` captures but",
        "no middleware, extractors, or async handlers; actix-web and ntex parse and",
        "route every request through a full framework. The load generator shares",
        "the host with the servers, so at the high end it is the limiting factor;",
        "treat the absolute figures as this host's numbers rather than any",
        "implementation's ceiling. A row where a server is slower than in the",
        "previous row is client-bound on this host, so compare servers within a",
        "row rather than reading the widest row as a ceiling.",
        "",
        "## Reproduce",
        "",
        "```sh",
        (
            "python3 benchmarks/http/run_http_benchmark.py"
            f" --runs {args.runs} --seconds {args.seconds:g}"
            f" --workers {' '.join(str(count) for count in args.workers)}"
        ),
        "```",
    ]
    if set(args.servers) == set(SERVERS):
        (HERE / "RESULTS.md").write_text("\n".join(document) + "\n")
        print(f"\nwrote {HERE / 'RESULTS.md'} and {TARGET / 'results.json'}")
    else:
        print(f"\npartial run: wrote {TARGET / 'results.json'}; RESULTS.md left untouched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
