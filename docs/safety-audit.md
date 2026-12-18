# Protea safety audit

Date: 2026-11-14

This audit looks for places where Protea accepts a program that can corrupt
memory or expose data, and for fixes that keep the generated hot path unchanged.
It is not a proof of memory safety. Protea is an experimental teaching compiler;
the README and `docs/api-reference.md` already state that raw pointers,
`std::arena`, and imported assembly are trusted escape hatches.

## Summary

Two concrete holes were fixed in this change:

| ID | Surface | Impact | Status |
|---|---|---|---|
| SA-1 | `std::os_native` was a public module | Any program could pass a small buffer with a large capacity to a syscall wrapper and overflow the stack | **Fixed**: manifest is `internal: true`; user imports and fully-qualified calls are rejected |
| SA-2 | `@uninit` was accepted in user code | Reading an element before writing it disclosed uninitialized stack data | **Fixed**: requires a `@unsafe` function; standard-library sources remain trusted |

The remaining findings are API-design problems. They cannot be fixed by adding
a check inside each assembly routine, because a raw `(pointer, length)` pair
does not carry the extent of the pointed-to object. SA-3 now has a first-class
fat-slice type (`&[T]` / `&mut [T]`), which carries the element count with the
pointer and passes both in two registers. The slice surface is zero-cost at run
time; slice element indexing and assignment are bounds-checked. The other
findings still need move-only owning handles or boundary validation. `Drop`
only runs at scope exit.

| ID | Surface | Impact | Status |
|---|---|---|---|
| SA-3 | Public pointer + length APIs (`array`, `net`, `io`, `channel`) | Out-of-bounds read or write when the caller supplies a length larger than the real object | **Mitigated**: first-class `&[T]`/`&mut [T]` views and slice-taking wrappers exist; raw pointer + length manifest functions are marked `unsafe` and require a `@unsafe` caller |
| SA-4 | Raw file descriptors and handles (`net`, `thread`, `task`, `channel`, `arena`) | Double close/free, use-after-close, use-after-free | **Partially mitigated**: `std::thread::threads::Thread`, `std::channel::owned::Channel`, and `std::thread::task::owned::TaskPool` are move-only `Drop` guards; `net` and `arena` still expose raw handles |
| SA-5 | Manual pointer scans in `std::json` | A missed bound check would read past the input | Open; keep bounds checks and add differential fuzzing |
| SA-6 | `@uninit` HTTP buffers | Unwritten bytes are uninitialized; reading them would expose stack data | Mitigated by reviewed bounds and stdlib trust; fuzz malformed requests |
| SA-7 | `std::process::exit` / `std::os::exit` | Skips `Drop`, buffered I/O flush, and exit hooks | Documented; return an error instead when cleanup matters |
| SA-8 | `String` is an alias for `i8[]` | Arbitrary bytes can be appended, so a `&str` view can contain invalid UTF-8 | Open; validate once at the string boundary or make `String` nominal |
| SA-9 | Raw pointers and `extern` assembly generally | Null checks only: no bounds, liveness, alignment, or aliasing proof | **Mitigated**: raw dereference/indexing and imported extern/assembly calls require a `@unsafe` function; no liveness, alignment, or aliasing proof yet |

## SA-1: public `std::os_native` (fixed)

`stdlib/std/os_native/os_native.pmod.yaml` declared raw-pointer functions such as:

```yaml
getcwd:
  params:
    - [buffer, '*u8']
    - [capacity, i64]
read_environ:
  params:
    - [buffer, '*u8']
    - [capacity, i64]
```

Before the fix, user code could import the module and lie about the buffer
extent:

```protea
use std::os_native;

fn main() {
    var tiny: u8[1];
    // The kernel writes the current directory, not one byte.
    os_native::getcwd(&raw tiny[0], 4096);
}
```

`os_read_environ` is worse: it reads up to 32 KiB from
`/proc/self/environ` into whatever pointer it receives. A one-byte stack
object with a 32 KiB capacity is a direct stack overflow controlled by the
environment size.

The module now has `internal: true` in its manifest. `protea/modules.py`
records internal manifests and rejects an import or a fully-qualified call
unless the requester is a standard-library source file or a manifest
dependency of one. `std::os` is a standard-library source file, so its calls
continue to work; user code cannot reach the raw helper. The check is
compile-time only; generated code is unchanged.

Regression coverage:
`tests/test_modules.py::test_internal_standard_module_cannot_be_imported_by_user_code`
and `test_public_standard_module_can_use_its_internal_helper`.

