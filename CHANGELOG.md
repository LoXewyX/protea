## [Unreleased]

- Reduce counted imperative arithmetic-progression loops to a closed form at -O3: `while i < n { total += i; i += 1; }` (and the affine form `total += a + i * d`) becomes the triangular-number formula with the even factor divided before multiplication to preserve wrapping i64 semantics, including at i64::MAX and for negative bounds (guarded so the loop body is skipped). The induction variable is set to the bound so later uses keep their meaning. Turns an O(n) loop into O(1), giving large speedups on such workloads.
- Add implicit algebraic strength reductions in `fold_expr`: double negation/complement and unary plus cancel out, `0 - x` becomes `-x`, bitwise absorption (`x & (x | y)`, `x | (x & y)`) folds to the absorbed operand, wrapping-addition/subtraction cancellation (`a + (b - a)`, `(x + a) - a`, `(x - a) + a`, `a - (a - b)`) folds to the surviving term, `x % -1` folds to `0`, and `x ^ -1` folds to `~x`. All are guarded by purity so side effects and traps are preserved.
- Fix a missing import (`is_signed_integer`) that kept the signed power-of-two division strength reduction in `fold_expr` from running; signed `x / (1 << k)` now lowers to the bias-plus-shift form at the IR level instead of retaining `IDIV`.

- Let loop-invariant code motion hoist reads of an imported global inside functions that touch globals at all. Those functions skip every speculative `-O3` pass, so a global read in a hot loop stayed a load per iteration even when nothing in the program wrote it. The pass now runs on them alone, driven by a per-function call-graph analysis: a global is hoistable only when the function and every IR function it reaches never assign it and never take its address, and a loop that calls into an assembly module (unknown effects) opts out. A bare global load is deliberately left in place, because keeping the value needs a frame slot: on bintrees hoisting the load alone measured 80.0-80.8 ms against 77.5 ms median and added a frame pointer, while arithmetic built on the global is hoisted and its temporary is now register-preferred. `benchmark_bintrees.p` assembly is byte-identical to the previous compiler, so the workload is unaffected. See `tests/test_compiler.py` (`test_O3_hoists_expression_built_on_read_only_global`, `test_O3_does_not_hoist_expression_when_callee_writes_global`, `test_O3_does_not_hoist_global_read_across_assembly_call`).

- Record and document the binary-trees comparison and add an implicit-layout bound. `run_bintrees.py` gained `--output` (a report with a host header), `results/bintrees.txt` now holds the nine-run session, and the benchmark README documents the rows, the phase split, and why the pool base stays in a global. New `benchmark_bintrees_implicit.p` stores the same depth-19 tree in level order (children of node `i` are `2*i+1` and `2*i+2`) with no links at all: pinned on one core, 9 runs, `Rust Box` 583.78 ms, `Rust arena` 91.17 ms, `Protea pool` 77.68 ms, `Protea ptrs` 83.25 ms, `Protea implicit` 71.32 ms, all with checksum `16777200`. Removing the dependent load from the traversal only buys 8% over the best linked layout, so the linked layouts are already close to the structural bound; the phase split (build 42.4 ms vs 62.6 ms for Protea, check 34.4 ms vs 27.2 ms for Rust) shows the remaining gap is the per-node base reload.

- Allow implicit two-value returns: a function declared with a `(T, U)` ret type may end its body, or a terminal `if`/`else` branch, with `a, b` instead of `ret a, b;`. The parser previously treated the comma as the start of a multiple assignment and reported `expected '=', found '}'`. `-> i64, error?` is now also accepted as shorthand for `-> (i64, error?)` in function, lambda, and extern declarations. See `tests/test_errors.py` and `tests/test_native.py`.

- Allow positional `@route` arguments: `@route("/hello/:name")` defaults to GET, `@route("POST", "/items")` supplies both arguments, and the named form remains accepted. Set TCP_NODELAY on each HTTP listener so accepted connections inherit it, removing one `setsockopt` syscall per connection.

- Remove the `std::fmt` alias and keep formatting on `std::string`: use `string::fmt(...)` or the string-literal receiver form `"value={}".fmt(value)` with `use std::string`. Move `runtime`, `task`, and `threads` from separate top-level directories into `lib/std/thread/` as `std::thread::runtime`, `std::thread::task`, and `std::thread::threads`; imports now use those nested module paths.

- Store each bundled standard module in its own directory under `lib/std/<module>/`, together with its `<module>.pmod.yaml`, `.p`/`.asm` sources, and templates (`lib/std/json/templates/json.p`, `lib/std/http/templates/dispatcher.p`, `lib/std/core/templates/partial_eq.p`). The resolver checks `<module>/<module>.pmod.yaml` first and still accepts flat `<module>.pmod.yaml` and `<module>.p` files for custom standard-library roots, so existing external layouts keep working.

- Fold attribute and derive declarations into the single `<module>.pmod.yaml` manifest and remove the compiler's remaining knowledge of concrete names. The same manifest now binds a module's `.p` source and `.asm` runtime (`source:`, `assembly:`) and declares its `attributes` and `derives`; the separate `lib/std/*.toml` descriptors are gone. `@derive` field classification is declarative (`field_kinds`, `reject_types`, `field_errors`, with `{name}`/`{type}`/`{number_type}` templates), and parameterised attributes can declare a `dispatch` block that generates a dispatcher from a manifest template instead of a hard-coded Python module. `@route(...)`'s dispatcher, helpers, path syntax, handler ABI, and fallback response now all live in `lib/std/http/http.pmod.yaml` and `lib/std/http/templates/dispatcher.p`; `protea/routes.py` is removed. The parser stores parsed attribute values generically under `attribute_data`, and pruning/import tracking key off that data instead of `route`. Only the structural forms `@cfg`, `@repr(C)`, and `@derive(...)` remain in the grammar. See `docs/stdlib-modules.md` and `tests/test_modules.py`.

- Rename the loop-continue keyword from `continue` to `skip`, and add the pipeline operators `|>` and `<|`. `skip` advances the innermost (or named) loop to its post-action list or range increment; `continue` is no longer a keyword and now fails with a pointer to the new spelling. Pipelines bind tighter than comparisons and boolean operators and looser than arithmetic: `5 |> double` and `double <| 5` both lower to `double(5)`, `|>` associates left and `<|` right, and a call on the function side receives the value as its first argument (`x |> add(10)` is `add(x, 10)`, `x |> Type::method(10)` passes `x` as `self`). The parser lowers them to ordinary call nodes, so codegen and optimization are unchanged. Verified: a 1,000,000-iteration loop lowered with `|>` produced byte-identical assembly and identical runtime to the hand-written nested-call form. The standard library, examples, and documentation use `skip`. See `tests/test_compiler.py` and `tests/test_builtins.py`.

- Add `@derive(Json)` for named-field types, which generates `to_json(&self) -> String` and `from_json(&mut self, text: &str) -> error?`. Fields map to JSON object keys named after them, integers and floats keep their own width when formatting and parsing, `String` fields are escaped and decoded, and a field whose type is another `Json` type becomes a nested object. `from_json` rewrites an existing value instead of returning one because Drop-managed named-field types are still reference-only, and it reports missing fields, wrong field types, and malformed documents. `std::json` gained the document builders (`push_string`, `push_key`, `push_bool`, `push_i64`, `push_u64`, `push_f32`, `push_f64`, `push_raw`), `read_string`, and `u64_at`. See `examples/json.p` and `tests/test_json.py`.

- Add union types for type aliases: `type Foo = i64 | f64;` (and `T | null`/`T?` as before) now parses to a first-class `UnionType`, resolves in signatures and locals, and compiles. Added an optional pyo3+rayon Rust accelerator crate (`rust/protea_accel`) with a pure-Python fallback (`protea/accel.py`).

- Make error nullability explicit. `error` is now a non-nullable error value, and the optional form is spelled `error?`. Only `error?` can hold `null`: assigning `null` to an `error`, returning it from `fn ... -> error`, or comparing an `error` with `null` is now a compile error, so every fallible signature that can succeed must declare `error?` (for example `fn main() -> error?` and `(value, error?)` pair returns). `error("message")` still produces an `error` and coerces to `error?`. The standard library, examples, benchmarks, tests, and documentation use the new spelling; `error?[]` is accepted as a growable array of optional errors, `class error?: ...` can implement traits for the optional type, and `T | null` is accepted as an alternative spelling for `T?`.

- Add TypeScript-style `[paths]` aliases to `Protea.toml`. A pattern may contain one `*`, map to one or more targets, and is matched against quoted imports; exact keys beat wildcards, the wildcard with the longest prefix wins, and targets are tried in order. Targets resolve from the project root to a `.p` file or a `mod.p` directory entry, and the `.p` suffix may be omitted (`use "@/math";`). The compiler accepts aliases through the project CLI and the lower-level `compile_source(project_root=..., paths=...)` API; malformed patterns/targets are rejected at manifest load. Added module-resolution, fallback, validation, and end-to-end `protea check` tests.

- Pack specialized MPSC sequence slots to 16 bytes while keeping the generic MPMC layout at 64 bytes. The MPSC receiver does not recycle sequence words (publishing `HEAD` releases the slot), so isolating every sequence on its own cache line only increased the footprint: a 64-slot MPSC ring used 4 KiB of sequence storage and touched a new line per message. `mpsc_new` now replaces the constructor's 64-byte mapping with a 16-byte one, stores the active shift in the header, and `mpsc_send`/`mpsc_recv`/`mc_try_recv` use that shift; MPMC keeps the cache-line-isolated layout it needs for multi-consumer recycling. The `-O2`/`-O3` inline channel fast paths now cover mode 3 only and fall back to the runtime for mode 2, because they previously hard-coded the 64-byte shift. On this host (15 runs, 3 warm-ups) the real binary moves `channel-mpsc-affinity-p-producers-together-mpsc` from 4.318 ms/1.314x to 3.908 ms/1.209x, `channel-mpsc-throughput` from 3.173 ms/0.325x to 2.855 ms/0.274x, and `channel-throughput` from 1.786x to 1.536x with Protea unchanged at ~4.39 ms; E-distributed gives back about 5% (2.180 to 2.286 ms, still 0.639x versus Rust). Checksums match and the full suite passes.

- Raise the generic MPMC tail publication cap from 64 to 128 values and enforce it as a strict bound with `JAE`. With the shipped `capacity/4` rule, 64/128/256 slots still derive 16/32/64, 512 derives 128, and larger rings stay at 128; 512 remains the first capped capacity. On this host (21 interleaved runs, 5 warm-ups, pinned `0,2`), the cap moves `channel-large-throughput` from 1.152-1.156x/1.112-1.178x (cap 64, median/paired) to 1.132x/1.091x (cap 128). A final 11-run check puts `channel-capped-throughput` at 0.914x/0.896x, with matching checksums. The strict clamp also prevents a constructor target of exactly twice the cap from deriving a stride above it.

- Retry a transient SPSC full/empty interval inline before calling the blocking runtime. The scalar `_emit_spsc_send_inline`/`_emit_spsc_recv_inline` fast paths now spend up to 128 `PAUSE` iterations refreshing the peer cursor, and fall back to the runtime when the stall persists; the runtime keeps the long spin, close/drain handling, and bounded futex wait. `strace -f -c -e futex` showed only 1-3 futex calls per run for both the normal and spin variants, so the old 1.2-1.36x gap was the out-of-line runtime call on every short full/empty transition, not parking. With matching checksums, `channel-spsc-throughput` now measures 1.009x median / 0.974x paired (15 runs) and `channel-spsc-large-throughput` 1.101x / 1.106x (11 runs).

- Raise the shared `TAIL`-reservation collision backoff from 8 to 256 `PAUSE` instructions. The MPSC and generic MPMC senders both reserve with `lock cmpxchg`; at 8 pauses, the losing producer re-issued the locked RMW while the winner was still publishing, so two producers thrashed the line and the generic E-core topology stayed 1.83x behind Rust. The longer collision-only backoff leaves the uncontended path unchanged and moves the measured medians on this host to 0.309x for `channel-mpsc-throughput`, 0.332x for P-balanced MPSC, 0.611x for E-distributed MPSC, 0.971x for E-distributed generic, 1.068x for P-together generic, and 1.331x for P-together MPSC (11 runs, median and paired ratios, matching checksums). 512 and 1024 pauses did not improve the generic E-core case further, so 256 is retained. The remaining P-together specialized loss is SMT producer contention, not reservation retry thrash.

- Raise the generic MPMC empty-receive spin budget from 32 to 512. Mode-3 channels use the MPSC sender but the multi-consumer receiver, so this is the only place the budget runs; the sender remains at 32. On the producer-sharing P-core topology the ratio moved from 1.125x to 1.055x, E-distributed stayed at parity (0.988x to 0.995x), and the 64- and 128-slot scalar workloads were unchanged (1.605x to 1.608x and 1.200x to 1.227x, within run noise). The longer spin avoids most empty-ring park/wake oscillation without changing ring or wake semantics. The MPSC receiver stays at 32 because raising it to 512 did not improve P-together (1.310x to 1.325x).

- Unroll a counted-loop affine recurrence four-way with closed forms. When the body is one `state = A * state + B * i + C` update plus a reduction that consumes the state, the unroller now builds `state[i+4] = A^4 * state + B * (A^3 + A^2 + A + 1) * i + C * (A^3 + A^2 + A + 1) + A^3*B*3 + A^2*B*2 + A*B` and emits four halves that all feed one shared accumulator; the state, its `index * scale` term, and the counter step are lowered into their destination registers instead of going through `RAX`. Hand-written NASM of the same loop put the ceiling at about 3% of cycles (0.969 paired median, 69.3M vs 67.0M instructions), which the real lowering reaches: `common-subexpression` moves from 1.066-1.069x to 1.042-1.052x against Rust (four sessions of 21-31 pinned runs, matching checksum), and its hot body drops from 14 to 11 instructions per iteration against Rust's 11.25. It stays above the 1.03x target because four live halves leave no callee-saved register for the loop bound or the latch counter, so both live in the frame and the pre-guard is dropped; a three-accumulator variant spilled the state and counter and measured 6% slower, and explicit mixed temporaries in the IR raised pressure the same way. A destructive-XOR peephole (`xor a, b` followed by a dead copy of `a` into another register) removes three of the four `mov`s the halves would otherwise need. Only `common-subexpression` and `bitmix` in the suite reach this path.

- Derive the four-way unroll's counter instead of incrementing it. The loop test still runs against the counter, but the four-way latch counts down in a scratch register (`sub scratch, 4` / `jne`) and the counter is written once after the loop, so the hot body loses its `add counter, 4`; the tail loop then starts from that derived value. The unroller had already folded four increments into one `i += 4` at the end of the four halves, but that still cost an instruction per four iterations; the counter is now written once after the loop. `--ab` against the previous `bitmix` binary: 0.988-0.990x median paired ratio in two sessions (31 interleaved pinned runs each, matching checksum), and against Rust the same workload moves from 1.032x to 1.018-1.022x (1.018x in the full-suite run) while `common-subexpression` stays at 1.047x (1.042-1.052x over four sessions). It applies to the four-way unroll whose halves never read the counter (`bitmix`), not to the closed-form affine unroll, whose halves do; the latch needs one free scratch register, tried in a fixed order, and the transform declines when none is available or the limit lives in the frame. A differential `-O0`/`-O3` test covers spans 0-4, 7, and 101, so both the skipped loop and the remainder of the tail see the derived counter. See `tests/test_builtins.py`.

- Cut two instructions out of the string literal append fast path. `_gen_string_append_literal` copied the handle from `RAX` into `R10` only because `RAX` was reused for the 8-byte literal, and it added the length to the data pointer before storing; the fast path now publishes the new length first, stages the literal in `RDX`, and stores through `[data + length]`, so an 8-byte append costs 13 instructions instead of 15. Each step was measured with `--ab` against a binary built from the previous lowering (two sessions, 31 interleaved pinned runs, matching checksum): 0.977x and 0.974x median paired ratios, about 5% together. `string-concat-reserved` moves from 1.058x to 1.01-1.02x of Rust (1.005x in the best session, 1.012-1.024x in three later ones) and `string-concat` from 0.986x to 0.966x. What is left is the per-iteration reload of the handle, its length, capacity, and data pointer; a handle local cannot simply become register-resident because owned arrays keep their drop flag in the frame slot (the compiler currently reports "resource flag for value is unavailable" when the slot is absent), so closing that gap needs the ownership bookkeeping to follow the register.

- Add `--ab OLD NEW` to the benchmark runner. It takes two already-built Protea binaries, runs them interleaved against each other on one workload, verifies that both report the expected checksum, and prints the ratio of mins and the median paired ratio, so a lowering change can be measured against the previous binary instead of against Rust (whose own binary does not move with the compiler). It requires a single concrete `--workload` and is the mode used for the four-way unroll comparison above.

- Initialize register-resident i64 locals with `lea` when the expression is a base plus a constant. `var tmp = i + 2` used to emit `mov tmp, i; add tmp, 2`; the initializer now folds the constant into the LEA displacement (`lea tmp, [i + 2]`), which is one instruction instead of two and lands on the same result even for negative constants (`[base - k]`). This also removes the move in the CSE temporary that feeds both `i + 2` offsets of the unrolled `common-subexpression` loop. A/R of the `binary-operators` binary against the previous lowering is a wash (min 15.14M ns vs 15.28M, interleaved), so the change is kept for the shorter encoding, not as a timed win.

