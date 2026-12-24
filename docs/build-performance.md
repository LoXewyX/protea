# Rendimiento de compilación y del código generado

Fecha: 2026-12-14. Medido sobre `examples/orb_drift` en la misma máquina, sin
carga ajena. Los tiempos de build son de reloj de pared e incluyen el ensamblado
y el enlazado; los de `check` sólo el front-end. No se usó `perf stat`.

## Cuello de botella principal: cada módulo se compilaba una vez por namespace

`expand_protea_modules` guarda los módulos por `(ruta, namespace)`. Como cada
importador abre un namespace distinto, un módulo compartido se compilaba varias
veces. El caso visible era `stdlib/game/audio/chiptune.p`: se cargaba como
`audio::game::chiptune` desde el motor y como `music::chiptune` desde el
proyecto. Además de duplicar trabajo, cada copia tenía sus propios globals: el
registro de partituras escribía en una y el hilo de audio leía otra, así que la
música sonaba en silencio.

El arreglo está en `protea/modules.py`: el primer importador fija el namespace
del archivo (`module_namespaces`) y los siguientes reciben sus exports ya
compilados. Las búsquedas de constantes/globales/tipos usan
`module_cache_key`, que resuelve siempre al namespace canónico.

| Comprobación | Antes | Después |
|---|---|---|
| `protea.py check` de `orb_drift` | 18,0 s | 5,9 s |
| `protea.py build --force` (dev) | 32,1 s | 16,0 s |
| `protea.py build --release --force` | 60,0 s | 27,5 s |

El build incremental (sin `--force`) sigue siendo instantáneo cuando no cambian
las entradas: no hay que recompilar para cargar una partida.

## Optimizaciones aplicadas después

| Cambio | Efecto medido |
|---|---|
| Planificador XMM: contar llamadas del cuerpo una vez por plan, no una por local candidato (`xmm.py`) | elimina un recorrido O(locales × cuerpo) por bucle |
| Caché de `_count_calls_in` por subárbol mientras dura un plan (`support.py`) | comparte el conteo entre statements anidados |
| `fold_dead_copy_xor`: dividir cada línea del assembly una vez, no hasta tres veces por ventana (`assembly.py`) | 2,2 s → 1,5 s bajo perfil |
| Checks exactos de tipo (`type(x) is dict`) en los walkers genéricos más calientes de `optimizer.py`, `allocation.py` y `xmm.py` | 9,3 s de `isinstance` bajo perfil, repartidos entre muchos pases |

## Perfil actual del front-end (cProfile, ~61 s bajo perfil)

| Coste | Qué lo produce |
|---|---|
| `isinstance` (~49 M llamadas) | recorridos recursivos del AST en optimizador, allocation y semántica |
| `select.poll` (~4,4 s) | espera de los subprocesos de ensamblado/enlazado |
| `optimizer.py` walks | análisis de rangos, LICM y reasignaciones |
| `allocation.py` / `xmm.py` walks | planificación de registros y homes XMM |
| `waitpid` (~0,7 s) | lanzamiento de nasm/ld |

No hay un único hotspot: el front-end es una secuencia de pases que recorren el
mismo AST. Lo que quedó pendiente, por orden de rentabilidad:

1. **Walkers compartidos con memoización por identidad de nodo.** Varios pases
   (LICM, rangos, asignaciones, homes XMM) recorren subárboles solapados. Un
   helper común con caché por nodo mientras el AST no se mute quitaría la mayor
   parte de los `isinstance` restantes, pero exige auditar qué pases anotan el
   AST y en qué orden.
2. **Codegen por función en paralelo.** `multiprocessing` sólo es viable si se
   separa el estado compartido del compilador (símbolos, tablas de tipos,
   string pool). Con el GIL, hilos no ayudan; paralelizar el ensamblado
   (nasm/ld) es más sencillo pero sólo ahorra el `poll`/`waitpid`, no el
   front-end.
