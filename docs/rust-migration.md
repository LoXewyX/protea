# Migración de Python a Rust

Objetivo: que `protea/` deje de existir. El compilador pasa a ser un binario
Rust y `protea.py` / `proteac.py` solo lo invocan.

Este documento fija el orden, el criterio de aceptación de cada trozo y el
oráculo que decide si un trozo ya puede sustituir al código Python. La regla es
simple: **nada se borra hasta que el oráculo demuestre paridad**.

## Estado de partida

Ya vive en Rust (`rust/protea_accel/src/`):

| Módulo | Contenido |
| --- | --- |
| `lexer.rs` | Tokens, incluidas cadenas raw y literales de regex |
| `literals.rs` | Decodificación de números, cadenas, bytes y caracteres |
| `ast.rs` | Recorridos del AST (nombres, llamadas, escrituras, ubicaciones) |
| `optimizer.rs` | Plegado y comparación de constantes con ancho y signo reales |
| `peephole.rs` | Reescritura del ensamblador por fragmento |
| `nasm.rs` | Escaneo de símbolos `global`/`extern` |
| `asmcheck.rs` | Verificación del ensamblador importado antes de `nasm` |
| `config.rs` | Gramática de `--cfg` y validación/elección de alias de `paths` |

Sigue en Python: `parser.py` (3 853 líneas), `sema.py` (6 830),
`optimizer.py` (9 018), `cli.py` (5 599), `codegen/` (13 000) y los módulos de
apoyo. El total es 32 913 líneas.

## El AST es la pieza clave

Todo lo demás consume el árbol que produce `parser.py`: dicts con `kind` y claves
concretas, más objetos de `typesys` en posiciones de tipo. Por eso el parser va
primero. Portar otro módulo antes obliga a pasar dicts Python por la frontera y
no borra nada.

El árbol real está documentado en [`ast-schema.md`](ast-schema.md). Se regenera
con:

```sh
python tools/ast_schema.py
```

Hoy cubre 235 archivos `.p` de `examples/`, `stdlib/` y `benchmarks/`, 48 clases
de nodo y todas las formas de tipo que usan (`ArrayType`, `DynamicArrayType`,
`FunctionType`, `MultiReturnType`, `NullableType`, `RangeType`, `SliceType`).
`tools/ast_schema.py` ignora `*/templates/`: son plantillas, no fuente Protea.

## El oráculo

`tests/test_parser_parity.py` compara el árbol Python con el árbol Rust:

- `canonical()` quita `_line`, `_col` y `_path`, ordena claves y representa los
  objetos de tipo con `type_name`, así que la comparación es exacta y estable.
- Un test comprueba que el corpus entero sigue parseando con Python: si el
  oráculo se rompe, la migración no puede avanzar.
- `NativeParserParityTests` compara los dos parsers archivo por archivo. Hoy se
  omite porque `protea_accel.parse_program` todavía no existe; el día que exista,
  el test informa del primer punto de divergencia de cada archivo.

`protea/accel.py` ya expone el contrato: `parse_program(source, cfg)` y
`parse_type(source)` devuelven `None` mientras el puerto no esté.

## Fases

Cada fase termina con la suite completa en verde y, si toca al parser, con el
oráculo de paridad en verde.

1. **Gramática de tipos** (`typarse.rs`). Cubre `_parse_type_atom` y `parse_type`:
   tipos nombrados, `*`, `&`, `&mut`, `&str`, slices, arrays fijos y dinámicos,
   `?`, `|`, tuplas, `fn(...) -> ...` y genéricos. **Hecho:** el parser nativo
   acepta y rechaza lo mismo que el Python en las 29 variantes de
   `ACCEPTED_TYPE_SPELLINGS`, las 5 de `REJECTED_TYPE_SPELLINGS` y las 248
   grafías de tipo que aparecen en el corpus (se extraen envolviendo
   `Parser.parse_type` durante un parseo completo). Devuelve un árbol neutral y
   `protea/accel.py:_build_type` construye los objetos de `typesys`.

   **Conectado:** `Parser.parse_type` ya llama al nativo y solo usa
   `_parse_type_python` cuando falta el acelerador. El cursor Python pasa una
   ventana de 32 tokens (los tuplas se construyen una vez por parseo); si el
   tipo es más largo, reintenta con el resto. La suite completa pasa con y sin
   el acelerador. Coste medido: el parser aislado es ~1 ms más lento por 1 900
   tokens (7,4 ms contra 6,4 ms en `fractal_window.p`), y en `--check` completo
   la diferencia está dentro del ruido (~850 ms con y sin). La frontera FFI y
   ese coste desaparecen cuando el cursor entero viva en Rust.

   Diferencia conocida: la posición del error. El nativo apunta al primer token
   del tipo; el Python, al token donde se paró el cursor (el siguiente). El
   mensaje es idéntico.