- Cover the parity analysis end to end. `i % 2` over a counter with a known even low bit now has a regression test: the signed `x % 2 == 0` / `!= 0` rewrite feeds the parity fold, so both tests disappear from the IR and the loop body keeps only the surviving increment. A differential test compiles one program at `-O0` and `-O3` and compares its output over spans 0, 1, 2, 3, and 101, covering the odd step tail and both parity branches. Final pinned ratios on this host (three sessions, 21 runs): `common-subexpression` 1.065-1.068x and `binary-operators` 0.831-0.833x, with matching checksums; the full scalar set stays between 0.48x and 1.06x, and `recurrence` is 1.003x.

- Fold parity masks from a known induction low bit. `-O3` tracks which i64 locals are even or odd, keeps that fact through an induction counter with an even unrolling stride (even when the loop test becomes `i + 1 < bound`), and folds `x & 1` when the low bit of `x` is known; loop-carried values, branch arms, block writes, and non-even strides drop the fact. In `binary-operators` the unrolled-by-two body spends four instructions per half on `(i ^ 1) & 1` although the counter is even in one half and odd in the other; the fold turns those into `1` and `0`, shrinking the hot body from 41 to 34 instructions. Ratio of mins against Rust moves from 1.01x to 0.79-0.83x (three sessions, 21 runs, CPU 0) with matching checksums; `conditionals-*` stay at 0.33-0.35x, `loops-*` at 0.97-0.99x, and `common-subexpression` at 1.07x. See `tests/test_compiler.py`.

- Reduce modulo by a power of two to a bitwise AND. Unsigned `x % (1 << k)` becomes `x & ((1 << k) - 1)`, and signed parity/divisibility tests `x % (1 << k) == 0` / `!= 0` become `(x & ((1 << k) - 1)) == 0` / `!= 0`; the signed value itself is left alone because its remainder can be negative. New `binary-operators` benchmark exercises `% 2` parity plus `&`, `|`, `^`, and shifts in a 20M-iteration loop (Protea 0.80x vs Rust after the parity fold, 0 idiv).
- Branch directly on simple comparisons in `if` expressions and select pure `if`/`match` chains without branches. An `if`/`else` chain used to materialize every test as a 0/1 boolean (`cmp; sete; movzx; test; jz`, six instructions per arm); it first moved to the direct `gen_cond_jump` form (`cmp; jne`, 1.039x to 0.984x against Rust on `benchmark_conditionals_if.p`). Now, when every arm value is an eager, side-effect-free integer scalar and the conditions are plain comparisons, the chain evaluates each value and selects with `cmov` in reverse priority order; the selection lives in a reserved expression temp, or in a pushed slot in call-free leaves that reserve none. Literal integer `match` arms with a wildcard use the same path. On a P-core (min of 21 runs, three sessions) `conditionals-if` moves from 0.984x to 0.35x, `conditionals-match-dense` from 1.013x to 0.35x, and `conditionals-match-sparse` from 0.98x to 0.33x, with matching checksums. Arms containing calls, memory access, guards, bindings, division, or floats keep the branching path. See `tests/test_compiler.py`.

- Add a Cargo-crate interoperability path. `examples/interop/cargo_serde/` exports `serde` 1 and `serde_json` (both `default-features = false`) as one fat-LTO assembly file, supplies the `alloc` allocator on an `mmap` syscall and an aborting panic handler, and appends `memcpy`/`memmove`/`memset`/`bcmp` stubs, so a Protea program parses `{"a":20,"b":22}` through `serde_json` and prints `serde_json pair sum = 42`. The exported assembly is about 1 MB and requires `--heap`. See `examples/interop/README.md`.

- Add six construct-isolating workloads to the Rust/Protea suite: `conditionals-if`, `conditionals-match-dense`, `conditionals-match-sparse`, and `loops-while`, `loops-for-range`, `loops-for-in`. The conditional workloads share one data-dependent xorshift selector and the same arm values, so they cannot be folded or grouped by the periodic-branch pass; the loop workloads share one array, trip count, and loop-carried recurrence, so the traversal cannot be vectorized or hoisted. Loop windows time 100,000 traversals to keep MAD near 0.2%.

- Collapse the `std::http` serving API to `serve(port, handler)` and `serve_routes(port, routes)`: `serve_handler` is renamed to `serve`, and the fixed-body `serve(port, body)` variant is removed. `std::io` drops `write_str` (bytes go through `write`/`write_all` with `&[u8]`) and gains Rust-style names: `write_all`, `read_to_end`, `read_to_string`, and `eprint`, plus `read_exact(buffer, count)` and `copy()` (stdin to stdout). `std::http` pre-sizes the four per-request strings to their known lengths, builds decoded strings at exact size, decodes queries straight from the request pointer, selects reason phrases with a `match` expression, and builds responses with `string::new` + `append_str`/`append_i64` instead of `string::fmt`, so each response is one exactly-sized allocation. `std::array` exposes `allocation_count()` and `growth_count()` so programs and tests can verify that pre-sized buffers never grow.

- Rename the `std::http` response helpers to an overload pair: `http::res(body)` builds a `200 OK` response and `http::res(status, body)` takes an explicit status code, replacing `http::response` and `http::response_status`. Source modules can now declare arity overloads: each overload gets its own symbol and calls are resolved at compile time by argument count, so the response path still performs a single formatting call. Add `examples/interop/`, a Rust, C, and C++ interoperability project built by exporting each language to GNU Assembly.

- Add path captures to `@route(...)`: `:name` matches one non-empty segment and `*name` matches the rest of the path, with captures passed to the handler as `&str` after the optional `query`/`body` parameters in path order. Exact paths are compared before patterns (`/users/me` beats `/users/:id`), same-shape patterns such as `/users/:id` and `/users/:name` are duplicate errors, and captures are rejected when the handler arity cannot be resolved. Matching is exposed as `http::match_path` and `http::path_param`; the dispatcher still allocates only one owned `String` per captured segment.

- Add the built-in `@route(method: "GET", path: "/query")` function attribute. Route-annotated functions are collected across the root and imported `.p` modules, and the compiler synthesizes one static `routes` if-chain for `http::serve`, so routing adds no table, allocation, or indirect call. Handlers take zero, one (`query: &str`), or two (`query: &str, body: &str`) arguments and return `String`. Add `http::json(body)` and `http::html(body)` response helpers. Attributes remain compiler built-ins and are not importable symbols.

- Run the test suite in parallel with pytest-xdist. `make test` now uses `python -m pytest -q`, and `pyproject.toml` defaults pytest to `-n auto`; `make test-unittest` keeps the serial stdlib-unittest path. Generated concurrency fixtures now use per-call temporary files, and the two SPSC null-guard tests use distinct source names, so workers cannot race. With identical coverage, the 812-test suite drops from 38.0 s serial to 14.0 s on this machine.

- Add byte literals `b"..."`. They have type `&[u8]` (the existing two-word borrowed slice: data pointer plus element count, not `&u8[]`), live in `.rodata`, and need not be valid UTF-8. `io::write` now takes `&[u8]`, so `io::write(b"raw\n")` writes bytes through the same `io_write_str` runtime; `io::write_all` exposes the same operation under its Rust-style name. See `tests/test_builtins.py` and `tests/test_string_io.py`.

- Require `@unused` on intentionally unused items. A local variable that is never referenced and a user function that no call or function reference names now fail semantic analysis with a diagnostic pointing at the attribute; public functions, `main`, methods, test functions, imported module functions, trusted standard-library sources, names beginning with `_`, and destructured bindings are exempt. `@unused` is accepted on function declarations and on `var`/`let` statement declarations, emits no code, and does not change optimization or assembly.

- Keep a vectorized fixed-array i64 sum's eight SSE2 accumulators packed across an enclosing loop instead of folding them to a scalar on every traversal. When `while round < rounds { for value in values { total += value; } round += 1; }` is the only accumulator user inside the loop, addition modulo 2^64 lets the lanes stay packed and fold once afterwards, removing the serialized horizontal reduction from the loop-carried path; the scalar tail (when the array count is not a multiple of 16) accumulates into the scalar accumulator on every traversal. The transform declines when the accumulator is read elsewhere in the loop or the loop has `break`/`continue`. On `benchmark_array.p` this moves the ratio against Rust from about 1.0x to 0.81x with matching output. See `tests/test_compiler.py`.

- Keep a vectorized dynamic-array XOR reduction's four SSE2 accumulators packed across an enclosing loop instead of folding them to a scalar on every traversal. When `for value in values { total += value ^ k }` is the only accumulator user inside a loop, modulo-2^64 addition lets the lanes stay packed and fold once afterwards, which removes the serialized horizontal reduction and the scalar `add` from the loop-carried path; the scalar tail now accumulates across the whole loop too. The transform declines when the accumulator is read elsewhere in the loop or the loop has `break`/`continue`. On `benchmark_dynamic.p` this moves the ratio against Rust from 1.057× to 0.944× with matching output. See `tests/test_compiler.py`.

- Add a generic array constructor spelling `array::new<T>(capacity)` (for example `array::new<i64>(2)`), which lowers to the existing per-element-type constructor. The suffixed `array::new_i64(capacity)` spellings are no longer public; use `array::new<T>(capacity)`.

- Print named-field values with field labels. `io::println(point)` now writes `Point { x: 1, y: 2 }` instead of only the type name, formatting every scalar field (integers, `bool`, `char`, `f16`/`f32`/`f64`, `&str`) with its usual formatter and nested named-field fields recursively; a field whose type has no scalar formatter (enum, raw pointer, function value) prints as its type name. The value's address is spilled into a hidden frame slot first, so field reads survive the formatter calls, and the field formatters and label strings are registered before `.rodata` and the `extern` list are emitted.

- Fix initializing a `&str` struct field from a struct literal, which crashed the compiler with `KeyError: 16`. The field now stores the pointer and byte length as a pair. See `tests/test_native.py`.

- Return `Range<T>` values by value. The caller owns the 24-byte descriptor and passes its address in the hidden ABI slot after the declared parameters; the callee writes start, end, and inclusivity there and returns that address, so `fn span(a: i64, b: i64) -> Range<i64> { a..b }` can be bound with `let`, assigned, iterated directly (`for value in span(1, 4)`), or printed. A range literal in return position is materialized straight into the caller's descriptor. Ranges nested in function types, multi-result returns, named-field fields, and `extern` signatures remain rejected.

- Fix `for value in rangeValue` never entering the loop at `-O0`. The inclusive-flag `test` overwrote the flags set by the preceding bounds `cmp`, so the exclusive branch always took the loop-exit jump. The flag is now read before the comparison.

- Report a targeted error for `array::new_<Struct>`, which previously surfaced as an unknown function. Dynamic arrays of named-field types are still unsupported.

- Pass and return named-field types by value. A parameter of a named-field type is copied into the callee's frame from a caller-provided pointer, and a returned value is written through a hidden destination pointer that travels in the ABI argument slot after the declared parameters, so visible parameter numbering is unchanged. A returned value can be bound to a local, passed as an argument, read through a field (`make().x`), or assigned to a field of the same type. `let v = f()` and `v = f()` build the result directly in the destination slot. Drop-managed named-field types stay reference-only, `extern` C declarations still use pointers, and a call that would exhaust the six argument registers reports that no System V argument register is left for the destination pointer. See `tests/test_native.py`.

- Fix "is not a generic function" when a generic free function is called with an explicit named-field type argument. The first semantic pass rewrote the call to the specialized symbol but kept its `type_args`, so the per-function pass rejected the specialization; the call now clears them once it names a concrete function.

- Infer type arguments for generic free functions (`fn f<T>(...)`): a call such as `identity(7)` specializes to `identity<i64>` by matching each parameter typed exactly `T` against the argument type, while a type parameter that cannot be inferred still reports "requires explicit type arguments".

- Accept raw-pointer to raw-pointer `as` casts (`*u8 as *T`). The cast only reinterprets the address, so it needs no `@unsafe`; dereferencing the result still does. This lets generic low-level code (for example a thread payload decoder) recover a typed pointer from an opaque `*u8` handle. The aggregate-cast diagnostic now reads "numeric, bool, or raw pointer scalar types".

- Add `thread::spawn_bytes(fn(*u8) -> void, data, size)`, which copies `size` bytes of `data` into the child thread's own mapping (a static per-slot page heap-free, a mapping page with `--heap`) before starting it. The task receives a pointer to the copy, so any value type can cross the thread boundary without keeping the caller's storage alive until `join`; sizes above 4096 bytes return `null`. See `tests/test_native.py`.

- Fix `std::math::pow`, `pow_f64`, and `powf`, whose `exp` parameter shadowed the module's own `exp` function and made `exp(exponent * ln(base))` resolve to the parameter, so the semantic analyzer rejected the chained comparison in `pow` and the call argument in the others. `tests/test_compiler.py` now compiles every example again.

- Stage register-resident local arguments directly to their ABI register at call sites. The fast path bailed out for a local without a stack slot, so a variable held in a callee-saved register produced an extra `mov rax, reg; mov arg, rax` hop instead of a single move.

- Use RCX as a caller-saved temporary in call-free functions that use magic (non-power-of-two) division/remainder. The register allocator previously disqualified all volatile temporaries whenever a function used division, forcing intermediates such as the `value / 10` quotient in `noinline fn transform` into a callee-saved register (R12) with a per-call PUSH/POP. RCX is never touched by the magic division lowering (only RAX/RDX/R10 and R11 for the original operand), so it is now preferred for those intermediates; power-of-two division keeps the conservative path because that lowering uses RCX for large biases. `constant-division` drops from 1.447x to 0.991x versus Rust (9 runs, 3 warm-ups, CPU 0) with MAD 0.3%, and the full 780-test suite passes.

- Revert the single-threaded benchmark default to a P-core: the SMT-free (E-core) default stabilized MAD but cost up to 2x speed and flipped several ratios. `--pin auto` now pins the 16 single-threaded workloads to one logical P-core (CPU 0 on the reference host) instead of the `0,2` pair, removing cross-core migration variance while keeping P-core speed. SMT-sibling contention (`constant-division` 4.5-7.9 ms, up to 16% MAD) remains a measurement issue: use `--pin 4` for a fully SMT-free (slower but stable) core, or isolate the sibling with root. Threaded workloads keep `0,2`/`0,1,2,3`/`0,2,3` and affinity workloads stay unmanaged. Structural test updated in `tests/test_concurrency.py`.

- Stop rewriting the consumed slot sequence on the single-consumer MPSC path. `mpsc_recv` stored `HEAD + physical_capacity` back into every slot, which cost one extra cross-core cache-line transfer per received value; publishing HEAD already releases the slot, and the producer's conservative HEAD check only admits a position whose previous use that consumer has consumed. Generic multi-consumer channels keep the per-slot probe and recycle, and `channel::recv` on a mode-2 handle now routes to the single-consumer receive path so the invariant holds for every caller. Pinned measurements (9 runs, 3 warm-ups): `channel-mpsc-affinity-e-distributed-mpsc` 6.03 ms -> 3.09 ms (0.825x versus Rust) and `channel-mpsc-throughput` 5.45 ms -> 4.37 ms (0.446x). The full suite passes, including the capacity-8 two-producer stress and close/drain tests.

- Inline the generic MPMC/MPSC send and receive fast paths at `-O2`/`-O3`. Calls to `channel::send` and `channel::recv` paid a call/return plus argument reload per message; the code generator now emits the TAIL reservation, packed slot publication, HEAD claim (CAS for MPMC, plain store for the single-consumer MPSC receiver), and waiter wake at the call site, falling back to the existing runtime for null, closed, full, empty, a lost CAS, or a mode-1 handle. Pinned measurements (5 runs, 2 warm-ups) against Rust: `channel-medium-throughput` 1.07x -> 0.915x, `channel-mpmc-roundtrip` 0.993x, `channel-mpsc-generic-control` 0.913x, `channel-mpsc-throughput` 0.764x, and `channel-mpsc-affinity-p-balanced-mpsc` 0.602x; `channel-small-throughput` improves to 1.20x and `channel-mpsc-affinity-p-producers-together-mpsc` to 1.66x. Checksums match and the full suite passes.

- Pack each MPMC/MPSC slot's payload with its sequence word. Producers previously published an 8-byte payload into a separate ring and a 64-byte-strided sequence entry, so every transfer moved two cache lines; a slot now holds the payload at +8 and its sequence at +0, halving coherence traffic. The generic entry points also route mode-2 handles through the same lock-free paths, so batch operations on an MPSC handle read the packed slots instead of the retired ring. Pinned measurements (5 runs, 2 warm-ups): `channel-mpsc-affinity-p-producers-together-mpsc` 8.9 -> 6.1 ms, `channel-mpsc-throughput` 7.5 -> 5.3 ms, `channel-small-throughput` 3.7 -> 3.2 ms, `channel-medium-throughput` and `channel-capped-throughput` reach 1.07x paired against Rust; checksums match and the full suite passes.

- Prune callee-saved expression temporaries that a call-free function never references. The pressure estimator is conservative, so `noinline fn transform` reserved R12 and R13 for `value / 10 + value % -7 + 17` while lowering used only R12; the prologue and epilogue now drop provably unused saves and give their eight bytes back to the frame, which preserves local offsets because call-free functions have no pre-call alignment constraint. With 7 runs, `constant-division` measures 1.27x versus Rust (1.24x paired), down from 1.32-1.43x, and the leaf-heavy `function-calls`/`tail-recursive-sum` workloads measure 0.745x and 0.923x. The full suite passes.

