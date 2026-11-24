# Testing Protea

- Unit tests live in `tests/` and run with `python3 -m unittest discover -s tests`.
- Compiler/runtime tests are Python tests that invoke the compiler and run
  the generated binary.
- `protea test` runs functions annotated with `@test` using the synthesized
  test runner and emits TAP output.
- Use `--filter` to run a subset of tests by name.