2. **Cursor y expresiones**. Precedencia, `cast`, llamadas, indexado, `match`
   como expresión, lambdas y literales de regex. Aceptación: paridad de todos los
   nodos `binary`, `call`, `compare_chain`, `cast`, `arraylit`, `lambda` del
   corpus. Es una sola unidad de ~450 líneas (`parse_expr`): se porta entera, no
   por operadores sueltos.

   **Hecho antes de entrar ahí:**
   - `_normalize_tail_positions`, `_demote_tails` y `_value_statements` viven en
     `rust/protea_accel/src/parser_support.rs`. `Parser` las llama y solo usa
     `_normalize_tail_positions_python` si falta el acelerador.
     `tests/test_parser_parity.py::NativeHelperParityTests` compara el árbol
     completo con el nativo encendido y apagado en 10 fragmentos con colas de
     `if`/`match`/bucles y en 40 archivos del corpus: idénticos. En
     `fractal_window.p` el parser pasa de 7,34 a 7,16 ms.
   - `_json_quote`, `_json_constant_text`, `_json_object_text` y
     `_trait_owner_symbol` viven en `rust/protea_accel/src/jsontext.rs`. Son
     puros y hacían falta para portar los literales de `parse_expr`.
     `tests/test_accel.py::ProteaJsonTextAccelTests` compara ambos caminos con
     enteros grandes, `-0.0`, `1e300`, NaN, infinito, caracteres de control y
     Unicode.

   - El cursor ya existe: `rust/protea_accel/src/cursor.rs` (`ParserCursor`)
     guarda los tokens una vez por parse, más el índice, la ruta y las banderas
     `function_depth`/`f16_allowed`. `Parser.parse_type` lo usa
     (`accel.parse_type_at`) y ya no copia una ventana de 32 tokens por
     llamada: se quitó el reintento que una firma larga necesitaba. Ficha:
     `tests/test_accel.py::ParserCursorTests`, y dos grafías de más de 32 tokens
     en `ACCEPTED_TYPE_SPELLINGS`. En `fractal_window.p` el parser pasa de 7,16
     a 7,05 ms.

   - **`parse_expr` portado en parte** (`rust/protea_accel/src/expr.rs`). Hoy
     el nativo cubre literales (número, float, cadena, bytes, char, regex),
     `true`/`false`/`null`, nombres y rutas `a::b::c`, llamadas, paréntesis y
     tuplas, arrays con `[x; n]`, operadores unarios (incluido el plegado de
     `-128_i8`), `await`, el bucle de postfijos (`as`, `.campo`, `.método(...)`,
     `.await`, índice, los tres cortes de slicing, `?`, `++`/`--`) y la tabla de
     precedencia completa con rangos, cadenas de comparación y `**` asociativo
     a la derecha. Las localizaciones las rellena `ast_fill_locations`, igual
     que Python.

     También cubre los literales de struct (`Punto { x: 1 }`) y de mapa
     (`std::map::from_literal`), el mangle de llamadas estáticas
     (`Tipo::metodo` → `Tipo__metodo`) y los argumentos de tipo libres, tanto
     en llamadas (`f<T>(...)`) como en métodos (`valor.metodo<T>(...)`). El
     cursor recibe el conjunto `struct_names` del parser por referencia, así que
     no hay copia por expresión.

     También baja `|>` y `<|` a la llamada que abrevian (`_pipeline_call`):
     nombre, llamada, miembro y método, con el mangle estático, la copia de
     `type_args`, la marca `_pipeline` y los mismos mensajes de error.

     También cubre las lambdas (`_parse_lambda`): `|a: i64| expr`, `|| expr`, el
     tipo de retorno opcional (con `-> a, b` sin paréntesis) y las mismas
     comprobaciones de parámetro y de multi-retorno. El cuerpo es una expresión
     de cola o, si empieza por `{`, un bloque: `parse_block` sigue en Python y el
     nativo lo llama, pasándole la posición y recogiéndola al volver. La función
     generada se guarda en `Parser.generated_functions` con el siguiente
     `Parser.lambda_id`. Si la expresión entera acaba en respaldo, el estado
     `lambda_id`/`generated_functions` se restaura antes de devolver *no
     soportado*, porque Python la vuelve a parsear entera.

     También cubre `match`/`switch` y `if` de expresión (`parse_match` y
     `parse_if_expr`): patrones (tipo, comodín, entero, rango, char, `bool`,
     `null`, variante de enum y binding), guardas `if`, armas con valor o con
     bloque, la regla de la coma (un arma con bloque no la necesita) y las mismas
     excepciones. El `if` acepta paréntesis y el `;` opcional, y `else if`
     encadena como cola. Los cuerpos de bloque pasan por `parse_block`, igual que
     en las lambdas (helper `call_parse_block`).

     También cubre los bloques de módulo (`mod::{f(); g()}`) y de método
     (`valor.{a(); b()}`): el nativo llama a `parse_block` con
     `_comma_separated_block` puesto (`call_parse_comma_block`), arma cada
     llamada con el nombre completo o con el receptor copiado, y exige que el
     bloque solo contenga llamadas. Cubre también UFCS
     (`<T as Iface>::m(args)`), y los literales de regex (`/patrón/`), que solo
     desescapan `\/`.

     Cuando aparece una forma que aún vive en Python (el sufijo `f16`) o un `as`
     sin conversor de tipos, el nativo devuelve *no soportado* y
     `_parse_expr_python` parsea esa expresión entera. El cursor no se mueve en
     ese caso, así que no hay estado a medias.

     Oráculo: `NativeExpressionParityTests` parsea los 235 archivos del corpus
     con el nativo encendido y apagado y compara el árbol completo; además
     exige que el 100 % de las expresiones vayan por el nativo. Hoy van
     **33 021 de 33 021 (100 %)**. En `fractal_window.p` el parser baja de
     8,59 a 5,88 ms.

   Al portar `match`/`if` salió un respaldo que no estaba documentado: tras un
   miembro, el nativo devolvía *no soportado* al ver `<`, así que
   `valor.metodo<T>(...)` y `a.b < c.d` iban enteros a Python. Ya usa la misma
   heurística que Python (`_looks_like_method_type_args`), y `1.5`/`x` a la
   derecha de `<` se parsean como comparación.

   Ya no queda ninguna expresión del corpus en Python; lo que puede devolver
   *no soportado* es el sufijo `f16`, que necesita `_require_f16_experimental`,
   y un `as` sin conversor de tipos (el conversor solo falta cuando no hay
   acelerador).

   Nota de diseño: el tipo de un `as` lo construye un conversor que la parte
   Python instala en el cursor (`type_converter = accel._build_type`), porque
   los objetos de `typesys` son de Python. Es una llamada por cast, no por
   token.

   Nota de diseño: el cursor es reentrante. Una lambda llama a `parse_block`, y
   ese bloque parsea expresiones con el mismo cursor, así que todos sus métodos
   toman `&self` y guardan el estado en `Mutex` (índice, banderas, ruta y los dos
   objetos de Python). Ningún candado se mantiene durante una llamada a Python:
   si se mantuviera, el bloqueo se repetiría y el parseo se colgaría. El
   `Parser` se pasa en cada `parse_expr_at`; no se guarda en el cursor, para no
   crear un ciclo de referencias.