- Replace the generic MPMC endpoint locks with the lock-free sequence ring. `channel::new` now allocates the cache-line-padded per-slot sequence array that `mpsc_new` already used, so producers reserve TAIL with CAS and consumers claim HEAD with CAS; a consumer reads the payload before recycling the slot sequence, and the endpoint locks remain only in the full/empty futex handshake. `channel::mpsc_new` reuses that constructor and only narrows the receive contract (plain HEAD store, no CAS), and batch operations dispatch to loops over the lock-free scalar paths. Physical ring capacity is now at least two slots, because a one-slot ring let a producer recycle a slot whose payload a claiming consumer had not read yet (reproduced as a hang). Measured pinned on `taskset -c 0,2` (3 runs, 1 warm-up) against Rust: `channel-throughput` 6.74x -> 1.89x, `channel-small-throughput` 5.44x -> 1.50x, `channel-medium-throughput` 5.69x -> 1.08x, `channel-capped-throughput` 6.62x -> 1.14x, `channel-batch-throughput` 1.21x -> 0.34x, `channel-mpsc-generic-control` 2.89x -> 1.63x, and `channel-mpmc-roundtrip` 1.03x; checksums match and the full suite passes.

- Shard the heap-free array/string pool into eight 16 MiB per-thread regions keyed to static stack slots. A spawned thread derives its slot from `RSP` (weak `protea_thread_stacks` hint, so array-only programs are unchanged) and allocates lock-free; the main thread, later slots, and exhausted shards fall back to the shared 256 MiB locked pool. `benchmarks/heapless_pool/` measures four threads performing 2,000,000 allocations in 12.4-12.5 ms with shards versus 133 ms on the shared locked pool (10.6-10.8x), while the uncontended lock cost stays ~4.5 ns per allocation. New thread test: `test_default_heap_free_pool_shards_serve_threads_without_the_lock`.

- Make `f16` experimental and opt-in: functions that mention `f16` in a signature, local type, `_f16` literal, cast, or inferred type must be marked `@experimental_f16`, mirroring `@unsafe`. The parser rejects unmarked syntax and the semantic analyzer rejects inferred half-precision types; `std::display`'s `f16` conversion opts in explicitly. Existing f16 tests and docs were updated.

- Gate the heap-free pool benchmark in CI: `make bench-pools` runs `benchmarks/heapless_pool/run_benchmark.py --check`, which uses medians of paired runs and fails when the four-thread shard speedup drops below 3x or uncontended lock overhead exceeds 150% (reference measurements: about 10.6x and +50%).

- Add `benchmarks/heapless_pool/`, which measures the array/string pool spinlock against an otherwise identical unlocked build. On the reference host the uncontended lock costs +4.8..5.3 ns per allocation (+48..56% over a 9.5-10 ns allocation), and four threads sharing the pool reach ~15 M allocations/s against ~68 M/s single-threaded, so the lock is a correctness guard rather than a scalability mechanism. See `benchmarks/heapless_pool/RESULTS.md`.

- Protect the heap-free arena pool with a spinlock: `arena::new` reserves from a shared 64 MiB bump region, so concurrent reservations could hand overlapping arenas to two threads. Each arena remains single-owner. See `tests/test_native.py`.

- Protect the heap-free array/string pool with a spinlock: the 256 MiB static bump pointer is shared by every thread, so concurrent `array::new_*`, `push` growth, and string construction could previously hand overlapping blocks to two threads. Each array handle still needs external synchronization when several threads mutate it. See `tests/test_native.py`.

- Make `std::channel` work in the default heap-free profile: headers, rings, and MPSC sequence arrays come from one 8 MiB static region instead of `mmap`, `free` is a no-op reclaimed at process exit, and a constructor returns `null` when the region is exhausted. Every bundled concurrency module now runs heap-free; `--heap` still selects per-object mappings that are reclaimed on free. See `tests/test_native.py`.

- Make `std::thread`, `std::async`, `std::task`, and `std::sync` usable in the default heap-free profile: thread stacks, thread-scope handles, task-pool control blocks, and synchronization handles come from static pools instead of `mmap`. `join` returns its stack slot, so repeated spawn/join cycles reuse the 32-stack pool; a spawn or `sync::*_new` returns `null` when its pool is exhausted, and `task::pool_free` reclaims its block at process exit rather than unmapping. `std::channel` still requires `--heap`. See `tests/test_native.py`.

- Make the heap-free profile the default: dynamic arrays, strings, and `std::arena` use static `.bss` pools and issue no `mmap`/`mremap`/`munmap`; the generated `argv` slice also uses a static buffer. Runtime assembly that still maps memory is rejected with a diagnostic unless it opts in with `; protea-no-heap: supported`, so `std::thread`, `std::task`, `std::channel`, and `std::sync` now require the new `--heap` flag, which links the mmap-backed runtime. `--no-heap` remains accepted as an explicit spelling of the default. `free()` is a no-op in the default profile and allocation fails cleanly when the static pools are exhausted. See `tests/test_native.py` and the README section "Heap-free builds (default)".

- Add `--test`: compile with `--cfg test`, synthesize a `main` from the top-level `@test` functions, and run the resulting binary; `--check --test` only verifies. Test mode requires at least one marked function and rejects sources that define their own `main`.

- Add Rust-style `@derive(PartialEq, Eq)` for named-field types, which generates a field-wise `eq` method; fully qualified `<Type as Iface>::method(...)` and associated `Type::method(...)` calls, which lower to the existing mangled method; and `@test`, which implies `@cfg(test)` and is enabled with `--cfg test`. Explicit `&'static` annotations were already accepted and are now covered by tests. `Box<dyn Trait>` remains unsupported because Protea has no heap `Box`, generic type parameters, or vtables. See `examples/rust_syntax.p` and `tests/test_compiler.py`.

- Add `f16`, a 2-byte IEEE-754 binary16 primitive. Literals support the `_f16` suffix, values can be stored in variables, fixed and dynamic arrays, parameters, returns, and globals, and casts cover integers and `f32`/`f64`. Because baseline x86-64 has no scalar binary16 arithmetic, each operation widens to `f32` and rounds once back to binary16 through software helpers; `f16` is intended for compact low-precision storage, not as a faster `f32`. Add `f16` to `Display`/`printf`, `array::new_f16` and the array methods. See `tests/test_builtins.py`.

- Add prefix `++value`/`--value` updates alongside the existing postfix forms. Both spellings require a mutable integer local; prefix evaluates to the updated value, while postfix evaluates to the previous value. The two forms share the same side-effect and CSE handling. `f128` now fails with an explicit diagnostic instead of a generic unknown-type error: binary128 would require 16-byte values and a software-float ABI. See `tests/test_builtins.py`.

- Make `std::io::printf` a real formatted-output function: it now requires a string-literal `{}`/`{N}` template, validates placeholder indices and argument counts at compile time, streams through the existing display formatters without allocating, and appends no newline. Add constant-folding and native coverage. See `tests/test_string_io.py`.

- Emit large fixed-array zero initializers as compact `rep stos` fills instead of one store per element. This covers explicit all-zero literals, `[0; N]` repeat literals, and the automatic zero-fill of uninitialized fixed arrays. Add `examples/zeroed_arrays.p`. See `tests/test_compiler.py`.

- Add monomorphized generic methods on inherent `class Type { ... }` blocks. Declare `fn method<T>(...)` and call it with explicit type arguments such as `value.method<i64>(...)`; each distinct argument set produces one concrete function, including calls between generic methods. Generic methods must declare an explicit return type. Generic free functions and generic interface implementations remain unsupported. See `tests/test_compiler.py`.

- Add Rust-style `mod name;` file-module declarations, resolving `name.p` then `name/mod.p`, and allow selected imports to nest as `use dir1::{mod1::{fn1, var1}, fn2};`. Extend `string::fmt`/`fmt::format` with positional placeholders (`{0}`, `{1}`, repeated references) while keeping compile-time index, type, and unused-argument checks. Inline `mod name { ... }` bodies remain unsupported. See `tests/test_modules.py` and `tests/test_string_io.py`.

- Add `@cfg(...)` compile-time conditional inclusion for items and statements, with `all`/`any`/`not`, target predicates, custom `--cfg NAME` flags, and `--cfg 'feature="name"'` values. Disabled imports are not resolved and disabled code creates no symbols or runtime branches. Also allow `_` in destructuring declarations (`let (value, _) = f();`) and add labeled loops with `break 'label` / `continue 'label`, including cleanup of nested loop scopes. See `tests/test_compiler.py` and `tests/test_builtins.py`.

- Add typed numeric literals and digit separators. A literal can carry a fixed-width suffix (`0_u64`, `255_u8`, `1.5_f32`), which sets its type directly and is range-checked at compile time; `_` may separate digit groups in decimal, hexadecimal, binary, and octal forms (`100_000`, `0xFFFF_FFFF`). This makes repeat literals such as `[0_u64; 16]` self-describing without an element cast. Also allow `_` as the discarded binding in `for _ in 0..n` and `for _ in values`, so an iteration count can be expressed without naming an unused value, and as a declaration discard in `let _ = expr;` or `let _: Type = expr;`. A discard evaluates its initializer, checks an explicit type, and creates no binding. See `examples/concise_features.p` and `tests/test_builtins.py`.

- Add three compactness features drawn from the benchmark sources. Fixed-array repeat literals `[value; count]` evaluate `value` once and copy it into every element, replacing hand-written zero tables; the count must be a nonnegative compile-time integer. Destructuring declarations `let (value, err) = f();` and `var (value, err) = f();` bind both halves of a two-result call in one statement with the same inference and immutability rules as separate declarations. Postfix `?` now also accepts a `(T, error)` result: it yields `T` and returns the error half, so functions returning `error` and functions returning `(T, error)` both propagate without the three-line `if err != null { ret err; }` dance. See `examples/concise_features.p` and `tests/test_builtins.py`.

- Add indexed for-in (`for index, value in values`) for fixed arrays, dynamic arrays, and slices. The index is an immutable `i64` starting at 0 and advances once per element; ranges keep the existing `for value in range` form because the value already is the counter. See `examples/concise_features.p` and `tests/test_builtins.py`.

- Add `if let` and `while let` statements. Both accept the existing `match` arm pattern syntax (literals, `|` alternatives, integer/`char` ranges, and enum variants) and lower to the same comparison dispatch, so no new backend is involved: `if let p = value { ... } else { ... }` and `while let p = value { ... }`. A single binding pattern is rejected with a pointer to a plain `let`, because it can never fail and Protea bindings are not enum-payload unwraps, and `while let` rejects a wildcard pattern since it would never end the loop. `while let` re-evaluates its scrutinee at the top of each iteration. See `tests/test_compiler.py` and `tests/test_native.py`.

- Fix `std::io` `f64` formatting for large magnitudes, which previously printed garbage: the fractional part was truncated with a signed conversion that the scaled remainder overflowed, and integer parts at or above 2^63 saturated `cvttsd2si`. Values from 2^53 up to 2^63 now print their integer part, since no fractional precision remains there, and larger values are expanded into their exact decimal digits (the significand doubled into a stack-resident digit array), so `1e19` prints `10000000000000000000` and `1e300` prints its full 301-digit double value.

- Mark every source-level external declaration as `unsafe` automatically: calling an `extern "C" fn` or an `import "x.asm" { fn ... }` function now requires the caller to be marked `@unsafe`, since the compiler cannot inspect the foreign body. Manifest (`.pmod.yaml`) functions keep their explicit `unsafe` flag, preserving the curated standard-library surface. Compile-time only, no extra instructions.

- Extend `@unsafe` to raw-pointer operations, continuing the safety audit (SA-9). Dereferencing a raw pointer (`*pointer`) or indexing one (`pointer[i]`) now requires the enclosing function to be marked `@unsafe`; creating, storing, passing, comparing, and null-checking raw pointers remains safe code. Standard-library source modules stay trusted, as with `@uninit`. The check is compile-time only and emits no extra instructions; examples and benchmarks that access raw memory now declare the attribute. See `docs/safety-audit.md` and `docs/api-reference.md`.

- Add compile-time layout builtins (`size_of`, `align_of`, `offset_of`), SSE2 `sqrt_f64`/`sqrt_f32`, zero-cost `to_bits`/`from_bits` for `f32`/`f64`, and `unreachable()`. Add `std::mem` scalar/byte helpers, `std::buffer` safe wrappers for raw network/file APIs, and a sequentially consistent `std::atomic` module with a namespaced `std::atomic::AtomicI64` cell type and native `cell.load()`/`cell.store(...)` methods. Add first-class `&[T]`/`&mut [T]` slice views (construction from fixed arrays, `as_slice`/`as_mut_slice` for `u8[]`, bounds-checked indexing and assignment, and two-register extern passing) with slice-taking `array`, `net`, `io`, and `channel` entry points. `std::math::sqrt` now uses the hardware square root; `benchmarks/sqrt/RESULTS.md` measures about 61x over the previous 40-iteration loop with identical checksums. Slice indexing is no longer a limitation. Add `mem::fill_slice`/`copy_slice`, allow `for-in` over slices, restrict slice returns to slice parameters, and reject returning a view of local storage. Raw pointer + length manifest APIs now require a `@unsafe` caller. `std::atomic::AtomicI64` is the only atomic-cell spelling; the bare alias is rejected. `var` is the single writable declaration form, `let`/`const` are read-only (including imported globals), and `mut` is only a reference qualifier. Final expressions and `main() -> error` no longer need an explicit trailing `ret null;`; compound assignments `+=`, `-=`, `*=`, `/=`, `%=`, `&=`, `|=`, `^=`, `<<=`, `>>=`, and `>>>=` are accepted. See `tests/test_builtins.py` and `tests/test_compiler.py`.

- Close two safety holes found by the audit in `docs/safety-audit.md`. Mark `std::os_native` as `internal: true`: its raw-pointer syscall helpers now reject imports and fully-qualified calls from user code, while `std::os` and manifest dependencies retain access. Require `@unsafe` on user functions that use `@uninit`; standard-library source modules remain trusted, so `std::http` keeps its zero-fill-free buffers. Both checks are compile-time only and add no generated instructions.

- Add `std::os` (`lib/std/os.p` over `lib/std/os_native.asm`): `getpid`, `getppid`, `getcwd`, `chdir`, the six `uname` fields (`sysname`, `hostname`, `kernel_release`, `kernel_version`, `machine`, `domainname`), `getenv` via `/proc/self/environ`, `home_dir`, `temp_dir`, `platform`, `arch`, and `exit`. Uses Linux x86-64 syscalls directly with no libc; string queries return an empty `String` on failure and `chdir` returns an error. See `examples/os.p` and `tests/test_os.py`.

- Add `std::display` with the `ToString` trait for every integer width, `f32`/`f64`, `bool`, `char`, `error`, and `&str`; owning `String` values use the `&str` implementation through `Deref`. Allow source-level trait implementations to target built-in scalar types, which previously failed semantic analysis. See `examples/display.p` and `tests/test_display.py`.

- Optimize `std::json`: top-level field accessors validate the document in the same pass that locates the field, key matching compares raw bytes without allocating unless the key contains escapes, decoded and copied strings reserve their final capacity, and `f64` parsing reads each digit once. Add `json::array_length` for counting array elements at a path. The reproducible benchmark in `benchmarks/json/` measured a 751 ms median over 20,000 rounds, down from 4,304 ms before the pass (same workload; the baseline was unpinned, the final runs pinned to one core), and `-O3` did not improve on `-O2`.

- Extend `std::json` with dotted-path accessors (`has_path`, `raw_at`, `string_at`, `i64_at`, `f64_at`, `bool_at`) for nested objects and arrays, validate the whole document in every accessor, and report integers outside the `i64` range instead of wrapping.

- Add `std::json` (`lib/std/json.p`): document validation, top-level field accessors (`has_key`, `string_value`, `i64_value`, `f64_value`, `bool_value`, `raw_value`), and `escape`/`quote` for responses. Strings decode the standard escapes and `\uXXXX` surrogate pairs, nesting is capped at 64 levels, and the module has no runtime dependencies beyond `std::string`. See `examples/json.p` and `tests/test_json.py`.

- Fix `eliminate_dead_stores` dropping an assignment inside a non-constant `if` branch even when a later statement reads the variable. Branch bodies now inherit the names read by following statements as their live-out set, so pointer-dependent conditions at `-O2`/`-O3` retain the branch write (JSON scanning exposed the bug).

- Add statement attributes: `@...` now annotates local declarations as well as functions and types. `@uninit` on a fixed-size array local skips the prologue zero-fill, so the program must write every element before reading it; `std::http` uses it for its per-connection buffers, which removes the per-byte initialization code that dominated module compile time and lets request bodies stay at 8192 bytes. Function attributes outside functions remain `@inline`, `@noinline`, and `@repr(C)`.

- Add `std::net` (syscall-only IPv4 TCP: listen, accept, recv, send, poll, nodelay, close, shutdown) and `std::http` (poll-based keep-alive HTTP/1.1 responder in `lib/std/http.p`). A pinned benchmark against actix-web 4.19 with an identical Rust load generator measured 360,422 versus 263,140 req/s with one worker and 549,589 versus 443,506 req/s with seven workers on this 14-CPU host. `std::http` also exposes `serve_routes`, which parses the request method and path, serves a `METHOD /path body` routing table with query strings ignored, and answers unmatched requests with 404, plus `serve_handler`, which calls a `fn(String, String, String, String) -> String` handler with the parsed method, path, raw query string, and collected body (owned values, since four `&str` arguments would exceed the six argument registers; `query_value` splits before decoding so `%26` and `%3D` inside values round-trip, `decode_query` decodes a whole string, and `query_value(body, name)` reads form fields from an `application/x-www-form-urlencoded` body) so responses can be computed per request. Method tokens are matched verbatim, so GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS, and other methods work; `serve_handler` reads `Content-Length` bodies and decodes chunked bodies (sizes, extensions, trailers, and the final empty chunk are validated) up to 8192 bytes, answering larger bodies with 413 Payload Too Large and closing the connection, with malformed chunk framing also closing it, while `serve` and `serve_routes` still do not expose bodies (a `Content-Length` body is not read and closes the connection after its response, and a chunked body is discarded incrementally so the connection stays usable); the benchmark uses the fixed-response `serve` path, so the figures measure the request/response loop rather than framework feature parity.

