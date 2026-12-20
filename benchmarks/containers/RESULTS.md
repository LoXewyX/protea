# Container comparison: Protea, Rust and C

One workload, three languages, the same four phases on the same keys
(`k0`..`kN-1`, formatted into a reused buffer so the formatting cost is
identical and included in every row): insert every key, read every key back,
overwrite every key, remove every key. `checksum` accumulates the values read
and the members removed, and it matches across the three programs for every
size, so the workloads really are the same:

| Phase set | N = 1 000 | N = 5 000 | N = 10 000 | N = 50 000 |
|---|---:|---:|---:|---:|
| hash maps | 1 001 000 000 | - | 25 002 500 000 | 125 002 500 000 |
| JSON text maps | 10 010 000 | 25 005 000 | - | - |

Every number is ns per operation (phase total divided by N x rounds), median
of five interleaved runs, `taskset -c 0`, Protea `-O2`, C `cc -O2`, Rust
`rustc -O`. Rounds: 1 000 members 2 000, 10 000 members 500, 50 000 members
100 for the hash maps; the JSON text maps use 20 rounds at 1 000 members and
2 rounds at 5 000. Each program prints its own checksum line; the three must
agree before the numbers can be compared.

## Hash maps

| Implementation | N | insert | lookup | update | remove |
|---|---:|---:|---:|---:|---:|
| `std::hashmap` (Protea) | 1 000 | 62 | 39 | 58 | 38 |
| `std::hashmap` (Protea) | 10 000 | 74 | 50 | 68 | 50 |
| `std::hashmap` (Protea) | 50 000 | 72 | 51 | 68 | 51 |
| C open addressing + FNV-1a | 1 000 | 44 | 26 | 29 | 44 |
| C open addressing + FNV-1a | 10 000 | 61 | 43 | 45 | 61 |
| C open addressing + FNV-1a | 50 000 | 61 | 45 | 49 | 65 |
| Rust `HashMap` + FNV-1a | 1 000 | 56 | 28 | 26 | 52 |
| Rust `HashMap` + FNV-1a | 10 000 | 65 | 36 | 35 | 67 |
| Rust `HashMap` + FNV-1a | 50 000 | 81 | 50 | 50 | 90 |
| Rust `HashMap` + SipHash-1-3 | 1 000 | 63 | 63 | 62 | 81 |
| Rust `HashMap` + SipHash-1-3 | 10 000 | 71 | 72 | 71 | 92 |
| Rust `HashMap` + SipHash-1-3 | 50 000 | 88 | 95 | 95 | 118 |

A measured dead end on the probe loop: `key_equals` asked for `key.byte_len()`
on every probe, a call, so the length was hoisted into `find` and passed in as a
fifth parameter. It made the row slower, not faster (1 000 members, ns per
lookup: 57-61 before, 60-64 after, three interleaved runs), because the extra
parameter costs a frame slot in `key_equals` and in `find` while the byte length
of a two-to-five byte key was never the bottleneck. Reverted. The remaining gap
to C on this row is the call chain (`get` -> `find` -> `key_equals`, each with
its own prologue) and the per-lookup `hash_string` call; closing it needs the
inliner to accept reference-argument leaf helpers, not another micro-edit here.

The three hash maps are the same design at heart: open addressing with owned
key copies. The C one is the control for `std::hashmap` (linear probing, a 3/4
load factor, FNV-1a, one slot per member) and Rust's is the standard library's
SwissTable, measured twice so the hash function does not get blamed for the
table. Rust and C both allocate a copy of the key on insert, as `std::hashmap`
copies it into its arena, so all three pay for owned keys.

Key formatting is not free and is not the same in the three languages, which is
why it is measured on its own:

| Format `k<i>` into a reused buffer | N = 1 000 | N = 10 000 | N = 50 000 |
|---|---:|---:|---:|
| Protea (`append_str` + `append_i64`) | 20 | 18 | 19 |
| C (manual digits) | 10 | 12 | 15 |
| Rust (manual digits, `String::push`) | 10 | 15 | 18 |

Subtracting that baseline from the rows above isolates the table: at 50 000
members a lookup costs **~101 ns in Protea and ~30 ns in C and in Rust with the
same hash**, so `std::hashmap` is about 3.4x the C table for a hit. The gap is
inside one operation -- the FNV loop in `stdlib/std/hashmap/hashmap.p` runs a
per-byte `if byte < 0 { byte += 256 }` sign fixup (C casts to `unsigned char`)
and the slot-region helpers recompute their base pointers on every probe -- but
that is code reading, not a measurement, and it is the next thing to attack.
Against Rust's default hasher the table itself is slower (SipHash-1-3 costs
~45 ns more per lookup than FNV at 50 000 members): 101-131 ns against 50-95 ns.

