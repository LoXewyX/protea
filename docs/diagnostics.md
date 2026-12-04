# Protea Diagnostics

Protea emits diagnostics in two formats, selected with `--diagnostics`.

## Text (default)

```
error: <message>
  --> <path>:<line>:<column>
  | <source line>
  | <caret>
help: <hint>
```

When no source location is available, only `error: <message>` and an optional
`  --> <path>` line are printed. Hints come from `default_hint` in
`protea/errors.py` and may be overridden by an explicit hint attached to the
diagnostic.

## JSON (`--diagnostics json`)

One JSON object per diagnostic:

```json
{
  "severity": "error",
  "message": "...",
  "path": "...",
  "line": 1,
  "column": 1,
  "hint": "..."
}
```

`path`, `line`, `column`, and `hint` may be `null` when unavailable.

## Codes

Every diagnostic that has been classified carries a stable code, rendered as
`error[E0301]: ...` and as the `code` field in JSON. Codes never change once
published; a new condition gets a new code. Families:

| Code | Family |
| --- | --- |
| `E0001`-`E0003` | Internal compiler, IR, and codegen errors |
| `E0101`-`E0104` | Lexer: characters, terminated literals, escapes, literals |
| `E0201`-`E0202` | Parser: unexpected tokens and expected-token failures |
| `E0203`-`E0204` | Parser: unsupported declaration forms such as `thread fn` and `async fn` |
| `E0301`-`E0306` | Names: unknown variable/function/type/method, duplicates, reserved words |
| `E0401`-`E0403` | Types: mismatched argument or return types, conversions |
| `E0501`-`E0503` | Ownership: borrows, reads of uninitialized values, moves |
| `E0601`-`E0602` | Safety and visibility: `@unsafe` boundaries, private members |
| `E0701`-`E0704` | Modules: missing modules, assembly imports, non-public items |
| `E0801` | Constant folding: division or remainder by zero |

Diagnostics that have not been classified yet carry no code, and the JSON
record omits the field for them, so consumers can rely on its presence only
when a code exists.

## Warnings

Warnings share the text and JSON formats, render as `warning[W0101]: ...`, and
never fail a build. The compiler prints them to stderr when compilation
finishes.

| Code | Warning |
| --- | --- |
| `W0101` | `@unused` on a local binding, function, type, global, or constant that is used; the attribute is unnecessary |
| `W0301` | A statement follows an unconditional `ret`, `break`, or `continue` in the same block |

Pass `--deny-warnings` to report the same warnings and then fail the build;
the compiler exits non-zero with a summary diagnostic.

A project can set the level of any code in `Protea.toml`:

```toml
[warnings]
W0301 = "deny"    # allow, warn (default), or deny
```

`allow` drops the warning, `warn` reports it, and `deny` reports it and fails
the build. The same control is available to the compiler as a repeatable
`--warn CODE=LEVEL` flag. `--deny-warnings` still fails on every warning that
was not explicitly allowed.

## Severity

`error` and `warning` are the two severities. Errors stop compilation;
warnings are reported and the build continues. Diagnostics without a code keep
no code in the JSON record.