3. **Sentencias y bloques** (`stmt.rs`). **Hecho en parte:** `parse_block`
   (`ParserCursor.parse_block`, a través de `accel.parse_block_at`) y las
   sentencias que no son declaración. El nativo cubre:
   - el bloque entero: `{`, el bucle de sentencias, el error de bloque sin
     cerrar, la expansión de `var_group` (`var { a = 1, b = 2 }`) en una
     sentencia por ligadura y la de `_map_fields` en una llamada
     `std::map::set` por campo, la comprobación de la cola (`tail` solo si el
     bloque es un valor y es la última sentencia) y la normalización final con
     `normalize_statements`;
   - `ret` (con uno o varios valores), `break`/`skip` (con etiqueta), `defer`
     (expresión o bloque), el bloque suelto, `unsafe { ... }` y los errores de
     `continue`/`return`;
   - `if`/`else`/`else if`, `while`, `loop`, `for` (indexado `for i, v in`,
     `for v in`, con `_` de descarte, las tres cláusulas con `;`, solo
     condición, vacío y `for { }`) y los bucles etiquetados
     (`'nombre: while|for|loop`);
   - las sentencias de expresión: `expr`, `tail`, `assign`, `assign_multi` y
     las asignaciones compuestas, con la forma de lectura/modificación/escritura
     y la marca `_self_update` que ya conocen el optimizador y el codegen;
     también la sentencia que acaba en coma (`_comma_separated_block`) y los
     bloques de módulo y de método como sentencia.

   También cubre las declaraciones `let`/`var` (`parse_var_decl`) en todas sus
   formas: declaración simple con o sin tipo, `infer`, grupo `var { a = 1, b }`,
   descarte `_`, patrón de struct, patrón de array (con un `..`), multi-ligadura
   (`let a, b = ...` y `let (a, b) = ...`), tipos múltiples (`: i64, u32` y
   `: (i64, u32)`) y el literal de mapa. El tipo se parsea con la gramática
   nativa de `typarse.rs` y lo convierte el mismo conversor del cursor; el
   literal de mapa usa `json_object_text`: si todos los valores son constantes
   queda un solo `std::map::from_literal`, y si no, `std::map::new` más una
   llamada `std::map::set` por campo (la expansión la hace `parse_block`).

   También cubre los atributos de sentencia (`_parse_statement_attributes`):
   `@uninit`, `@unused`, `@cfg(...)` y sus errores. La especificación de cada
   atributo se lee de `protea.attributes.load_spec()` y el `@cfg` se evalúa en
   Rust leyendo `flags`, `values` y `features` del `CfgContext` del parser
   (`all`, `any`, `not`, `true`, `false`, `nombre` y `nombre = "valor"`).
   Cuando `@cfg` desactiva la sentencia, el nativo la parsea, borra las
   funciones que generó y no devuelve nada, igual que Python.

   También cubre `if let` y `while let`: los patrones salen del parser nativo de
   patrones de expresión (`parse_match_pattern_at`), con el rechazo de ligaduras
   y del comodín en `while let`, y la condición se arma con `_pattern_test_expr`
   (un `match` que devuelve `bool`).

   Ya no queda ninguna sentencia en Python: las 26 372 del corpus van por el
   nativo y los 2 632 bloques también. `Parser.parse_stmt` y
   `_parse_stmt_body` siguen como referencia y como respaldo sin acelerador.

   Oráculo: `NativeBlockParityTests` compara el árbol completo con el nativo
   encendido y apagado en los 10 fragmentos de cola, en 77 fragmentos de
   sentencia y en los 235 archivos del corpus; también exige que el parser use
   el camino nativo. Suite completa 1 471 pasan, 3 omitidos; sin el acelerador
   1 444 pasan, 30 omitidos.

   **Hecho en parte (fase 4, declaraciones):** `_parse_function_decl` es nativo
   (`ParserCursor.parse_function_decl`, `accel.parse_function_decl_at`). Cubre
   `async fn` (con su error si es método o prototipo), el error de `thread fn`
   con su código `E0203`, los parámetros (`parse_params`, con el límite de seis
   y el rechazo de arrays fijos y `void`), los genéricos y lifetimes
   (`_parse_generic_params`), el tipo de retorno (`parse_return_type`) y
   `_multi_return_type` con sus dos reglas (solo escalares y `error` al final).
   Las comprobaciones de tipo leen el árbol neutral de `typarse.rs`, no los
   objetos de `typesys`; el cuerpo usa el parser nativo de bloques. Mientras
   dura la declaración, el nativo pone `Parser._function_depth` y
   `Parser._f16_allowed` (según `experimental_f16`) y los restaura al volver.
   Los errores con código se construyen llamando a `protea.errors.ProteaError`.

   Oráculo: `NativeDeclarationParityTests` compara el árbol entero con el
   nativo encendido y apagado en 28 fragmentos de declaración (con sus códigos
   de error) y en los 235 archivos del corpus. Las 1 838 funciones y métodos
   del corpus van por el nativo. El test de grafías de tipo del corpus también
   recoge las firmas con `type_name`, porque ya no pasan por `Parser.parse_type`.

   También son nativos los atributos de elemento (`_parse_item_attributes` y
   `_parse_function_attributes`, con `_parse_function_attribute` y
   `_parse_spec_attribute`): marcas con o sin argumento, la tabla de valores
   admitidos, `@derive(...)`, `@repr(C)`, `@cfg(...)`, la regla de repetición y
   las de error de los atributos parametrizados (`@route(...)`, con argumentos
   posicionales o con nombre, valores por defecto, obligatorios y
   restricciones de prefijo). Las especificaciones se leen de
   `protea.attributes.load_spec()` y el valor que se guarda en `attributes` se
   renderiza con `json_quote`. `_derive_impl` sigue en Python: sintetiza los
   métodos a partir de las plantillas del manifiesto.

   Oráculo: `NativeAttributeParityTests` compara el árbol entero con el nativo
   encendido y apagado en 31 fragmentos de atributo y en el corpus. Las 2 517
   listas de atributos de elemento y las 119 de método del corpus van por el
   nativo.

   También son nativas las declaraciones `type` y `enum` (`parse_type_decl`,
   `_parse_type_alias_target`, `parse_enum_decl`): campos sueltos y agrupados
   con `pub`/`prot`, alias simple y alias de tupla (`MultiReturnType`),
   variantes sin payload y los errores de campo o variante duplicada, nombre
   repetido, campo `void` y variante con payload. El nombre se añade al mismo
   conjunto `Parser.struct_names`, así que `_rollback_item` sigue funcionando
   cuando `@cfg` desactiva el elemento.

   Oráculo: `NativeTypeDeclarationParityTests` compara el árbol entero con el
   nativo encendido y apagado en 20 fragmentos de `type`/`enum` y en el corpus.
   Las 58 declaraciones `type` y la única `enum` del corpus van por el nativo.

   También son nativas las declaraciones `iface` y los bloques `class`/`impl`
   (`parse_iface_decl`, `parse_trait_block`): firmas de método con visibilidad
   `pub`/`prot`/`priv`, bloque con rasgo opcional (`class Foo: Trait`),
   `noinline`/`inline` por palabra clave o atributo, y el prefijo de nombre
   mangled con `_trait_owner_symbol`. Las firmas reusan `parse_function_decl`.

   Oráculo: `NativeInterfaceTraitParityTests` compara el árbol entero con el
   nativo encendido y apagado en 9 fragmentos de `iface`/`class`/`impl` y en
   el corpus. Las 9 declaraciones `iface` y los 58 bloques `class`/`impl` del
   corpus van por el nativo.

   **Hecho en parte (fase 4, programa completo):** `parse_program` es nativo
   (`rust/protea_accel/src/program.rs`, `ParserCursor` no aplica; entrada
   `accel.parse_program`). El bucle orquesta los elementos ya portados (type,
   enum, iface, class/impl, fn, mod inline y por ruta) en Rust y delega a un
   parser Python fresco los elementos que siguen viviendo allí (`use`,
   `extern fn`, `var`/`let`/`const` y sus formas `pub`/`prot`). `_derive_impl`
   y `_merge_inline_module` se invocan desde Rust sobre el parser Python. El
   oráculo `NativeParserParityTests.test_native_parser_matches_the_python_parser`
   compara los 235 archivos del corpus y pasa. Suite completa: 1 485 pasan,
   2 omitidos; sin acelerador: (no re-medido en este corte).

   **Hecho:** `use`, `extern fn`, `const` y `var`/`let` de módulo, la fusión de
   módulos inline y la validación/ensamblado de `@derive(...)` viven en
   `rust/protea_accel/src/program_helpers.rs`. `ParserCursor` expone
   `parse_use_imports`, `parse_extern_decl`, `parse_module_consts` y
   `parse_module_globals`; `accel.merge_inline_module` y `accel.derive_impl`
   cubren el resto. Las sub-lecturas (tipos, expresiones, parámetros) todavía
   pasan por los métodos equivalentes del `Parser` Python, que ya delegan al
   cursor nativo. `tests/test_parser_parity.py::NativeProgramHelperParityTests`
   compara los dos caminos en 24 fragmentos y en los 235 archivos del corpus,
   y exige que el parser use los seis helpers nativos.

   También es nativo el motor de plantillas y la clasificación de campos de
   `@derive(...)` (`rust/protea_accel/src/derive.rs`): `{{name}}`,
   `{{#section}}..{{/section}}`, listas de contexto, los kinds del manifiesto,
   `number_type`/`write_expr`/`read_cast` y los errores de campo. El parseo del
   fuente generado usa `program::parse_program`. `attributes.render_template`
   ya delega en Rust con respaldo Python, y
   `NativeTemplateParityTests` compara ambas plantillas con el renderizador de
   referencia.

   **Corte del bucle del programa:** `Parser._parse_program` llama ahora a
   `accel.parse_program_tokens` (el bucle nativo sobre el mismo flujo de tokens
   y el mismo objeto `cfg`). Si el nativo falla, el árbol de Python decide el
   error y el analizador vuelve a `_parse_program_python`, que sigue siendo la
   referencia. El bucle nativo propaga los errores de los atributos y valida
   `attribute_data` igual que Python; antes tragaba el error y devolvía un
   árbol vacío para ese elemento.

   `_parse_inline_module_body` también es nativo
   (`ParserCursor.parse_inline_module_body`, `accel.parse_inline_module_body_at`):
   cuenta las llaves, saca el cuerpo entre ellas, añade el token `EOF` con la
   posición de la llave de cierre y parsea el cuerpo con el bucle del programa.
   `parse_inline_module_body_at` está en la lista de helpers que el test de
   paridad apaga para comparar ambos caminos.

   `Parser.ident` también es nativo (`parser_support::parse_ident_token`,
   `ParserCursor.ident`, `accel.ident_at`): comprueba el token `ID`, el mensaje de
   error y la regla de `await` con su código `E0306`. `stmt.rs`, `expr.rs` y
   `program_helpers.rs` ya no llaman a Python para leer un identificador.
   Oráculo: `NativeIdentParityTests`. Suite completa: 1 494 pasan, 2 omitidos.

   También son nativos `_parse_lifetime_params`, `parse_params` y
   `parse_return_type` (`parser_support::parse_lifetime_params_token`, y
   `stmt::parse_params_at`/`parse_return_type_at` sobre `ParserCursor`): las
   listas `< 'a, 'b >`, el límite de seis parámetros, el rechazo de `_`,
   arrays fijos y `void`, y las reglas de multi-retorno y `error`. Las firmas
   de `extern fn` ya usan el camino nativo. Oráculo:
   `NativeSignatureParityTests`, que apaga y enciende los tres helpers.

   También son nativos `_parse_generic_params`, `_parse_type_alias_target` y
   `_parse_cfg_expression` (`stmt::parse_generic_params_at`,
   `parse_type_alias_target_at` y `parse_cfg_expression_at`). Cubren listas
   genéricas y vidas, alias de tipos y alias de tupla, y los predicados
   `all`/`any`/`not`, flags y valores de `@cfg`. Oráculo:
   `NativeGenericAliasCfgParityTests`.

   También son nativos los ayudantes de `use`: `_parse_import_path`,
   `_parse_import_selection`, `_flatten_import_selection` y
   `_parse_asm_symbol_declarations` (en `program_helpers.rs`), con sus
   métodos en `ParserCursor`. Oráculo: `NativeImportHelperParityTests`.

   También son nativos `_rewrite_inline_type` y `_rewrite_inline_ast`
   (`rewrite_inline_type_from_py` / `rewrite_inline_ast_from_py` en
   `program_helpers.rs`), con métodos en `ParserCursor`. Oráculo:
   `NativeInlineRewriteParityTests`.

   También es nativo `_parse_lambda` (`expr::parse_lambda_at`,
   `ParserCursor.parse_lambda`, `accel.parse_lambda_at`). Reusa el analizador
   nativo de lambdas y devuelve también `saw_regex_literal`; si la lambda acaba
   en respaldo, restaura `lambda_id` y `generated_functions`. Oráculo:
   `NativeLambdaParityTests`. Suite completa: 1 502 pasan, 2 omitidos.

   **Corte del estado del parser:** el bucle nativo ya no crea un `Parser`
   Python. `rust/protea_accel/src/native_parser.rs` define `NativeParser`, que
   guarda en Rust el estado compartido (`i`, `loop_id`, `lambda_id`,
   `generated_functions`, `struct_names`, `cfg`, profundidad de función y
   banderas de `f16`/regex/coma) y expone los atributos y métodos que usan
   `expr.rs`, `stmt.rs` y `program_helpers.rs`. Cada método llama primero a la
   entrada `accel.*_at` correspondiente, así que los interruptores de paridad
   siguen funcionando; si esa entrada devuelve `None`, se construye un `Parser`
   Python temporal con una copia del estado, se ejecuta el método de referencia
   y se sincroniza el estado de vuelta.

   **Sublecturas de `program_helpers.rs`:** las expresiones de `const`/`var` de
   módulo usan `expr::parse_expr_at` directamente, los tipos usan
   `typarse::parse_type_into` con el conversor de `accel._build_type`, las
   vidas usan `parser_support::parse_lifetime_params_token` y las firmas de
   `extern fn`/`.asm` usan `stmt::parse_params_at` y
   `parse_return_type_at`. Solo queda el respaldo Python cuando el analizador
   devuelve *no soportado*. Los tres tests de conteo que dependían del salto
   por los métodos Python comparan ahora el árbol nativo con el parser Python
   de referencia (desactivando `accel.parse_program_tokens`) y mantienen una
   comprobación de que la entrada nativa se llama.

   **Acceso directo al estado:** `native_parser.rs` expone funciones
   (`parser_i`, `parser_loop_id`, `parser_lambda_state`,
   `parser_generated_append`, `parser_function_depth`, ...) que leen y escriben
   los campos de `NativeParser` sin pasar por atributos Python; si el objeto es
   el `Parser` Python de referencia, usan los mismos atributos de antes.
   `expr.rs`, `stmt.rs`, `program_helpers.rs` y `program.rs` ya las usan para
   `i`, `loop_id`, `lambda_id`, `generated_functions`, `saw_regex_literal`,
   `struct_names`, profundidad de función, banderas `f16`/regex/coma, `cfg` y
   `path`. El bucle del programa ya no lee ni escribe atributos del parser.
   **Llamadores del parser:** `accel.parse_source` usa el parser nativo,
   conserva el manejo de errores y deja un respaldo Python. `driver.py`,
   `modules.py`, `attributes.py` y `synthesis.py` ya llaman a `accel.parse_source`
   y no construyen un `Parser` Python directamente. El mensaje de error de
   `thread fn` se igualó al de la referencia (`E0203`). Los literales con
   sufijo `f16` ya se parsean en Rust (incluido el error de `@experimental_f16`)
   y `accel.parse_program_tokens` deja pasar los `ProteaError` reales en vez de
   devolver `None`; un sondeo del corpus (235 archivos) no registró ningún
   `None`. Los errores propios de `program.rs` ya lanzan `ProteaError` y no
   activan el respaldo Python; el nombre de `mod` también da el mismo error
   `expected an identifier, found ...` que la referencia. **Escapes de
   literales:** el decodificador nativo conserva las secuencias desconocidas
   (`\d`, `\z`, `\8`) como barra invertida más carácter, igual que Python, en
   cadenas y bytes; un sondeo de la suite sin paridad no registró ningún `None`.
   **Números y bytes Unicode:** los enteros fuera de `i128` y los números
   inválidos usan las funciones `int`/`float` de Python desde Rust, los bytes
   con caracteres Unicode se codifican como UTF-8 y los casos que el Rust no
   cubre (`\N{...}`, escapes inválidos) llaman a `ast.literal_eval` desde Rust
   sin crear un `Parser` Python. `tests/test_literals.py` cubre esos bordes.
   **Nombres antes de `@derive`:** `program.rs` sincroniza `struct_names`
   después de parsear el `type` y antes de generar el derive; antes se perdía
   el nombre recién declarado y `@derive(Json) type P ... type P ...` no
   detectaba el duplicado como la referencia. Las pruebas de paridad comparan
   ahora mensaje y código en vez de la posición del error, y el camino Python
   de los helpers apaga `parse_program_tokens`. Intenté quitar el respaldo
   Python de `NativeParser`, pero los parses anidados (plantillas de derive,
   módulos inline) todavía lo usan cuando una prueba apaga un helper; se
   restauró. Pendiente del parser: el respaldo Python de `NativeParser` crea un
   `Parser` temporal cuando un helper nativo devuelve `None` (por ejemplo, los
   interruptores de paridad) o en casos sin contexto de parser completo. Oráculo:
   `tests/test_parser_parity.py` tiene 46 pruebas y la suite completa pasa con
   1 503, 2 omitidos.