3. **Caché en disco del assembly generado por módulo.** Requiere una clave
   estable de configuración, tipos y dependencias; hoy el caché de AST en
   memoria ya evita el reparseo dentro de una compilación.
4. **Codegen de `match` con rangos** (two `cmp` per range) es una ineficiencia
   de runtime, no de build; ver `benchmarks/range_match/RESULTS.md`.
   **Hecho 2026-12-20:** las bandas contiguas y ordenadas se bajan a una
   comparación por banda; el benchmark ya trae columnas de C y Rust. La misma
   ronda quitó el `jmp` de cada brazo a la etiqueta de retorno compartida (un
   `jmp` a un `ret` pelado es ese `ret`), actualiza los locales `u64` en sitio,
   hoistea las dos constantes anchas del bucle LCG y usa `imul` de tres
   operandos: `match` 20 → 17 ns y el bucle de llamada al nivel de C (2-3 ns).

## Limpiezas aplicadas en `orb_drift`

- `try_reroll` unifica el clic y la tecla R; no hay dos copias de la secuencia
  «decrementar, barajar, sonido».
- Se eliminaron las asignaciones muertas de `open_chest` (`card_choice` se
  sobrescribía con `roll_offer`).
- `draw_card_choices` lee `w.card_choice[row]` una vez por carta.
- `spawn_wave` calcula `wave_count(w.wave)` una vez.
- El menú calcula los tres anchos una vez, no dos veces por botón enfocado.
- `card_rarity`, `card_cost_kind`, `card_cost_amount`, `card_is_weapon`,
  `card_accent` y la etiqueta de FPS usan `match` en lugar de cadenas de `if`.
  Son código frío, así que aquí manda la legibilidad; en las bandas calientes se
  mantiene la cadena de `<` según el benchmark.
- El códice y la sala comparten helpers pequeños (`draw_codex_panel`,
  `draw_codex_card`, `draw_door`) para que el layout no repita coordenadas.
- No hay funciones ni locales duplicados en `src/` (comprobado con un escaneo de
  nombres).

## Actualización 2026-12-15: más reducción de build y syscalls

Medido de nuevo sobre `examples/orb_drift`, sin carga ajena y con el
acelerador Rust (`protea_accel`) compilado:

| Comprobación | Antes (2026-12-14) | Después |
|---|---|---|
| `protea.py check` | 6,5 s | 5,4 s |
| `protea.py build --force` (dev) | 19,1 s | 17,1 s |
| `protea.py build --release --force` | 33,2 s | 23,8 s |
| build incremental sin cambios | ~0,2 s | 0,26 s |

Cambios medidos:

- `optimizer.py`: comparación estructural sin `repr`/copia intermedia,
  recorridos iterativos de escrituras LICM y escaneo combinado de signos;
  el `eliminate_dead_stores` nativo ya no llama a Python para comparar
  listas de statements.
- Acelerador Rust: nuevos `licm_loop_writes` y
  `reassigned_to_unknown_sign`, y comparación estructural nativa para el
  punto fijo del optimizador. El assembly generado de `orb_drift` es idéntico
  byte a byte al de antes de estos cambios.
- `driver.py`: el objeto del programa generado y los imports sin caché se
  ensamblan en paralelo (`PROTEA_ASM_JOBS`, por defecto hasta 8); los objetos
  de imports se siguen cacheando por contenido en `.protea-cache/objects`.
- `codegen/assembly.py`: se reutiliza un único pool de procesos del peephole
  entre las pasadas del punto fijo y entre compilaciones del mismo proceso.
- `codegen/assembly.py`: el recorte de instrucciones inalcanzables ya no
  elimina directivas `global`/`extern` que pertenecen a la función siguiente
  (afectaba a helpers emitidos tras un `ret`, como `__protea_f16_to_f32`).
