#!/usr/bin/env python3
"""Compare the Protea std::http server with actix-web on requests per second.

Both servers answer GET / with "Hello, World!" and keep connections alive. The
same Rust load generator drives each one. The runner builds everything, starts
each server, warms it up, measures several runs, and reports medians.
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
PROTEA_BIN = TARGET / "http_hello"
ACTIX_BIN = CARGO_TARGET / "release" / "actix_hello"
LOADGEN_BIN = CARGO_TARGET / "release" / "loadgen"

PROTEA_PORT = 8080
ACTIX_PORT = 8081
CPU_COUNT = os.cpu_count() or 1


def run(command: list[str], env: dict[str, str] | None = None) -> None:
    print("+ " + " ".join(command), flush=True)
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def build() -> None:
    TARGET.mkdir(parents=True, exist_ok=True)
    run(
        [
            sys.executable,
            str(ROOT / "proteac.py"),
            str(HERE / "http_hello.p"),
            "-O3",
            "-o",
            str(PROTEA_BIN),
        ]
    )
    run(
        [
            "cargo",
            "build",
            "--release",
            "--manifest-path",
            str(HERE / "actix_hello" / "Cargo.toml"),
            "--target-dir",
            str(CARGO_TARGET),
        ]
    )
    run(
        [
            "cargo",
            "build",
            "--release",
            "--manifest-path",
            str(HERE / "loadgen" / "Cargo.toml"),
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


def start_protea(workers: int, log: Path) -> list[subprocess.Popen]:
    handle = log.open("ab")
    processes = []
    for index in range(workers):
        command = pinned([index % CPU_COUNT]) + [str(PROTEA_BIN)]
        processes.append(subprocess.Popen(command, cwd=ROOT, stdout=handle, stderr=handle))
    return processes


def start_actix(workers: int, log: Path) -> list[subprocess.Popen]:
    environment = dict(os.environ)
    environment["ACTIX_WORKERS"] = str(workers)
    environment["ACTIX_PORT"] = str(ACTIX_PORT)
    handle = log.open("ab")
    command = pinned(list(range(workers))) + [str(ACTIX_BIN)]
    return [
        subprocess.Popen(
            command, cwd=ROOT, env=environment, stdout=handle, stderr=handle
        )
    ]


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
    label: str, starter, port: int, workers: int, args: argparse.Namespace, log: Path
) -> dict:
    samples = []
    for index in range(args.runs):
        if not can_bind(port):
            time.sleep(0.5)
        processes = starter(workers, log)
        try:
            wait_ready(port, timeout=20)
            result = measure(
                port, workers, args.threads, args.connections, args.seconds, args.warmup
            )
            samples.append(result["rps"])
            print(
                f"  {label} run {index + 1}/{args.runs}: {result['rps']:,} req/s",
                flush=True,
            )
        finally:
            stop(processes)
        time.sleep(0.4)
    return {"label": label, "workers": workers, "samples": samples, "median": int(statistics.median(samples))}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--warmup", type=float, default=1.0)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--connections", type=int, default=12, help="connections per load thread")
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 7])
    parser.add_argument("--no-build", action="store_true")
    args = parser.parse_args()

    if not args.no_build:
        build()
    for binary in (PROTEA_BIN, ACTIX_BIN, LOADGEN_BIN):
        if not binary.exists():
            print(f"missing binary: {binary}", file=sys.stderr)
            return 1

    TARGET.mkdir(parents=True, exist_ok=True)
    log = TARGET / "servers.log"
    log.write_bytes(b"")

    results = []
    for workers in args.workers:
        print(f"\n== {workers} server worker(s) ==", flush=True)
        results.append(run_case("protea", start_protea, PROTEA_PORT, workers, args, log))
        results.append(run_case("actix", start_actix, ACTIX_PORT, workers, args, log))

    groups: dict[int, dict[str, dict]] = {}
    for result in results:
        groups.setdefault(result["workers"], {})[result["label"]] = result

    print("\n| Workers | Protea median req/s | actix-web median req/s | Protea lead |")
    print("|---:|---:|---:|---:|")
    for workers in sorted(groups):
        pair = groups[workers]
        protea = pair["protea"]["median"]
        actix = pair["actix"]["median"]
        lead = (protea / actix - 1.0) * 100.0
        print(f"| {workers} | {protea:,} | {actix:,} | {lead:+.1f}% |")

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

    lines = [
        "# Protea std::http vs actix-web",
        "",
        "Hello-world HTTP/1.1 benchmark: both servers answer `GET /` with the same"
        " `Hello, World!` body over keep-alive connections.",
        "",
        f"- Date: {report['date']}",
        f"- CPU: {report['cpu']} ({report['logical_cpus']} logical CPUs)",
        f"- Load: {args.threads * args.connections} concurrent keep-alive connections "
        f"({args.threads} threads x {args.connections}), {args.seconds:g}s per run, "
        f"median of {args.runs} runs",
        "- Protea runs one process per worker; actix-web runs one worker per core.",
        "  Both are pinned to CPUs `0..W-1`; the load generator uses the remaining CPUs.",
        "",
        "| Workers | Protea req/s | actix-web req/s | Protea lead |",
        "|---:|---:|---:|---:|",
    ]
    for workers in sorted(groups):
        pair = groups[workers]
        protea = pair["protea"]["median"]
        actix = pair["actix"]["median"]
        lead = (protea / actix - 1.0) * 100.0
        lines.append(f"| {workers} | {protea:,} | {actix:,} | {lead:+.1f}% |")

    lines += [
        "",
        "## Method",
        "",
        "- `http_hello.p` uses `http::serve(8080, \"Hello, World!\")` from the new"
        " `std::http` module; `actix_hello` is the standard actix-web 4 hello-world handler.",
        "- `loadgen` gives every client thread one keep-alive connection, sends `GET /`, and"
        " reads exactly the response length probed at startup, so per-request client work is"
        " one write and one read. The same client and configuration measure both servers.",
        "- Each run starts the server, warms it up, then measures. Reported values are medians of the per-run requests-per-second counts.",
        "",
        "## Scope",
        "",
        "This compares a deliberately minimal HTTP responder with a full web framework. The Protea module scans only for the end of the request headers and always returns 200; it does not parse methods, paths, headers, or bodies, and does not split pipelined requests. actix-web parses and routes every request. The numbers measure the cost of the request/response path on this machine, not framework feature parity.",
        "",
        "The load generator runs on the CPUs the servers do not use, but it is still the limiting factor at the high end; treat the absolute figures as this host's numbers rather than either server's ceiling.",
        "",
        "## Reproduce",
        "",
        "```sh",
        "python3 benchmarks/http/run_http_benchmark.py --runs 3 --seconds 5 --workers 1 7",
        "```",
    ]
    (HERE / "RESULTS.md").write_text("\n".join(lines) + "\n")
    print(f"\nwrote {HERE / 'RESULTS.md'} and {TARGET / 'results.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
