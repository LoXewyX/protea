# Calling libm from Protea

Does the C boundary work, and what does it cost? A C shim exposes `sin`,
`sqrt` and an identity function to Protea; `benchmark.p` calls each 2 000 000
times, pinned to CPU 0, `-O2`.

## The import works, the link does not (by default)

`proteac` imports the shim as assembly and `extern "C"` declares the ABI:
encouragingly, compilation and assembly succeed. The next step fails:

```
/usr/bin/ld: import_1.o: en la función `c_sin':
       referencia a `sin' sin definir
protea: Command '['/usr/bin/ld', '--gc-sections', '-o', '/tmp/cmath/main', ...]
        returned non-zero exit status 1
```

The driver ends with `ld --gc-sections -o out *.o`: no `-lm`, no `-lc`, no
`-dynamic-linker`, and there is no flag to add them (`docs/api-reference.md`,
"Assembly interoperability and C ABI"). A C library that is self-contained
compiles and links fine; anything that calls into glibc, including libm,
needs the final link done by hand. `link.py` does exactly what the driver does
(compile, assemble every import) and then links with
`-dynamic-linker /lib64/ld-linux-x86-64.so.2 -lm -lc`. With that, the program
runs and the numbers below are real.

## Cost per call

| Call | ns per call |
|---|---|
| C shim, empty body (`c_noop`) | 1.6 |
| glibc `sin` through the shim | 3.9 - 4.1 |
| `std::math::sin` (Protea assembly) | 4.9 - 5.0 |
| glibc `sqrt` through the shim | 1.6 |
| `std::math::sqrt` (Protea assembly) | 1.6 |

Three runs, each value stable to one tenth. The readings are tenths of a
nanosecond divided by the 2 000 000 iterations.

- **The boundary itself costs 1.6 ns**, and that is a plain `call`/`ret` plus
  the System V argument moves: there is no trampoline, no indirection table and
  no argument marshalling in the generated code. A non-inlined Protea function
  call costs the same.
- **Interop is not slower than Protea's own code.** `sqrt` is one instruction in
  both, and both measure 1.6 ns, which is the call floor.
- **glibc's `sin` is 20% faster than `std::math::sin`** (3.9 against 4.9 ns),
  because the call floor is the same and the remaining 2.3 ns against 3.3 ns is
  the algorithm. That is the only real difference the benchmark found: the
  boundary is free, the implementation is not.

What the boundary cannot carry is worth repeating: scalars, pointers and
`@repr(C)` structs by pointer. No `&str`, no arrays, no variadics, no callbacks,
and the caller must be `@unsafe`.

## Reproduce

```
bash benchmarks/interop_math/build.sh
taskset -c 0 /tmp/interop_math_bench
```