- Ship the capacity/4 tail publication stride for the MPMC constructor (`lib/std/channel.asm`): change the stride divisor from `capacity/8` (`shr rax, 3`) to `capacity/4` (`shr rax, 2`), so 64 slots now derives 16, 128 derives 32, 256 derives 64 (clamped), and larger rings stay clamped at `MPMC_PUB_BATCH_MAX`. Reassembles cleanly with NASM; the concurrency suite passes. Measurement of the resulting 64/128/256 (and 256/512) runs is pending before claiming any speedup.

- Add a `channel-small-throughput` workload at 128 slots, inside the band where the generic MPMC path still loses to Rust. A capacity sweep with paired interleaved runs (`taskset -c 0,2`, 15 rounds, 200,000 values, alternating order) measured Protea at 4.13 ms against Rust's 2.45 ms at 64 slots (1.685x) and 3.75 against 2.71 ms at 128 (1.383x), against 0.909x at 256 and 0.702x at 4096, so the crossing sat between 128 and 256 while the shipped workloads bracketed it from both sides without measuring inside it. The 128-slot ring derives a tail publication stride of 16, between the 8 of the 64-slot default and the 32 of `channel-medium-throughput`, so it also extends the covered doubling sequence. The workload transfers the same 200,000 values with the same checksum through `channel::new(128)` and Rust's `sync_channel(128)`, and is registered in the runner with the default `0,2` pinning. Runtime, existing workloads, and checksums are unchanged.

- Add a `channel-capped-throughput` workload at 512 slots, the boundary of the capacity-scaled tail publication stride. The stride is the largest power of two not above `capacity >> 3`, clamped to 64, so `capacity >> 3` reaches 64 for the first time at 512 slots and every larger ring is clamped to the same value: the workload therefore pins where the clamp begins, which `channel-large-throughput` (4096 slots) only pins from the far side. It transfers the same 200,000 values with the same checksum through `channel::new(512)` and Rust's `sync_channel(512)`, and is registered in the runner with the default `0,2` pinning. Runtime, existing workloads, and checksums are unchanged.

- Add a `channel-medium-throughput` workload at 256 slots, the only capacity whose derived tail publication stride is an intermediate value. The stride is the largest power of two not above capacity/8, clamped to 64, so 64 slots derives 8 and everything from 512 slots up derives the capped 64; a 1024-slot ring would therefore add nothing beyond `channel-large-throughput`. 256 slots derives 32, which is the value that actually exercises the scaling law between those ends. The workload transfers the same 200,000 values with the same checksum through `channel::new(256)` and Rust's `sync_channel(256)`, and is registered in the runner with the default `0,2` pinning. Runtime, existing workloads, and checksums are unchanged.

- Add a `channel-large-throughput` workload so the capacity-scaled MPMC tail publication stride stays covered. Every shipped generic MPMC workload used a 64-slot ring or a one-slot ring, so nothing measured the stride rule that came in with `MPMC_PUB_TAIL`: 64 slots derives a stride of 8, which is also what the earlier fixed-stride tuning chose, so the two agree there and only a large ring separates them (on this host 4096 slots measure 5.03 ms with the derived stride of 64 versus 6.83 ms with a fixed stride of 8, 0.741x across 25 interleaved rounds). The new workload transfers the same 200,000 values with the same checksum through `channel::new(4096)` and Rust's `sync_channel(4096)`, keeping the capacity equal on both sides, and is registered in the runner with the default `0,2` pinning like `channel-throughput`. Runtime, existing workloads, and checksums are unchanged.

- Poll the generic MPMC tail once per batch instead of once per message. CPU placement showed where the generic path actually spends its time: with both endpoints on separate physical cores `channel-throughput` took 21.85 ms against Rust's 7.14 ms (3.06x), but on SMT siblings sharing one L1/L2 the same binaries measured 5.88 ms and 6.02 ms (0.98x) - Rust barely moved (0.84x of its cross-core time) while Protea fell to 0.27x, so the gap was the tail and head lines moving between cores, not the locks, the receive protocol, or the capacity. The consumer refreshed the exact `MPMC_TAIL` on every message it caught up with; each refresh moved the line out of the producer's cache, and the producer's next store had to reclaim it, so the line ping-ponged once per message. `protea_channel_send` now mirrors the tail into `MPMC_PUB_TAIL` (new cache line at 576, `CHANNEL_HEADER` 576 -> 640) once per publication stride, which it derives from the ring's logical capacity (8 values at 64 slots, up to 64 at 512 slots or more), and unconditionally when the `MPMC_RECV_WAITERS` snapshot it already takes under the send lock shows a registered sleeper, so a parked reader cannot miss a partially filled batch. `protea_channel_recv` polls that cursor and adopts it only when it advances past `HEAD`. The published cursor only ever lags the exact tail, so it can only hide values: after a `PAUSE` window that scales with that stride (32 iterations per published value, folded into the header at construction so the miss path pays one load) the consumer reads the exact tail once, which takes the residue below the publication boundary and preserves `HEAD <= TAIL`, the invariant the producer's capacity check depends on. Wakeups and termination still key on the exact cursor and the epoch protocol, so no lost-wakeup window was introduced. `protea_channel_send_batch` publishes once per call, which is already one publication per batch. Measured pinned on `taskset -c 0,2` (15 interleaved rounds, paired medians): baseline 11.17 ms, batch-8/256 6.49 ms (0.472x, faster in 15/15 rounds), batch-8/64 7.23 ms (0.528x, 15/15), against Rust at 3.69 ms, moving `channel-throughput` from 3.02x to 1.76x. A larger *fixed* stride regressed on that same 64-slot ring (stride 16: 0.90-0.97x, stride 32: 1.03-1.04x), because a stale cursor hides as many slots as a small ring can spare - which is the rule the stride now follows, an eighth of the capacity. That rule is what large rings were missing: at 4096 slots a fixed stride still moved the line every 8 values, and the derived stride of 64 measures 5.03 ms against 6.83 ms for the fixed stride (0.741x, faster in 24/25 rounds, IQR 0.648-0.782) and 16.95 ms for the pre-batching baseline (0.320x). Capacity 64 is unaffected by the derivation (10.58 ms versus 10.25 ms, 0.998x, 13/25 rounds) and capacity 1 is unaffected within noise (91.38 ms versus 91.06 ms, 1.015x, 11/25). A capacity that yields a stride of one stores a zero wait budget: every send then publishes, so the consumer reads the exact cursor immediately instead of paying a window per message, which reproduces the previous behaviour for rings too small to batch. The stride and budget are read-only after construction and share the published cursor's cache line (`MPMC_PUB_MASK` at 584, `MPMC_PUB_WAIT` at 592), so neither costs a line of its own. The exact cursors, lock protocol, MPSC mode-2 per-slot sequences, SPSC paths, and the batch copy loops are unchanged; checksums match (`339998300000`) and the concurrency suite passes.

- Give the MPSC producer a bounded backoff when its tail reservation collides. `protea_channel_mpsc_send` reserves a slot with an unconditional `lock cmpxchg` on `MPMC_TAIL` and, when that CMPXCHG lost to the other producer, jumped straight back to reloading `TAIL`: two producers collided on nearly every message, and each collision immediately re-issued a serializing RMW on the same cache line (HEAD and TAIL are on separate lines, so this was collision retry, not false sharing). The generic MPMC path avoids comparable thrash because its producer lock is test-and-test-set with a PAUSE budget. A failed reservation now spends `MPSC_SEND_RETRY_PAUSES` (default 8) `PAUSE` instructions before retrying; the backoff is emitted only on the collision path, so the uncontended fast path is unchanged and single-producer throughput is unaffected. Measured on the pinned CachyOS host (`taskset -c 0,2,3`, 21 interleaved runs, median): `channel-mpsc-throughput` 17.61 ms with no backoff, 12.61 at 1 PAUSE, 10.16 at 2, 8.89 at 4, 8.11 at 8, and 7.58 at 16, against Rust at 10.19 ms, so 8 PAUSE moves the workload from 1.73x to 0.80x. Parking was a symptom rather than the cause: with a 4096-entry adaptive spin budget the sender made 1 futex wait instead of 6,676 and still took 13.0 ms. `MPSC_SEND_LOCK_PAUSES`, both adaptive spin budgets, the ring and per-slot sequence protocol, the receive path, and MPMC are unchanged.

- Pin every benchmark child process to fixed CPUs. The runner executed each workload with the full CPU mask, so the same binary could land on a performance core in one suite and an efficiency core in the next: repeated 40-workload runs on the CachyOS host moved individual ratios by 20-40% with no source change (`channel-spsc-spin-throughput` 0.890x -> 0.480x and `channel-spsc-large-throughput` 1.122x -> 0.734x improved; `constant-division` 1.206x -> 1.319x and `channel-throughput` 2.551x -> 2.667x regressed). Every child is now launched as `taskset -c 0,2` (`DEFAULT_PIN_CPUS`, the two physical P-cores of the reference host), falling back to the first two CPUs available to the process when those are not in its affinity mask, and the resolved affinity is printed per workload. The six `channel-mpsc-affinity-*` workloads are marked `"placement": True` and keep the full CPU set, because they pin their own threads to specific P/E cores and a process-wide mask would make those `pin_cpu` calls fail or displace the benchmark. `threads`, `async-spawn`, and `waitgroup-fan-in` instead get `"pin": "0,1,2,3"` (the same two P-cores plus their SMT siblings): `protea_thread_spawn` refuses to create more than `runtime_parallelism()` children, whose lazy default is the affinity-mask size, so under a two-CPU mask the four-at-a-time spawns started returning null non-deterministically (`threads` checksum 744..1011 instead of 1024) and `waitgroup-fan-in` never completed. `channel-mpsc-throughput` and `channel-mpsc-generic-control` get `"pin": "0,2,3"` for the same reason in the other direction: they spawn two producers around a consumer main thread, and a two-CPU mask forced two of the three threads to time-share one logical CPU, which measurably penalised Protea's park/wake path (pinned suite: 3.79x and 4.91-5.06x) rather than the intended three-thread measurement. `--pin CPUS` overrides the set (including for the placement and four-CPU workloads) and `--pin none` reproduces the old unpinned numbers; `--memory-runs` uses the same affinity. Added a structural test that pins the placement opt-out and the four-CPU masks.

- Make MPSC slot publication fence-free with a bounded park. `protea_channel_mpsc_send`'s per-slot sequence store and `protea_channel_mpsc_recv`'s HEAD publish previously issued an `MFENCE` before observing the peer waiter state, because a peer registering in that window would otherwise sleep without a wakeup. Both fences are gone: publication is a plain store and the waiter observations are hopeful, while both MPSC park paths now pass an `MPSC_PARK_TIMEOUT_NS`-bounded `FUTEX_WAIT` (defaults to `SPSC_PARK_TIMEOUT_NS`, 1 ms), so a racing registration recovers on the timeout. Tail reservation, per-slot sequences, RECV_LOCK handling, close/drain behavior, and MPMC remain unchanged.

- Give `channel-spsc-batch-large-throughput` a four-batch ring on both sides. The benchmark used a one-batch buffer on each side (Protea `spsc_new(64)`, Rust `sync_channel::<[i64; 64]>(1)`), so with 64-value batches the producer always found zero free slots after each batch and every one of the 312,500 batches became a full drain-and-refill handoff. A capacity sweep with batch size fixed at 64 measured 252.5 ms at capacity 64 versus 76.3 ms at 256, 71.6 ms at 1024, and 70.7 ms at 4096 (pinned, median of 7), while batch-size scaling at capacity 4096 showed publish rate as only a secondary bound (about 41 ns per publish: 162.3 ms at 2.5M publishes versus 72.0 ms at 312,500). Futex traffic was identical at both capacities (131/127 versus 118/112 waits/wakes), so the gap was the per-batch full-ring spin, not parking. Protea now uses `spsc_new(256)` and Rust uses a four-message `sync_channel`, keeping equal capacity in batches so neither side is privileged. Checksum is unchanged.

- Extend the fence-free publish plus bounded park to the SPSC batch paths. `protea_channel_spsc_send_batch` and `spsc_recv_batch` published each contiguous batch with `MOV` + `MFENCE` before inspecting the peer waiter word; they now publish with a plain store, make the same hopeful plain load, and take the locked `XCHG` (barrier plus handoff) only when a peer may be parked. Both batch park paths now use the `SPSC_PARK_TIMEOUT_NS`-bounded `FUTEX_WAIT`, so a registration racing the hopeful load recovers on the timeout instead of stalling. Segment copying, cached cursors, close/partial-count behavior, and the generic MPMC batch path in `protea_channel_send_batch`/`recv_batch` are unchanged; the batch structural test now pins the fence-free ordering and the bounded park.

- Remove the Store->Load barrier from the SPSC scalar publish path and replace it with a bounded-park protocol. `protea_channel_spsc_send`/`spsc_recv` (and the `-O2`/`-O3` call-site fast paths in `_emit_spsc_send_inline`/`_emit_spsc_recv_inline`) now publish the cursor with a plain store and then make a hopeful plain load of the peer waiter word; the locked `XCHG` runs only when that load suggests a peer may be parked. This drops the last serializing operation from the per-message path. Safety no longer rests on the barrier: both park paths now issue `FUTEX_WAIT` with a relative timeout (`SPSC_PARK_TIMEOUT_NS`, default 1 ms), so an endpoint that registers between the producer's publish and its hopeful waiter load is woken by the timeout and rechecks the ring. That bounds a lost wakeup to one timeout instead of a deadlock. The trade-off is deliberate: a channel whose peer is idle wakes at most once per timeout per parked endpoint. Slot publication order, cached cursors, close/drain behavior, the SPSC try/spin paths, batch paths, and MPSC/MPMC are unchanged.

- Collapse the SPSC scalar publish/wake handshake into a single locked `XCHG`. Publishing used to be `MOV` + `MFENCE` followed by a separate plain load of the peer waiter word and, only if that load saw a waiter, a locked `XCHG`; the fence plus the reload cost two serializing operations per message. The locked `XCHG` on the waiter word supplies the same Store->Load ordering and consumes a registered waiter in one operation, so the fast path no longer needs the fence or the pre-load. Applied to both `protea_channel_spsc_send`/`protea_channel_spsc_recv` in `lib/std/channel.asm` and to the `-O2`/`-O3` call-site fast paths in `_emit_spsc_send_inline`/`_emit_spsc_recv_inline`; the inlined copies are what the benchmarks execute, so runtime-only edits have no measurable effect at `-O3`. Measured on the CachyOS target host with both threads pinned to distinct P-cores (`taskset -c 0,2`, 7 runs, median), `channel-spsc-large-throughput` (20M messages, capacity 64) improves from 1143 ms to 812 ms. Removing the barrier entirely measures 192 ms, which bounds the remaining opportunity for a fence-free park/wake protocol. Batch publication, the SPSC try/spin paths, MPSC/MPMC behavior, and the blocking fallback paths are unchanged; updated the structural tests that pinned the previous MOV+MFENCE ordering.

- Give the generic MPMC send/receive paths the bounded adaptive spin that MPSC already used. A producer that finds the ring full, or a consumer that finds it empty, now spins `MPMC_SEND_ADAPTIVE_SPINS`/`MPMC_RECV_ADAPTIVE_SPINS` (both default 32) `PAUSE` iterations before registering a futex waiter; a mode-2 handle keeps using `MPSC_SEND_ADAPTIVE_SPINS` for the shared send body, and a zero budget still skips the loop. Previously every full/empty transition dropped straight into the SEND -> RECV waiter handshake, so a producer/consumer pair oscillating around the capacity boundary paid a sleep/wake round trip for nearly every message: `channel-throughput` issued 255,025 futex syscalls for 200,000 messages where Rust issued 852. On the CachyOS target host futex traffic falls to ~2,100 calls and `channel-throughput` goes from 47.3 ms to 19.6 ms (5.66x -> 2.52x versus Rust), `channel-mpsc-generic-control` from 47.7 ms to 24.4 ms (3.72x -> 2.04x), and `channel-capacity-1` from 1190 ms to 83 ms (1.13x -> 0.058x). Ring publication, waiter registration, close/drain behavior, and the SPSC and batch paths are unchanged; benchmark checksums match and the concurrency suite passes.

- Add an experimental MPSC test-and-test-and-set producer-lock backoff. The sender retains the measured 64-PAUSE maximum budget but now polls the lock with read-only loads at a configurable interval before attempting another locked CMPXCHG. An interval equal to the pause budget assembles the previous fixed-delay loop unchanged; smaller intervals allow an early retry after unlock. MPMC's eight-PAUSE path, ring publication protocol, queue-full/empty wait protocol, and close behavior remain unchanged. Add a randomized P-core/E-core matrix for polling intervals 1, 2, 4, 8, 16, 32, and 64. The default remains 64 (compatibility mode) pending target-host measurements.

- Set the provisional MPSC producer-lock backoff default to 64 `PAUSE` instructions based on the 2026-11-12 CachyOS randomized matrix. The E-core ratio plateaued from 64 to 128 (1.704x versus 1.699x), while the P-core results were noisier and showed 2 and 64 effectively tied on paired ratios. Add a four-round confirmation runner for 2, 8, 32, 64, and 128. This does not alter the MPMC path or the independent full/empty spin budgets; the default remains provisional pending confirmation.