- Se eliminaron helpers privados sin referencias (`_nasm_declared_symbols`,
  `_is_register_update_tree`, `_replace_sum_base`,
  `_match_induction_affine_expression`, `_peek_type_repr_c`, `_read_names`).

Para el runtime de display, `wayland::attach_and_commit` concatena ahora
`attach` + `damage` + `commit` en un único paquete de 52 bytes enviado con un
solo `sendto`, en lugar de tres syscalls por fotograma.

## Actualización 2026-12-15: recorridos de AST en Rust

Perfilado con `cProfile` sobre `examples/orb_drift` (`build --force`, dev):
antes de estos cambios el build tardaba 16,1 s de reloj y el perfil mostraba
más de 42 millones de llamadas a `isinstance` y decenas de recorridos
recursivos completos del AST (`xmm.py`, `allocation.py`, `pressure.py`,
`sema.py`, `parser.py`).

Cambios:

- Nuevo módulo nativo `rust/protea_accel/src/ast.rs` expuesto vía
  `protea/accel.py`. Los pases Python lo usan cuando está disponible y
  mantienen su implementación pura como fallback:
  `ast_var_counts`, `ast_names`, `ast_updated_var_names`, `ast_call_count`,
  `ast_contains_call`, `xmm_f64_loops_allowed`,
  `ast_nonintrinsic_call_count`, `ast_nested_call_staging_pressure`,
  `ast_call_end_positions`, `ast_written_names`,
  `ast_find_range_call_args`, `ast_find_slice_literal_nodes`,
  `ast_address_taken_by_block`, `ast_address_taken_names` y
  `ast_fill_locations`.
- Integrados en `codegen/xmm.py`, `codegen/allocation.py`,
  `codegen/support.py`, `codegen/pressure.py`, `sema.py` y `parser.py`.
  `_xmm_home_stats` ahora obtiene nombres y conteos de usos en una sola
  pasada nativa por subárbol, y `collect_range_call_temps` /
  `collect_slice_literal_temps` reciben directamente los nodos candidatos ya
  localizados.

Resultado medido en la misma máquina:

| Medición | Antes | Después |
|---|---|---|
| `protea.py build --force` (dev, reloj de pared) | 16,13 s | 14,01 s |
| Perfil `cProfile` del mismo build | 58,36 s | 50,89 s (primera tanda; la segunda reduce aún más los walks de allocation/support) |
| Suite `test_builtins + test_compiler + test_modules + test_cli` | 866 tests | 867 tests, 511 subtests, todo en verde |

El assembly generado de `orb_drift` y la suite completa se verificaron tras
los cambios; los helpers nativos respetan las mismas reglas semánticas que sus
fallbacks Python.

## Actualización 2026-12-17: check más barato y peephole con caché

Medido sobre `examples/orb_drift` en la misma máquina, con el acelerador Rust
compilado y sin carga ajena:

| Comprobación | Antes | Después |
|---|---|---|
| `protea.py check --force` | 6,5 s | 4,2 s |
| `protea.py build --force` (dev) | 19,0 s | 16,0 s |

Cambios:

- `driver.py`: `check` ya no ejecuta el optimizador cuando no se pidió el IR
  (`--dump-ir` sigue optimizando). El resultado del optimizador no se usaba y
  costaba cerca de un tercio del `check`.
- Walkers calientes de `sema.py`, `modules.py`, `optimizer.py`, `parser.py`,
  `ir.py`, `typesys.py` y `codegen/*.py`: las comprobaciones exactas
  `isinstance(x, dict | list | tuple)` se cambiaron por `type(x) is ...`,
  manteniendo el mismo comportamiento sobre los nodos del AST/IR.
- `codegen/assembly.py`: `_split_assembly` y `_gpr_tokens` tienen caché más
  grande, `_line_registers` memoiza el análisis de registros por línea y
  `fold_dead_copy_xor` se ejecuta por fragmento de función dentro del pool de
  peephole. La salida del peephole es idéntica a la ruta serie.