## 2026-12-19: assembly probe hot path

`std::hashmap` now performs the hash, key comparison and open-addressing probe
in `stdlib/std/hashmap/hashmap.asm`. The lookup helpers avoid the per-call
`hash_string`/`key_equals` frames and keep the slot loop in registers; the
source path, layout, growth and fallback semantics are unchanged.

Interleaved A/B on the same host (`taskset -c 0`, `-O2`, median of three runs,
ns per operation), old binary against the new one:

| `std::hashmap` | N | insert | lookup | update | remove |
|---|---:|---:|---:|---:|---:|
| before | 1 000 | 68 | 63 | 64 | 65 |
| after | 1 000 | 59 | 47 | 54 | 48 |
| before | 10 000 | 82 | 78 | 79 | 79 |
| after | 10 000 | 74 | 61 | 68 | 62 |
| before | 50 000 | 77 | 77 | 75 | 77 |
| after | 50 000 | 73 | 65 | 70 | 67 |

Checksums are identical. The improvement is mostly in lookup/remove (about
17-26%) and update (about 10-16%); insert still pays the growth check and key
copy on the source path.

## JSON text maps

`std::map` is still a canonical JSON object -- `as_str`, `ToJson` and the
`*_at` readers all see the same compact text -- but it now keeps a persistent
open-addressing index over the top-level members. Hash buckets point into a
compact, insertion-ordered entry array; each entry stores one absolute member
offset, the key length, and the value's delta and length. Insert and lookup are
O(1) expected. Update and removal still move the text tail, but they no longer
rescan the document, and offsets are maintained with a global base delta plus
compensation of only the cheaper side, so removing the first member does not
walk every entry. The index is rebuilt from the text only when a wholesale
assignment replaces it.

C has no standard equivalent, so `benchmark.c` implements the same
representation -- one growable buffer holding `{"k0":0,"k1":1,...}` with a
linear member scan, an in-place value replacement and a `memmove` removal --
without the validation pass. `benchmark.rs` has the same `TextMap` over a
`Vec<u8>`. C and Rust only look at keys; `std::map` also proves that a mutated
document is still valid JSON, and it maintains the index described above.

| Implementation | N | insert | lookup | update | remove |
|---|---:|---:|---:|---:|---:|
| `std::map` (Protea, indexed) | 1 000 | 1 493 | 186 | 349 | 259 |
| `std::map` (Protea, indexed) | 5 000 | 1 370 | 252 | 409 | 309 |
| C JSON text map, no validation | 1 000 | 7 456 | 7 189 | 6 949 | 140 |
| C JSON text map, no validation | 5 000 | 33 619 | 33 375 | 31 857 | 862 |
| Rust `TextMap`, no validation | 1 000 | 7 543 | 7 703 | 7 551 | 501 |
| Rust `TextMap`, no validation | 5 000 | 35 392 | 36 493 | 34 560 | 2 634 |

At 1 000 members `std::map` inserts **5.0x faster** than C and 5.1x faster than
Rust, looks up **39x** faster, and updates **20x** faster. At 5 000 the factors
are 25x, 132x and 78x. Removal is lazy: `remove` unlinks the member's index
entry and zeroes the member and its separator comma, leaving every other
offset untouched, so it copies no tail. A raw NUL cannot appear in valid JSON;
the next read that needs the document (for example `as_str`, `get_raw`,
`keys_json` or `json::*`) compacts the holes in one pass and schedules an index
rebuild. `std::map` therefore removes in 259 ns at 1 000 members and 309 ns at
5 000: 1.9x slower than C's 140 ns at 1 000, but 2.8x faster than C's 862 ns
at 5 000, and 1.9x/8.5x faster than Rust's 501/2 634 ns. The old tail copy is
gone from the removal path; AVX2 and ERMS in `string::bytes_move` still serve
replacements and other copies, and ERMS is deliberately skipped on overlapping
ranges. Holes consume capacity until a read or a later `set` compacts them. The
ordered Rust `BTreeMap` and the hash maps are still faster on some phases,
which is why `std::hashmap` exists.

For an ordered container that is not a JSON document, Rust's `BTreeMap` with
the same owned keys and the same workload:

