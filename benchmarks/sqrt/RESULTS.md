# Protea `math::sqrt` benchmark

This benchmark applies square root to 200,000 positive `f64` values. The first
pass uses 40 Newton iterations (the previous implementation); the second uses
`std::math::sqrt`, which lowers to SSE2 `sqrtsd`.

- Date: 2026-11-14
- CPU: Intel Core Ultra 5 125U (14 logical CPUs), Linux 7.3.3-1-cachyos
- Build: `./proteac.py benchmarks/sqrt/benchmark.p -O2 -o /tmp/sqrt_bench`
- Runs pinned with `taskset -c 0`.

| Implementation | Checksum | Median | Runs (ms) |
|---|---:|---:|---|
| 40 Newton iterations | 59,528,927 | 61 ms | 60 / 60 / 61 / 61 / 61 |
| SSE2 `sqrtsd` | 59,528,927 | 1 ms | 1 / 1 / 1 / 1 / 2 |

The checksums match exactly. On this workload the hardware square root is
about **61x faster** than the 40-iteration loop; the 1 ms timer resolution
makes that ratio approximate. Reproduce with:

```sh
./proteac.py benchmarks/sqrt/benchmark.p -O2 -o /tmp/sqrt_bench
taskset -c 0 /tmp/sqrt_bench
```
