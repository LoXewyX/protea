# Protea Compatibility Policy

## Supported platform

Protea targets **Linux x86-64** only. See `README.md` and
`docs/api-reference.md` for the platform decision and the porting notes for
ARM64/macOS.

## Versioning

Protea follows Semantic Versioning (`MAJOR.MINOR.PATCH`):

- `MAJOR`: breaking changes to the language, ABI, module format, or standard
  library API.
- `MINOR`: backwards-compatible additions (new language features, new standard
  library APIs, new CLI commands).
- `PATCH`: backwards-compatible bug fixes, documentation, and performance work.

Pre-release versions use a `-rc.N` suffix. The `0.x` series makes no stability
guarantee: any release may break compatibility.

## Deprecation

A public API, CLI flag, or language feature scheduled for removal is marked
`@deprecated` (or documented as deprecated) for at least one minor release
before removal. Removal happens only in a `MAJOR` release, or in `0.x` with a
note in `CHANGELOG.md`.

## What counts as breaking

- Changing the meaning of existing syntax or types.
- Removing or renaming a `pub` item from `std::*`.
- Changing the calling convention or layout of `@repr(C)` types.
- Changing the on-disk module format (`.pmod.yaml`).
- Changing CLI exit codes for existing commands.

## What does not count as breaking

- Adding new `pub` items, new CLI options, or new diagnostic messages.
- Improving error messages or performance.
- Bug fixes that make previously-accepted invalid programs reject.

## Migration

Each `MAJOR` release ships a migration note in `CHANGELOG.md` listing the
removed/deprecated items and the recommended replacement. There is no
automated migration tool yet.