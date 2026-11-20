# Protea safe indexing vs `std::raw`

Same column, same arithmetic, three access styles. One pass is a full sum of
1,000,000 `i64` values (`(index * 37) % 1001`), the other is a filtered sum
(`value % 3 == 0`). Each measurement runs 20 rounds so the millisecond clock
has something to resolve.

- Date: 2026-11-19
- CPU: Intel Core Ultra 5 125U (14 logical CPUs), Linux 7.3.4-1-cachyos
- Build: `./proteac.py benchmarks/unsafe/benchmark.p -O2 -o /tmp/unsafe_bench`
- 7 runs in each argument order (`/tmp/unsafe_bench`, `/tmp/unsafe_bench
  reverse`), pinned with `taskset -c 0`; medians of 14 samples per cell.

| Access style | Sum (20 × 1M) | Filter (20 × 1M) |
|---|---:|---:|
| `(*values)[index]` (safe) | 15.0 ms | 36.0 ms |
| `raw::load_unchecked<i64>(pointer, index)` | 14.0 ms | 37.0 ms |
| `pointer[index]` (raw, hoisted `as_ptr`) | 9.0 ms | 28.5 ms |

Checksums are identical in every build: `9,999,990,000` for the sum and
`3,333,323,340` for the filter.

- **Validated bounds + hoisted pointer** removes the length check from the
  loop: **1.67x** on the sum and **1.26x** on the filter.
- **The `std::raw` helper called per element buys almost nothing**: 14.0 ms
  vs 15.0 ms on the sum and 37.0 ms vs 36.0 ms on the filter (slightly worse).
  The generic helper is not inlined, so every element pays `call` + `ret`. It
  is the right tool for one-off accesses, not for the inner loop of a kernel.
- The safe loop is more than one compare. Per element it reloads the array
  handle, checks it for null, normalizes a negative index, loads the length,
  compares, branches to the status-101 trap, then loads the base pointer and
  the value. On the filter workload the modulo and the branch hide most of
  that, which is why the gap shrinks to 1.26x.

## What the loop bodies look like

Safe (`sum_safe`):

```asm
    mov rax, qword [r15]        ; length
    test r15, r15
    jz .L_sum_safe_null_fail    ; status 102
    ...                         ; sign-correct the index
    cmp rax, qword [r15]
    jae .L_sum_safe_bounds_fail ; status 101
    mov r11, qword [r15 + 16]   ; base pointer
    mov rax, qword [r11 + rax*8]
```

Raw pointer (`sum_raw`): a null check (status 102) and `mov rax, qword
[r15 + rax*8]`, with no length check. Calling the helper adds `call
__protea_generic_1` to every iteration.

## Recommendation

Validate the length once at the boundary, hoist `as_ptr()` once, and walk the
raw pointer in the kernel (`examples/unsafe.p` shows the shape). Reach for
`load_unchecked`/`get_unchecked_i64` when the access is occasional or when the
extra call is irrelevant next to the work being done.

## Reproduce

```sh
./proteac.py benchmarks/unsafe/benchmark.p -O2 -o /tmp/unsafe_bench
taskset -c 0 /tmp/unsafe_bench
taskset -c 0 /tmp/unsafe_bench reverse
```

Each line is `workload mode checksum milliseconds`; modes are `safe`, `api`,
and `raw`.