4. **Declaraciones e imports**. Funciones y métodos, atributos, `type`, `enum`,
   `trait`/`impl`, `use`, imports de `.asm` y módulos inline. Aceptación: paridad
   del programa completo en los 235 archivos.
5. **Corte del parser**. `Parser.parse` pasa a ser una llamada nativa; se borra
   `parser.py` y su respaldo. El esquema `ast-schema.md` se regenera desde Rust y
   debe coincidir con el anterior.
6. **Sema y codegen**. Cada pase se compara con el ensamblador generado para el
   corpus (`--emit-asm` byte a byte), no con el árbol. Empezar por `sema.py`
   porque el codegen depende de sus resultados.

   **Primeros helpers de `sema.py`:** `rust/protea_accel/src/sema.rs` implementa
   `_statements_terminate`, `_statements_have_break`, `_find_returns`,
   `_is_array_runtime_symbol`, `_is_array_mutating_symbol`, `_wrap_const_i64`,
   `_const_int`, `_const_bool`, `_call_expressions`, `_move_out_nodes`,
   `_has_unsupported_range_return`, `_unsupported_range_return_position`,
   `_explicit_lifetimes`, `_infer_generic_arguments`, `_check_suffixed_literal`,
   `_rough_expr_type`, `_parse_braced_format`, `_is_array_new_name`,
   `_is_map_get_name`, `is_lvalue`, `_is_map_initializer` y `_is_text_type`.
   `sema.py` conserva las versiones `_python` de referencia y llama a `accel`
   con respaldo. Los enteros mayores que `i128` usan el respaldo Python.
   Oráculo: `tests/test_sema_parity.py` (sintético y corpus). Suite completa:
   1 514 pasan, 2 omitidos.

## Orden recomendado dentro de cada fase

1. Escribir el módulo Rust con su propio test unitario.
2. Añadir la función a `accel.py` con respaldo Python.
3. Activar el test de paridad para ese trozo y corregir hasta que pase.
4. Cambiar el llamador Python a la versión nativa.
5. Medir: la suite completa y `python tools/ast_schema.py` siguen iguales.

## Riesgos conocidos

- **Ubicaciones.** `_line`, `_col` y `_path` se rellenan en `_attach_location`.
  Rust debe producirlas igual, o el oráculo fallará por un detalle que no cambia
  el programa.
- **`f16` experimental.** `parse_type` consulta el estado de la función
  (`@experimental_f16`). El parser nativo necesita el mismo estado, no una copia.
- **Nombres canónicos.** `std::atomic::AtomicI64` se canonicaliza durante el
  parseo; ese nombre lo usa el codegen.
- **Errores.** Los mensajes llevan `linea:columna:`. Muchos tests los comparan;
  el puerto tiene que reproducirlos, no solo el resultado.
- **Rendimiento.** El parser no es el cuello de botella (lo es el codegen y el
  peephole). La migración se mide por líneas de Python retiradas, no por tiempo.
