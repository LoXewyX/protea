# Cost of an `async fn` task: Protea, Rust and C

`benchmark.p`, `benchmark.rs` and `benchmark.c` run the same work and print the
same checksums, so the three columns measure the same thing:

* **leaf** -- `leaf(x) = x * 3` awaited N = 100 000 times in a loop;
* **two awaits** -- a task that awaits `leaf(x)` and then `leaf(a)`, N times;
* **nested** -- 2 000 chains of 1 000 tasks, `ret chain(n - 1).await + 1`;
* **nested body** -- the same chain with the await in the middle
  (`var a: i64 = chain_body(n - 1).await; ret a + 1`), which cannot be fused;
* **delegate** -- the same chain in tail position with no adjustment
  (`ret delegate(n - 1).await`);
* **handle loop** -- a task handle created and awaited inside the loop
  (`var t: *u8 = leaf(i); sum += t.await;`).

## Build and run

```
./proteac.py benchmarks/async_tasks/benchmark.p -O3 --cpu baseline -o /tmp/at_p
rustc -O --edition 2021 -o /tmp/at_rs benchmarks/async_tasks/benchmark.rs
cc -O2 -o /tmp/at_c benchmarks/async_tasks/benchmark.c
taskset -c 0,2 /tmp/at_p
taskset -c 0,2 /tmp/at_rs
taskset -c 0,2 /tmp/at_c
```

`-O3` for Protea, `-O` for Rust and `-O2` for C (each compiler's usual release
level), pinned to the two P-cores of the reference host (`0,2`), medians of five
runs. Every program prints `leaf_check=14999850000` and
`two_awaits_check=59999400000`, so they do the same work.

Both the Protea and Rust programs route `x * 3` through a function the compiler
must not inline (`@noinline mix` / `#[inline(never)] mix`). Without that barrier
the await of a non-suspending function is free, so `sum += leaf(i).await` over a
known trip count is folded into a closed form and the row times nothing at all:
it printed `0 ns`. Rust's earlier runs used `black_box(i)` for the same reason.
The barrier costs one non-inlined call per iteration, in both languages.

## Results

ns per iteration of the benchmark loop, except `nested`, which is per nested
task. The `two awaits` iteration creates three tasks in Protea and Rust (two
coroutine runs in C, which has no task handle). `nested` is the fused chain, so
it runs in one frame; the unfused shape is the row below it.

| Backend | leaf | two awaits | nested |
|---|---:|---:|---:|
| Protea, state machine | **2** | **5** | **8** |
| Rust, inline `await` (no task) | 1 | 1 | -- |
| Rust, `Box::pin` task handle | 19 | -- | -- |
| C, `ucontext` coroutine (64 KiB stack) | 1 014 | 2 023 | -- |
| C, `pthread` per task (8 MiB stack) | 30 179 | -- | -- |

Protea-only rows, same run:

| Row | ns |
|---|---:|
| tail-await chain (`delegate(1000)`), per level | 7 |
| tail-await chain with `+ 1` (`chain(1000)`), per level | 9 |
| await in the middle of the body, per level | 52 |
| handle created and awaited in a loop (one frame for the loop) | 12 |
| handle stored and awaited once, outside a loop (arena per task) | 49 |
| suspend (`yield_now`) and resume | 50 |
| 60 000 live tasks, resident memory | 8 000 kB |

Against the stackful coroutine backend Protea used before this work
(`stdlib/std/coro`, 74-91 ns per task, 16 KiB reserved per task), the state machine
is 25-45x faster on these rows and 128x smaller per task. Against C's coroutines
it is 500x faster, and against an OS thread per task 15 000x.

## What an await costs now

The lowering picks the cheapest shape that is correct for the callee, in this
order:

1. **The callee cannot suspend** (`leaf`, and anything that only awaits such
   functions -- a fixed point over the call graph). Awaiting it is not a task:
   the lowering emits an ordinary function `f__call(x)` and the await becomes a
   call to it. No frame, no poll, no state, no runtime call. **The row is then
   nothing but the caller's own work**, which is why Protea (2 ns) and Rust
   (1 ns) are within a call of each other here: both are timing their `mix`
   helper.
2. **The callee suspends and the await ends the function** (`ret f(x).await`).
   Nothing of the caller survives the call, so the frame is re-armed as the
   callee's -- its entry point, its argument, state 0 -- and the driver polls
   the same frame again (`std::sm::tail`, return code 2). A chain of these costs
   **one frame in total** and **7 ns per level**, with no allocation, no call per
   level and no stack growth: `delegate(5 000 000)` completes in 58 ms.
   An additive tail (`ret f(x).await + k`, `ret k + f(x).await`,
   `ret f(x).await - k`) is fused the same way: `k` is evaluated before the call
   and accumulated in the frame's adjustment word, and the value the task
   reports is the deepest result plus every adjustment on the way out. That is
   9 ns per level, and it is what makes `chain(200000)` -- 200 000 nested levels,
   each adding one -- finish in one frame.
3. **The callee suspends and the caller needs its frame afterwards** (an await
   in the middle of the body, or `ret f(x).await * 2`). The child's frame lives
   in the stack of the call (`std::sm::await_local`): no pool, no atomic, no
   `free`. This row is **52 ns** per level -- a 128-byte frame, an indirect
   `poll` and the dispatch -- and it is the shape that cannot be fused at
   compile time, because the caller's own state has to survive the child.
