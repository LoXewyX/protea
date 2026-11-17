# Protea std::http vs actix-web and ntex

Hello-world HTTP/1.1 benchmark: every server answers `GET /` with the
same `Hello, World!` body over keep-alive connections.

- Date: 2026-11-17 19:11:20
- CPU: x86_64 (14 logical CPUs)
- Load: 96 concurrent keep-alive connections (8 threads x 12), 3s per run, median of 3 runs
- Protea runs one process per worker; actix-web and ntex run one process
  with one worker per CPU. All are pinned to CPUs `0..W-1`; the load
  generator uses the remaining CPUs.

| Workers | actix req/s | ntex req/s | protea-routes req/s |
|---:|---:|---:|---:|
| 1 | 88,829 | 166,969 | 173,687 |
| 2 | 240,561 | 244,091 | 304,049 |
| 4 | 376,985 | 340,661 | 440,961 |
| 7 | 404,617 | 375,247 | 437,130 |

## Contenders

- `protea-routes`: `#[route(method: "GET", path: "/")]` plus
  `http::serve`, so the server parses the request line and matches
  method and path against the compiler-generated static dispatcher.
- `actix-web` 4: the standard `web::get().to(hello)` router.
- `ntex` 3: the other leading Rust HTTP/1.1 framework. Leaderboards
  disagree about which one is fastest: ntex sits above actix-web on
  HttpArena's composite ranking, while may-minihttp tops TechEmpower's
  plaintext run but is a coroutine runtime without the async ecosystem.
  Both contenders are measured here instead of trusting either list.

## Method

- `loadgen` gives every client thread one keep-alive connection, sends
  `GET /`, and reads exactly the response length probed at startup, so
  per-request client work is one write and one read. The same client and
  configuration measure every server.
- Each run starts the server, warms it up, then measures. Reported values
  are medians of the per-run requests-per-second counts.
- The same host, kernel, load generator, connection count, and pinning are
  used for every contender in a given row.

## Scope

This compares HTTP request/response paths, not feature parity. The Protea
`routes` dispatcher supports exact paths and `:name`/`*name` captures but
no middleware, extractors, or async handlers; actix-web and ntex parse and
route every request through a full framework. The load generator shares
the host with the servers, so at the high end it is the limiting factor;
treat the absolute figures as this host's numbers rather than any
implementation's ceiling. A row where a server is slower than in the
previous row is client-bound on this host, so compare servers within a
row rather than reading the widest row as a ceiling.

## Notes

- The load generator now anchors its deadline at the start barrier, so a run
  without warmup measures the full requested seconds (`elapsed_s=2.019` for a
  2 s run). Earlier tables measured only the time left after connection
  setup, which inflated their rates.
- The host was shared: per-run spread reached roughly 25% at one worker, so
  compare servers within a row rather than absolute values across rows.
- The widest row is client-bound. In a dedicated probe with the server on
  CPUs `0..W-1` and the client on `W..13`, client-CPU saturation rose
  60% -> 73% -> 89% -> 98% for W=4..7 while throughput stopped scaling.
- A thread-per-connection Rust static responder reached only 150k-190k req/s
  under the same client, below `protea-routes`, so it does not establish the
  client ceiling; the saturation probe is the stronger evidence.

## Reproduce

```sh
python3 benchmarks/http/run_http_benchmark.py --runs 3 --seconds 3 --workers 1 2 4 7
```
