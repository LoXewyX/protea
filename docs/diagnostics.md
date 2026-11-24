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

## Severity

Today every diagnostic is an `error`. Warnings are not yet implemented; see
`TODO.md` (stable diagnostic codes and warnings).