Pendiente, por orden de rentabilidad:

1. Punto fijo del peephole por fragmento: hoy se llama 4 veces sobre todo el
   ensamblado; saltar los fragmentos que ya no cambian ahorraría las pasadas
   finales (unos 2 s). **Hecho 2026-12-19:** cada fragmento recuerda su
   resultado por contenido (y por los conteos de slots que él mismo nombra),
   y el pegado final de colas se memoiza; ver la actualización de abajo.
2. Portar `_peephole_chunk` al acelerador Rust, en una llamada por lote de
   fragmentos. **Hecho 2026-12-20:** ver la actualización de abajo.
3. Codegen por función en paralelo (requiere separar el estado compartido del
   `Compiler`).
4. Combinar los walks repetidos de `allocation.py` (`collect_vars`,
   `inspect_function`, `collect_struct_temps`, ...) en una sola pasada.

## Actualización 2026-12-19: el peephole recuerda cada fragmento

`compiler.py` repite `peephole_assembly` hasta que el texto deja de cambiar.
En `orb_drift` hacen falta cuatro pasadas, y las pasadas 3 y 4 reescribían los
611 fragmentos para producir casi el mismo texto: la 3 solo cambiaba 3,5 KB.

Ahora `peephole_assembly` guarda, por fragmento y por contenido:

- el resultado de `fold_dead_copy_xor` (clave: el texto del fragmento);
- el resultado de `_peephole_chunk` (clave: el texto del fragmento más los
  conteos de slots de frame que ese fragmento nombra, que es lo único que lee
  del recuento global);
- los últimos cuatro resultados de `_fuse_tail_loop_backedges`.

Las cachés están acotadas (4096 fragmentos, 4 fusiones) y se vacían en vez de
crecer, y el pool de procesos sigue recibiendo solo los fragmentos pendientes.
Medido en el mismo proceso sobre el mismo ensamblado de `orb_drift` (611
fragmentos, 3,4 MB), tres pasadas alternas de cada versión:

| Punto fijo del peephole | Antes | Después |
|---|---|---|
| 4 pasadas | 3,55-3,96 s (mediana 3,66) | 2,71-2,85 s (mediana 2,79) |

El ensamblado resultante es idéntico byte a byte. La compilación completa
`build --force` pasó de 20,1 s a 18,7 s en ejecuciones sueltas, que está dentro
de la dispersión de esta máquina; solo el punto fijo del peephole es una medida
repetida. Prueba: `test_peephole_chunk_cache_reproduces_the_fresh_result`.

## Actualización 2026-12-20: el peephole vive en Rust

`_peephole_chunk` era la función más costosa del peephole: 940 líneas de
patrones locales sobre un ensamblado que ya estaba partido en fragmentos
independientes. Es una función pura del texto del fragmento (más los conteos
de slots de frame), así que ahora está portada a Rust en
`rust/protea_accel/src/peephole.rs`, junto con las ayudas que usa:
`_split_assembly`, `_instruction_registers`, `_live_after_lines`,
`_rax_dead_after`, `_register_live_after` y `_flags_replaced_before_read`.

`peephole_assembly` ya no necesita el pool de procesos para reescribir: manda
en una sola llamada todos los fragmentos pendientes a `peephole_chunks`, que
reparte los fragmentos con rayon. Si la extensión no está disponible, la ruta
Python (con su pool) sigue siendo el respaldo.

Medido en el mismo proceso sobre el mismo ensamblado de `orb_drift` (611
fragmentos, 3,4 MB), tres pasadas alternas de cada versión:

| Punto fijo del peephole | Pool de procesos | Rust |
|---|---|---|
| 4 pasadas | 2,66-2,71 s (mediana 2,68) | 1,32-1,45 s (mediana 1,33) |