Residual risk: this is module privacy, not a sandbox. A program can still
name the linked symbol through an explicit `extern fn os_getcwd(...)` or import
`stdlib/std/os_native/os_native.asm` directly. Those are the documented trusted-FFI and
assembly escape hatches; they are not hidden by the manifest check. The same
applies to any user-marked `@unsafe` function.

## SA-2: `@uninit` in user code (fixed)

`protea/sema.py` only checked that `@uninit` was attached to an
uninitialized fixed-size array. Code generation then skipped the zero-fill:

```protea
fn main() -> i64 {
    @uninit
    var leak: u8[8];
    ret leak[0] as i64; // reads whatever was on the stack
}
```

`@uninit` is useful for the HTTP server's per-connection buffers, where the
kernel fills exactly the bytes that are later scanned. It is not a safe
general-purpose feature: the compiler cannot know that every byte was written
before a read.

The rule is now:

- A function marked `@unsafe` may use `@uninit`.
- Functions loaded from the standard-library source tree may use it without
  the attribute; this preserves the existing `stdlib/std/http/http.p` buffers.
- Every other use is rejected during semantic analysis.

`@unsafe` is a promise by the programmer, not a proof. It emits no code and
does not disable any existing checks. The error text points to the safe
alternative: use a zero-initialized array when the write-before-read invariant
is not obvious.

Regression coverage:
`tests/test_compiler.py::test_uninit_requires_explicit_unsafe_function_attribute`,
`test_uninit_statement_attribute_skips_fixed_array_zero_fill`, and
`test_statement_attributes_reject_invalid_placements`.

## SA-3: pointer + length APIs (mitigated for manifest APIs)

These public manifest functions take a raw pointer and a separate count and are
marked `unsafe` in their manifests:

| API | Operation | Consequence of a bad count |
|---|---|---|
| `array::append_bytes(values, source, count)` | copies `count` bytes from `source` | out-of-bounds read; source may also alias the destination allocation, which the assembly comment forbids but does not enforce |
| `net::recv(connection, buffer, length)` | kernel writes `length` bytes | out-of-bounds write |
| `net::send_bytes(connection, buffer, length)` | kernel reads `length` bytes | out-of-bounds read sent to the peer |
| `net::poll_fds(fds, count, timeout_ms, ready)` | reads `count` descriptors, writes ready indices | out-of-bounds read and write |
| `io::write_file_bytes(path, data, count)` | writes `count` bytes to a file | out-of-bounds read |
| `channel::send_batch` / `recv_batch` | copies `count` `i64` values | out-of-bounds read or write |
| `task::pool_submit_batch` / `pool_submit_ptr_batch` | queues `count` tasks | out-of-bounds read of the task/argument array |

The assembly routines validate null pointers, negative counts, and some upper
bounds (`net_poll_fds` rejects counts above 256). None of them can know the
real extent of the object behind the pointer.

Implementado: `&[T]` y `&mut [T]` son ahora valores de dos palabras
`(puntero, longitud)`. `&array`/`&mut array` construyen una vista de un array
fijo con longitud conocida en compilación, y `as_slice(&array)`/
`as_mut_slice(&array)` la construyen desde un `u8[]` dinámico usando el campo
`len` existente. `len(slice)` lee esa longitud. La indexación y la asignación
de elementos están comprobadas contra esa longitud y fallan en tiempo de
ejecución fuera de rango; `&[T]` rechaza escrituras en compilación.
`array::append_slice`, `net::recv_slice`, `net::send_slice`,
`io::write_file_slice` y los `channel::*_batch_slice` consumen la vista y pasan
puntero y longitud en dos registros, igual que `&str`.

Las funciones antiguas que todavía aceptan `(puntero, count)` requieren un
llamador `@unsafe`; las variantes slice siguen siendo la opción segura
para compatibilidad: un slice elimina el error de longitud en las rutas nuevas,
no en las antiguas. `std::buffer` añade `recv_slice`, `send_slice`,
`write_file_slice` y `poll_fds`, que derivan o validan las longitudes antes de
llamar a la implementación raw.

Los wrappers de `std::buffer` para arrays dinámicos siguen siendo válidos:

```protea
pub fn recv_into(connection: i64, buffer: &mut u8[]) -> (i64, error?) {
    ret recv(connection, &raw (*buffer)[0], len(*buffer));
}
```

## SA-4: raw handles and manual lifetimes (partially mitigated)

`std::thread::threads` now exports `Thread`, a move-only `Drop` guard around a
raw thread handle: binding a handle to a `Thread` local joins it at scope exit,
and `Thread.join()` can join early. `std::channel::owned` exports `Channel` and
`std::thread::task::owned` exports `TaskPool` with the same contract: the
constructor returns the owning value, `free` clears the handle so the
destructor becomes a no-op, and the type cannot be copied, so the channel ring
or worker pool is released exactly once. The remaining handles are move-only in
practice but not in the type system: `std::net` exposes `i64` file descriptors
and `std::arena` exposes an opaque `*u8`.