| Implementation | N | insert | lookup | update | remove |
|---|---:|---:|---:|---:|---:|
| Rust `BTreeMap<String, i64>` | 1 000 | 332 | 173 | 168 | 128 |
| Rust `BTreeMap<String, i64>` | 10 000 | 385 | 190 | 184 | 138 |
| Rust `BTreeMap<String, i64>` | 50 000 | 416 | 214 | 206 | 170 |

`BTreeMap` keeps keys sorted, so it pays per-level comparisons instead of a
hash. The lesson is the one `std::hashmap` exists for: use `std::map` when the
map must be a JSON document, a hash table when the map is an index, and a
`BTreeMap` when the keys must stay in order.

## Reproduce

```
./proteac.py benchmarks/containers/benchmark.p -O2 -o /tmp/containers_p
cc -O2 -o /tmp/containers_c benchmarks/containers/benchmark.c
rustc -O -o /tmp/containers_rs benchmarks/containers/benchmark.rs
for run in 1 2 3 4 5; do
  taskset -c 0 /tmp/containers_p
  taskset -c 0 /tmp/containers_c
  taskset -c 0 /tmp/containers_rs
done
```

Each program prints one line per container and size, then a `checksum` line
that must match across the three. The first run of a build is slower (CPU
frequency ramp), which is why the table takes the median of five interleaved
runs rather than the best run.

## 2026-12-10: hot-path pass on `std::hashmap`

The tables above were recorded on an earlier host, so their absolute values are
not comparable with the numbers below. This section only records the effect of
one change, measured on the current tree with the same commands and a pinned
core (`taskset -c 2`, `-O2`, median of three to five runs). Every run still
printed the same checksum (`1001000000`, `25002500000`, `125002500000`).

The probe path stopped calling helpers that return one field, folded the
`0`/`-1` sentinel fixup into `find`/`set`, declared `hash_string` and
`key_equals` `@nonnull`, and compares/stores a short key through a byte view of
its slot word instead of extracting each byte with a variable shift (the
generated compare loop drops from ~26 to ~10 instructions per byte; see the
`perf/stdlib` entry in `CHANGELOG.md`).

| Implementation | N | insert | lookup | update | remove |
|---|---:|---:|---:|---:|---:|
| `std::hashmap`, before | 1 000 | 65 | 67 | 66 | 67 |
| `std::hashmap`, after | 1 000 | 62 | 58 | 58 | 58 |
| `std::hashmap`, before | 10 000 | 79 | 82 | 81 | 81 |
| `std::hashmap`, after | 10 000 | 76 | 72 | 72 | 72 |
| `std::hashmap`, before | 50 000 | 81 | 84 | 83 | 85 |
| `std::hashmap`, after | 50 000 | 78 | 74 | 75 | 74 |

A warm-table probe with a prebuilt key and no formatting fell from 54 ns to
45 ns per lookup (5 M probes: ~2.90 G -> ~2.35 G instructions). What remains
is not in the table code: the Protea lookup executes about 470 instructions
where the C table executes about 40, because the inliner rejects
reference-argument helpers (`hash_string`, `key_equals`, `find`) and the probe
loop reloads its frame slots. Closing that gap needs statement-level inlining,
not another micro-optimisation of this file.

Short keys are now compared through a byte view of the slot word, four bytes
per trip. The first version wrote `(packed as *u32)[position / 4]` and exposed a
codegen bug: the base pointer was staged in R10 and the division lowering
clobbered it. `gen_addr` now stages the base on the stack when the index
subtree contains `/`, `%`, a shift or a call; the benchmark is the regression
case, and `test_pointer_subscript_with_division_keeps_its_base` pins it.

## 2026-12-19: reference-parameter `inline fn` helpers

The note above said closing the gap needed an inliner that accepts
reference-argument leaf helpers. It now does (`docs/codegen-audit.md`, 14): an
explicit `inline fn` with a `&T`/`&mut T`/`&str` parameter and a scalar result
expands to one expression of pure loads (field reads, subscripts) and
arithmetic. `std::map` was the container that could use it, because its
`entry_*`/`bucket_word` getters are exactly that shape.

Same source, two compiler revisions of the same tree, pinned to one core, three
alternating runs (`-O2`), `std::map` with 5 000 members, ns per operation
(median of three); every `checksum` line is unchanged:

| `std::map` | before | after |
|---|---:|---:|
| insert | 1 208 | 1 183 |
| lookup | 144 | 127 |
| update | 391 | 310 |
| remove | 229 | 184 |

`std::hashmap` does not move (74-77 / 65-67 / 69-71 / 65-67 ns): its probe is
`find` in `.p` source, which is not declared `inline fn`, plus `key_equals` and
`hash_string` in `hashmap.asm`. Inlining `find` would need a cost model for a
loop body with stores, which this inliner does not have.

