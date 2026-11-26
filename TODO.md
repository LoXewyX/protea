# TODO de madurez de Protea

Lista de trabajo para llevar a Protea de compilador experimental a lenguaje
usable y mantenible. Cada ítem debe cerrarse con su propia prueba y, cuando
aplique, con documentación en `docs/` y una entrada en `CHANGELOG.md`.

Convenciones:

- Un ítem = un cambio revisable. No mezclar refactor y feature.
- Marcar con fecha y enlace al commit/PR al completarlo.
- Un ítem solo está hecho si sus pruebas corren en CI.

## P0 — Contrato del lenguaje

- [x] `--version` en `proteac.py` y `protea.py` (2026-11-20).
- [ ] Especificación normativa en `docs/spec/`: gramática EBNF completa,
      semántica de tipos, modelo de memoria, reglas de `Drop`, ABI y formato
      de módulos. La especificación no puede depender de `parser.py`.
- [x] Política de compatibilidad y versionado semántico documentada en
      `docs/compatibility.md` (2026-11-24).
- [ ] Etiquetas `vX.Y.Z`, notas de release y artefactos publicados.
- [x] Decisión explícita y documentada sobre plataformas soportadas
      (hoy Linux x86-64) y qué implicaría portar a ARM64/macOS (2026-11-24).
- [ ] Información de depuración: line tables o DWARF mínimo, flag `-g`, y
      símbolos para que `gdb` muestre funciones y líneas.
- [x] `panic(mensaje)` con ubicación (archivo:línea) (2026-11-24).
      Backtrace mínimo sigue pendiente.
- [ ] Códigos de diagnóstico estables (`E0001`, ...): infraestructura `code`
      añadida a `ProteaError`; falta asignar códigos y warnings.
- [x] Formato de diagnóstico documentado en `docs/diagnostics.md` (texto y JSON) (2026-11-24).

## P0 — Modelo de datos

- [x] `std::fs` básico: `mkdir`, `create`, `remove`, `rmdir`, `rename`,
      `exists`, `is_file`, `is_dir`, `size`, `read_dir` (2026-11-20).
- [x] `std::map` como objeto JSON canónico: dinámico (`new` + `set_*`) y de
      capacidad fija (`new_static` + `try_set_*`), lectura directa desde
      `std::json`, valores anidados por path y claves en orden de inserción
      (2026-11-20).
- [x] `std::set` sobre las claves de un mapa: `add`, `has`, `remove`, `len`,
      `values_json`, `union`, `intersection`, `clear` y modo estático con
      `new_static` + `try_add` (2026-11-20).
- [ ] `String` nominal con validación UTF-8 en la frontera (cierra SA-8).
- [ ] Arrays dinámicos de structs, enums y strings.
- [ ] Genéricos de propósito general: funciones libres, implementaciones de
      interfaces y restricciones (`T: Trait`).
- [ ] Iteradores y adaptadores básicos (`map`, `filter`, `fold`, `take`).
- [ ] `Range<T>` como campo de tipo y en firmas `extern`.
- [ ] `error` con mensajes dinámicos (formateados en runtime).

## P1 — Tooling

- [ ] `protea fmt`: formateador canónico (hoy indentación por llaves + `--check`).
- [x] `protea test`: filtros por nombre, salida TAP y capa de CLI (2026-11-24).
- [ ] LSP mínimo: diagnósticos, hover, go-to-definition y autocompletado.
- [x] `protea doc`: extracción básica de doc comments y APIs públicas a Markdown (2026-11-24).
- [ ] `protea lint`: reglas configurables (el comando ya ejecuta `check`; falta
      convertir diagnósticos existentes en warnings configurables).
- [x] Volcado de símbolos y perfilador simple (`protea build --profile`) (2026-11-24).

## P1 — Paquetes y proyecto

- [ ] `[dependencies]` en `Protea.toml` con resolución semver y lockfile.
- [ ] `protea add`, `protea remove`, `protea update`.
- [ ] Vendor local y modo offline; registro/índice en una fase posterior.
- [x] `protea new --lib` / `protea init --lib` con `src/lib.p` + `src/main.p` (2026-11-24).
- [ ] Compilación incremental por módulo y caché en `target/`.
- [ ] Builds reproducibles (timestamps, orden de símbolos, rutas absolutas).

## P1 — Biblioteca estándar

- [x] `std::fs` básico (2026-11-20).
- [x] `std::fs` completo: metadatos de `stat`, symlinks, permisos, `read_link`,
      `copy`, `canonicalize` y recorrido recursivo (2026-11-21).
- [x] `std::random`: PRNG determinista con semilla y fuente de entropía (2026-11-21).
- [x] `std::regex`: motor lineal con límite de pasos.
- [x] `std::time`: sleep de alta resolución (`sleep`, `sleep_ms`, `sleep_us`,
      `sleep_ns`); parseo/formateo de fechas en `std::datetime` (2026-11-24).
- [x] `std::datetime`: formateo y parseo UTC, offsets (2026-11-21).
- [x] `std::unicode`: validación, iteración de code points y normalización.
- [x] `std::hash`: FNV, SHA-256 y comparación en tiempo constante (2026-11-21).
- [x] `std::log`: niveles, destino configurable y formato (2026-11-21).
- [x] `std::path`: join, normalize, basename, dirname, extensión (2026-11-21).
- [x] `std::process`: `spawn`, `wait`, `exec`, señales y códigos de salida (2026-11-21).
- [x] `std::net`: UDP (IPv4/IPv6) y `std::dns` con resolución DNS sobre UDP (2026-11-24).
- [ ] `std::json`: árbol de valores (`JsonValue`) además del acceso por path
      (bloqueado por arrays dinámicos de structs/enums).
