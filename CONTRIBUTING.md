# Contributing to Protea

## Getting started

1. Install Python 3.10+, NASM, and GNU binutils (`ld`).
2. Clone the repository and run the test suite:

   ```sh
   python3 -m unittest discover -s tests
   ```

## Making changes

- Keep each change focused: one feature or fix per pull request.
- Add or update tests for any behavior change.
- Update `docs/` and `CHANGELOG.md` when user-visible behavior changes.
- Run `python3 -m unittest tests.test_modules` before submitting.

## Code style

- Python: follow the existing style; Ruff configuration is in `pyproject.toml`.
- Protea source: prefer `pub` for public APIs and keep private helpers unexported.
- Assembly: follow the existing NASM Intel-syntax conventions.

## Reporting issues

Open an issue with a minimal reproducible Protea program and the compiler
output. Include the platform and Protea version (`protea --version`).