## Actualización 2026-12-20: por qué estas filas son las peores, y qué se arregló

Estas son las filas más desfavorables del proyecto: Protea paga 1,2x a 1,5x lo
de C en `insert`, `lookup` y `update`, y hasta 1,75x lo de Rust con FNV. Se
volvió a medir todo con el compilador de hoy (la tabla de arriba ya está
actualizada; las cifras anteriores, 114 ns de `insert` a 10 000 miembros, eran
de antes de que el inliner aceptara hojas con argumentos por referencia).

Medido con `perf stat` y parcheando el ensamblado a mano, la diferencia se
reparte así a 10 000 miembros:

| Parte | Coste | Qué es |
|---|---:|---|
| formateo de la clave (`clear` + `append_str` + `append_i64`) | 17 ns | entra en **todas** las filas |
| marco de `find` (pila y organización de argumentos) | 4 ns | `get_or` -> `find` -> `hashmap_find`: tres marcos por consulta |
| sonda (`hashmap_find`: 5 `push`/`pop`, FNV por bytes, `repe cmpsb`) | ~20 ns | el resto de la consulta |

Lo que se arregló en esta ronda:

`string_append_i64` (`stdlib/std/string/string.asm`) escribe **dos dígitos por
iteración** con una tabla de 100 pares y la magia exacta de 32 bits
(`0x51EB851F`, `shr edx, 5`), y sólo cae al bucle de un dígito con la magia de
64 bits cuando el valor no cabe en 32 bits (más de diez dígitos). Además no
guarda registros callee-saved: el constructor se queda en RDI. En el bucle
aislado baja las instrucciones un 16 % y en estas filas el formateo pasa de
21-24 a 18-20 ns (`dict`, que formatea dos claves por vuelta, de 48 a 37 ns).
En ciclos del bucle aislado la diferencia está dentro del ruido: ese bucle está
limitado por latencia y saltos, no por instrucciones.

Se probó también a quitar el booleano materializado de un `if` cuya
comparación no se puede nombrar en una instrucción (un cast de una carga, por
ejemplo): el ensamblado del bucle escalar de `hashset` pasaba de 13 a 10
instrucciones por byte, pero los ciclos no cambiaban y además rompía la regla
de paridad entre los dos ports del peephole (ver `docs/codegen-audit.md` §25).
Se revirtió.

Lo que quedaba y se cerró después de escribir lo anterior (medianas de tres
pasadas del binario final, `-O2`, 10 000 miembros, ns por operación):

| `std::hashmap`, 10 000 | antes | después |
|---|---:|---:|
| insert | 73 | 74 |
| lookup | 63 | 50 |
| update | 68 | 68 |
| remove | 62 | 50 |

`insert` y `update` no se mueven (su coste está en el crecimiento de la tabla y
en la copia de la clave, no en la sonda). `lookup` y `remove` bajan un 20 %,
y con `remove` en 50 ns la tabla supera a la de C (61-65 ns); `lookup` queda en
1,2x C y 1,4x Rust con FNV:

**La sonda no usa marcos.** `hashmap_find` guardaba cinco registros callee-saved
(diez `push`/`pop`) sólo porque `repe cmpsb` necesita RDI, RSI y RCX a la vez, y
el arranque de esa instrucción se paga en cada ranura candidata con claves de
dos a cinco bytes. Ahora vive entera en registros volátiles (RDI ranuras, RDX
máscara, RSI origen, R8 longitud, R9 hash, R10 ranura; RAX, RCX y R11 de
trabajo), compara de cuatro en cuatro bytes con base fija e índice en RAX, hace
la cola byte a byte, y acota la sonda comparando la ranura siguiente con la de
partida (`and rax, rdx; cmp r10, rax`) en vez de llevar un contador.

**Salto final con puntero.** `hashmap::find` era el envoltorio que quedaba:
`get_or` -> `find` -> `hashmap_find`, tres marcos por consulta. El generador de
código sólo hacía `ret f(...)` -> `jmp f` con argumentos escalares. Ahora acepta
punteros si no pueden apuntar al marco que se libera (parámetros y globales, no
`&local`), y `find` termina en `lea rsp, [rbp-16]; pop r12; pop rbx; leave; jmp
hashmap_find`. El resto del hueco de `lookup` son los `push` y los duplicados
del reparto de argumentos que hace `find` antes del salto.

Sigue sin cerrarse la mitad del hueco de ramas: cada consulta pasa por
`get_or` y `find` porque el inliner no acepta un cuerpo con bucles y tiendas.