- [x] Framework de tests en la propia biblioteca (`assert_eq`, informes): `std::test` con genéricos `assert_true`, `assert_false`, `assert_eq<T>`, `assert_ne<T>` (2026-11-24).

## P1 — Seguridad y semántica

- [ ] Cerrar SA-4: handles move-only con `Drop` para `net`, `thread`, `task`,
      `channel` y `arena` (sin doble close ni use-after-free).
- [ ] Cerrar SA-8: `String` nominal y validación UTF-8.
- [ ] Borrow checker path-sensitive, NLL completo y reborrowing.
- [ ] Cierre ordenado en `process::exit` o API explícita que ejecute `Drop`.
- [x] Globals mutables: semántica de sincronización documentada en `docs/globals.md` (2026-11-24).
- [ ] Closures que capturen variables locales.
- [x] `f128`: decisión documentada de no soportarlo (x86-64 sin hardware binary128; usar `f64` o biblioteca externa) (2026-11-24).
- [ ] Patrones anidados en `match` (la verificación de exhaustividad ya existe).
- [ ] Auditoría de seguridad repetible con checklist y fuzzing por superficie.

## P2 — Runtime, compilador y rendimiento

- [ ] Compilación separada real: objeto por módulo y enlace incremental.
- [ ] Scheduler M:N con `async`/`await` real, cancelación y concurrencia
      estructurada.
- [ ] Interop C completa: enlazar `.o`/`.a`, libc opcional, headers, callbacks
      y variádicos; dejar de exigir exportar todo a `.s`.
- [ ] SSA y asignación de registros por coloreo de grafos.
- [ ] Reducir transformaciones ad-hoc del optimizador y cubrirlas con tests
      diferenciales `-O0` vs `-O3` generados.
- [x] Fuzzer diferencial de codegen en el repo (`tests/fuzz_codegen.py`, 3 semillas
      en la suite y barrido manual de 120) (2026-11-26).
- [ ] Frontend más rápido o self-hosting; medir tiempo de compilación por KLOC.
- [ ] Soporte ARM64 con backend propio o vía LLVM.
- [ ] Instrumentación y perfilado integrados en el runtime.

## P2 — Ecosistema y proceso

- [ ] CI matrix: Ubuntu y macOS, Python 3.10–3.14, con NASM y binutils.
- [ ] `ruff` y `mypy` obligatorios en CI (la configuración de Ruff ya existe).
- [ ] Cobertura con umbral y fuzzing continuo (`json`, parser, `fs`, `http`).
- [x] Consolidar `CHANGELOG.md`: una sola sección `[Unreleased]` (2026-11-24).
- [ ] Automatización de releases y changelog por versión (proceso manual documentado en `docs/release-process.md`).
- [ ] Sitio web, tutorial progresivo y libro del lenguaje.
- [x] `CONTRIBUTING.md` con flujo de contribución y estilo (2026-11-24).

## P2 — Codegen y rendimiento (ataques concretos)

- [x] Promover el base pointer de pools/arenas no-escaping a registro callee-saved que sobreviva a llamadas recursivas (bintrees check). Cambio: no marcar como address-taken las bases de punteros raw al tomar `&raw ptr[index]`, permitiendo que el allocator las promueva a callee-saved (verificado en asm: base ahora en rbx/r14). (2026-11-23)
- [x] (Micro) En expresiones `acc + f(...)` commutativas, evaluar la llamada primero y combinarla con el registro callee-saved del LHS sin spill cuando éste vive en un registro preservado (bintrees: eliminado el copy a r15 en el hot path). (2026-11-23)
- [x] Medir append de `String` con capacidad reservada: ya está en paridad (string-concat-reserved 1.024× min, 1.022× mediana); no hay hueco accionable.
- [x] Medir overhead de latch en `while`/`for range`/`for in`: ya está en paridad (loops-* 0.941–1.004× min, 0.951–1.011× mediana); no hay hueco accionable.
- [x] Extender inlining de send/recv MPMC al layout compacto MPSC (mode 2): el inline ahora acepta modes 2 y 3, usa el shift del header para el stride de slots y omite el probe de secuencia reciclada en mode 2. (2026-11-23)
- [ ] Medir y, si procede, eliminar código/pases muertos del optimizador (matchers sin callers) antes de añadir más pases ad-hoc.
- [ ] (Estructural) Migrar IR a SSA + coloreo de grafos solo tras medir 1-4; hoy los pases no se componen.

- [x] Reducir spills en bucles de funciones recursivas: LICM ya no hoistea expresiones invariantes de coste 1 en bucles con llamadas, dejando `rbx`/`r12` para valores que cruzan la llamada. `recursive-loop` pasa de ~2.2× a 1.494× Rust (min de 9 runs, checksum correcto). Un segundo cambio usa R10 como temporal seguro y deja `c` en `r15`: 1.307× (min de 9 runs), sin regresiones en `function-calls`, `binary-tree` ni `loop-invariant`.

## P3 — Calidad y mantenibilidad del codegen

- [ ] Añadir tests diferenciales `-O0` vs `-O3` generados para cada optimización nueva (loops latch, inline string, base pointer).
- [ ] Medir antes/después con `run_benchmarks.py` fijando `--pin 0` y reportar min, no mediana, para evitar ruido SMT.
- [ ] Auditar pases del optimizador sin callers (script + grep) y eliminar los que no se ejecuten.
- [ ] Documentar invariantes del codegen (qué registros son callee-saved, cuándo se derrama un puntero) en `docs/`.
