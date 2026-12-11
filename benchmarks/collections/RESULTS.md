# Array scan versus hash-set probe

Same N integer keys in both containers (the hash set stores them as decimal
strings, its only key type). Each round probes every key once as a hit and once
as a miss; the number is the average membership test, `-O2`, 20 rounds, pinned
to CPU 0.

| Members | `i64[]` scan (`contains`) | `HashSet` probe (`has`) | Winner |
|---|---|---|---|
| 8 | 22 ns | 48 ns | array, 2.2x |
| 64 | 70 ns | 44 ns | hash set, 1.6x |
| 512 | 428 ns | 47 ns | hash set, 9x |
| 4096 | 3 392 ns | 56 ns | hash set, 60x |

The scan is already at roughly 0.8 ns per element (2-3 cycles, byte-for-byte
what a hand-written loop costs on a 32 KB working set). It cannot be brought
level with a hash table: the scan reads N words, the table reads one slot, so
the gap only grows with N. Below ~16 members the constant factor decides and
the array wins (no hashing, no probe, cache-resident); from ~32 members on, a
hash set is the right container.

Anything that makes arrays "as fast as a hash set" at 4096 members would have
to stop being a scan, which is what `HashSet` already is.

## Reproduce

```
./proteac.py benchmarks/collections/benchmark.p -O2 -o /tmp/collections_bench
taskset -c 0 /tmp/collections_bench
```
