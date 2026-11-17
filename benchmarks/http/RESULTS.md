# Protea std::http vs actix-web

Hello-world HTTP/1.1 benchmark: both servers answer `GET /` with the same `Hello, World!` body over keep-alive connections.

- Date: 2026-11-17 00:00:56
- CPU: x86_64 (14 logical CPUs)
- Load: 96 concurrent keep-alive connections (8 threads x 12), 3s per run, median of 2 runs
- Protea runs one process per worker; actix-web runs one worker per core.
  Both are pinned to CPUs `0..W-1`; the load generator uses the remaining CPUs.

| Workers | Protea req/s | actix-web req/s | Protea lead |
|---:|---:|---:|---:|
| 1 | 369,372 | 261,240 | +41.4% |
| 7 | 521,284 | 424,470 | +22.8% |

## Method

- `http_hello.p` uses `http::serve(8080, "Hello, World!")` from the new `std::http` module; `actix_hello` is the standard actix-web 4 hello-world handler.
- `loadgen` gives every client thread one keep-alive connection, sends `GET /`, and reads exactly the response length probed at startup, so per-request client work is one write and one read. The same client and configuration measure both servers.
- Each run starts the server, warms it up, then measures. Reported values are medians of the per-run requests-per-second counts.

## Scope

This compares a deliberately minimal HTTP responder with a full web framework. The Protea module scans only for the end of the request headers and always returns 200; it does not parse methods, paths, headers, or bodies, and does not split pipelined requests. actix-web parses and routes every request. The numbers measure the cost of the request/response path on this machine, not framework feature parity.

The load generator runs on the CPUs the servers do not use, but it is still the limiting factor at the high end; treat the absolute figures as this host's numbers rather than either server's ceiling.

## Reproduce

```sh
python3 benchmarks/http/run_http_benchmark.py --runs 3 --seconds 5 --workers 1 7
```