El ensamblado resultante es idéntico byte a byte: los 611 fragmentos coinciden
en la primera pasada, y una `build --force` completa reprodujo 1401
reescrituras de fragmento en sus cuatro pasadas sin una sola diferencia.
Prueba: `test_native_peephole_chunk_matches_the_python_reference`.

## Actualización 2026-12-20: el peephole reenvía `store`s y termina en el destino

Dos reglas nuevas en `_peephole_chunk` (y en su gemelo `peephole.rs`) alargan el
mismo pase, así que el coste por fragmento es unas pocas comparaciones más:

1. `mov <slot>, R` seguido de `mov D, <slot>` se convierte en `mov D, R`, y el
   `store` se cae cuando ese slot no tiene otro lector en el fragmento. La
   ventana se corta en la primera rama, etiqueta o `call`, y en cuanto una línea
   escribe `R` o toca el slot.
2. `mov R, S` / operaciones sobre `R` / `mov D, R` pasa a hacer las operaciones
   sobre `D`: el registro construido tiene que morir justo después de la copia
   (un `call` mata los volátiles del llamante), `D` no puede aparecer antes de
   recibir el valor y ninguna mención de la familia puede usar otro alias
   (`al`, `eax`), porque el rename sólo sustituye tokens de 64 bits.

Cómo comprobar que no se desvía del motor nativo: el ensamblado de
`benchmarks/range_match` sale idéntico por las dos rutas
(`diff` de `--emit-asm` con y sin `protea_accel.so`). Las reglas también bajaron
tres instrucciones del bucle caliente del benchmark (16 → 13) y el total de
instrucciones del programa un 10 %; los ciclos, en cambio, dependen del lugar
donde cae el bucle, y por eso `loops.py` lo alinea a 64 bytes (medido: 2,30 G a
16, 2,37 G a 32 y 2,24 G a 64 para el mismo cuerpo). Detalle en
`benchmarks/range_match/RESULTS.md`.

## Actualización 2026-12-24: menos copias, recorridos y búsquedas repetidas

Medido sobre `examples/orb_drift` en la misma máquina, con el acelerador Rust
compilado y sin carga ajena:

| Comprobación | Antes | Después | Mejora |
|---|---|---|---|
| `protea.py check --force` | 5,43 s | 4,11-4,18 s | ~24 % menos |
| `protea.py build --force` (dev) | 18,99 s | 16,69 s | ~12 % menos |

Cambios:

- `modules.py`: se eliminó la caché de AST parseado que copiaba cada módulo con
  `deepcopy` y nunca se reutilizaba, porque el namespace canónico ya carga cada
  archivo una sola vez. Las comprobaciones de módulos estándar ya no recorren
  toda la librería para construir sugerencias cuando sólo preguntan si existe;
  las resoluciones de manifiestos y las comprobaciones de módulos locales se
  memoizan. Además, `prune_unused_module_declarations` guarda las referencias
  de cada función y deja de recorrer todas las referencias en cada paso.
- `ast.rs`: `ast_clone` copia árboles AST en Rust (con respaldo `deepcopy` para
  hojas de tipo personalizadas) y se usa en `modules.py`, `sema.py`,
  `optimizer.py` e `ir.py`. Copiar un AST es unas 5 veces más rápido que
  `copy.deepcopy`.
- `sema.py`: `_collect_raw_type_names` y `_check_unused_declarations` usan un
  escáner nativo de referencias de tipo; se quitó el segundo recorrido
  redundante de `_check_unused_declarations`.
- `allocation.py`: seis recorridos por función pasan a Rust: intervalos de vida
  de variables, constantes de bucle, objetivos de bucles con llamadas, arrays
  dinámicos marcados, brazos de `match` y llamadas de display. El codegen deja
  de hacer esos recorridos recursivos en Python.
- `modules.py` usa un conjunto de referencias nativo para decidir qué
  declaraciones importadas se conservan.

La suite completa pasa: 1 514 tests, 2 omitidos, 678 subtests.