```protea
let listener, listen_error = net::listen(8080);
net::close(listener);
// The descriptor number may now belong to another file or socket.
net::send_bytes(listener, &raw data[0], 4);
```

The same pattern applies to double `task::pool_free`, double `channel::free`,
and `arena::free`. `thread::join` now rejects both a second join and a stale
handle whose context slot has been reused, because handles carry a per-slot
generation checked before joining. Spawn publishes the generation and active
bit atomically, and join claims the context with a compare-exchange, so a stale
join racing with slot reuse is rejected too. The other assembly often guards against null and
negative descriptors, but it cannot detect a reused descriptor or a second
free.

Performant fix: owning wrapper types with `Drop`. The language already emits
deterministic destructor calls and supports move-only named-field types:

```protea
use std::net;

type Socket { fd: i64 }

class Socket: Drop {
    fn drop(self: &mut Self) {
        net::close(self.fd);
    }
}
```

A `Socket` value cannot be copied, is closed exactly once at scope exit, and
adds no reference count. Methods that need the descriptor take `&Socket` or
`&mut Socket`. The raw `net::*` functions can then become internal, like
`os_native`, or be marked `@unsafe`.

The same treatment applies to `Arena`, `TaskPool`, `Sender`, and `Receiver`.
It is a type-system change, not a run-time check.

## SA-5: manual pointer scans in `std::json` (open)

`stdlib/std/json/json.p` intentionally indexes raw input after manual checks. The
small helper `byte_at` performs the complete `index < 0 || index >= length`
test, but the hot loops (`scan_string`, `scan_number`, `scan_object`,
`scan_array`, and the path accessors) index `source[cursor]` directly after
checking `cursor < length` at the loop head. The optimized accessors also
compare raw key bytes.

No specific out-of-bounds path was found in this review, but this is the
highest-risk code to change: a single missed check in a future optimization
becomes an arbitrary read. The release path must keep the manual checks; do
not replace them with a helper call in the hot loop.

Mitigation: add a differential/property test that feeds random byte strings,
truncated valid documents, and mutations of valid documents to `json::valid`
and compares the result with Python's `json` parser. A guard-page allocation
around the input would turn any missed bound into a fault instead of a silent
read. Keep the existing benchmark checksum to detect performance regressions.

## SA-6: `@uninit` HTTP buffers (mitigated, still fuzz)

`stdlib/std/http/http.p` uses `@uninit` for `buffers` and `body_buffers` at lines
156, 756, 1175, and 1180. The scans use `while scan + 3 < total`, so the
four-byte CRLF check stays inside the bytes reported by `recv`. Body copies
are bounded by `content_length <= MAX_BODY_BYTES` and by `body_counts` against
an 8192-byte row. The review did not find an uninitialized read on the current
paths.

This is still trusted code. Any new access to `buffers[slot][i]` must prove
`i < counts[slot]` (or `i < header_end`), and any access to
`body_buffers[slot][i]` must prove `i < body_counts[slot]` or
`i < content_length`. Add malformed-request fuzzing (short headers, split
CRLF, oversized chunk sizes, truncated bodies) before changing the scanning
logic.

## SA-7: immediate process exit (documented)

`std::process::exit` and `std::os::exit` terminate immediately. They do not run
`Drop`, flush `std::io` buffers, or run process-exit hooks. This is a resource
leak and can lose buffered output; it is not memory corruption. Prefer
returning an `error` from `main` or a normal function return when cleanup
matters. If immediate exit is required, flush first.

## SA-8: `String` invariant (open)

`String` is currently `i8[]`. `string::from_str` starts from a valid `&str`,
but `array::append_bytes` can append arbitrary bytes, and the resulting
`&str` view is not validated. Text APIs that assume UTF-8 can then observe
invalid sequences. This does not by itself read or write out of bounds, but it
violates the type's advertised invariant.

Performant fix: either make `String` a distinct nominal type that only exposes
validating constructors, or validate once when a `String` is converted to
`&str`. Validation is linear in the string length and happens at the boundary,
not on every byte access. The current alias should be documented as a byte
buffer, not as a guaranteed UTF-8 string.

## SA-9: raw pointers and imported assembly (mitigated)

The compiler inserts a null guard before raw-pointer dereference and raw
indexing, and rejects creating a safe reference from a raw dereference. It
does not prove that a non-null pointer is live, points to a sufficiently large
allocation, is aligned, or obeys aliasing rules. `&raw` can be used to bypass
the borrow checker, and imported assembly is trusted to honor its declared
signature. `README.md` and `docs/api-reference.md` already say this.

