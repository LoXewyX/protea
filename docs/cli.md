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