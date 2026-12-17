# CLI

See `protea --help` and `docs/api-reference.md`. Commands include build, check, run, test, fmt, lint, doc, clean, new, init.

`build`, `check`, `run` and `test` stamp the project sources, the manifest and
the compiler, and skip the work when nothing changed; `--force` rebuilds. `check`
stops after semantics and typed IR, so it does not run the assembly backend.
`build` and `run` always run those semantic checks too; `lint` is the same check
under another name, so there is no separate lint pass to enable.

`fmt` normalizes indentation, writes simple imports as `use foo;` (relative
paths and file extensions keep their quotes) and turns a function's final
`ret expr;` into an implicit tail value. A `ret` inside an `if` stays explicit,
because it would otherwise change which value the block yields.

Formatter options live in `[format]` in `Protea.toml`. Besides
`use-semicolons`/`semicolons`, `explicit-returns`, and `explicit-null`, the
boolean `use-pipes` option chooses the call style: `false` rewrites every
`|>` and `<|` pipeline into ordinary function calls, while `true` rewrites
calls such as `double(inc(3))` or `add(double(inc(3)), 4)` into pipelines
(`3 |> inc() |> double()` and `3 |> inc() |> double() |> add(4)`). The
`pipe-direction` option (`"right"` by default, or `"left"`) selects the
emitted operator: `"right"` writes `3 |> inc() |> double()` and `"left"`
writes `double() <| inc() <| 3`.