## [Unreleased]

- Expand the MPSC producer-lock backoff matrix to test 1, 2, 4, 8, 16, 32, 48,
  64, 96, and 128 PAUSE instructions. Run two shuffled rounds by default, keep
  Rust/Protea sample order alternating within each benchmark, and record raw
  benchmark output plus per-round medians/ratios in a CSV for later comparison.
  Queue-full and receive-empty spin budgets remain fixed at 32; the MPMC path
  and runtime algorithm are unchanged.

## [Unreleased]

- The MPSC adaptive-spin matrix selected defaults of 32 iterations for producer waiting on a full queue (`MPSC_SEND_ADAPTIVE_SPINS`) and 32 for consumer waiting on an empty queue (`MPSC_RECV_ADAPTIVE_SPINS`). These settings do not tune contention on the producer lock: that path previously retained a fixed eight-`PAUSE` backoff shared with MPMC. Add an independent `MPSC_SEND_LOCK_PAUSES` setting (default 8) and a P-core/E-core matrix for testing 1, 2, 4, 8, 16, and 32 pauses. Keep the generic MPMC producer-lock backoff fixed. Native NASM/runtime tests and target-host measurements are still required.

## [Unreleased]

- Revert the experimental MPSC per-slot sequence-ring implementation after CachyOS measurements showed substantial regressions (MPSC 33.8–46.8 ms versus 15.1–23.5 ms in prior runs; the generic control also regressed). Restore the measured shared MPMC ring for producer publication, using the existing producer lock and bounded adaptive spin on transient full states, while retaining the specialized single-consumer MPSC dequeue path and its bounded empty-state spin. This removes per-message CAS reservation, per-slot sequence traffic, and the unconditional store-to-load MFENCEs from the MPSC fast path. Keep the MPMC API and its implementation unchanged. Update source-level regressions and API documentation to describe the restored contract. The best previously observed specialized MPSC result was 9.338 ms; this rollback must be rebenchmarked on the target host before claiming that result is recovered.

## Unreleased

- Replace MPSC per-slot futex epochs/waiter counters and 64-byte slot padding with compact 16-byte sequence/value slots and the channel-wide SEND/RECV epochs already present in the header. Publishers now perform the necessary MOV + MFENCE store-to-load ordering, inspect the corresponding waiter count, and only increment an epoch/call FUTEX_WAKE when a waiter exists. Waiters snapshot the global epoch, atomically register, recheck the epoch and queue predicate, then FUTEX_WAIT; close advances and wakes both epochs after draining reservations. This removes an unconditional locked epoch increment from every publish and release and reduces MPSC slot storage by 4x. Updated assembly regression coverage and runtime documentation. Native performance and concurrency validation remain required.

## Unreleased

- Replace MPSC's shared endpoint-lock/epoch waiter registration with per-slot futex epochs and waiter counts. A producer publishes a slot sequence, then uses a locked epoch increment as the store-to-load ordering point before checking whether a receiver is waiting; the consumer uses the symmetric protocol when releasing a slot. Waiters increment the same slot's waiter count, recheck the epoch and queue predicate, then wait on that slot epoch. This removes global SEND/RECV lock acquisition and MFENCE from MPSC's common send/receive path while preserving the futex compare-before-sleep guarantee. Non-power-of-two logical capacities retain a channel-wide send epoch because logical fullness may occur while the candidate physical slot is unused. MPSC close gates new reservations, drains pre-close reservations, publishes CLOSED, then advances/wakes all slot epochs and the non-power-of-two capacity epoch. Added source-level checks for waiter handshake, close wake coverage, and the non-power-of-two fallback. Native correctness and performance validation remain required.

## Unreleased

- Pad MPSC sequence-ring slots to a 64-byte cache-line stride. The sequence and `i64` payload remain at offsets 0 and 8, while padding isolates adjacent producer slots so two producers no longer write distinct 16-byte slots that share one cache line. MPSC allocation and every slot-index calculation use the same stride constant; MPMC and SPSC layouts are unchanged. This trades 4× MPSC slot-array memory for reduced producer/producer false sharing. Added a source regression for the stride. Native performance validation is required before keeping this layout as the default.

## [Unreleased]

- Optimize the MPSC sequence-ring hot paths after native CachyOS profiling showed repeated work inside the bounded full/empty spin loops. The producer now computes its candidate slot address once and polls only the TAIL reservation cursor and that slot's sequence; the single consumer keeps its expected slot pointer and sequence fixed while spinning. Replace per-item locked `XCHG` sequence publication/release with aligned single-writer stores plus one `MFENCE` before waiter-state loads, preserving x86 store-to-load ordering for the FUTEX handshake while removing locked read-modify-write operations from the slot lines. Add a closed-state slot recheck so a receiver cannot report unavailable based on a stale pre-publication slot read after close has drained outstanding reservations. Add assembly regressions for bounded polling, single-writer stores, fences, and the close recheck. Native timing and runtime concurrency validation remain required.

- Replace the specialized MPSC producer lock with a bounded per-slot sequence ring. `mpsc_new` allocates 16-byte slots (`sequence` + `i64` payload); producers reserve monotonically increasing positions with CAS, publish payloads by advancing the slot sequence, and the sole consumer releases slots by advancing each sequence by the physical ring capacity. The ordinary MPSC path no longer acquires the global MPMC SEND lock. Exact non-power-of-two logical capacity is retained by checking the outstanding reservation distance against the requested capacity. Persistent full/empty conditions still use the SEND -> RECV waiter-registration protocol and FUTEX. MPSC close sets the high bit of the enqueue cursor to reject new reservations, wakes blocked producers, waits until all positions reserved before close are published or consumed, then exposes CLOSED and wakes the receiver. This is a lockless CAS-reservation design, not a wait-free guarantee: a producer preempted after reserving a position can temporarily block FIFO consumption behind that position. Added source-level regressions for allocation/layout, CAS publication, per-slot dequeue/release, waiter paths, and close draining. Native NASM/runtime and performance validation remains required.

- Add bounded adaptive spinning to the specialized MPSC path. When a producer observes a full ring, it polls HEAD for a short fixed budget while retaining producer serialization before entering the existing SEND -> RECV futex-registration path; the sole consumer similarly polls TAIL briefly before registering an empty-queue waiter. Persistent full/empty states still use the original lock-and-recheck protocol, so the change does not remove or reorder the lost-wakeup handshake. Add `channel-mpsc-generic-control`, an identical two-producer/one-consumer workload using the general MPMC API, to compare specialized MPSC against the old path on the same host and run. Native timing is required to determine whether the spin budget helps.

- Add an explicit MPSC channel API (`mpsc_new`, `mpsc_send`, `mpsc_recv`) for multi-producer/single-consumer workloads. Producers retain the existing serialized MPMC publication and futex handshake, while the sole consumer owns HEAD and skips `MPMC_RECV_LOCK` acquisition on the common dequeue path. The consumer checks the producer-waiter state after publishing HEAD and acquires the receiver lock only when a producer may be registering a full-queue waiter; empty-queue registration still takes SEND then RECV locks and rechecks before sleeping. Existing `new`/`send`/`recv` MPMC behavior is unchanged. The MPSC benchmark now uses the specialized API, and source-level plus native multi-producer/single-consumer regressions cover its contract. Native performance improvement still needs measurement on a Linux host.

- Refine loop-local register lifetimes: scalar locals declared inside a loop body keep their actual lexical intervals instead of being conservatively pinned across the entire loop back edge. Loop-carried values declared outside the body and `for` initializer variables remain extended across the loop, and address-taken values remain excluded. Disjoint per-iteration temporaries can now reuse one physical register, reducing callee-saved register pushes/pops in scalar loop bodies. Added positive assembly coverage for three loop-local temporaries sharing one register and a negative test ensuring a live incoming `R8` argument is not clobbered.
- Prefer free caller-saved `R8`/`R9` for expression temporaries in eligible call-free scalar functions before consuming `R12`-`R15`. The existing lowering-safety scan remains the gate: calls, division, strings, aggregate/pointer values, pointer dereference, array/index operations, membership, and SIMD keep the preserved-register path. This reduces unnecessary callee-save prologue/epilogue traffic when the pressure estimator reserves more temporaries than the emitted expression ultimately needs, and lets actual compare-chain temporaries use volatile registers directly. Added assembly regressions for both reserved-but-unused temporaries and a live compare-chain temporary.
- Extend expression-temporary allocation in safe call-free scalar leaf functions to use otherwise-free caller-saved `R8`/`R9` in addition to `R12`-`R15`. Incoming argument registers are excluded, and the extra registers are disabled when calls, division, strings, array/index operations, membership, or SIMD lowering may clobber them. Parameter-only leaf functions prefer the free volatile temporaries and add preserved temporaries only when expression pressure requires them; the general allocator uses remaining `R8`/`R9` only after local allocation. This removes stack spills for eligible deeply nested expressions without changing call-containing or scratch-heavy code paths. Added positive deep-expression and negative membership-scratch assembly regressions.
- At `-O3`, lower eligible pairs of register-resident `i64` power-neighbor products (such as `a * 17 + b * 31 + 11`) to two three-operand immediate `IMUL`s plus one `LEA` when both coefficients and the addend fit signed 32-bit immediates. The multiplies remain independent, while the final sum and constant are folded into one address-generation instruction. Larger coefficients retain the previous interleaved shift/add lowering because x86-64 immediate `IMUL` cannot encode them. Added code-generation tests for both paths.
- At `-O3`, interleave two independent register-resident `i64` constant-product terms when they are summed, recognizing narrow `2^k + 1` / `2^k - 1` coefficients (for example `a * 17 + b * 31 + 11`). The fused lowering starts both partial products before finishing either shift/add chain, exposing instruction-level parallelism instead of serializing recursive expression evaluation. It is restricted to pure register-resident `i64` operands and leaves memory-backed, non-neighbor coefficients, coerced, and lower-optimization expressions on the normal path. Added positive and negative assembly regressions.
- Correct MPMC wake cardinality for multiple blocked endpoints. Every scalar send now advances the receiver futex epoch and wakes one receiver when sleepers exist, even when the queue was already non-empty; batch send wakes up to the number of newly published values. Scalar and batch receives symmetrically wake up to the number of freed slots for blocked producers. This prevents additional consumers from remaining asleep while newly enqueued values are already available. Added generated-assembly regression coverage for scalar and batch notification counts.
- Snapshot MPMC waiter counts once while holding the corresponding endpoint lock. The send path now reuses its receiver-waiter snapshot for cursor refresh and notification, and batch send/receive reuse the snapshot for wake cardinality. Since new waiters cannot register until that endpoint lock is released, this removes duplicate cache-line loads without missing a newly registered waiter. Added assembly checks that each hot batch/scalar sender loads its waiter count only once.
- Split blocking MPMC channels into producer- and consumer-owned cache-line-isolated locks. MPMC now uses monotonic HEAD/TAIL sequences on separate cache lines rather than a single shared lock and a shared count; the logical capacity remains exact and physical ring indexing still uses the power-of-two mask. Each endpoint also caches the peer sequence on its own private cache line, refreshing only on apparent full/empty or waiter paths, so ordinary scalar transfers avoid remote sequence loads. Scalar and batch operations on opposite endpoints can now progress independently. Full/empty waiter registration and close take both endpoint locks in a fixed SEND-then-RECV order, recheck the queue condition before `FUTEX_WAIT`, and advance per-endpoint futex epochs while protected, preserving lost-wakeup safety without a per-transfer store-load fence. Added assembly regressions for lock separation, sequence publication, lock ordering, and futex rechecks. Native contention benchmarks are still required to establish the speedup.
- Round MPMC backing rings up to a power-of-two physical slot count while retaining the exact requested logical capacity. Scalar send/receive now wrap indices with a mask instead of increment/compare/conditional-move sequences; batch copy segmentation uses the physical stride while full/empty checks and blocking semantics continue to use the logical capacity. The extra slot allocation is less than the requested ring size. Added assembly regressions and a native capacity-3 scalar wraparound test.
- At `-O3`, fuse the fixed-count SPSC consumer polling pattern `value, ready = spsc_try_recv(...); if ready { break; }; thread::spin_loop()` into a direct branch. The successful receive publishes HEAD and jumps straight to the retry-loop exit; the empty/null path falls through to `PAUSE` and retries. The availability boolean is not materialized and the payload is written directly to its register-backed destination. This transformation is limited to a proven preloaded SPSC handle, a stable register-backed payload, an exact `while true` retry shape, and an availability local with no reads elsewhere in the function. All other cases retain the existing `(value, available)` ABI path. Added generated-assembly coverage and a negative test proving the bool is preserved when used after the loop.

- At `-O2`/`-O3`, let an eligible preloaded SPSC `try_recv` write its `(value, available)` results directly into the two assigned local registers. The empty/null path still explicitly writes `(0, false)`, preserving the standard return semantics. This avoids routing successful payloads through `R8`/`RAX` and availability through `RDX` before copying to locals. The optimization is enabled only when both destination registers are distinct from the endpoint cursor/cache/metadata registers; other call sites retain the normal RAX/RDX ABI path. Added generated-assembly regression coverage.

- At `-O2`/`-O3`, let inlined SPSC try/spin senders store an `i64` payload directly from its existing callee-saved local register. When the payload is a stable local distinct from the endpoint cursor registers, argument staging to `RSI` is skipped and the ring store consumes that source register directly. This removes one hot-path register-to-register move per send/retry without changing the SPSC publication protocol or the checked/unchecked API semantics. Added generated-assembly regression coverage for the large custom-ring producer.

- At `-O3`, prove an SPSC handle non-null for the remainder of a function when a top-level `if handle == null { return; }` (or equivalent inverted guard) dominates every SPSC access. Eligible inlined try/spin loops now omit the repeated per-attempt null branch; unguarded, reassigned, aliased, or escaped handles retain the check. The pre-loop cursor initializer remains null-safe when it executes before the source guard.
- Optimize boolean conditions and tuple assignments from native channel receive operations. Their ABI explicitly returns the availability flag as canonical `EDX = 0/1`, so a 32-bit destination move replaces a generic move-plus-`MOVZX`; `if bool_local` now tests its normalized register or byte slot directly instead of copying it through `RAX`. Added code-generation regressions for guarded and unguarded SPSC loops.
- Extend the `-O3` SPSC register-preload analysis to accept safe `break` and `continue` statements in retry loops. This keeps the channel handle, ring base, mask, and cached peer cursor resident when a fixed-count consumer retries with `while true`/`break`. Restructure the small and 20-million-value custom-ring Protea benchmarks so each producer/consumer fast path has one static code site, matching the control-flow shape of the Rust reference more closely. Added generated-assembly regression coverage.
- Extend `-O3` SPSC loop analysis to recognize `thread::spin_loop()` as an inline `PAUSE` hint and safely carry channel/ring metadata across nested try/retry loops. This enables register-resident channel handles, ring bases, masks, capacities, and cached peer cursors in explicit nonblocking retry loops without broadening the optimization to opaque calls. Added generated-assembly regression coverage.
- Add a 20-million-value custom SPSC ring benchmark, mirroring the existing 200,000-value Rust Acquire/Release ring comparison. It uses the same fixed-count channel lifetime contract and checksum to distinguish sustained scalar-ring scaling from fused-spin behavior.

- Add opt-in unchecked SPSC fast paths (`spsc_try_send_unchecked`, `spsc_spin_send_unchecked`, and `spsc_spin_recv_unchecked`) for fixed-count transfers with externally managed channel lifetime. They retain the existing boolean / `(value, bool)` result shapes but omit per-operation closed-state checks. The spin operations can wait indefinitely if the peer stops making progress, so callers must keep both endpoints active until the exact transfer count completes and must close/free only after both endpoints stop. Preserve the checked APIs and their close behavior. Inline the new paths at `-O2`/`-O3`, include them in SPSC cursor/metadata preloading, and use them in the Rust custom-ring/spin benchmarks so the benchmark compares fixed-count endpoint semantics. Added runtime assembly and generated-code regression coverage.

- At `-O3`, preload immutable SPSC ring metadata in eligible call-free loops: the sender keeps the ring mask and capacity in registers, and the receiver keeps the mask in a scratch register that its restricted loop cannot clobber. This removes repeated loads of `SPSC_MASK` and `SPSC_CAPACITY` from the per-element path. The preload is guarded for null handles and disabled for loops with unsafe scratch usage or incoming-argument register conflicts; ordinary memory-backed lowering remains the fallback. Added assembly tests for send/receive metadata residency and conservative fallback.

- At `-O3`, preload the stable SPSC channel handle into `r9` and its contiguous ring base into `rdi` in eligible call-free `while` loops. Inlined `try`/`spin` sends now consume their payload directly from `rsi`, and send/receive access ring slots through the preloaded base, removing repeated handle loads, argument shuffles, and per-item ring-base LEAs. The optimization is disabled when the loop contains other calls or either volatile register is allocated to a local/parameter; the conservative path remains the fallback. Added assembly tests for producer/consumer preheaders and for disabling preloading in a loop with an opaque call.

- At `-O3`, keep the SPSC endpoint-local cached peer cursor in a register as well as the endpoint-owned HEAD/TAIL cursor for eligible single-direction loops. Refresh the peer cursor from the published shared index only when the ring appears empty/full, avoiding a cache-line load on each successful transfer. When callee-saved register pressure is high, a volatile `r11` cache is used only for a simple call-free `while` loop and is initialized in its preheader; complex loops, direct handle aliases, and ambiguous uses retain the conservative header-backed path. Added generated-assembly regression coverage for producer and consumer cache residency and header fallback.