The zero-cost direction is an explicit unsafe context, as Rust does:

- Raw pointer dereference, raw indexing, and calls to `@unsafe` functions
  are allowed only inside a `@unsafe` function or an `unsafe { ... }` block.
- Safe code can still hold and compare raw pointers; it just cannot
  dereference them.
- Imported assembly declarations are marked `@unsafe` automatically.
- No run-time check is added; the boundary becomes visible in source review.

Implementado. `protea/sema.py` rechaza una desreferencia (`*pointer`) o una
indexación (`pointer[i]`) de un puntero crudo cuando ni la función que la
contiene está marcada `@unsafe` ni la operación vive dentro de un bloque
`unsafe { ... }`. El bloque otorga el permiso solo a su cuerpo, mantiene el
ámbito y la limpieza de un bloque normal, y el chequeo es puramente semántico:
el IR y el ensamblado de los programas ya válidos no cambian.

```protea
fn peek(pointer: *i64) -> bool { pointer != null }  // permitido

@unsafe
fn load(pointer: *i64) -> i64 { *pointer }           // límite explícito
```

Crear, guardar, pasar, comparar y comprobar contra `null` sigue siendo seguro:
la restricción alcanza solo a las operaciones que acceden a memoria. Las
funciones de los módulos fuente de la biblioteca estándar se consideran
trusted (`_trusted_uninit`) y no necesitan el atributo, igual que con
`@uninit`. Además, toda declaración externa escrita en código Protea
(`extern "C" fn ...;` o `use "x.asm" { fn ...; }`) se marca `unsafe`
automáticamente: el compilador no puede comprobar su cuerpo, así que cada
llamada exige un llamador `@unsafe`. Las funciones de los manifiestos
`.pmod.yaml` conservan su flag `unsafe` explícito (por defecto `false`),
porque son la superficie curada de la biblioteca estándar. El atributo no
aporta ninguna prueba de vida, alineación o aliasing.

Regression coverage:
`tests/test_compiler.py::test_raw_pointer_dereference_requires_unsafe_function`,
`test_raw_pointer_index_requires_unsafe_function`,
`test_raw_pointer_construction_stays_safe`, y
`tests/test_modules.py::test_imported_extern_call_requires_unsafe_caller`,
`test_imported_assembly_call_requires_unsafe_caller`,
`test_unsafe_caller_can_call_imported_assembly`. El resto de la suite usa
`@unsafe` en los ejemplos y benchmarks que acceden a memoria cruda o
llaman a ensamblado importado.

## Verification

The fixes are covered by the tests listed above. The full suite passes:
**708 tests OK** (`PYTHONPATH=.:tests python3 -m unittest discover -s tests`).
Neither fix changes generated code for existing safe programs: the
internal-module check runs during module expansion, and the `@uninit` check
runs during semantic analysis.

The JSON benchmark was rebuilt and run pinned to CPU 0:

```text
checksum 4,460,000
749 ms / 762 ms / 752 ms (median 752 ms)
```

The `benchmarks/json/RESULTS.md` reference is 751 ms, so the change is within
run-to-run noise. The HTTP benchmark was not rerun; its generated server code
is not touched by either compile-time check.

See [`unsafe.md`](unsafe.md) for the complete `@unsafe` boundary rules.

## Actualización 2026-12-15: préstamos de slices

El checker de préstamos ignoraba las vistas `&[T]`/`&mut [T]`: un slice
obtenido con `values[0:2]` o `as_mut_slice(&mut values)` no impedía hacer
`push()` (que puede reasignar el buffer) ni `free()` antes del último uso del
slice, permitiendo un use-after-free en código sin `@unsafe`:

```protea
use std::array;
fn main() {
    var values: u8[] = array::new<u8>(1);
    let view = as_slice(&values);
    values.push(2);      // reasigna; `view` quedaría colgante
    let first = view[0];
    values.free();
}
```

`protea/sema.py` registra ahora toda variable de tipo slice como un préstamo
del mismo lugar raíz que su array o slice de origen, con mutabilidad heredada
de `as_mut_slice` y análisis de última utilización existente. El rechazo es
puramente estático: no añade comprobaciones ni código generado. Las regresiones
están en
`tests/test_builtins.py::BuiltinCompileTests::test_slices_borrow_their_owner_until_last_use`.
Los punteros crudos, `std::arena`, el ensamblado importado y los módulos
internos de la librería estándar siguen siendo las fronteras de confianza
documentadas; no son memoria segura demostrada.