4. **The handle escapes into the arena, but only inside one loop iteration**
   (`while .. { var t = f(x); sum += t.await; }`, or the same with `t` declared
   before the loop and reassigned inside it). The frame is free again by the end
   of the body, so the lowering takes it once before the loop
   (`std::sm::start`), re-initializes it in place each iteration
   (`std::sm::reset`) and drives it without returning it
   (`std::sm::run_recycled`), then frees it once after the loop: **12 ns** per
   iteration instead of 49. The lifetime rule is narrow and checked: the
   variable must have exactly two reads or writes in the whole function -- the
   assignment and the await -- both inside the loop, so nothing can observe it
   before it is assigned or after the loop ends. The transformation is also
   skipped when the body can `ret` past the loop, which would leak the frame.
5. **The handle really escapes** (`var t = f(x); t.await;` outside a loop, or a
   loop the lowering cannot recycle). The frame needs a stable address, so it
   comes from the arena and goes back once per task: **49 ns**, and the
   difference to (4) is almost entirely the two locked compare-and-swaps the
   pool needs. Removing the `lock` prefix from both (a measurement, not a fix --
   the pool would then be wrong) drops this row to 19-23 ns, and a bare
   `lock cmpxchg` measures 12-17 ns on this host against 3.8 ns without it.

Rust's remaining advantage is in the *suspending* case, which this benchmark does
not reach: its compiler merges a chain of nested futures into one `poll`, so
`chain(1000).await` is a single call with no frames at all, where Protea pays one
53 ns frame per level. Rust's own `Box::pin` row (19 ns) is the fair comparison
for a task handle and is 3.9x slower than Protea's pooled frame.

The nested row has no C counterpart: a C coroutine chain needs one 64 KiB stack
per live task (1 000 live = 64 MiB, and `makecontext` costs ~1 µs per task).
Protea nests frames, so 1 000 live tasks cost 128 kB and 53 ns each.

## Memory

60 000 tasks alive at the same time (spawned and never awaited) peak at
**8 000 kB of RSS**: 128 B per task, with no stack. The arena is a static 8 MiB
block for 65 536 tasks. Tasks that never escape a call do not touch the arena at
all, and a callee that cannot suspend allocates nothing.

For the same 60 000 live tasks the other backends would need: C `ucontext`
3.8 GiB of reserved stacks, `pthread` 469 GiB, and Rust only the frames it
happens to have inlined -- which is why Rust cannot hand out 60 000 live tasks
at all without boxing them, and then it is the `Box::pin` row plus a heap block.

## Limits, measured

* **Nesting depth.** A chain that cannot be fused keeps one frame and one call
  per level, so `chain_body(46000)` completes and `chain_body(48000)` exhausts
  the 8 MiB process stack. A fused chain reuses its frame and has no depth limit
  at all: 5 000 000 levels run in 58 ms and 128 B, and 200 000 levels that each
  add one still come out to exactly 200 000.
* **Live tasks.** 65 536 frames. Past that the runtime aborts with a diagnostic
  and exit status 1 rather than returning a shorter chain.
* **Nested cost.** Driving a child in place, instead of re-polling the chain
  from the top, is what keeps the nested row at 53 ns; handing the pending state
  back to the driver made the same row 21 ms per task, quadratic in depth.
* **The pool is still there for escaping handles.** A task takes and returns a
  frame, so two atomics are ~35 ns of its ~49 ns. The pool is a lock-free stack
  that packs the frame index in 16 bits under a generation counter; its first
  version handed the same frame to two threads as soon as the list drained to its
  last entry, because a null link still carried a generation
  (`tests/test_concurrency.py` pins the four-thread case).

## Generated code: size and dead code

The poll functions were measured with `objdump` and a reachability pass over
each function's control-flow graph (every instruction not reachable from the
entry counts as dead), on the same binary the benchmark is built from.

| | before | after |
|---|---:|---:|
| generated `poll` + `call` text | 2 211 B | 1 187 B |
| unreachable instructions | 35 B (1.6 %) | **0 B** |
| null checks in the poll body (`test`/`jz` per frame access) | 61 | 0 |
| per-block dispatch cost | 12 instructions | 3 (state read once per pass) |
| `leaf__call` (`ret mix(x)`) | 32 B, 17 instructions | 16 B, 1 (`jmp mix`) |
| `sm` runtime (9 functions) | 506 B, 0 dead | 506 B, 0 dead |

What changed:

* the runtime rejects a null or foreign handle before it ever jumps into a
  `poll` (`protea_sm_poll` and the inlined entries check it), so the generated
  `poll` is declared `@nonnull` and no longer re-checks the frame pointer on
  every slot access;
* the state word is read once per dispatch pass into a local of the poll
  function, so each block test is `cmp`/`jne` on a register instead of a frame
  load with its own null check and a materialized boolean;
* a constant subscript of a raw pointer folds into the `lea` displacement
  (`lea rax, [r12 + 16]` instead of `mov rax, 2` + `lea rax, [r12 + rax*8]`);
* the peephole pass no longer treats a local label that nothing jumps to as a
  landing pad, so instructions after an unconditional terminator stay dead until
  a reachable label: this removes the loop latch the dispatch's `break` skips
  and the `leave`/`ret` after a tail jump;
* a pure forwarder (`ret f(a, b)` passing its own parameters unchanged) is
  emitted without a stack frame, and `sub rsp, N`/`add rsp, N` pairs around a
  tail jump are dropped.

The same scan over `benchmarks/calls`, `benchmarks/dict`,
`benchmarks/hashmap` and the examples finds no unreachable instruction left:
the only bytes that do not execute are `align` padding before the next symbol.