- At `-O3`, keep the local producer TAIL or consumer HEAD cursor for eligible SPSC `spin`/`try` loops in a callee-saved register across iterations, while continuing to publish each successful cursor update to the channel header for the peer. The optimization is restricted to a stable single handle and one direction per function; reassigned, aliased, escaped, mixed-direction, and otherwise ambiguous cases retain the memory-backed lowering. Added generated-assembly tests for register initialization, loop updates, callee-save handling, and conservative fallback at `-O2` and for reassigned handles.

- Add fused busy-wait SPSC operations `channel::spsc_spin_send` and
  `channel::spsc_spin_recv`. Their caller-side inline fast paths keep the channel
  handle and send value in registers across retries, use only the ring's cached
  remote indices, and avoid per-item FUTEX/waiter handling and MFENCE. These
  operations require both endpoints to use the spin API; they intentionally
  consume CPU while waiting and do not wake a peer using the blocking API.
  Closed receivers drain queued values before returning unavailable. Added
  small and 20M-value custom-Rust-ring benchmarks plus runtime and assembly
  regression tests.

- Allocate SPSC channel metadata and ring slots in one contiguous mapping. The
  SPSC constructor now performs one `mmap` instead of allocating the header and
  ring separately; SPSC runtime and `-O2`/`-O3` inline fast paths derive the
  ring base with `lea` from the channel handle, avoiding a per-operation load
  of the buffer pointer. MPMC allocation and free behavior remain unchanged.
  Added regressions for allocation layout, mode-aware deallocation, and all
  scalar/batch SPSC access paths.

- Reduce SPSC false sharing by moving producer/consumer cached remote indices
  to dedicated 64-byte cache lines in the channel header; increase the header
  from 384 to 512 bytes and keep the published HEAD/TAIL lines isolated. Added
  tests that verify the runtime layout and generated inline offsets.

- Add nonblocking SPSC try APIs and spin-loop hint.
- Add `channel-spsc-custom-ring-throughput` alongside the Rust `sync_channel`
  SPSC workload. It compares Protea's nonblocking SPSC API with a Rust custom
  ring using cache-line-padded monotonic indices, cached remote cursors, and
  Acquire/Release publication. Both transfer 200,000 values and verify the
  same checksum; the benchmark documents the `UnsafeCell` slot safety invariants.

- Added `-O2`/`-O3` SPSC call-site fast-path lowering for `channel::spsc_send` and `channel::spsc_recv`. The compiler emits the uncontended ring read/write, sequence publication, and waiter notification inline; null, closed, full, and empty cases branch to the existing runtime routines, preserving their spin/FUTEX and close behavior. The inline path deliberately retains `MOV` + `MFENCE` before waiter checks; it does not replace single-writer sequence stores with locked `XCHG`. Added assembly tests for inline fast paths, cold runtime fallbacks, offset synchronization with the channel header, and unchanged out-of-line calls at `-O1`. Native execution benchmarks are still required to establish the performance effect.
- Refined channel contention paths using native benchmark feedback. MPMC/MPSC shared-lock contention retains a short read-only `pause` backoff before retrying `cmpxchg`; the uncontended path is unchanged. Scalar SPSC send/receive retain caller-saved register usage and reuse the producer tail snapshot, but sequence publication was reverted from memory `xchg` to `mov` + `mfence`: user-host benchmarks showed that locked 64-bit exchanges materially regressed scalar SPSC throughput. The store-load fence remains before waiter checks to preserve the futex lost-wakeup handshake. The same correction applies to SPSC batch publication. Added assembly regressions to prevent reintroducing locked sequence exchanges without benchmark evidence.
- Renamed the concurrency-limit API to `runtime::maxprocs` and its native symbol to `protea_runtime_maxprocs`. The function queries or updates the maximum number of active Protea child threads.
- Fixed display constant propagation for locals assigned through multi-result calls. Both targets of `value, err = array.get/remove/pop(...)` are now treated as writes, preventing their zero initializers from replacing the runtime result in later `println` calls. Added assembly regressions across `-O0` through `-O3`; the existing native dynamic-array example also covers the runtime output values.
- Strengthened `-O2`/`-O3` optimization with conservative elimination of unused scalar loop accumulators. The pass distinguishes declaration names from real reads, keeps values used after a loop or by loop conditions/iterables, and preserves address-taken or potentially trapping updates. Range-loop induction values are now preferentially held in callee-saved registers, avoiding per-iteration stack traffic. Small constant ranges whose sole effect is printing a compile-time scalar, string, or fixed array are expanded and coalesced into one static stdout write; fixed-array display reads known local storage directly without spilling a temporary base pointer. Added tests for dead/live accumulators, while-condition liveness, register induction, static range/array output, and mutation-sensitive display fallback.
- Fixed printing a runtime `Range<T> as T[N]` expression directly: `println(range as i64[3])` now materializes the cast into a hidden fixed-array temporary before recursively formatting it, rather than incorrectly requiring the expression to be an assignable l-value. Added `-O0` and `-O1` regression coverage; optimized constant ranges remain eligible for compile-time folding.
- Fixed `std::io::print`/`println` code generation for `Range<T>`: endpoint formatter symbols and `io_write_char` are now included in the generated external-symbol declarations. Removed a redundant jump to the immediately following range-display label that NASM could eliminate between passes, causing late label-redefinition errors. Added regressions for i64/char range externs and stable range-display labels.
- Extended `std::io::print`/`println` to display `Range<T>` values in source notation (`start..end` or `start..=end`), formatting endpoints with the normal scalar formatter. Fixed-array type parsing now also accepts immutable string slices as elements (`&str[3]`, including multidimensional shapes), so fixed arrays of strings can be initialized and printed just like arrays of numeric and other supported scalar types. Added regressions for named and literal ranges, `Range<char>`, and fixed/inline `&str` arrays.
- Added multidimensional fixed-size arrays using repeated dimensions such as `i64[2][3]`. Their layout is contiguous and row-major; type sizing/alignment, chained indexing with bounds checks, nested literal initialization, row iteration, and recursive nested-list printing are supported. Fixed arrays remain local stack values and are still not accepted as function parameters or return values. Dynamic arrays remain one-dimensional.
- Added direct array-literal expressions and type-directed array construction. Integer array literals infer `i64` by default; `[1, 2, 3] as u32[3]` constructs a `u32[3]` directly rather than generating scalar cast operations. Explicitly typed initializers apply the same contextual element typing, and integer literals targeting `f32`/`f64` are stored as compile-time IEEE-754 bit patterns. Fixed arrays can be printed directly, including nested values, when a scalar formatter exists for the leaf type; floating-point output remains unsupported by `std::io`.
- Extended default-level optimization with conservative propagation of named constant `Range<T>` values into fixed-array casts. Named constant ranges now become compile-time array literals, so unused range-to-array conversions and their stack storage, validation branches, and element stores disappear; dynamic range casts retain their runtime validation and scratch storage. Added regressions for unused, used, aliased, and dynamic ranges.
- Simplified `for-in` loops over syntactic range expressions: their inclusive/exclusive test is now selected at compile time instead of storing and testing a hidden runtime boolean on every iteration. The loop compares allocated induction/bound registers directly and uses `inc` for `i64`/`u64` induction values where possible. Iteration over a named `Range<T>` keeps the runtime flag because the value can be dynamic.
- Pruned unused external symbols from every generated assembly program, regardless of which standard-library API is used. Runtime modules loaded from standard manifests are now selected by the symbols referenced by generated code, then closed over each selected module's explicit assembly dependencies; macro-generated NASM exports are recognized, and explicit user assembly imports are preserved. This removes unrelated `array_*`, I/O, string, channel, time, and concurrency dependencies from programs that do not use them.
- Added range-to-fixed-array casts such as `let values: i64[3] = 1..=3 as i64[3]` and `let values: i64[3] = range as i64[3]`. Constant range literals are expanded at compile time; named `Range<T>` values are validated at runtime for ascending order and an exact target length, then expanded directly into fixed-array storage. Runtime casts require identical range and array element types and trap on invalid bounds or lengths. Added regression tests for literal and named-range materialization.
- Fixed fixed-size array value initialization: `let copy: T[N] = source` now accepts another fixed array only when element type and length match, copies its complete stack representation, and participates in normal definite-initialization checks. Fixed-array `for-in` iteration works on the copied value; added regression coverage for copying, iteration, and mismatched lengths.
- Optimized static stdout displays: string, integer, boolean and character literals (plus simple constant integer arithmetic) are formatted at compile time into UTF-8 `.rodata`; small constant range loops (up to 64 iterations) whose sole effect is a simple `std::fmt::format` display are unrolled and formatted at compile time; adjacent `print`/`println` calls are coalesced into one write loop. For a display-only `main`, the backend removes the I/O runtime, `extern` declarations, `main` call/return and function frame, and emits a standalone `_start` entry. Direct writes retry `EINTR` and exit nonzero on other write failures. Added regression coverage for standalone output, constant formatting and dynamic fallback.
- Added a narrowly matched `-O3` SSE2 reduction for pure `*i64` slice sums with the canonical zero-initialized accumulator/index loop. It processes 16 values per vector iteration with eight accumulators, uses a scalar tail, and preserves wrapping 64-bit arithmetic and empty/negative-count behavior. Other loop shapes, side effects, and `-O2` remain scalar. The SPSC batch benchmark consumers now use this path.
- Optimized SPSC batch channel notifications: send/receive batch paths now read the waiter flag first and execute the locked `xchg` only when a peer may be sleeping. The existing register-before-recheck protocol prevents lost wakeups when a peer arrives after the read. Added assembly-shape regression coverage.

- Reworked the O3 affine-XOR SSE2 reduction used by `nested-loops` and `nested-loops-low`: four affine pairs and four shifted-index pairs are now initialized once and advanced by constant vector increments. The vector hot loop drops from 43 to 23 instructions per eight source elements. The scalar tail now restores a low-qword-only base before horizontal reduction, preserving correct results for spans not divisible by eight. Added assembly-shape and native regression coverage.
- Removed the full recursive AST copy at the typed-IR boundary in the normal compiler path. Semantic analysis now transfers ownership of function bodies directly to IR, while `lower_to_ir()` keeps defensive-copy behavior by default for callers that do not transfer ownership. This avoids copying unused type, trait, import, and module metadata; added tests for both ownership contracts.
- Reduced module-expansion overhead by transferring parser-owned function and external-declaration AST nodes directly into the expanded program instead of recursively deep-copying them. Assembly imports now normalize their consumed declaration nodes in place, and external-declaration merging keeps owned records without a second clone. Literal AST substitutions still receive independent copies where sharing would be unsafe.

- Reduced task-pool queue contention by letting each worker claim up to eight FIFO entries per spinlock acquisition, copy them to a private stack batch, and execute them outside the queue lock. Outstanding-task completion remains atomic per task, and shutdown still drains claimed and queued work before joining workers.
- Added source-level regression coverage for bounded worker batches, queue-head/count updates, and releasing the queue lock before callbacks. Native execution and benchmark measurements are still required on a Linux host with NASM.

# Changelog

## Unreleased

- At `-O3`, lower eligible preloaded SPSC `try_send` boolean conditions as direct control-flow branches. In retry conditions such as `while not spsc_try_send_unchecked(...)`, a successful publication jumps directly to the loop exit and a full ring falls through to the retry body; the compiler no longer materializes `true` in `EAX` only for the caller to test it immediately. Ordinary value-producing calls and conditions without a proven preloaded SPSC plan retain the normal boolean ABI. Added a generated-assembly regression for the fixed-count custom-ring producer.
- Cached parsed standard-library YAML manifests by exact source content (bounded to 128 entries), avoiding repeated YAML construction across separate compilations while automatically invalidating edits. The cached manifest trees are treated as read-only; declarations are copied only when normalization requires mutation. Added cache-hit and content-change regression coverage.
- Reduced code-generation analysis overhead by collecting address-taken names for every nested statement block in one function-tree traversal. by collecting address-taken names for every nested statement block in one function-tree traversal. Reused the block-scoped sets in register allocation, pressure estimation, frame selection, register updates, and dynamic-array fast paths instead of repeatedly walking overlapping subtrees.
- Avoided recomputing register pressure for each physical register trial: pressure is now calculated at most once for each candidate local, and reused while checking compatible register slots. Removed a redundant loop-constant count pass and its unused temporary.
- Batched standard-library function and trait signature parsing through one lexer/parser pass per manifest category, and kept an indexed external-declaration table to avoid rebuilding it on every merge.
- Accelerated standard-library manifest loading by preferring PyYAML’s safe C loader when LibYAML is available, with the pure-Python safe loader retained as a fallback. This reduces manifest parsing overhead without changing accepted YAML or safety behavior.
- Refactored module AST rewriting to share one traversal, and unified `.asm`/`.s`/`.S` path resolution between module expansion and the build driver. Removed a duplicate Assembly-interoperability explanation from the README.
- Kept `-O1` through `-O3` active when Assembly globals are imported. Only functions that directly access those globals are protected from local-state optimizer passes; unrelated functions can still be inlined and optimized. Added O2/O3 regression coverage.
- Removed an unused code-generator type import and reformatted its type imports.
- Reduced task completion contention in `std::task`: workers now decrement the outstanding-task counter atomically without acquiring the queue spinlock. Submission increments the same counter atomically, while the zero transition still advances the idle sequence and wakes `pool_wait` callers. Removed the benchmark's redundant second wait after `pool_wait`; retained per-task completion accounting for parity with Rust's atomic counter.
- Added all-or-nothing task-pool batch submission APIs for integer and pointer task arguments. A batch is inserted under one queue-lock acquisition, updates counters once, and notifies workers once; updated the task-pool benchmark to compare bulk enqueue against Rust's single-lock batch enqueue.
- Reduced task-pool submission wakeups: workers are notified only when the queue transitions from empty to non-empty, broadcasting once for each newly arriving batch instead of issuing one futex wake per accepted task. Added a regression test for the transition guard.
- Fixed task-pool shutdown broadcasts: `FUTEX_WAKE` now receives a positive `INT_MAX` wake count instead of `-1`, ensuring all sleeping workers are eligible to wake during shutdown and rollback. Added a regression test for broadcast wake arguments.

- Added `std::task`, a bounded reusable worker pool layered over native Linux threads, with non-blocking task submission, completion waiting, queue draining, and worker joining.
- Added a Rust/Protea worker-pool benchmark and native integration coverage for task completion and pool shutdown.

- Removed the `.protea` source suffix; `.p` is now the sole Protea source extension for files and imports.
- Standard-library manifests now require the `.pmod.yaml` suffix; legacy `.pmod.json` and `.pmod.toml` fallback loading has been removed.

- Added Rust-style function attributes `@inline`, `@inline(always)`, `@inline(never)`, and `@noinline`; the existing `inline fn` and `noinline fn` syntax remains supported.
- Added the `std::fmt` shorthand, so `fmt::format(...)` can be used alongside `string::fmt(...)`.
- Changed source declarations to `type Name { ... }` and `iface Name { ... }`; method blocks now use `class Type { ... }` or `class Type: Iface { ... }`. The old `struct` declaration and `impl Iface for Type` form are no longer accepted; interface declarations use `iface`, with method signatures ending in `;`. Loop `for` syntax is unchanged.

## 0.12.0

- Renamed the language, compiler package, CLI, examples, standard-library runtime symbols, benchmark runner and documentation to Protea. `proteac.py` and the `.p` extension are canonical; `pebblec.py` and `.peb` imports remain as deprecated migration compatibility paths.
- Extended ownership from dynamic arrays to structs that implement `Drop` or contain nested Drop-managed struct fields. Whole local values can move between bindings; the source drop flag is cleared, the destination becomes the owner, assignment destroys the old destination first, and partial field moves are rejected.
- Emits custom `Drop` and nested-field destruction at function and nested lexical-scope exits, in reverse local declaration order. Loop-body resources are dropped on normal iteration completion and on `break`/`continue`. Dead-store elimination preserves Drop-bearing locals, and tail-call lowering is disabled when it could bypass resource cleanup.
- Improved local borrowing: borrows of struct fields are tied conservatively to their root binding, and last-use analysis allows shared or mutable borrows to expire before the enclosing block ends. Borrowed references cannot escape nested scopes or be converted into owning Drop-managed struct values.
- Added assembly regression tests that count `CALL` instructions and inspect backward loop spans. Scalar while/range loops, fixed-array iteration, dynamic-array iteration and the CSE benchmark assert zero helper calls in hot loop spans; explicit `noinline` loop calls remain separately asserted. `len()` and `capacity()` queries on unchanged dynamic-array owners are now hoisted out of `while` conditions, while loop writes through `push`, `set`, `pop`, `insert`, `remove`, `clear`, and `free` prevent unsafe hoisting. Added tests for Drop moves, reassignment, nested destruction, early loop exits and call-preserving tail returns.
- Compiler suite: 397 tests run; 374 passed and 23 native-execution tests skipped because NASM is unavailable in this environment.

## 0.11.39

