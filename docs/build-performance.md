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
   finales (unos 2 s).
2. Codegen por función en paralelo (requiere separar el estado compartido del
   `Compiler`).
3. Combinar los walks repetidos de `allocation.py` (`collect_vars`,
   `inspect_function`, `collect_struct_temps`, ...) en una sola pasada.