- Introduced move-only ownership for heap-backed dynamic arrays (`T[]`): initializing/assigning another binding, passing to Protea by-value array parameters, and returning an array transfer the owner. Use-after-move and use-after-free are compile-time errors; `clone()` remains the explicit independent-copy operation.
- Dynamic-array parameters and local owners receive runtime ownership flags. The backend automatically frees still-owned arrays at function exit, skips moved/freed handles, and drops the old value before replacing an owner during assignment. `std::array` must be imported so the runtime `array_free` destructor is available.
- Added shared and exclusive borrows of dynamic-array handles (`&T[]` and `&mut T[]`). Exclusive references can call mutating Array methods; mutation, move, or free while conflicting local borrows are live is rejected. Mutating an array during `for-in` iteration is also rejected.
- Kept `&str[]` main arguments as borrowed process-startup slices; they are not owners and are never passed to `array_free`.
- Added safe restrictions for this milestone: dynamic-array owner declarations inside loop bodies are rejected until per-iteration lexical drop scopes are implemented; owned values inside structs, user-defined `Drop`, explicit lifetimes, general reborrowing and fully path-sensitive CFG borrowing remain unsupported.
- Added regressions for moves, use-after-move/free, ownership transfer through function parameters and returns, shared/exclusive array references, conflicting mutation, control-flow expression moves, mutation during iteration, borrowed-handle escape and free, simultaneous borrow-and-transfer arguments, temporary mutable aliases during iteration, and indirect owner replacement.
- Compiler suite: 363 tests run; 341 passed and 22 native execution tests skipped because NASM is unavailable.

## 0.11.38

- Refined expression-pressure estimation to match the backend's direct-operand lowering for pure commutative expressions and direct comparison conditions. This avoids reserving callee-saved expression registers that code generation never uses; the CSE benchmark no longer saves/restores unused R14/R15.
- Optimized paired affine-state expressions of the form `7 * state + index + constant` with `LEA` plus `SUB`, avoiding a dependent immediate `IMUL` on the hot path while preserving modulo-2^64 semantics.
- Updated paired affine state writeback to perform `IMUL` and `LEA` in the destination state register when source and target locations match, removing a redundant `RAX` copy.
- Kept the ordinary non-inlined call benchmark ABI path unchanged; its most recent user-host result was 0.950x Rust median CPU time with a matching checksum. The common-subexpression loop contains no function calls, so its remaining cost is arithmetic and register scheduling rather than call overhead.
- Added compiler regressions for exact paired-loop instruction selection and for avoiding unused temporary-register saves.
- Compiler suite: 345 tests run; 323 passed and 22 native tests skipped because NASM is unavailable. Runtime timings for this release require re-running benchmarks on the target host.

## 0.11.37

- Added direct scalar tail-call lowering: `return callee(args)` and implicit tail expressions restore the current frame and jump to the callee instead of emitting `CALL` followed by `RET`. This also makes eligible scalar tail recursion stack-constant.
- Tail calls are limited to direct calls with matching scalar return types and scalar by-value parameters. Indirect calls, pointers/references, strings, ranges, aggregates, and ABI-incompatible returns retain ordinary calls so caller-owned storage cannot be invalidated.
- Extended automatic pure-function inlining to small imported Protea-module functions and iterate inlining to a fixed point, allowing wrapper chains to disappear after their leaf helpers are expanded.
- Dead-store elimination removes pure call results once inlining exposes a side-effect-free expression; calls with observable side effects remain intact.
- Added regressions for direct and recursive tail calls, pointer-argument frame lifetime, imported-module inlining, unused pure calls, and retained I/O calls.
- Compiler suite: 344 tests run; 322 passed and 22 native tests skipped because NASM is unavailable (including the new million-step tail-recursion runtime check).


## 0.11.36

- Fixed the O3 paired-loop reduction for expressions that read the induction variable. The odd iteration now advances every induction-variable use by one (for example, `i + 1` becomes `i + 2` and `i + 2` becomes `i + 3`) while keeping the affine state transition anchored to the original pair index.
- Added a regression assertion to the common-subexpression benchmark test to verify the shifted odd-iteration operands in IR and assembly.

## 0.11.35

- Optimized the generated O(log n) affine-recurrence kernel's register allocation.
  Eligible leaf kernels now keep their state, remaining count, multiplier, and
  increment in caller-saved registers, reusing an argument register only after
  the corresponding parameter's last read. This removes per-call callee-save
  push/pop traffic from the 4,096-call recurrence benchmark.
- Restricted the fast path to scalar leaf functions without division, strings,
  indexing/array scratch, or SIMD lowering that clobbers ABI argument registers.
- Added a code-generation regression assertion that the affine kernel has no
  callee-saved register prologue/epilogue.

## 0.11.34

- Extended the `-O3` paired counted-loop reduction transform to recognize left-associated accumulator sums such as `total = total + a + b`, not only the narrower `total = total + value` shape. The even and odd iterations accumulate independently, while the state at the second iteration is substituted as a pure affine expression.
- Reworked paired affine-state lowering to retain the original state in one register and compute the two-step state update directly with `IMUL` plus `LEA`; the odd state is no longer copied into a hidden stack-backed local. The second iteration's shared multiply-add remains eligible for CSE.
- Restricted pair-state collapsing when the state or accumulator is address-taken; counted-loop unrolling is also declined when the counter or bound is address-taken.
- Added a specialized expression lowering for `state * factor + index + offset` in the paired reduction path, avoiding shift/sub sequences and repeated intermediate materialization.
- Increased the recurrence benchmark duration by repeating 4,096 independent workloads with varying iteration counts. This avoids interpreting sub-microsecond measurements as meaningful speed ratios; the Rust and Protea references perform the same number of calls.
- Updated CSE assembly regression tests for the register-only paired reduction. Compiler suite: 339 passed; 21 native tests skipped when NASM is unavailable. Benchmark timings must still be collected on the target host.

## 0.11.33

- Reordered `-O3` loop unrolling and CSE so materialized common-subexpression temporaries no longer block canonical counted-loop recognition; unrolled loop bodies now retain CSE reuse.
- Refined scalar live intervals for compiler-generated CSE temporaries declared inside loops. Their lifetimes remain local to the iteration instead of being conservatively extended across the entire loop, allowing sequential temporaries in unrolled iterations to share a preserved register.
- Added direct `LEA` lowering for register-local integer offsets such as `i + 1`/`i + 2`, eliminating a `MOV` plus `ADD` pair in common indexed loop expressions.
- Added regression coverage proving that the common-subexpression benchmark receives two-way loop unrolling, computes the repeated multiply-add once per iteration, and reuses the same register for non-overlapping CSE temporaries.
- Compiler suite: 338 passed; 21 native tests skipped where NASM is unavailable. Native benchmark timings still need to be measured on a host with NASM and Rust installed.

## 0.11.32

- Replaced the guarded eight-step affine-recurrence batching with binary exponentiation of `x = x * A + C`, reducing eligible `-O3` recurrences from O(n) updates to O(log n) updates modulo 2^64.
- Tightened recurrence eligibility: the state, induction counter, and loop bound must not be address-taken, and the counter must not be read after the loop. This avoids changing behavior visible through raw-pointer aliases.
- Added specialized `TEST`/`SHR`/`JNZ` lowering for the generated exponentiation loop and direct-operand x86-64 lowering for commutative `i64` operations, reducing branches and temporary-register copies.
- Corrected the common-subexpression benchmark so its repeated multiply-add reaches CSE, and made the Rust recurrence reference use the same binary-exponentiation algorithm as Protea's optimized scalar source loop.
- Added wrapping-arithmetic, raw-pointer eligibility, CSE-lowering, and direct-operand regressions. Compiler suite: 338 passed; 21 native tests skipped where NASM is unavailable.

## 0.11.31

- Replaced guarded x8 affine-recurrence batching with exact binary exponentiation of the affine transform `x = x * A + C`, reducing eligible counted recurrences from O(n) work to O(log n) work modulo 2^64.
- Preserve the original zero/negative-trip-count behavior and reject the transform when the induction counter is read after the loop, or the state, counter, or bound has its address taken; loops outside the narrowly proven scalar pattern are unchanged.
- Added a dedicated `TEST`/`SHR`/`JNZ` backend lowering for affine exponentiation, avoiding a general comparison and loop-condition branch on every bit.
- Improved x86-64 lowering for commutative `i64` expressions with a direct local on the left and a pure scalar expression on the right; the backend now evaluates the right side first and consumes the local directly, avoiding unnecessary temporary-register copies.
- Corrected the `common-subexpression` benchmark so the repeated multiply-add reaches CSE instead of being removed first by the independent `(x ^ y) + (x & y) -> (x | y)` identity; the expected checksum is now `4175310997484872816`. Updated the Rust recurrence reference to use the same binary-exponentiation algorithm as Protea’s transformed source, keeping the timed workloads algorithmically equivalent.
- Added regression tests for wrapping affine exponentiation, address-taken counter safety, CSE benchmark lowering, and direct-operand code generation.

## 0.11.30

- Added selected imports with `use {name, original as local} from path;` for standard-library modules and Protea source files.
- Added namespace-first aliases such as `use io as std::io;` and `use math as "math.p"`, including aliases for imported assembly files; existing `use path as alias` syntax remains supported.
- Extended import alias and selected-symbol handling to imports nested inside Protea source modules.
- Implemented explicit scalar casts with `value as Type` for integer widths, unsigned widths, `char`, `bool`, `f32`, and `f64`.
- Defined integer casts as low-bit truncation followed by destination sign/zero extension; float casts use IEEE conversion, while float-to-integer casts truncate toward zero and saturate (NaN becomes zero). Invalid integer-to-`char` values become U+FFFD.
- Added compiler tests for import forms, source/assembly file aliases, nested selected imports, cast type checking, and integer/float conversion code generation.

## 0.11.29

- Added first-class `Range<T>` values for signed/unsigned integer widths and `char`, with inferred and explicit declarations, `.start`, `.end`, and `.inclusive` fields, copying, assignment, and `type`/`type_of` inspection.
- Added range iteration over stored `Range<T>` values while preserving the existing `for item in start..end` syntax; range loops snapshot their endpoints and inclusivity at loop entry.
- Added the internal Protea function-parameter ABI for ranges and caller-side temporary descriptors so range literals can be passed directly to Protea functions.
- Documented current boundaries: range returns by value, struct fields, and extern parameters are not supported yet.
- Added compiler regressions and the `examples/range_values.p` example.

## 0.11.28

- Reworked the standard `Array` trait to use an associated `Item` type and added implementations for signed/unsigned integers, `f32`, `f64`, `bool`, `char`, and `error` scalar arrays.
- Replaced suffixed array utility module functions with unsuffixed receiver methods (`push`, `get`, `set`, `pop`, `insert`, `remove`, `clear`, `contains`, `clone`, and `free`); element-type-specific constructors remain (`new_i8`, `new_i64`, `new_f32`, etc.).
- Replaced the `i64`-only array storage routines with a width-aware runtime using a stable 32-byte header and 1/2/4/8-byte element storage.
- Added sign-extending typed result wrappers for narrow signed integers and IEEE-equality handling for floating-point `contains` and `in` membership.
- Added compiler regressions for all supported dynamic-array scalar types and float membership.

## 0.11.25

- Added manifest-defined native trait implementations. `std::array` now provides an `Array` trait for `i64[]`, enabling receiver syntax (`items.push`, `items.len`, `items.get`, etc.); mutating methods preserve the existing `var` enforcement. Legacy namespace functions remain available.
- Extended `impl Trait for Type` parsing and validation to support dynamic-array targets such as `impl Array for i64[]`.
- Added `std::thread` and `std::async` with Linux 1:1 OS-thread creation, typed function-pointer arguments, join/await, yield, sleep, thread IDs, per-thread CPU pinning, current-CPU reporting, per-process CPU-affinity detection, and a configurable active-thread limit (`runtime::maxprocs`).
- Added `std::channel` with bounded blocking multi-producer/multi-consumer `i64` channels, futex-based waits, close/wakeup, and explicit lifetime management.
- Added `std::sync` with futex-backed wait groups, plus `examples/concurrency.p` and `examples/parallel.p`.
- Documented the concurrency model and its limitations: no M:N goroutine scheduler, automatic work queue, work stealing, growing stacks, or language-level preemption; a failed over-limit spawn returns `null`.

## 0.11.24

- Removed built-in numeric spelling aliases; only fixed-width primitive type names are accepted.
- Added fixed-layout structs, fieldless enums, trait declarations, inherent and trait implementations, function types, named function values, and captureless lambda functions.
- Added automatic inlining of very small pure scalar leaf functions at `-O2` and above, with `inline fn` and `noinline fn` controls for explicit tuning.
- Extended common-subexpression elimination to `f32` and `f64` expressions.
- Added regression coverage for new type declarations, dispatch, function values, lambda capture rejection, alias rejection, floating-point CSE, and inlining controls.

## 0.11.23

- Added signed `i8`/`i16`/`i32` and unsigned `u8`/`u16`/`u32`/`u64` scalar types alongside `i64`, plus `f32` and `f64` floating-point values. Added common integer and floating-point type aliases; `float` maps to `f32` and `double` to `f64`.
- Added width-aware scalar loads, stores, sign/zero extension, integer arithmetic and signed/unsigned division and comparisons. Added scalar SSE arithmetic and unordered-aware floating-point comparisons.
- Extended register allocation to numeric and boolean scalar locals, reducing memory traffic for hot values across the new types.
- Added half-open (`start..end`) and inclusive (`start..=end`) integer/character ranges for `for-in` loops. Endpoints are evaluated once, and inclusive loops stop before incrementing the terminal value to avoid wraparound.
- Added regression coverage for type aliases, narrow integer operations, floating-point operations/comparisons, register allocation, and range-loop semantics.

## 0.11.22

- Replaced the fixed standard-module allow-list with filesystem discovery: `std::x::y` resolves to `x/y.pmod.json` under the configured standard-library root.
- Added `--std-path` and `PROTEA_STD_PATH` so projects and toolchains can select a standard-library root without changing compiler code.
- Moved array, I/O, and time function signatures, assembly runtime files, display formatters, mutation contracts, and process-exit hooks into `std/*.pmod.json` manifests.
- Removed standard-module names, function signature tables, mutating-array symbol lists, and standard module call rewriting from semantic analysis. Sema now validates standard native calls through the same external-function signatures and generic lowering descriptors as other calls.
- Replaced I/O-specific private call names in codegen with a generic manifest-described `display` lowering. Formatter symbols, array formatters, newline, stderr, and flush symbols are provided by the module manifest.
- Removed the driver's special-case time-to-I/O dependency; `std::time` declares its assembly runtime dependencies in its manifest.
- Removed the code generator's `buffered_io`/`io_flush` process-exit special case. Modules now declare generic process-exit hooks and optional error-result registers/status values in their manifests.
- Removed the last array-constructor and clone function names from semantic-analysis diagnostics; dynamic-array rules now describe language-level ownership constraints, not a particular standard-library API.
- Added tests proving that an additional `std::math` module can be introduced with only a manifest and assembly file, that manifest signatures drive type checking, and that array mutation rules are manifest-driven.

## 0.11.21

- Removed custom module aliases from all import forms. An imported module's namespace is now derived from its canonical path component; quoted `.p` and `.asm` imports use the file stem.
- Standard modules now have one canonical spelling after import: `io::`, `array::`, and `time::`. Removed the uppercase `Array::` spelling and all lowercase/uppercase compatibility aliases.
- Protea and assembly modules use the same file-stem namespace rule, so imports such as `use "math.p";` and `use "platform.asm" { ... }` resolve to `math::...` and `platform::...`.
- Duplicate canonical module names produce an explicit diagnostic instead of being silently renamed. Import paths and module namespaces are now the single source of truth.
- Updated examples, compiler fixtures, module tests, and API documentation to the no-alias convention.

## 0.11.20

- Fixed the `io::eprintln`-only code-generation path; it now compiles without relying on symbol-discovery state from formatted stdout printing.
- `io::eprintln` flushes pending buffered stdout before writing to stderr, preserving output ordering, and retries interrupted/partial stderr writes.
- `time::print_utc` flushes buffered `std::io` output before its direct UTC write and propagates a flush error instead of silently discarding it. Importing `std::time` and calling `print_utc` automatically links the I/O runtime it needs.
- Added regression tests for standalone stderr output, automatic I/O flushing, and the time-to-I/O dependency.

## 0.11.19

- Removed the global `print`, `println`, and `eprintln` compiler built-ins. Output is now accessed explicitly through `use std::io;` and `io::print`, `io::println`, `io::eprintln`, or the fallible `io::write_*` functions.
- Added a 4 KiB buffered `std::io` output path. Formatted output is specialized at compile time from each argument's static type, queued in the buffer, and flushed when full or automatically before process exit. `io::flush` exposes explicit error handling.
- Standard modules are imported with Rust-style `use std::io;`, `use std::array;`, and `use std::time;` paths. Module calls use `::`; `.` remains reserved for instance methods/fields.
- Added Protea source-module imports (`use "module.p" as name;`) and `pub fn` exports. Imported functions are namespace-mangled, so multiple modules can export identically named functions without collisions. Private module helpers remain callable from within their defining module only.
- Added aliased assembly-module imports (`use "module.asm" as name { fn symbol(...); }`) and qualified calls such as `name::symbol()`.
- Kept `std::array` as the home of typed dynamic-array functions (`Array::new_i64`, `Array::push_i64`, etc.) and `std::time` as the home of Linux clock functions. The time runtime automatically links buffered I/O for its UTC-print ordering dependency.
- Added import-cycle, visibility, duplicate-name, namespace, standard-module, and legacy-global-print regression tests and updated examples/documentation.

## 0.11.18

- Added `-O3` affine induction strength reduction for canonical zero-based
  counted `while` loops. Repeated `i * coefficient + offset` expressions in
  eligible straight-line loop bodies become a running scalar initialized to the
  offset and incremented by the coefficient each iteration.
- Restricted the transformation to loops whose induction variable and bound are
  stable, whose counter is not address-taken or observed through unsupported
  control flow, and whose body does not write the counter or bound. This
  preserves wrapping `i64` behavior and leaves unmatched loops unchanged.
- Added a regression that verifies affine call arguments are moved out of the
  hot-loop multiply/add path; the 10-million-call benchmark now uses the
  strength-reduced value.
- Recorded optimizer pass metadata for affine induction strength reduction.

## 0.11.16

- Added command-line arguments as a read-only `&str[]` parameter on `fn main(args: &str[])`; the slice includes `argv[0]` (the executable path) followed by user arguments.
- The Linux x86-64 startup wrapper reads `argc`/`argv` from the initial process stack, creates a slice header and 16-byte string-view descriptors with `mmap`, and passes the handle in `RDI` without copying argument bytes.
- Added `len(array)` for fixed-size and dynamic arrays, `&str[]` indexing and `for-in` iteration, and string-slice element loading from the array's pointer/length descriptor.
- Preserved both `fn main(args: &str[])` and `fn main(args: &str[]) -> error`; normal completion exits 0 and a returned error still prints to stderr and exits 1.
- Added examples and compiler/native regression tests for argument count, indexed access, iteration, read-only enforcement, and error exits.

## 0.11.15

- Added heap-backed `i64[]` dynamic arrays through `std/array.asm`, using a stable 24-byte handle header and Linux `mmap`/`munmap` for explicit allocation and growth.
- Added array utilities for creation, length/capacity, push, indexed get/set, pop, insert/remove, clear, contains, clone, and free. Fallible operations return explicit errors or boolean allocation status.
- Added `let`/`var` enforcement for dynamic arrays: immutable bindings cannot modify elements or call mutating utilities; dynamic handles cannot be shallow-copied, and `array_clone_i64` creates an independent copy.
- Added dynamic-array indexing, membership, and `for value in array` iteration to the compiler backend.
- Added language-level `print` (no newline), `println` (newline), and `type`/`type_of` built-ins. They support integers, booleans, characters, strings, and errors, and automatically link `std/io.asm`.
- Added end-to-end examples for dynamic arrays and a fallible `main` that returns an error, causing `Error: ...` on stderr and process exit status 1.
- Added compiler regression tests for dynamic-array semantics, immutability, explicit cloning, array-runtime symbols, print utilities, type introspection, and fallible entry points.
- Dynamic arrays currently support `i64` elements only; other array types remain available as fixed-size arrays.

## 0.11.14

- Removed `nil` as a null-literal alias; `null` is the sole null keyword.
- Changed the process entry point to `fn main()` with no integer return value. The process exits successfully when `main` returns normally.
- Added Rust-style entry-point error reporting via `fn main() -> error`: `null` means success, while a non-null error is printed as `Error: ...` to stderr and exits with status 1.
- Updated examples, benchmarks, documentation, and regression tests for the entry-point and null-literal changes.

## 0.11.13
- Fixed a native crash in `-O3` fixed-array reductions: stack arrays are guaranteed only element alignment, so the memory-source `PADDQ` form could fault on an address that was 8-byte but not 16-byte aligned.
- The SSE2 reduction now loads each 128-bit chunk with unaligned-safe `MOVDQU` and performs register-to-register `PADDQ`, preserving baseline x86-64 compatibility and wrapping `i64` semantics.
- Added a native regression test matching the 256-element array benchmark and assembly checks forbidding aligned-only `PADDQ` memory operands.

## 0.11.12

- Added conservative `-O3` SSE2 vectorization for large fixed-array `i64` sum reductions of the exact form `acc = acc + item` / `acc += item`; four independent packed accumulators process eight values per loop iteration, then horizontally reduce and handle a scalar tail.
- Restricted vectorization to pure one-statement range-loop bodies without calls or other side effects; all other array loops retain scalar code generation. SSE2 is part of the x86-64 baseline and packed addition preserves modulo-2^64 `i64` semantics.
- Removed redundant per-iteration array-base `LEA` instructions from scalar `for value in array` loops by using direct RBP-relative indexed addressing.
- Added assembly regressions for SIMD activation, scalar fallback at `-O2`, side-effect guards, non-multiple-of-eight tails, and a native checksum test.

## 0.11.11

- Optimized scalar function-call argument lowering: safe pure argument suffixes are placed directly into System V argument registers `RDI`, `RSI`, `R8`, and `R9`, avoiding push/pop staging for common calls.
- Kept `RDX` and `RCX` on temporary stack slots because scalar arithmetic may use them as scratch; earlier arguments are also stack-staged if a later complex expression or nested call could clobber their assigned registers. String and complex call cases retain conservative staging.
- Added regression coverage for direct argument-register placement, stack staging of scratch-register slots, and nested-call safety, plus a 10-million-call Rust/Protea benchmark with an independently checked checksum and generated assembly artifact.

## 0.11.10

- Expanded common-subexpression elimination from a single statement to straight-line basic-block regions at `-O2` and above. Expressions are keyed by the versions of their input locals, allowing reuse across unrelated assignments while invalidating after writes to an input.
- Kept control-flow joins, memory-writing lvalues, address-taken inputs, short-circuit expressions, side effects, calls inside candidates, and potentially trapping arithmetic outside CSE regions.
- Added conservative live-interval register reuse so non-overlapping scalar locals can share an ABI-preserved register. Variables referenced inside loops are conservatively live across the full loop region to preserve values across back edges.
- Added regression tests for CSE reuse, write/postfix invalidation, branch boundaries, and physical-register reuse.
- Updated the dedicated Rust/Protea CSE benchmark so the duplicate multiply-adds occur in separate local initializers, testing cross-statement reuse rather than only intra-expression reuse.

## 0.11.9

- Added statement-local common-subexpression elimination at `-O2` and above for repeated pure scalar expressions; calls, memory reads, pointer operations, short-circuit expressions, side effects, and potentially trapping operations are excluded.
- Extended the preserved-register heuristic from loop-only scoring to frequently reused scalar parameters and locals throughout a function, using up to five callee-saved registers when estimated expression pressure permits, while retaining strong loop weighting and prioritizing short-lived CSE temporaries.
- Lowered simple stack-local assignments as RHS evaluation followed by a direct fixed-offset store, avoiding an unnecessary lvalue-address temporary across calls.
- Added a Rust/Protea common-subexpression microbenchmark with a matching checksum and assembly regressions for optimizer safety and register allocation.

## 0.11.8

- Added conservative `-O3` loop-invariant code motion for `while`, `for`, and `for_in` loops. Safe scalar arithmetic and comparisons over unchanged local values are evaluated in a preheader rather than on every iteration.
- Restricted hoisting to non-trapping, side-effect-free scalar expressions; calls, division/remainder, exponentiation, memory reads, pointer dereferences, address-taken locals, loop-written values, and loop-scoped bindings are not hoisted.
- Added a dedicated Rust/Protea loop-invariant arithmetic benchmark and regression tests for positive and negative LICM cases.

## 0.11.7

- Added signed magic-multiplier lowering for non-power-of-two constant division/remainder, with exact signed truncation and remainder semantics; dynamic divisors keep the checked `IDIV` path.
- Improved fixed-array range-loop register-allocation scoring so the hidden induction variable, yielded item, and loop-carried accumulator are favored over setup-loop locals in nested-loop functions.
- Expanded the Rust/Protea benchmark suite with independent constant-division and fixed-array traversal workloads, using matching per-thread CPU clocks and checksum validation.
- Added code-generation and arithmetic property regressions for constant division/remainder and register-backed array loops.

## 0.11.6

- Added signed magic-multiplier lowering for division and remainder by nontrivial constant `i64` divisors, avoiding `IDIV` while preserving truncation toward zero and signed remainder semantics.
- Retained the dedicated sign-bias/shift path for powers of two and the guarded `IDIV` path for dynamic divisors and the `-1` overflow case.
- Optimized fixed-array range loops to keep the induction index and eligible `i64` item binding in callee-saved registers, with direct memory-to-register element loads.
- Added arithmetic property tests, array-loop call-preservation coverage, and native edge-case coverage for positive/negative divisors and signed `i64` boundaries.

## 0.11.5

- Added a guarded `-O3` affine-recurrence batching pass for a narrow zero-based counted-loop pattern. It composes eight `state = state * A + C` updates modulo 2^64 and uses signed quotient/remainder for an exact scalar tail, including zero and negative iteration counts.
- Added a countdown-loop code-generation form that emits one preheader check followed by a `DEC`/`JNZ` latch for compiler-generated affine batch and tail loops.
- Prioritized the batch recurrence constants for loop-invariant register hoisting so both constants remain outside the hot loop.
- Added optimizer and assembly regression coverage, plus a native test for counts around batch boundaries and negative counts.

## 0.11.4

- Added `time_thread_ns()` backed by Linux `CLOCK_THREAD_CPUTIME_ID` for measuring CPU time consumed by the calling thread.
- Updated the Rust/Protea benchmark to use the same clock syscall on both sides, excluding scheduler wait from the internal timing.
- Added median absolute deviation and paired timing ratios to help identify noisy benchmark runs.

# Changelog

## 0.11.11

- Optimized scalar function-call argument lowering: the compiler evaluates arguments left-to-right and places the safe pure suffix directly into System V argument registers `RDI`, `RSI`, `R8`, and `R9`, avoiding push/pop staging for common one- and two-argument calls.
- Kept `RDX` and `RCX` on temporary stack slots because arithmetic expressions can clobber them; any earlier argument is stack-staged when a later complex expression or nested call could clobber an already-used argument register. String, SIMD, intrinsic, and nested-call cases retain conservative staging as appropriate.
- Added regression tests for direct register staging, scratch-slot staging, and nested-call safety, plus a 10-million-iteration Rust/Protea function-call benchmark with checksum validation.

## 0.11.3

- Added direct `CMP`/conditional-branch code generation for simple scalar conditions, avoiding boolean materialization in `RAX` in loop headers and `if` statements.
- Added in-place generation for left-associated arithmetic updates rooted at a register-local variable, avoiding round-trips through `RAX`.
- Expanded the conservative loop allocator to three hot `i64` values and eligible immutable `i64` parameters; register-backed parameters are copied directly from their incoming System V argument registers and no longer receive stack slots.
- Refined expression-pressure estimates so direct conditions and in-place updates do not reserve unnecessary temporary registers.
- Added regression tests for direct branches, in-place recurrence updates, and register-resident loop bounds.

## 0.11.2

- Added conservative register allocation for up to two hot loop-local `i64` variables using ABI-preserved registers, while keeping address-taken and compiler-generated bindings in memory.
- Added loop-invariant hoisting for large integer literal operands, loading them into preserved registers before loop execution.
- Preserved System V AMD64 callee-saved register rules across generated function calls and updated expression-temporary allocation to use only unreserved registers.
- Added assembly regression tests for loop-local registers, call preservation, address-taking fallbacks, and large-constant hoisting.

## 0.11.1

- Fixed an optimizer correctness bug where level 2/3 dead-store elimination could remove loop-carried assignments from `while`, `for`, and `for_in` bodies.
- Added an equivalent Rust/Protea scalar integer-loop microbenchmark, plus a runner that verifies matching checksums and reports repeated median timings.

## 0.11.0

- Added `std/time.asm` with UTC clock display, monotonic nanosecond timestamps for benchmarks, and realtime Unix nanosecond timestamps.
- Time functions use the Linux x86-64 syscall interface and Protea's `(value, error)` return convention.
- Added `examples/time.p` demonstrating UTC output and monotonic elapsed-time measurement.

## 0.10.1

- Fixed NASM symbol scoping for compiler-generated string literals. String data now uses non-local, uniquely numbered symbols (`__protea_string_N`) rather than dot-prefixed local labels.
- Added regression tests for error literals referenced from multiple functions.
- Documented why NASM local-label scoping matters for `.rodata` references.
- No change to the Protea source-language syntax or calling convention.


## 0.11.17

- Added `Array.*` and `array.*` typed namespace calls for the i64 dynamic-array
  runtime; the compiler generates matching external declarations and links the
  assembly module automatically.
- Added compile-time type-directed `print`/`println` formatting for i64 arrays
  and the `&str[]` command-line argument slice.
- Made `print` and `println` variadic. Each argument gets a statically selected
  formatter; `println` emits one final newline and neither builtin inserts
  implicit separators.
- Added native array formatting helpers in `std/io.asm` and regression examples.
- Array capacity growth now tries Linux `mremap(MREMAP_MAYMOVE)` before its
  allocate/copy fallback, avoiding an extra userspace copy in the common case.

## 0.11.26

- Replaced bundled standard-library `.pmod.json` manifests with TOML `.pmod.yaml` manifests parsed by Python's `PyYAML`.
- Added Rust-style selected imports (`use std::io::{println, print as write};`).
- Added module aliases (`use std::io as console;`) and aliases on selected imports.
- Kept legacy JSON manifest loading as a migration compatibility path for external stdlib roots.

## 0.11.27

- Replaced bundled standard-library `.pmod.toml` manifests with YAML 1.2 `.pmod.yaml` manifests.
- Standard-module discovery now prefers YAML manifests; TOML and JSON remain supported as migration fallbacks.
- Added `PyYAML` as an explicit runtime dependency (`requirements.txt`).

## 0.11.37

- Added direct scalar tail-call lowering: `return callee(args)` and implicit tail expressions restore the current frame and jump to the callee instead of emitting `CALL` followed by `RET`. This also makes eligible scalar tail recursion stack-constant.
- Tail calls are limited to direct calls with matching scalar return types and scalar by-value parameters. Indirect calls, pointers/references, strings, ranges, aggregates, and ABI-incompatible returns retain ordinary calls so caller-owned storage cannot be invalidated.
- Extended automatic pure-function inlining to small imported Protea-module functions and iterate inlining to a fixed point, allowing wrapper chains to disappear after their leaf helpers are expanded.
- Dead-store elimination now removes pure call results once inlining exposes a side-effect-free expression; calls with observable side effects remain intact.
- Added regressions for direct and recursive tail calls, pointer-argument frame lifetime, imported-module inlining, unused pure calls, and retained I/O calls.
- Compiler suite: 343 passed; 21 native tests skipped where NASM is unavailable.

## Unreleased

- Added Sethi-Ullman evaluation scheduling for commutative `i64`/`bool` expression trees. When both operands are eager, side-effect-free scalar expressions, the backend evaluates the higher-pressure subtree first and uses the same schedule in expression-pressure estimation, reducing peak live temporaries and stack spills.
- Kept source evaluation order for calls, external globals, address-taken locals, short-circuit expressions, memory operations, division/remainder, exponentiation, and other potentially trapping or effectful expressions.
- Added regressions showing a deeply unbalanced commutative tree fits the six-register temporary pool without a stack spill, and verifying calls remain left-to-right and unsafe operands are not reordered.

## Unreleased

- Reverted the MPSC producer ticket lock after native benchmark results showed a substantial regression versus the adaptive binary-lock path.
- Added an MPSC-only userspace wake-epoch preflight after waiter registration locks are released. If the peer has already advanced the epoch, the waiter decrements its registration count and retries without entering `FUTEX_WAIT`; races after the preflight remain protected by the futex kernel's atomic expected-value check.
- Kept the existing bounded adaptive spin and MPMC synchronization path unchanged. Added assembly regressions for both producer-full and consumer-empty epoch preflights.


## Unreleased

- Fixed the MPSC sequence-ring state alias for logical capacity one. The
  sequence protocol requires distinct published (`position + 1`) and released
  (`position + physical_capacity`) states, so MPSC now allocates at least two
  physical slots while preserving the exact requested logical capacity.
- Added an assembly regression for the minimum physical slot count and retained
  the native close/full-producer/drain regression for capacity one.


## Unreleased

- Added MPSC benchmark variants that pin both producer threads and the consumer
  to explicit P-core and E-core logical CPUs.
- Added matching generic-MPMC controls under the same per-thread placement to
  isolate the benefit of the single-consumer specialization.
- Rust uses Linux `sched_setaffinity`; Protea uses `thread::pin_cpu`. The pinning
  is diagnostic-only and does not change runtime scheduling defaults.

- Add an isolated MPSC adaptive-spin tuning matrix. Split the single 32-PAUSE
  budget into independent producer-full and consumer-empty budgets, retaining
  32/32 defaults. The benchmark runner accepts `--std-path` so each experiment
  can compile against a private standard-library copy without mutating the
  working tree. The matrix tests 0/8/32/128 on P-core producer-sharing and
  distributed E-core placements, then independently varies producer and
  consumer budgets on the P-core layout. This is diagnostic only; native
  timing is required before changing defaults.


## Unreleased

- Changed the default MPSC adaptive spin budgets from 32/32 to 8/8 based on
  the measured affinity matrix: 8/8 was substantially better than 32/32 on
  the P-core producer-sharing placement (6.852 ms vs 9.650 ms) and slightly
  better on the distributed E-core placement (11.916 ms vs 12.280 ms).
- Documented 32/8 as an opt-in P-core-tuned profile (6.376 ms in the measured
  P-core producer-sharing case); it is not the universal default because
  32/8 has not yet been measured on E-cores.
- Extended the adaptive-spin matrix with asymmetric E-core cases to measure
  producer and consumer budgets independently across core types.

- Isolate the MPMC/MPSC producer lock on its own 64-byte cache line by
  extending the channel header from 512 to 576 bytes. Receiver waiter
  registration previously modified metadata sharing the producer-lock line,
  invalidating the line polled by contending producers. SPSC offsets and ring
  semantics remain unchanged. Added a layout regression test; native benchmark
  validation is still required.
