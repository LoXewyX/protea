# Auditoría del código generado: `fractal_window.p` → `i.asm`

Fecha: 2026-12-03. Fuente: `examples/fractal_window.p` (311 líneas).
Salida auditada: `i.asm` (7.066 líneas, 54 funciones, 6.042 instrucciones,
`; CPU mode: auto`).

El objetivo del ejemplo es duro para un compilador: matemática en coma flotante
en el bucle más interno, dos arrays construidos al vuelo, un protocolo binario
escrito byte a byte y varios hilos. Casi todo lo que sigue aparece también en
programas menos ambiciosos, así que sirve como lista de trabajo del generador.

Los conteos son estáticos y se obtienen con el script del apéndice. Ninguna de
las cifras de ahorro es una medición de tiempo: son instrucciones que
desaparecerían; el tiempo sólo se afirma cuando se mide con
`benchmarks/math/run_benchmarks.py` o `perf stat`.

## Perfil del archivo

| Métrica | Valor |
|---|---|
| Instrucciones | 6.042 |
| `mov` (todas las formas) | 2.345 (39 %) |
| `movq` (tráfico GPR ↔ XMM) | 237 |
| Llamadas | 343 a 77 destinos |
| Accesos a slots de marco | 1.271 en 82 direcciones |
| `push`/`pop` | 265 / 244 |
| `lea` | 271 |
| `jmp` | 229 |
| Pares `mulsd`+`addsd` adyacentes | 10 (a `-O3`: 20) |
| Inmediatos de 64 bits | 7 |
| Marco más grande | 32.896 bytes (`os::getenv`) |

Comparación entre niveles (mismo fuente, `--emit-asm`):

| | `-O1` | `-O2` | `-O3` |
|---|---|---|---|
| Instrucciones | 5.993 | 5.968 | 5.941 |
| Llamadas | 343 | 335 | 335 |
| Accesos a marco | 1.273 | 1.261 | 1.207 |

`i.asm` corresponde a `-O1`/`-O2` (343 llamadas). Lo importante es que las
carencias de abajo **sobreviven a `-O3`**: no son un problema de nivel de
optimización, son huecos del generador.

## 1. La convención de llamada manda los `f64` por registros generales

> **Adoptado (medido 2026-12-04, segunda vuelta).** La primera implementación
> no compensaba porque cada local `f64` vivía en un espejo GPR; con el espejo
> diferido y los parámetros de solo lectura homados en XMM, sí. Ver «El
> experimento del punto 1» y «El experimento del punto 1, segunda vuelta» al
> final de esta sección.

`ARG_REGS` es `rdi, rsi, rdx, rcx, r8, r9` (`protea/codegen/function.py`) y no hay
registros XMM en la lista, así que un `f64` viaja como sus 64 bits en un GPR.
Consecuencias visibles en `escape_time`:

```asm
    movq rax, xmm0        ; el valor f64 sale de XMM
    mov rdi, rax          ; ... y entra en un GPR para el argumento
    call __protea_user___protea_mod_std__math__sqrt
    mov rdi, rax          ; el retorno vuelve por rax
```

y en el prólogo de cualquier función con parámetros `f64`, que empieza por
volcar los argumentos a la pila (`mov qword [rbp - 48], rdi`) para poder
volver a meterlos en XMM (`movq xmm0, qword [rbp - 48]`) en cada uso.

Incluso un valor temporal puramente interno hace el viaje:

```asm
    movq rax, xmm1
    mov qword [rbp - 112], rax
    movq xmm13, qword [rbp - 112]
```

Cada `movq` cruzando dominios es una instrucción con latencia de 2–3 ciclos que
sólo puede ejecutarse en el puerto 5 en algunas microarquitecturas; encadenados
en el camino crítico del bucle, cuestan más que las operaciones que envuelven.

**Qué falta:** pasar los argumentos `f64`/`f32` en `xmm0`–`xmm7` (y devolverlos
en `xmm0`), como hace SysV para los tipos escalares de coma flotante, y ordenar
los argumentos mixtos por clase (enteros en GPR, flotantes en XMM) en lugar de
por posición. Es el cambio de mayor alcance de toda la lista: toca
`ARG_REGS`, la asignación de argumentos, el prólogo, los retornos y las
llamadas a funciones `extern "C"` ya existentes (que hoy funcionan porque la
propia convención coincide en pasar todo por GPR; habría que respetar la ABI
del destino en los `extern`).

### El experimento del punto 1 (2026-12-04)

Se implementó entero, incluidos los detalles que el párrafo anterior anticipa:

- `_param_slots` devuelve clase e índice por clase, con contadores GPR y SSE
  independientes (un `&str` sigue ocupando dos slots GPR seguidos).
- El prólogo mueve el argumento `f32`/`f64` desde `xmmN` a su espejo GPR o a su
  slot de marco; si el plan de hogares ya lo va a tener en XMM, lo carga
  directamente (`movq xmm8, xmm0`) y no toca ni el marco ni el espejo. En
  funciones sin llamadas y con el parámetro de solo lectura eso deja prólogos
  de dos instrucciones, sin marco (antes eran `movq xmm10, rdi`).
- La llamada elige destino por clase y coloca cada argumento directamente en su
  registro cuando los argumentos posteriores no lo pueden pisar; el resto se
  apila. Los `extern "C"` siguen su propio camino, y los `extern` de ensamblado
  importado (`use "..." { fn ... }`) conservan la convención GPR para la que
  están escritos.
- El retorno viaja en `xmm0` y el llamante lo vuelve a poner en `rax` con un
  `movq`, que es lo que consumen los árboles `f64` actuales.

El ensamblado sale como se pretendía y la suite completa (1198 tests, 667
subtests, fuzzer de 60 casos, `make check-examples`) queda verde. Aun así **no
gana**, y el motivo es estructural: cada local `f64` sigue viviendo en un espejo
GPR, así que el valor tiene que cruzar de dominio igualmente, sólo que ahora en
el prólogo del callee (`movq r12, xmm0` en vez de `mov r12, rdi`) y en el
retorno. Se midió en A/B con los dos binarios construidos y ejecutados
intercalados (5 pasadas, mínimo). El retorno en `xmm0` todavía era peor —render
33 223 us, `sqrt` 1,46 → 1,70 ns, `tan` 7,02 → 7,50 ns, por el `movq rax, xmm0`
que cada llamante paga para volver al árbol `f64`—, así que la tabla es de la
mejor variante, la que deja el argumento en XMM y el retorno en `RAX`:

| Medición | Antes | Después |
|---|---:|---:|
| `gfx_bench` render, mínimo de 5 (conservando espejos) | 32 293 us | 32 629 us |
| `gfx_bench` render, mínimo de 5 (sin espejo para params de solo lectura) | 32 293 us | 33 082 us |
| `benchmarks/math` `sin` | 7,07 ns | 8,17 ns |
| `benchmarks/math` `cos` | 7,09 ns | 8,17 ns |
| `benchmarks/math` `atan` | 6,67 ns | 5,72 ns |
| `benchmarks/math` `cbrt` | 12,88 ns | 11,53 ns |

`sin`/`cos` pierden justo lo que cuesta el puente: reenvían su parámetro a
`_reduced` y a las series, y `movq xmm0, rbx` + `movq rbx, xmm0` sustituye a dos
`mov reg, reg` que el renombrador elimina a coste cero. Las funciones cuyos
parámetros se leen muchas veces sí ganan (`atan`, `cbrt`, `acos`, hiperbólicas),
pero pesan menos en el render. El A/B de `gfx_bench` sale un 1–2,4 % peor, con el
mismo número de instrucciones (±0,5 %), así que el cambio se revirtió y el
ensamblador vuelve a coincidir con el de `HEAD`.

**Conclusión para la prioridad:** este punto no se puede cobrar solo. Para que
pagara, el lowering tendría que dejar de usar el espejo GPR para los locales
`f64` (el ítem pendiente de `TODO.md`: pinning por región en el asignador) y,
con la ABI nueva, el parqueo tendría que limitarse a los hogares vivos a través
de la llamada (punto 2). Con el lowering de entonces, mover los argumentos a XMM
sólo mueve el puente de sitio.

### El experimento del punto 1, segunda vuelta (2026-12-04)

Esa conclusión envejeció por dos de sus tres condiciones. El espejo GPR de un
hogar ya no se escribe después de cada paso (el cambio de `pending_home_syncs`
de la sección anterior), así que el llamante de `benchmarks/math` mantiene el
acumulador en `xmm8` y la llamada ya no puede convertir el resultado a `rax`
sin pagar el viaje de vuelta. Y el parámetro `f64` de un núcleo puede quedarse
en un hogar XMM desde que llega, que es justo lo que el primer intento
necesitaba y no tenía.

La implementación es la misma clasificación SysV, con cuatro arreglos que son
los que la hacen pagar:

- **El árbol `f64` se escribe directo en el registro de argumento.** Antes,
  `exp(x)` con `x` una expresión pura bajaba a `gen_expr` (que deja el valor en
  `rax` por convención) y de ahí a `xmm0`: `mulsd xmm0, c / movq rax, xmm0 /
  movq xmm0, rax / call`. Ahora `_emit_split_abi_arguments` reconoce el árbol y
  llama a `_emit_float64_tree(arg, sse_index)`, que construye el valor en
  `xmm0` y no lo toca más: `mulsd xmm0, c / call`.
- **Un argumento posterior hoja o árbol sólo escribe su propio registro.** La
  guarda anterior era «todos los argumentos posteriores evitan XMM», y un
  literal `2.5` no la cumple aunque sólo escriba `xmm1`: por eso `pow(x, 2.5)`
  metía `x` en la pila y lo sacaba (`push rax` / `pop rax` / `movq xmm0, rax`).
  La condición nueva distingue el literal y el árbol puro, que ocupan su ranura
  SSE y ninguna por debajo.
- **Un parámetro de solo lectura se homa en XMM si está muerto antes de la
  primera llamada real.** El plan de hogares rechazaba cualquier valor de
  solo lectura en un cuerpo con llamadas porque habría que recargarlo después
  de cada una. `_reads_precede_first_call` recorre el cuerpo en orden: si todas
  las lecturas del parámetro están antes de la primera llamada real (las
  intrínsecas no cuentan), no hay nada que parquear. En `exp` el único uso
  posterior es el `jmp` de cola a `_scale_by_power_of_two`, así que el
  parámetro vive en `xmm8`, la función pierde `push rbx`/`pop rbx` y el
  prólogo pasa a `movq xmm8, xmm0`. En `sqrt` el mismo criterio recupera el
  cuerpo sin frame que la ABI le había quitado: `movq xmm8, xmm0 / movsd xmm0,
  [0.0] / maxsd / sqrtsd / movq rax, xmm0`.
- **Un peephole borra el viaje de vuelta redundante.** `movq R, xmm` seguido de
  `movq xmm, R` deja el segundo registro con el valor que ya tenía, así que la
  segunda instrucción sobra siempre (la primera se queda: `R` sí cambia). Sale
  en cada prólogo que copia el parámetro a su espejo y en cada argumento que
  pasó por `rax`.

Lo que se deja fuera a propósito: el retorno sigue en `rax`. En `xmm0` fue peor
en la primera medición y sigue siéndolo siempre que el llamante no alimente un
árbol XMM (una comparación, un `as i64`, un almacén), porque entonces paga un
`movq rax, xmm0`. Y un parámetro leído **una sola vez** en un cuerpo sin
llamadas no se homa: homarlo hace que un helper mínimo toque `xmm8`-`xmm15`, y
eso es exactamente lo que impide que `eliminate_redundant_xmm_parking` borre el
parqueo en todos sus llamantes. Ese caso lo cubre el test
`test_a_call_to_a_function_that_never_touches_xmm8_keeps_the_home`.

Efecto en el texto generado: `exp` 70 → 66 instrucciones y un callee-saved
menos, `tan` 72 → 70, `asin` 73 → 70, `acos` 78 → 73, `sin`/`cos` una menos, y
`sqrt` vuelve a no tener frame (7 instrucciones). A/B intercalado de dos
binarios del mismo compilador (`taskset -c 3`, 24 pasadas, mínimo de 200 000
llamadas): `ln` 1 586 634 → 1 501 434 ns (−5,4 %), `exp` entre neutro y −2,3 %
según la sesión, `tan` −4,1 %, `atan` −3,5 %, `sinh` −6,5 %, `cosh` −7,8 %,
`tanh` −5,0 %. `sin`, `cos`, `asin`, `acos`, `sqrt`, `cbrt`, `pow` y `floor` quedan
dentro de la banda de 1-3 % que repite la máquina (con carga media 2 durante la
medida); en una pasada anterior `pow` llegó a +5 % y luego volvió al ruido, así
que no se afirma nada sobre esas filas. `benchmarks/gfx_bench`: render 32 230 →
32 129 us de mínimo y 32 293 → 32 207 de mediana (11 pasadas apareadas), con el
mismo checksum y los mismos md5 de PNG y PPM.

Verificación: suite 1201 + 667 subtests, fuzzer de 60 casos sin discrepancias,
`make check-examples` limpio y `gfx_bench` byte a byte. Dos tests que fijaban
la ABI por GPR se actualizaron (`movq xmm10, xmm0` en vez de `rdi`), y hay dos
tests nuevos: `test_f64_arguments_travel_in_xmm_and_integers_in_gpr` fija la
llamada mixta y `test_peephole_drops_the_round_trip_back_from_a_gpr_copy` el
peephole (incluido el caso en que algo se interpone y no debe plegarse).

## 2. Parqueo completo de los hogares XMM en cada llamada

> **Probado y descartado (medido 2026-12-04).** El liveness por llamada quita
> instrucciones del camino de escape y no mueve el reloj. Ver «El experimento
> del punto 2» al final de esta sección.

El generador mantiene locales `f64` en `xmm8`–`xmm14` ("hogares") y, antes de
cada `call`, los salva **todos** a la pila y los recarga después. En el camino
de escape de un píxel, con tres llamadas (`sqrt`, `ln`, `ln`):

```asm
    movsd [rbp - 176], xmm8      ; 6 stores
    movsd [rbp - 168], xmm9
    movsd [rbp - 96],  xmm10
    movsd [rbp - 88],  xmm11
    movsd [rbp - 112], xmm13
    movsd [rbp - 104], xmm14
    call __protea_user___protea_mod_std__math__sqrt
    movsd xmm8,  [rbp - 176]     ; 6 loads
    ...
```

Medido en el archivo: **36 instrucciones de parqueo** dentro del cuerpo del
bucle, que tiene 93 instrucciones contando el camino base y el de escape. De
las instrucciones que se ejecutan una vez por píxel que escapa, más de un
tercio es salvar y restaurar registros.

Además el reparto de slots es agresivo: `[rbp - 176]` recibe los seis registros
distintos en el mismo punto, y `[rbp - 96]`/`[rbp - 88]` se reutilizan para
pares distintos en sitios distintos. Eso crea dependencias falsas de memoria
(store-to-load forwarding entre valores no relacionados).

**Qué falta:** parquear sólo los hogares **vivos a través** de la llamada
(liveness real), y dar a cada uno un slot estable. Con la ABI del punto 1, los
argumentos y el retorno ya no necesitan parqueo, y muchos de estos 36
desaparecen sin más.

### El experimento del punto 2 (2026-12-04)

Se implementó el liveness de verdad, en el IR y no en el texto ensamblado:
`_block_suffix_read_names` recorre el cuerpo y, para cada bloque que no puede
caer al siguiente (`_block_terminates`, es decir que su última sentencia es un
`ret`), calcula de atrás hacia delante los nombres que el resto del bloque
todavía lee; `gen_stmt` publica ese conjunto mientras genera cada sentencia y
`call()` parquea únicamente los hogares que aparecen en él. Los bloques
anidados heredan el conjunto del padre, que es un superconjunto y por tanto
conservador: nunca deja un valor vivo sin parquear. En `escape_time` la rama de
escape acaba en `ret` y sus tres llamadas (`sqrt`, `ln`, `ln`) no vuelven a
tocar `z_real`, `z_imaginary`, `real` ni `imaginary`, así que 10 de las 36
instrucciones de parqueo desaparecen del camino de escape. La salida no cambia:
mismo checksum (`790038497614`) y PNG y PPM byte a byte idénticos.

Medido en A/B con los dos binarios construidos y ejecutados intercalados
(`taskset -c 3`, 9 pasadas, mínimo y mediana de la fase render):

| | Antes | Después |
|---|---:|---:|
| `gfx_bench` render, mínimo de 9 | 32 303 us | 32 383 us |
| `gfx_bench` render, mediana de 9 | 32 381 us | 32 425 us |

No gana: el mínimo sube un 0,25 % y la mediana un 0,14 %, dentro del ruido del
banco pero del lado equivocado. El motivo es de reparto de trabajo, no del
pase. El render son 144 000 píxeles y **el 73,1 % escapa**, pero de las
10 828 556 iteraciones totales el **93,02 % son del bucle interior** de píxeles
que nunca escapan y nunca llaman a nada. Las llamadas se ejecutan una vez por
píxel que escapa —unas 105 000 veces— y su parqueo completo son 3,8 M
instrucciones sobre las ~1 490 M del programa (**0,3 %**). Quitar 10 de esas 36
no puede verse. Es la misma conclusión que ya estaba medida al borrar el
parqueo entero en un experimento anterior (608 M ciclos frente a 595 M con
él), y encaja con el diagnóstico de latencia: el bucle interior corre a ~11,5
ciclos por iteración sobre una cadena dependiente de 12, así que quitar
instrucciones que no están en esa cadena no mueve el reloj.

El cambio se revirtió y `protea/codegen.py` vuelve a coincidir con `HEAD`. Lo
que sí queda demostrado es dónde está el trabajo: el 93 % de las iteraciones
viven en un bucle sin llamadas, sin parqueo y con el contador ya en registro, y
lo único que puede acortarlo es la cadena de dependencia (punto 8, FMA
opt-in, o una reasociación que también cambia el redondeo), no el trabajo
alrededor de las llamadas.

### El experimento del escalado de `exp` (2026-12-04)

Con el espejo ya diferido, el único coste de `exp` que no es la propia llamada
en cola era `_scale_by_power_of_two`. Su guarda de rango (`k > 1023 or k <
-1022`) es fría —el campo de exponente aguanta casi cualquier `k` que produce
`exp`—, así que la idea era dejar el producto por un solo factor en línea y
sólo la versión de dos factores en la rama fría. Se probaron las dos formas
posibles.

1. **Guardar la llamada en la rama fría** (`if k malo { ret
   _scale_by_power_of_two(result, k); } ret result * 2^k;`). Sale peor por
   construcción: `result` queda vivo a través de una llamada, así que el
   parqueo lo baja a la pila y lo recarga (`mov qword [rbp - 64], rax` /
   `movq xmm14, qword [rbp - 64]`) y la función gana un callee-saved (`r13`).
   El cuerpo de `exp` pasa de 70 a 78 instrucciones; descartada sin medir.
2. **Escribir también el camino de dos factores**, para no llamar a nada. Es
   la que se midió. La guarda `or` bajaba a una cadena de dos comparaciones con
   sus dos ramas `true`/`false` y un merge —15 instrucciones en el camino
   caliente—, así que se reescribió como una sola comparación sin signo sobre
   `(k + 1022) as u64 > 2045`. Aun así `exp` pasa de 70 a 103 instrucciones: la
   rama fría en línea son 33 instrucciones, `k` necesita su ranura
   (`[rbp - 72]`) y el frame no desaparece (`push rbp`, `push r13`,
   `push r14`, `sub rsp, 104`).

A/B intercalado de los dos binarios (`taskset -c 3`, 12 pasadas, mínimo de
200 000 llamadas por pasada):

| | Antes | Después |
|---|---:|---:|
| `exp` | 1 461 140 ns | 1 481 210 ns (+1,4 %) |
| `pow` | 3 878 279 ns | 3 896 173 ns (+0,5 %) |
| `sinh` | 1 965 260 ns | 2 021 357 ns (+2,9 %) |

Es la tercera vez que esta llamada se intenta quitar (las otras dos, con
`inline fn`, están en `TODO.md` y en el `CHANGELOG`, y también perdían) y la
conclusión es la misma: el tejido de la cola —`lea rsp`, dos `pop`, `leave`,
`jmp`— es más barato que cualquier cosa que se ponga en su lugar dentro de una
función que ya tiene el frame por sus propios locales. El escalado se queda
como llamada. Revertido; el `.s` de `benchmarks/math` vuelve a ser idéntico
byte a byte al de `HEAD` para `exp`.

## 3. Las funciones que tocan memoria no se inlinean nunca

`inline_small_functions` (`protea/optimizer.py:2651`) exige un cuerpo sin
llamadas ni efectos, así que un helper de dos líneas que lee o escribe memoria
queda fuera aunque sea trivial. En este programa eso deja 343 llamadas, de las
cuales:

| Función | Instrucciones | Llamadas |
|---|---|---|
| `x11::push_byte` | 14 | 31 |
| `x11::push_u16` | 27 | 26 |
| `x11::push_u32` | 45 | 17 |
| `x11::byte_at` | 14 | 11 |
| `math::clamp` | 11 | 3 |
| `math::max_f64` | 11 | 1 |

`byte_at` es el caso extremo: un `movzx eax, byte [rax]` con un `push`/`pop`
alrededor y un `movzx rax, al` redundante, 14 instrucciones y un `call`/`ret`
para leer un byte. `push_byte` es `out.push(value)`, es decir, un `array_push`
con su comprobación de capacidad.

**Qué falta:** un criterio de inlinado que cuente *coste en el sitio* para
cuerpos con memoria acotada —una carga, un almacén, un `array_push` de un
elemento— en vez de exigir pureza. Alternativa complementaria: `inline` en la
propia stdlib para los helpers de protocolo (`push_byte`, `byte_at`, `u16_at`),
que es una línea por función y no toca el compilador.

## 4. `array::new(n)` seguido de `n` `push` no se reconoce como escritura directa

`render_rows` construye dos arrays de coordenadas con tamaño conocido:

```protea
var real_coords: f64[] = array::new<f64>(render_width);
while column < render_width {
    real_coords.push(real_min + real_step * (column as f64));
    column += 1;
}
```

y el bucle generado llama a `array_push` en cada vuelta (40 llamadas en todo el
archivo), recargando el puntero del array desde el marco:

```asm
.L_render_rows_while_1:
    mov r14, qword [rbp - 144]
    movq xmm0, qword [rbp - 104]
    ...
    call array_push
    inc rbx
```

`array_push` comprueba capacidad, posiblemente reasigna y actualiza longitud en
cada elemento, cuando el array acaba de reservarse con la capacidad exacta.

**Qué falta:** un pase que reconozca el patrón "array recién creado con tamaño
`n` + bucle de `n` pushes sin lecturas" y lo baje a un bucle de almacenes
`movsd [base + i*8], xmm`, con la longitud fijada una vez. También conviene
que el puntero del array no se recargue del marco en cada iteración (hoy se
guarda porque `array_push` puede moverlo; el pase anterior lo elimina).

## 5. Un array de pila de 32 KiB en `os::getenv`

```asm
__protea_user___protea_mod_std__os__getenv:
    push rbp
    mov rbp, rsp
    push rbx
    push r12
    push r13
    push r14
    sub rsp, 32896
    mov byte [rbp - 32889], 0
    ...
    lea rdi, [rbp - 32808]
    mov ecx, 32768
    rep stosb
```

El `var buffer: u8[32768]` (`stdlib/std/os/os.p:95`) se materializa en la pila y se
pone a cero con `rep stosb` antes de que `read_environ` escriba el buffer
completo. Se pagan 32 KiB de páginas de pila y una pasada de escritura por cada
`getenv`, y la función se vuelve peligrosa en hilos con pila pequeña.

**Qué falta:** dos cosas independientes. En el generador, un diagnóstico
(`warning`) para arrays de pila por encima de un umbral, y no generar el
zeroing cuando el array se pasa inmediatamente como buffer de salida a una
llamada `extern` (hoy `rep stosb` se emite siempre). En la stdlib, `getenv`
puede usar un buffer estático protegido por un cerrojo, o reservar en el arena
y liberar, en lugar de 32 KiB de pila.

## 6. Contadores y locales que viven en memoria

El bucle de `escape_time` mantiene `iteration` en la pila y lo recarga dos
veces por vuelta:

```asm
    mov rax, qword [rbp - 80]
    add rax, 1
    mov qword [rbp - 80], rax
.L_escape_time_while_latch_7:
    mov r10, qword [rbp - 80]
    cmp r10, qword [rbp - 64]
    jne .L_escape_time_while_5
```

Son seis accesos a memoria por iteración para un contador que cabe en un
registro (`inc rax` + `cmp`/`jne`). Lo mismo con `max_iterations`
(`[rbp - 64]`) y con `real`/`imaginary` (`[rbp - 48]`, `[rbp - 56]`) dentro del
cuerpo: `addsd xmm12, qword [rbp - 48]` carga el parámetro del marco cada
vuelta porque el parámetro se guardó al entrar y nunca se promovió.

**Qué falta:** un asignador de registros con ámbito de bucle (mantener
inductores y parámetros invariantes en registro mientras el bucle no llame a
nada que los pueda tocar). Hoy la asignación es por sentencia y por hogar XMM;
los enteros caen al marco con mucha facilidad (1.271 accesos en el archivo).

## 7. `mulsd`+`addsd` no se convierten en FMA

El generador ya sabe emitir `vfmadd213sd` para el intrínseco `fma_f64`, pero no
fusiona el patrón aritmético. En el bucle del Mandelbrot:

```asm
    movapd xmm0, xmm9
    addsd xmm0, xmm0
    mulsd xmm0, xmm8
    addsd xmm0, qword [rbp - 56]
```

es exactamente `2·z_re·z_im + c_im`, un `vfmadd` con el factor 2 sacado a un
`addsd` previo (que a su vez podría ser un `mulsd` por 2 o un `addsd` con el
mismo operando). Hay 20 pares adyacentes en `-O3`.

**Qué falta:** un pase que pliegue `a*b + c` en `fma_f64(a, b, c)` cuando la
CPU lo soporta, con la misma estrategia de multiversión que ya existe para
`exp`/`ln` (cuerpo "hardware" y "portable" tras un stub), y el respeto a la
diferencia de redondeo: fusionar cambia el último bit, así que debe ser una
decisión documentada del lenguaje (o un `--fast-math` explícito), no un
comportamiento silencioso. Para el código que no puede cambiar de resultado,
la alternativa es la contracción sólo cuando la expresión ya está marcada
`@fma` o dentro de un `fma_f64` explícito.

## 8. Inmediatos de 64 bits repetidos y constantes recargadas

```asm
    mov rax, 13830554455654793216        ; bits de -2.0, 10 bytes
    mov r10, 0x8000000000000000          ; máscara de signo, 10 bytes
    mov r10, 4503599627370495            ; mantisa, 10 bytes
```

Cada materialización son 10 bytes y dos ranuras de decodificación, y las
mismas aparecen varias veces (7 en total). Además hay constantes `f64` que se
recargan de `.rodata` dentro de bucles:

```asm
.L_escape_time_while_5:
    movsd xmm1, qword [rel __protea_f64_4616189618054758400]   ; 4.0
```

En el archivo, 78 cargas de 29 constantes distintas (`1.0` nueve veces, `0.0`
ocho).

**Parcial (2026-12-04):** la comparación ya no materializa su hoja derecha.
`ucomisd` admite m64 o XMM, así que las tres rutas de comparación emiten
`ucomisd xmm{left}, qword [rel c]` (o `xmm8`-`xmm15` si el local está homado)
y sólo cargan en `xmm1` cuando el lado derecho es un árbol. En `escape_time`
se va un `movsd` por iteración; en el render de `gfx_bench`, 15 instrucciones.
El render sigue neutro (±0,2 % en A/B de 21 pasadas por orden), así que se
mantiene por ser estrictamente menos trabajo, no por tiempo.

**Qué falta:** para los patrones de bits de `f64`/`f32` que no cambian (0.0,
1.0, 4.0, -2.0, máscaras), cargar una vez fuera del bucle a un registro libre
cuando el bucle no tiene llamadas; y para los inmediatos, preferir
`mov eax, imm32` con extensión de signo cuando el valor cabe (varios de estos
no caben, pero la mitad de los que hay sí), o `btc`/`btr` para la máscara de
signo. Un pool de patrones de bits en `.rodata` con carga única por función
también eliminaría los `mov r10, imm64` repetidos.

## 9. Copias de registro y micro-basura

- **23 `mov reg, reg`** sin efecto (`mov r12d, r12d`, `mov rbx, rbx`).
- **`push rax` / `pop rcx` usado como copia** dentro de `byte_at`, en lugar de
  `mov rcx, rax`: toca la pila, desalinea el seguimiento de la profundidad y
  crea una dependencia de memoria.
- **`movzx rax, al` justo después de `movzx eax, byte [rax]`**, que ya deja el
  registro limpio: dependencia falsa gratuita.
- **`imul rax, r13` para multiplicar por 2**, con `mov r13, 2` antes, en lugar
  de `shl rax, 1` o `lea rax, [rax*2]`.
- **Etiquetas vacías consecutivas** (`.L_escape_time_else_1:` seguida de `.L_escape_time_endif_2:`): ruido, sin coste en ejecución, pero engorda el archivo y complica leer el asm.

Resuelto: el paso de argumentos ya no pasa por RAX. Un argumento constante
salía como `mov rax, 3` / `mov rdi, rax`; el peephole de `peephole_assembly`
lo escribe directo en el registro de la ABI (GPR, inmediato o `qword [...]`)
cuando `_rax_dead_after` prueba que RAX muere después, con un test para el
caso y el contraejemplo (RAX vivo después, el par se queda).

Resuelto también en esa línea: la normalización de un valor de 32 bits ya no
cuesta dos instrucciones. `mov r12, rdi` / `mov r12d, r12d` pasa a
`mov r12d, edi` (la escritura de 32 bits limpia la mitad alta), con la forma
inmediata cuando el valor cabe (`mov r13d, 0`), y un self-move de 32 bits
repetido tras otra escritura del mismo registro (`mov eax, eax` dos veces en
el retorno de una función que devuelve `u32`) se queda en uno. En el render de
`gfx_bench`, 6 040 → 5 979 líneas de ensamblado, salida byte-idéntica
(`997079f...` / `1f5c13c...`). Sin afirmación de tiempo: es una instrucción
por llamada, por debajo de la resolución de esta máquina.

**Qué falta:** un pase de limpieza final sobre el texto ensamblado que borre
`mov r, r`, encadene `movzx` redundantes, convierta multiplicaciones por
constantes potencia de dos en desplazamientos y colapse etiquetas contiguas.
Es barato y no requiere tocar la generación.

## 10. Falta de reutilización local de subexpresiones

En el camino de escape, `real_squared + imaginary_squared` se calcula dos veces
(una para el test `> 4.0`, otra para pasarla a `sqrt`):

```asm
    movapd xmm0, xmm11
    addsd xmm0, xmm10        ; test
    ...
    movapd xmm0, xmm11
    addsd xmm0, xmm10        ; otra vez, para sqrt
```

Un CSE local de una sola sentencia lo eliminaría. No hay pase de CSE más allá
del plegado de constantes.

## 11. La aritmética `f64` sobre constantes no se plegaba

`fold_expr` plegaba enteros, `bool`, cadenas y hasta `from_bits_f64` de un
literal, pero no una operación entre dos `float`. Así, `PI / 2.0` en `asin`
—`if a >= 1.0 { ... ret PI / 2.0; }` y su rama simétrica— se dividía **en cada
llamada**: un `movsd` de la constante, `movq` a dos GPR, `movq` de vuelta a
`xmm` y un `divsd` de 14 ciclos. Y esa rama no es fría: la muestra del banco
cae en `[-4, 6]`, así que casi la mitad de las llamadas sale por ahí.

El plegado se añadió en `fold_expr` para `+`, `-`, `*` y `/` con tipo `f64`,
con dos condiciones para no cambiar resultados: sólo `f64` (el `float` de
Python es binary64 con el mismo redondeo al par más cercano, así que el valor
plegado es idéntico bit a bit a lo que haría `addsd`/`mulsd`/`divsd`; en `f32`
habría doble redondeo) y nada de operandos no finitos ni división por cero, que
se dejan al runtime para que los infinitos y NaN conserven signo y payload. El
literal de un módulo llega envuelto en un `cast` a su tipo declarado, así que
el ayudante `_float_literal_value` lo desenvuelve y también acepta el menos
unario (`-PI / 2.0`).

En `asin` desaparecen los dos `divsd` y la función pasa de 97 a 84
instrucciones. Medido en A/B intercalado de dos binarios (`taskset -c 3`, 12
pasadas, mínimo): `asin` 1 755 469 → 1 753 316 ns por 200 000 llamadas (0,1 %),
`acos` 1 662 894 → 1 656 534 (0,4 %), `atan` y `tan` dentro del 0,1 %. Es
decir: **neutro en tiempo**, porque el bucle del banco solapa muchas llamadas
y la división no está en la cadena crítica de ninguna. Se queda igualmente
porque es estrictamente menos trabajo, es exacto y beneficia a cualquier
programa con aritmética constante; pero no explica el hueco de `asin`/`acos`
(1,86x / 1,62x), que está en `_asin_core`: cinco y seis pasos Horner en
paralelo, un `divsd` y una llamada con ABI por GPR.

## 12. Detalles de calidad ya correctos

Conviene no romperlos al tocar lo anterior:

- Deduplicación de constantes `f64` (`__protea_f64_<bits>`), con nombre por
  patrón de bits.
- `xorps xmm, xmm` antes de `cvtsi2sd` para romper la dependencia del registro
  destino.
- `align 16` en las cabeceras de bucle y `ucomisd` + `jp`/`ja` para las
  comparaciones que deben propagar NaN.
- Alineación de funciones y secciones separadas para `.rodata`/`.bss`.
- Ausencia de `jmp` a la etiqueta siguiente (0 en todo el archivo).
- Multiversión de `fma` ya funcionando: el stub elige cuerpo una vez y el
  `--cpu baseline` quita el probe.

## 13. La guarda de un bucle materializaba la comparación (2026-12-04)

La condición de `while sample_x < supersample && !inside` en `render_rows`
de `examples/fractal_window.p` costaba 17 líneas y cinco saltos, y se evaluaba
cuatro veces por píxel (2×2 muestras):

```asm
    mov r10, qword [rbp - 192]
    mov rax, r13
    cmp r10, rax
    jge .L_render_rows_chain_false_18
    mov eax, 1
    jmp .L_render_rows_chain_done_19
.L_render_rows_chain_false_18:
    xor eax, eax
.L_render_rows_chain_done_19:
    test rax, rax
    jz .L_render_rows_logic_short_16
    movzx eax, byte [rbp - 225]
    test rax, rax
    sete al
    movzx rax, al
    test rax, rax
    setne al
    movzx rax, al
    jmp .L_render_rows_logic_done_17
```

Hay tres desperdicios independientes, y los tres eran de la generación, no
del texto:

1. `gen_compare_chain` no tenía ruta directa para el caso de dos operandos.
   La cadena guarda el operando izquierdo porque puede necesitar compararlo
   con varios operandos siguientes, pero con dos no hay nada que guardar: el
   derecho se materializaba en `rax` y la comparación leía una copia. Ahora,
   si el derecho es un local, una ranura de marco, una constante de bucle o un
   literal que cabe en `imm32`, se emite `cmp rax, {operando}`; si además el
   izquierdo ya vive en un registro, `cmp {reg}, {operando}` sin cargar nada.
2. `gen_logic` normalizaba el operando derecho de `&&`/`||` con
   `test`/`setne`/`movzx`, aunque una comparación, `!` o un literal `bool` ya
   deja 0 o 1: tres instrucciones sobre el camino que no cortocircuita, es
   decir en cada iteración. Se omite cuando la forma del nodo garantiza
   0/1 (`_emits_canonical_bool`).
3. `setcc al` / `movzx R, al` seguido de `test R, R` / `setne al` /
   `movzx R, al` es la identidad: el primer par ya canonizó el valor. Un
   peephole la borra cuando las banderas no se leen después (comprobado
   siguiendo también un `jmp` hasta su etiqueta).

La guarda queda en 11 líneas y dos saltos, y `fractal_window.p` pasa de
6 844 a 6 565 líneas de ensamblado (−4,1 %) con la misma salida. En los 66
ejemplos a las opciones por defecto el total va de 81 152 a 76 082 líneas
(−6,2 %), sin que ningún archivo crezca.

Medido con A/B de dos binarios en la misma máquina (el «viejo» es una copia
del árbol con los tres cambios desactivados; compila byte a byte el mismo asm
que antes de empezar):

| banco | antiguo | nuevo | Δ |
|---|---|---|---|
| `benchmarks/json` (dos sesiones de 7 pasadas) | 193–212 | 168–185 | −13 a −15 % (mediana) |
| `benchmarks/map` insert | 45–48 ms | 38–41 ms | −13 % |
| `benchmarks/map` lookup | 44–48 ms | 40–41 ms | −13 % |
| `fractal.p` 640×400 (render, 3 pasadas) | 251–257 ms | 249–255 ms | neutro, PPM md5 idéntico |

El render del fractal no se mueve porque su bucle interior está dominado por
`sqrt`/`ln`; lo que estos cambios quitan son comparaciones de guarda, y ahí
`json` y `map` (bucles con contador) sí lo notan. La salida es idéntica en
todos los casos: los 1 217 tests, el fuzzer diferencial de 60 casos, los
checksums de los bancos y el PPM del fractal.

### Lo que todavía ataca este frente

Con la guarda arreglada, el cuerpo del bucle de pintado de `fractal_window.p`
(480×300 = 144 000 píxeles por fotograma, el bucle que corre mientras la
ventana está abierta) sigue teniendo, por píxel:

```asm
    mov rax, qword [rbp - 312]      ; índice del bucle, recargado 3 veces
    lea rax, [r15 + rax*8]
    mov rax, qword [rax]
    mov qword [rbp - 320], rax      ; valor, guardado y recargado
    test rax, rax
    jge .L_main_else_35
    mov rax, qword [rbp - 168]
    ...
    mov rax, qword [rbp - 240]      ; palette_steps (4096) recargado
    sub rax, 1                      ; 4095 recalculado
    and rax, r13
    mov rdx, rax
    sar rdx, 63                     ; arreglo de signo que no puede activarse
    and rdx, qword [r10]
    add rax, rdx
    cmp rax, qword [r10]
    jae .L_main_bounds_fail
```

Es el punto 6 (índice y `shade` en memoria) más dos cosas nuevas, las dos de
riesgo bajo y ambas medidas aquí sólo por lectura del ensamblado:

- **La constante `let` no se propaga.** `palette_steps` es `let … = 4096` y
  cada vuelta hace `mov rax, [rbp - 240]` + `sub rax, 1`. Si el optimizador
  plegara un `let` escalar de tipo entero, `palette_steps - 1` sería 4095,
  entraría en `imm32` y el `and` sería inmediato.
- **El arreglo de signo del índice es demostrablemente muerto.**
  `_is_non_negative_expr` ya sabe que `x & m` no es negativo cuando `m` es un
  literal no negativo; con la constante plegada, `& 4095` dispara esa prueba y
  `_non_negative_index` elimina `mov rdx, rax` / `sar rdx, 63` /
  `and rdx, [r10]` / `add rax, rdx`, cuatro instrucciones por acceso a array.
  El archivo conserva 13 arreglos de signo y 42 comprobaciones de límites (más
  71 de puntero nulo); el bucle de pintado ejecuta una de cada por píxel.

Y lo que no es un peephole sino asignación: `index`, `shade` y `offset` viven
en el marco. Promover el inductor de un bucle que no llama a nada (aquí el
cuerpo no tiene ninguna llamada) es el cambio de mayor recorrido que queda en
este archivo; el mecanismo ya existe (punto 6, contador prestado de
`temp_regs`), pero hoy sólo se activa cuando el cuerpo contiene una llamada.

## 14. La constante `let` no llegaba plegada al subíndice (2026-12-04)

El punto 11 de la tabla está hecho: `substitute_immutable_scalar_literals`
—que hasta ahora sólo corría en `-O3`— también corre en los niveles bajos, con
dos límites deliberados. En `examples/fractal_window.p` la lectura de la paleta
pasa de:

```asm
    mov rax, qword [rbp - 240]      ; palette_steps (4096)
    sub rax, 1
    and rax, r13
    mov rdx, rax
    sar rdx, 63
    and rdx, qword [r10]
    add rax, rdx
    cmp rax, qword [r10]
```

a:

```asm
    add rax, qword [rbp - 296]
    and rax, 4095
    cmp rax, qword [r10]
```

Siete instrucciones menos por píxel, y con los dos registros que libera la
máscara el allocator se queda con el inductor del bucle en `r12`
(`inc r12`) en lugar de recargarlo del marco tres veces por vuelta. El archivo
baja de 6 566 a 6 552 líneas; los 66 ejemplos con flags por defecto, de 76 148
a 76 134, y en `-O3` de 76 282 a 76 262 (ningún archivo crece en ninguno de los
dos niveles). El arreglo de signo del archivo pasa de 13 a 12 y el PPM 640×400
sigue con el mismo md5.

Los dos límites, ambos aprendidos midiendo:

- **Sólo dentro de un subíndice por debajo de `-O3`.** Habilitar la sustitución
  en todo el cuerpo plegaba también condiciones y expresiones completas:
  `a + (b * (c + (d * …)))` quedaba en `mov rax, 15`, y `if let`/`match` sobre
  un `let` constante se resolvían en tiempo de compilación. Es correcto, pero
  vacía los tests que fijan el plan de presión de registros y el *lowering* de
  `match`/`if let`, y cambia el contrato de `-O1`. Acotada al subíndice, la
  ganancia que buscábamos se queda y el resto del código sale igual.
- **Sólo enteros que caben en `imm32`.** En `benchmarks/json` el límite
  `1844674407370955161` no cabe en un inmediato: sustituirlo convertía
  `cmp rbx, qword [rbp - 80]` en `mov r10, imm64` / `cmp rbx, r10`, porque por
  debajo de `-O2` el `store` que declara el `let` todavía no se elimina como
  muerto. Con el filtro, el archivo no cambia.

Lo que quedaba de este ataque era el punto 12 (promover el inductor de un bucle
sin llamadas); aquí salió gratis al liberarse dos registros, pero no era una
decisión del allocator. Está hecho en el punto 15.

## 15. El inductor de un bucle sin llamadas no se promovía (2026-12-04)

El punto 12 de la tabla está hecho. El mecanismo del punto 6 ya existía:
`_loop_counter_candidate` reconoce `while i < bound` con un contador `i64` en
el marco que el cuerpo escribe una sola vez, y `gen_stmt_while` lo pasa a un
temporal preservado (`temp_regs`, reservado con `reserved_loop_regs`) durante
el bucle, con un único store de vuelta al salir. Pero la elegibilidad tenía dos
puertas que lo limitaban a los bucles **con** llamada: el sitio de llamada
exigía `self.has_call` (la función entera) y `_loop_counter_candidate` exigía
`_statement_contains_call(body)`. Un cuerpo sin llamadas quedaba a lo que
decidiera el asignador por sentencia, que es exactamente donde se pierde: en
`save_png` el contador del CRC se recargaba del marco para la condición, para
la lectura del cuerpo y para el latch.

El cambio quita las dos puertas, con dos límites aprendidos midiendo:

- **Un cuerpo sin llamadas sólo promueve si él mismo lee el contador.** Un
  contador que sólo tocan el latch y el `i += 1` ya sale compacto en su ranura
  (`mov`/`add`/`mov` contra `inc`), y quitarle un temporal al cuerpo cuesta más
  de lo que ahorra: con un solo temporal libre, un bucle de cuatro acumuladores
  pasó de 110 a 115 líneas porque cada expresión empezó a usar `push rax` /
  `pop rcx`. Cuando el cuerpo lee el contador, en cambio, el asignador está
  dejando recargas reales sobre la mesa y la promoción las elimina.
- **Sólo se toma el registro si queda otro temporal libre** (`require_spare`),
  para que el cuerpo conserve su scratch. Es la misma condición del caso
  anterior vista desde el otro lado, y no cambió ninguno de los bucles que sí
  ganan en el corpus.

Efecto medido sobre los 66 ejemplos, flags por defecto: 76 134 → **76 067**
líneas; `-O3`: 76 262 → **76 204**. Cambian cinco archivos: `fractal` −1
(`save_png`), `hashset` −4 (`add_bytes`), `http_server` +2 y
`http_handler_server` +2, y `json` ya no cambia tras el segundo límite. Los dos
que crecen lo hacen por el `push r15`/`pop r15` que el registro preservado
añade al prólogo y al epílogo, una sola vez por función, mientras el cuerpo del
bucle pierde dos instrucciones por vuelta (`mov r14, [rbp-64]` + `inc` en vez
de `mov`/`add`/`mov`, y la condición y el latch leen `r14` en vez del marco);
en `discard_chunked` ese bucle recorre el cuerpo de la petición byte a byte.
`examples/fractal_window.p` sale **byte idéntico**: el inductor del bucle de
pintado ya estaba en `r12` desde el punto 11 y `_loop_counter_candidate` no
actúa sobre un contador que el allocator ya tiene en registro.

Verificación: 1 222 tests y 667 subtests pasan; el fuzzer diferencial de 60
casos no reporta discrepancias; `make check-examples` limpio; `benchmarks/json`,
`map` y `math` ensamblan byte-idénticos; `benchmarks/gfx_bench` cambia sólo en
`save_png` y su render queda dentro del ruido (A/B intercalado de 9 rondas:
mínimo +0,07 %, mediana +0,12 %; `present` +0,14 %/+0,75 %, que es el orden de
las rondas, no la señal). No hay por tanto una mejora de tiempo que declarar:
lo que baja es el número de instrucciones por iteración de esos bucles. Test
nuevo: `test_a_call_free_loop_reading_its_counter_keeps_it_in_a_register`
(falla contra el árbol anterior y pina además que el cuerpo no gane spills).

## 16. Sobrecarga restante en el ejemplo de `Display` (2026-12-05)

Auditoría del ensamblado de este programa (257 líneas, `User__fmt` 116 y el
envoltorio genérico 29):

```protea
type User { name: String, age: i64 }
class User: Display { fn fmt(self: &User, out: &mut String) {
    out.append_str(self.name.as_str());
    out.append_str(" (");
    out.append_i64(self.age);
    out.append_str(" years old)");
} }
fn foo<T>(value: &T) -> String { var out = string::new(64); value.fmt(&mut out); ret out; }
```

Lo que ya es óptimo y no hay que tocar: la llamada del genérico es directa
(`call User__fmt`, devirtualizada al monomorfizar; `inline fn` en el método **no**
la inlinea, medido), el layout de `User` ya llega al formateo (`[r12]`,
`[r12+8]`), y los `append_str` de literales ya se emiten como fast path inline
con `array_append_bytes` sólo en la rama de crecimiento.

Tres patrones se repetían y se han eliminado en `peephole_assembly`:

- **`mov R, S` + `mov R, [R]`.** El cuerpo de un método vuelve a leer el receptor
  `&mut` antes de cada append: cuatro copias por cuerpo. Ahora es un solo
  `mov R, [S]`. El test existente
  `test_peephole_does_not_fold_alu_operand_that_reads_rax` cazó la primera
  versión de la regla, que no comprobaba el mnemónico y se comía un `add`; la
  regla exige `mov` en las dos líneas.
- **`test X, X` / `js L` / `test X, X` / `jz L`.** `test` limpia OF, así que
  `js ∪ jz` sobre el mismo resultado es exactamente `jle`: una instrucción y un
  salto menos por append.
- **`push A` / `push B` / `pop C` / `pop D`.** El staging de dos argumentos por
  la pila son cuatro instrucciones donde bastan dos copias. Cuando `C` es `A`
  hay que emitir `mov D, A` antes de `mov C, B`; el caso en que ambos destinos
  son las fuentes necesita un temporal y se deja intacto.

Efecto: `examples` completo (67 archivos) 80 567 → **79 798** líneas (−769), y
el ejemplo de `Display` 257 → **249**. Los archivos que más bajan son `map`
(−171), `json` (−139), `set` (−136), `http_handler_server` (−80) y `hashset`
(−63).

Sin mejora de tiempo que declarar: A/B intercalado de 9 pares con
`benchmarks/json` da mediana 169 → 169 ns, y `benchmarks/map` queda igual
(37/37 ms). Las instrucciones retiradas están en el setup por append y en la
rama fría de crecimiento, no en el cuerpo del bucle.

Lo que sigue habiendo y no se ha tocado:

1. **Guarda de `as_str`.** Cinco instrucciones y dos saltos por uso (32 en
   `fractal_window`). El camino caliente no puede demostrar que el `String` no
   es nulo, y compartir el bloque en un helper cambiaría esas instrucciones por
   un `call`/`ret` en el camino caliente.
2. ~~**Staging de un solo argumento.**~~ Resuelto, y la nota anterior estaba
   mal. Se decía que el `pop` de un argumento único quedaba separado por el
   cálculo del argumento, pero en una llamada de un solo argumento no hay nada
   que se evalúe después del valor: el par `push`/`pop` era adyacente y el
   peephole ya lo plegaba a un `mov`. La consecuencia es que el ensamblado final
   no gana ni una instrucción con este arreglo; lo que se retira es trabajo de
   emisión. `_emit_single_argument_destination` (en `codegen/calls.py`) planifica
   el destino antes de emitir el valor en las tres rutas que hacían staging: ABI
   C, la ruta general (`&str` y agregados) y la split-ABI. Medido sobre los 67
   ejemplos: 273 pares `push`/`pop` menos en el flujo emitido (`push` 3 636 →
   **3 363**, líneas crudas 74 917 → **74 644**), y el ensamblado final idéntico
   salvo el orden de `mov rdi, rax` y `mov rsi, rdx`. El staging que sí queda en
   el binario es el de llamadas con    **varios** argumentos. Ahí se ha aplicado la mitad que no necesita planificar
   nada más: el **último** argumento no tiene nada evaluado después, así que se
   escribe directo en su slot (y el par `&str` mueve primero la longitud, porque
   el slot del puntero puede ser `RDX`), el puntero oculto de resultado agregado
   se emite como `lea <slot>, [rbp - N]` y una llamada de cero argumentos que
   devuelve un agregado recibe su `rdi` directo. Efecto: `examples` completo
   79 813 → **79 783** líneas en el ensamblado final (−30, en cinco archivos:
   `regex_literals` −12, `fractal` −8, `fractal_window` y `hashset` −4,
   `unsafe` −2) y el flujo emitido 74 644 → **74 136** líneas (pares en pila
   3 363 → **2 878**).

   Los argumentos intermedios ya no van a la pila cuando el presupuesto de
   presión tiene un registro preservado libre: `save_rax_temp` (el mismo que usa
   la ruta escalar, alimentado por `_nested_call_staging_pressure`) guarda el
   valor en `r12` y el sitio de llamada queda `lea r12, [rbp - 16]` / `mov rdi,
   r12` en vez de `lea rax, [rbp - 16]` / `push rax` / `pop rdi`; si no hay
   registro, el `pop` va directo al registro de argumento (`pop rdi`) en lugar
   de pasar por el acumulador. El par `&str` conserva sus dos palabras en pila.
   `examples` completo: 79 783 → **79 685** (−98; `set` −21, `map` −19,
   `fractal_window` −14, `hashset` −10, `regex_literals` −9, `json` −8,
   `http_server` −7). La cifra de tiempo ya existe: `benchmarks/calls`
   (2026-12-05) llama en bucle con argumentos que son resultados de otra
   llamada, que es lo que fuerza el staging, y mide de 0 a 6 argumentos más el
   par `&str` en cada posición, cada bucle en su propia función. Mediana de 9
   pasadas: 307, 553, 963, 1 315, 1 693, 2 165 y 2 359 ps para 0-6 argumentos.
   Contra una reconstrucción temporal que escalona todo en la pila, y **tras
   arreglar la alineación** (ver abajo), los dos planes cuestan lo mismo: las
   diferencias cambian de signo por fila y caben en el ruido de ±50 ps. Es un
   ahorro de instrucciones y de emisión (un par `push`/`pop` por argumento
   escalonado pasa a dos `mov`, y el último argumento se salta la pila), no una
   mejora de tiempo medible; el banco queda como guardia de regresión. Tablas y
   comandos en `benchmarks/calls/RESULTS.md`.

   El pico de 5,8 ns de la fila de 5 argumentos no era staging ni el bucle: con
   `align 16`, ese bucle arrancaba a caballo de una ventana de instrucciones de
   32 bytes y costaba 2,5 veces más, y reordenar funciones movía el pico a otra
   fila. Reensamblar el mismo `.asm` con `align 32` en la etiqueta del bucle lo
   devolvía a 2,1 ns sin cambiar una instrucción, así que el compilador ahora
   alinea las entradas de bucle a 32 bytes (mismo motivo que el relleno a 16 de
   las entradas de función): que un bucle caliente no se mueva porque un cambio
   no relacionado desplace su dirección. Cuesta como mucho 16 bytes de relleno
   por bucle (+1,8 % de texto en `gfx_bench`, +7,8 % en el banco pequeño) y el
   render de gfx queda neutro (31,9 ms en ambos builds, intercalado).

El retorno muerto de las funciones `void` ya no existe: `_emit_ownership_cleanup`
no aparca `rax`/`rdx` cuando la función no devuelve nada y el marco pierde los
dos slots, cuatro instrucciones menos por función `void`. Con los tres
peepholes y este arreglo, el ejemplo de `Display` queda en **245** líneas
(desde 257) y los 67 ejemplos en **79 746** (desde 80 567).

## Lo que ya se probó y no ganó

Dos arreglos de esta lista se implementaron y se midieron sobre
`benchmarks/gfx_bench` (9 corridas por binario, mínimo y mediana de la fase
render, que es el 95 % del programa).

| Cambio | Antes (min) | Después (min) | Veredicto |
|---|---:|---:|---|
| `inline` en `math::sqrt` | 32 258 us | 32 216 us | 0,1 %, dentro del ruido; revertido |
| `ucomisd` con la constante en memoria | 32 306 us | 32 265 us | 0,1 %, dentro del ruido; revertido |
| Contador del bucle en `r15` (reserva fija antes del allocator) | 32 340 us | 64 480 us | **2x peor**; revertido |
| Contador del bucle compartiendo un temporal (`r14`) | 32 236 us | 32 231 us | 0,2 % de mediana, dentro del ruido; **-6,1 % instrucciones**; se queda |

`sqrt` es instructivo: el inliner lo dejaba fuera por **un nodo** (mide 9 y el
límite automático es 8), y con `inline` la llamada desaparece del bucle. Aun
así no se gana tiempo, porque sólo se ejecuta **una vez por píxel que escapa**,
no por iteración: el coste está en las ~200 vueltas del bucle interior, que no
llaman a nada. Lo mismo con la carga de `4.0` en la comparación del bucle.

Perfil (`perf stat`, `cpu_core`): 549 M ciclos, 1 670 M instrucciones, **IPC
3,04**, 209 M ramas con 0,18 % de fallos y 301 M operaciones FP escalares. Un
IPC de 3 significa que el bucle está limitado por **throughput de uops**: cada
instrucción que se quite del cuerpo interior se traduce casi directamente en
tiempo. De ahí que el siguiente paso con evidencia no sea microajustar
instrucciones sueltas, sino quitar las ~9 por iteración que hoy sobran:

- 6 accesos a la pila sólo para el contador `iteration` (`mov`/`add`/`mov` en
  el cuerpo y `mov`/`cmp`/`jne` en el latch);
- 2 `movapd` de copia para escribir `z_re`/`z_im` en sus hogares;
- 1 `movsd` de la constante `4.0`.

Eso es el trabajo del punto 4 de la tabla (contadores y parámetros vivos en
registro mientras dure el bucle), no de un pase de texto.

El contador se intentó ya dos veces, y la diferencia entre ambos intentos es
la lección de este apartado. En el primero se le dio `r15` al contador de
`escape_time` **antes** de repartir: el ensamblado salía como se esperaba (una
carga, `cmp` e `inc` por el registro), pero el render pasaba de 32,3 ms a
**64,5 ms**. `escape_time` mantiene cinco `f64` vivos y los cinco registros
callee-saved son sus mirrors para el parqueo; sin el quinto, el plan de hogares
XMM se descarta y cada operación vuelve a cruzar a GPR y a la pila. Quitarle un
registro al allocator cuesta mucho más de lo que ahorra un `inc`.

En el segundo se dejó el allocator **intacto** y se tomó prestado un temporal
de la función (`r14`) sólo mientras corre el bucle, con liveness por bucle:
el registro sigue en `temp_regs` (el prólogo lo salva y el marco no se mueve),
se añade a `reserved_loop_regs` mientras dura el cuerpo para que ninguna
subexpresión ni parqueo lo reutilice, y el contador se publica por
`info["reg"]` para que lecturas e incremento bajen al registro y la ranura no
se toque dentro del bucle. Los mirrors XMM y el contador comparten el espacio
temporalmente sin pisarse porque el mirror sólo hace falta alrededor de una
llamada y el contador es callee-saved (el callee lo preserva). El resultado:
32 236 → 32 231 us de mínimo y 32 374 → 32 318 us de mediana (21 corridas
intercaladas con afinidad fija), **-6,1 % de instrucciones** (1 585 → 1 489 M)
y los mismos ciclos. Se queda porque no cuesta nada y reduce trabajo, pero
confirma el diagnóstico de IPC: el render está limitado por puertos FP, así que
quitar enteros y accesos a pila no mueve el reloj. La ganancia real vendrá de
las 2 copias `movapd` y del `4.0`, que sí son FP.

### La copia del parámetro homado a su espejo (2026-12-04)

El prólogo de una función con auto-llamada de cola escribía el argumento XMM de
un parámetro homado también en su espejo GPR, con el argumento de que la
reentrada directa a `.L_<fn>_tail_body` recarga los hogares desde los espejos.
El argumento es falso: la inicialización de parámetros se emite **debajo** de
`.L_<fn>_tail_loop`, así que cada reentrada vuelve a ejecutarla y carga el hogar
desde el registro XMM entrante. Los únicos lectores del espejo son el parqueo
de una llamada, el sync diferido y el store-back del epílogo, y los tres lo
escriben antes de leerlo, así que la copia era muerta.

La rama además **sí era alcanzable**, al contrario de lo que se anotó en su
momento: `let scaled = scale * 3.0` lee el parámetro en una sentencia sin
llamada y la llamada de cola no lo nombra, así que `_reads_precede_first_call`
lo deja homarse. Con `refine(scale: f64, n: i64)` el prólogo pierde
`movq rbx, xmm0` y, con él, el `push rbx`/`pop rbx` que el registro arrastraba:
cinco instrucciones de entrada y salida pasan a tres, con la misma salida
(`88573.5`). En el corpus el ensamblado no cambia (ni en `examples/*.p` ni en
los dos bancos, a `-O1`, `-O2` y `-O3`), que es justo la razón de que la copia
sobreviviera tanto tiempo: ninguna prueba ni ejemplo la ejecutaba.

### El par `&str` escalonado en registros preservados (2026-12-05)

Con los argumentos intermedios ya en un registro preservado cuando lo hay, el
siguiente candidato era el par `&str` (puntero + longitud), que seguía yendo a
la pila. Se implementó guardando las dos palabras con el mismo mecanismo (un
temporal para cada una, o pila si no había) y se midió sobre el corpus: **peor
en todos los archivos que toca**. `examples` completo pasa de 79 685 a
79 734 líneas (+49): `regex_literals` +13, `set` +11, `json` +9, `map` +7,
`hashset` +5, `fractal_window` y `http_handler_server` +2.

La razón es que en el sitio de llamada no se ahorra nada: el par cuesta dos
`mov` al guardar y dos al colocar, igual que los dos `push` y los dos `pop`, y
además el peephole ya plegaba `push rax`/`push rdx`/`pop rsi`/`pop rdi` a dos
movimientos. Lo único que añade es un registro preservado más en
`temp_regs`, que el prólogo y el epílogo salvan y restauran: +2 instrucciones
por función afectada sin ninguna compensación en el sitio. Revertido; el par
sigue en la pila, con un comentario en `calls.py` que explica por qué.

## Prioridad sugerida

| # | Cambio | Alcance | Riesgo |
|---|---|---|---|
| 1 | ~~Argumentos `f64`/`f32` en XMM~~ (medido y adoptado en la segunda vuelta; el retorno sigue en RAX; ver arriba) | `protea/codegen/` (ABI, prólogo, retorno, `extern`) | alto |
| 2 | ~~Parqueo de hogares sólo si están vivos a través de la llamada~~ (medido y descartado; ver arriba) | `protea/codegen/` + `eliminate_redundant_xmm_parking` | medio |
| 3 | Inliner con coste para cuerpos con memoria; `inline` en helpers de `x11` | `optimizer.py`, `stdlib/std/x11/x11.p` | medio |
| 4 | Asignación de registros para contadores y parámetros en bucles | `protea/codegen/` | medio |
| 5 | `new(n)` + `push` → almacenes directos | `optimizer.py` | medio |
| 6 | Diagnóstico de arrays de pila grandes; `getenv` sin 32 KiB | `protea/codegen/`/`semantics`, `stdlib/std/os/os.p` | bajo |
| 7 | Pase de limpieza del asm (movs, movzx, imul, etiquetas) | post-proceso del texto | bajo |
| 8 | Contracción `a*b+c` a FMA (opt-in) | `protea/codegen/` + bandera | medio |
| 9 | Carga única de constantes de bucle y pool de bits | `protea/codegen/` | bajo |
| 10 | CSE local de subexpresiones repetidas | `optimizer.py` | bajo |
| 11 | ~~Plegar `let` escalares enteros en subíndices~~ (adoptado en el punto 14) | `optimizer.py` | bajo |
| 12 | ~~Promover el inductor de un bucle sin llamadas~~ (adoptado en el punto 15) | `protea/codegen/` | medio |

Los puntos 6, 7, 9 y 10 son independientes y de bajo riesgo. El 1 está
adoptado en su mitad de argumentos (con el espejo diferido y el hogar XMM para
parámetros de solo lectura muertos antes de la primera llamada); el retorno
sigue en `rax` porque no paga. El 2 quita
instrucciones reales del camino de escape (10 de 36) pero ese camino sólo se
ejecuta una vez por píxel que escapa, mientras el 93 % de las iteraciones son
del bucle interior. Con el 12 adoptado (punto 15) y esas dos descartadas, el
único cambio que queda en esta lista y puede mover el render es el 8 (contracción a FMA o reasociación de la
recurrencia, ambos opt-in porque cambian el último bit): el bucle corre a ~11,5
ciclos por vuelta sobre una cadena de 12, y LLVM, que sí fusiona, lo lleva a
8,8. Los puntos 3, 5, 9 y 10 ahorran trabajo real pero fuera del bucle
caliente.

## Apéndice: cómo reproducir los conteos

```bash
.venv/bin/python proteac.py examples/fractal_window.p -O3 --emit-asm /tmp/fw.s -o /tmp/fw
```

y sobre el `.s` resultante, con las mismas expresiones del análisis:

- funciones: etiquetas de nivel superior (`^[A-Za-z_]\w*:$`, sin `.L`);
- instrucciones: líneas con `^\s+[a-z]`;
- accesos a marco: `\[rbp - \d+\]`;
- tráfico cruzado: `movq r.., xmm..` seguido de `movq xmm.., r..`;
- candidatos a FMA: `mulsd` seguido de `addsd`/`subsd`;
- parqueo: rachas de `movsd [rbp - n], xmm` antes de un `call` y de
  `movsd xmm, [rbp - n]` después.

## 13. `ref.field += literal` como una lectura-modificación-escritura

El camino genérico de asignación compuesta preparaba la dirección del campo en
un temporal, cargaba por él, operaba y guardaba de vuelta: seis a ocho
instrucciones y un registro de trabajo por cada contador. Cuando la base es una
referencia o un puntero crudo con hogar en un registro callee-saved y el lado
derecho es un literal entero, la dirección es un modo de direccionamiento puro
y el cuerpo entero cabe en una instrucción: `inc qword [rbx + 32]` para
`target.used += 1`, `dec qword [rbx + 24]` para `target.count -= 1`, y un
`add`/`sub`/`and`/`or`/`xor` sobre memoria para cualquier otro literal de 32
bits. El plegado no toca campos `f64`, lados derechos con efectos, bases sin
registro ni punteros crudos fuera de `@unsafe` (que siguen pagando su chequeo
de nulo).

Conteo de instrucciones de programa completo, mismo fuente y dos revisiones del
compilador: `benchmarks/map` 551 489 314 → 543 387 007 (−1,5 %) y
`benchmarks/hashset` 5 413 690 925 → 5 399 271 985 (−0,27 %). En tiempo de
pared, doce pasadas alternas fijadas a un núcleo dejan todas las filas dentro
de la dispersión de esta máquina (±2-5 %, con el signo de las diferencias
pequeñas cambiando al invertir el orden), así que no se anuncia ninguna fila
más rápida: se conserva por ser estrictamente menos trabajo, igual que el
plegado de constantes de la sección 11.

## 14. Una hoja con parámetro de referencia no se inlineaba

El inliner de IR solo consideraba funciones cuyos parámetros y resultado eran
escalares y cuyo cuerpo era una cadena de `let` inmutables más un `ret`. Un
helper como `inline fn key_base(target: &Dict) -> i64 { target.capacity * 32 }`
—una carga y una multiplicación— quedaba fuera porque su parámetro es una
referencia, así que cada llamada seguía pagando marco propio, salto, paso de
argumentos y recarga de la variable en la pila. Lo mismo pasaba con todos los
getters de `std::map` (`entry_word`, `entry_member_start`, `entry_value_start`,
`bucket_word`, …), que son lecturas de un puntero y aritmética de índices.

La regla nueva acepta, solo para declaraciones `inline fn` explícitas:

- parámetros escalares (`i8`-`i64`, `u8`-`u64`, `f16`/`f32`/`f64`, `bool`,
  `char`), referencias (`&T`, `&mut T`) y `&str`, con al menos una referencia y
  resultado escalar;
- un cuerpo que sea exactamente una cadena de `let` inmutables escalares y un
  `ret`, donde cada expresión es aritmética, un `cast`, una **lectura de campo**
  o un **subíndice** (`words[i]`), sin llamadas ni escrituras.

Un campo o un subíndice es una carga sin efecto: puede repetirse o moverse
mientras ninguna escritura lo cruce, y el cuerpo inlineado es una sola
expresión, así que las cargas quedan en el mismo enunciado que la llamada. Las
restricciones que hacen esto seguro y acotado:

- el argumento de una carga puede ser a su vez una carga
  (`entry_member_start(map, map.live_head)`);
- un argumento que se repite (el parámetro se lee más de una vez) debe ser un
  nombre, un literal o la dirección de un nombre; así una carga nunca se
  duplica;
- una función `@unsafe` solo se inlinea en un llamador `@unsafe` o en el árbol
  de fuentes de la biblioteca estándar de confianza, que es exactamente la
  regla que ya permite llamarla;
- un cuerpo que escribe (`point.x += 1`), que usa un `var` o que lee un local
  dos veces sigue siendo una llamada;
- el presupuesto de tamaño de la expresión expandida es de 40 nodos, porque un
  subíndice son ocho nodos y dos instrucciones.

Conteo de instrucciones de programa completo, mismo fuente y dos revisiones del
compilador: `benchmarks/dict` 49 644 M → 48 391 M (−2,5 %) y `benchmarks/map`
549 M → 532-541 M (−2,5 %). Tiempo de pared, cinco pasadas alternas fijadas a
un núcleo: `std::map` en `benchmarks/map` baja `lookup` 218 → 204 ns, `update`
380 → 360 ns y `remove` 306 → 266 ns con los mismos checksums; en
`benchmarks/containers` el `std::map` de 5 000 miembros baja `lookup` 144 → 127
ns y `remove` 229 → 184 ns. `std::hashmap` no cambia: sus helpers calientes
(`find`, `key_equals`) no son declaraciones `inline fn` ni funciones Protea.

## 17. Un bucle contado que hace `push` del contador usa el kernel de llenado (2026-12-19)

`while i < N { if !values.push(i) { ... } i += 1 }` sobre un `i64[]` local
guardaba longitud y capacidad en el encabezado en cada vuelta: unas 19
instrucciones por `push`, con la cadena almacén→carga de la longitud en serie.
Es la misma escritura que `values[i] = i`, que ya usa el kernel SSE2 de
`_gen_while_i64_iota`, más la actualización de la longitud.

`_gen_while_i64_push_iota` (en `protea/codegen/loops.py`, justo después de
`_gen_while_i64_iota`) reconoce la forma exacta:

- condición `i < N` con `N` literal (o constante de módulo), `N >= 16`;
- cuerpo de dos sentencias: `if !values.push(i)` o `push(i + K)` sin `else`, y
  `i += 1` (o `i = i + 1`);
- `values` es un `i64[]` local y la llamada es el externo `array_push`.

Antes del bucle emite una sola comprobación: `handle != null`, sin desbordar
`N - i`, y `len + (N - i) <= capacity`. Si se cumple, ningún `push` puede
fallar (no hace falta crecer), el cuerpo del `if` no se ejecuta nunca, y el
bucle se emite como el kernel de `movdqu` de 16 elementos por viaje, con la
longitud puesta a `len + (N - i)` y el contador a `N`. Si la comprobación falla
—el array tiene que crecer o el puntero es nulo— se emite el bucle original sin
cambios, con su `push` por elemento y su ruta de fallo. El reparto por `N >= 16`
y el kernel SSE2 son los mismos que los de `a[i] = i`, así que el código
generado no añade rutas nuevas de memoria. Queda fuera `push(i * 3)` u otra
expresión que no sea el contador más un literal.

Medido en `benchmarks/arrays` (`-O2`, núcleo 2 fijo, siete pasadas alternas,
mediana, ps por elemento): `push` 1 741 → 191 en 1 000 miembros y 1 689 → 304 en
10 000; el resto de las filas y todos los checksums no cambian. Con eso `push`
queda por delante de C (427/473 ps) y de Rust `Vec` (1 155/1 316 ps) en esa
máquina. `pop` no cambia: es la cadena simétrica y no tiene kernel todavía.

## 18. El optimizador multipaso de NASM acorta los bucles calientes (2026-12-19)

El driver invocaba `nasm -f elf64 -O1`. Esa opción es rápida pero no elige
codificaciones cortas para etiquetas: cada salto condicional sale como `jcc
rel32` de 6 bytes y `mov rbx, 0` se codifica como inmediato de 7 bytes. Con
`-Ox` NASM hace pasadas múltiples y emite `jcc rel8` de 2 bytes y `mov ebx, 0`
de 5 bytes; el programa es el mismo, los checksums no cambian y el tiempo de
compilación de `examples/http_server.p` y `examples/map.p` queda dentro del 5 %.

Mismo fuente y dos revisiones, ejecuciones `--ab` alternas fijadas a un núcleo,
checksums correctos: `fib` pasa de 1,18x a 1,00x del tiempo de Rust (mínimo
1,176x -> 0,998x, mediana emparejada 1,168x -> 1,001x), `ackermann` de 1,167x a
1,130x, `nqueens` de 1,163x a 1,117x y `slot-table-pairs` de 1,713x a 1,604x.
El cambio es global al ensamblado, no toca el generador de IR ni la biblioteca.

## 19. `std::slab` en línea: direccionamiento y válvula de generación (2026-12-19)

El camino rápido en línea de `slab::insert`, `slab::get` y `slab::remove`
calculaba la dirección de la ranura con `mov rcx, r8; shl rcx, 4; add rcx, r9`
y luego leía `[rcx]` / `[rcx + 8]`. x86-64 admite base + índice en un solo
operando, así que con el índice ya desplazado se usa `[r9 + rcx]` y se elimina
el `add`; en `get` se usa `[r9 + r8 + 8]` sin perder el índice. `insert` además
deja la generación en `RAX` y evita el `mov rax, rdx` final; `remove` reemplaza
`test rsi, rsi; jz` por el `jz` que ya dejan los flags de `shr rax, 32`.

Mismo fuente y dos revisiones, `--ab` alterno fijado a un núcleo, checksum
`333004398887` correcto: `slot-table-pairs` baja a 0,93x del binario anterior
(mediana emparejada; mínimo 0,926x) y el ratio frente a Rust pasa de 1,61x a
1,48x.

Al revisar ese código apareció un error real: comprobar solo `rsi == 0` no
rechaza un handle con generación cero apuntando a una ranura libre (la palabra
de generación de una ranura libre es 0). `get(table, 0)` después de liberar la
ranura 0 devolvía el siguiente índice de la lista libre sin error. Ahora `shr
rax, 32; jz` rechaza toda generación cero tanto en el camino en línea como en
`slab.asm` (`get`, `remove`, `set` y `contains`); el test nuevo
`test_zero_generation_handle_never_aliases_a_free_slot` lo fija.

## 20. La cláusula de guarda no se difería porque el plan XMM vacío contaba (2026-12-19)

La optimización de `if cond { ret ...; }` sin `else` debía invertir el salto y
poner el bloque frío después del epílogo, para que el camino común caiga sin
saltar sobre el caso base. La condición comprobaba `not self.xmm_home_frames`,
pero el plan XMM de cuerpo completo se apila siempre como marco aunque esté
vacío (`support.py`), así que la lista nunca era falsa y la optimización no se
ejecutaba: cada ruta caliente hacía el salto tomado por encima del bloque
inline. Ahora la condición es `not any(self.xmm_home_frames)`.

Mismo fuente y dos revisiones, ejecuciones `--ab` alternas fijadas a un núcleo,
checksum `8189` correcto: `ackermann` queda en 0,919x del binario anterior
(mediana emparejada 0,921x) y su ratio frente a Rust pasa de unos 1,13x a
**1,039x** (siete pasadas). `nqueens`, `recursive-loop`, `fib` y `tak` quedan
dentro del ruido de disposición (mediana emparejada 1,011x, 1,003x, 1,001x y
0,983x). El test nuevo
`test_guard_clause_cold_return_is_deferred_after_epilogue` fija que el salto de
la guarda va al bloque frío y que el camino caliente no contiene el `ret`.

## 21. `slot-table-pairs`: acumulador y tabla fuera de la cadena de memoria (2026-12-19)

Al perfilado con `perf stat` el binario Protea y el de Rust ejecutaban un
número parecido de instrucciones (821 M frente a 765 M por vuelta) pero Protea
Tardaba 181 M de ciclos frente a 121 M. La diferencia estaba en dependencias de
memoria dentro de los bucles:

- cada `get` actualizaba `total` con `add qword [rbp - 80], rax`, una
  lectura-modificación-escritura serializada en cada vuelta; Rust mantiene el
  acumulador en un registro;
- el puntero de la tabla `std::slab` se recargaba de la pila en cada
  `insert`/`get`/`remove`;
- un `if` sin `else` emitía siempre un `jmp` sobre el bloque `else` vacío,
  incluso cuando el destino era la instrucción siguiente.

Cambios:

- `gen_stmt_if` ya no emite el `jmp` final si no hay rama `else`.
- `_emit_counted_loop_slab_table_cache` (en `loops.py`) reconoce un bucle
  contado cuyas llamadas `protea_slab_insert/get/remove` de primer nivel usan
  una misma variable inmutable de tabla. Carga esa variable una vez en un
  temporal conservado (`R14`/`R15`) y lo reserva mientras se genera el cuerpo;
  el emisor en línea (`concurrency.py`) usa ese registro como base y el bloque
  frío de `support.py` copia el registro a `RDI` antes de llamar al runtime.
  Solo se aplica al bucle que contiene las llamadas directamente, no a un bucle
  exterior con bucles anidados.
- El asignador (`allocation.py`) permite que un escalar mutable actualizado
  sobre sí mismo (`total += ...`, `i += ...`) dentro de un bucle que contiene
  una llamada use un registro conservado más allá del presupuesto de
  temporales, siempre que el plan SPSC no esté activo. Los bucles sin llamadas
  siguen conservando sus temporales de expresión.

Mismo fuente y dos revisiones, `--ab` alterno fijado a un núcleo, checksum
`333004398887` correcto: el cambio combinado deja `slot-table-pairs` en 0,902x
del binario de inicio de ronda (mínimo 0,905x; mediana emparejada) y el ratio
frente a Rust pasa de 1,47x a **1,32x** (11 pasadas: Rust mínimo 69,9 ms,
Protea mínimo 92,0 ms). Una pasada A/B sobre 18 workloads queda dentro del 1 %
salvo `slot-table-pairs` 0,90x, `string-concat` 0,99x y `tak` 0,95x.
`test_loop_accumulator_updated_around_a_call_stays_in_a_register` fija el
acumulador en registro; la suite `test_compiler.py`, `test_slab.py` y
`test_concurrency.py` pasa (768 tests, 560 subtests).

## 22. Puntero de tabla `std::slab` en `R11` dentro de bucles simples (2026-12-19)

En `slot-table-pairs` todos los registros conservados están ocupados por
contadores y el acumulador, así que el bucle de `get`/`remove` no podía usar
otro registro conservado para la tabla y seguía haciendo `mov rdi, qword [rbp -
56]` en cada operación. `R11` es caller-saved, pero el camino lento solo se
ejecuta en errores raros y puede recargarlo.

`_emit_counted_loop_slab_table_cache` prueba ahora un barrido conservador del
cuerpo (`_loop_body_safe_for_r11`): acepta aritmética escalar simple (sin `/` ni
`**`; `%` solo con literal positivo y dividendo variable directo, porque ese
resto constante usa `R10` y no `R11`), subíndices de arrays que ya tienen base
cacheada, variables,
literales, `if`/asignaciones simples y las propias llamadas `std::slab` con la
misma tabla. División, casts, agregados, strings, subíndices sin caché y
cualquier otra llamada mantienen el camino anterior. Cuando el bucle pasa el
barrido y no hay temporal conservado libre, el preheader emite `mov r11, ...`,
`_emit_slab_inline` usa `R11` como base del encabezado y `calls.py` omite el
movimiento a `RDI`. El bloque frío de `support.py` copia `R11` a `RDI` antes
de llamar al runtime y lo recarga desde el slot de la tabla después.

Mismo fuente y dos revisiones, ejecuciones `--ab` alternas fijadas a un núcleo,
checksum `333004398887` correcto: el caché de `get`/`remove` dio 0,985x del
binario anterior y ampliarlo al bucle de `insert` dio 0,965x más (mediana
emparejada; mínimo 0,977x), aproximadamente 0,95x del binario de inicio de
ronda. Una pasada posterior de 11 ejecuciones dio ratio frente a Rust de
1,300x por mínimos y 1,308x de mediana emparejada, con ~3 % de MAD en este
host. Para un bucle contado cuyo único acceso `std::slab` es `remove`, se añadió
además un caché de `free_head` en `R10`: el camino rápido escribe el registro en
la ranura y lo actualiza con el índice liberado en vez de cargar y guardar
`[tabla + 24]` en cada vuelta; el bloque frío lo recarga desde el encabezado, y
la salida normal del bucle lo vuelve a escribir antes de la etiqueta final. El
preheader lo inicializa con comprobación de nulo, así que un bucle de cero
vueltas no toca el encabezado. Se restringe a bucles sin `break`/`skip`, sin
`%` ni división y con una sola tabla. Medido con `--ab` alterno sobre
`slot-table-pairs`, checksum `333004398887` correcto: 0,990x del binario
anterior (mediana emparejada; mínimo 0,996x). También se probó un caché de la
base de ranuras en `R10`, que quedó neutro y se descartó.
`test_compiler.py`, `test_slab.py` y `test_concurrency.py`: 769 tests y 560
subtests pasan.

## 23. Centinela de tabla nula para `std::slab` en bucles (2026-12-19)

El bucle con tabla cacheada en `R11` seguía haciendo `test r11, r11` y un salto
al bloque frío en cada `insert`/`get`/`remove`; en `slot-table-pairs` son dos
instrucciones por operación, doce por entidad. Se añadió en
`stdlib/std/slab/slab.asm` el encabezado de solo lectura
`protea_slab_null_probe` con `touched = 0` y `free_head = -1`: el preheader
sustituye una tabla nula por su dirección y el camino rápido siempre cae al
bloque frío (el límite de `get`/`remove` falla y `free_head` negativo falla en
`insert`). El bloque frío convierte el centinela a nulo antes de llamar al
runtime, lo restaura si la tabla recargada es nula, y el commit de `free_head`
no escribe el centinela. El compilador declara el símbolo cuando se importa
`std::slab`. El camino rápido de las tres operaciones ya no comprueba nulo.

Mismo fuente y dos revisiones, ejecuciones `--ab` alternas fijadas a un núcleo,
checksum `333004398887` correcto: **0,912x** del binario anterior (mediana
emparejada; mínimo 0,913x). Pasada de 11 ejecuciones: ratio frente a Rust
**1,183x** por mínimos y **1,187x** de mediana emparejada; `nqueens` sigue en
1,128x por mínimos. Un bucle con tabla nula (`slab::new(-1)`) cae al runtime y
devuelve los mismos errores que antes; se comprobó que no falla en el bucle
largo de 512 elementos. `test_compiler.py`, `test_slab.py` y
`test_concurrency.py`: 769 tests y 560 subtests pasan.

## 24. Despacho de `match` por bandas contiguas con `cmov` (2026-12-20)

`_contiguous_range_bands` ya bajaba una racha de bandas a una comparación por
banda, pero la cadena seguía teniendo una rama por banda y, con un escrutinio
pseudoaleatorio, 0,9 fallos de predicción por llamada: ninguna rama se predice
cuando el valor que decide es aleatorio.

`_branchless_range_arms` y `_try_gen_branchless_range_match`
(`protea/codegen/intrinsic_ops.py`) bajan esa misma forma a una cascada de
`cmov`. Condición: de 3 a 12 brazos de un solo rango, sin `guard` ni binding,
bandas ordenadas y contiguas (sin huecos ni solapes, que son justo lo que el
escrutinio dispersa), cuerpos enteros y puros según `is_pure_scalar_expression`
(sin llamadas, memoria ni trampas) y comodín final; el escrutinio no puede
vivir en RAX, R10, R11 ni RCX, que un cuerpo puro usa como temporal (un
desplazamiento variable va por `cl`). Se evalúa cada valor de banda y
`cmovge`/`cmovae` guarda el de la última cuyo inicio alcanza el escrutinio; para
bandas contiguas es el mismo brazo que elige la cadena. Un valor por encima de
la última banda cumple su inicio, así que el comodín se evalúa una vez más y
una comparación final se lo devuelve.

En `benchmarks/range_match` el despacho pasa de nueve ramas a ninguna y `match`
de 17 a 7 ns por iteración (mediana de siete pasadas fijadas a un núcleo), con
el programa completo en 1,89 G de ciclos frente a 2,09 G de `cc -O2` y 2,00 G de
`rustc -O`. Las instrucciones suben (2,05 → 2,61 G) porque se evalúan todos los
cuerpos; ese bucle no las satura. Las cadenas de `if` del benchmark no son un
`match` y no cambian. Detalle en `benchmarks/range_match/RESULTS.md`; tests:
`test_match_selects_contiguous_range_bands_with_conditional_moves`,
`test_match_keeps_the_chain_when_a_band_body_is_not_pure`,
`test_branchless_range_bands_pick_the_same_arm_as_the_chain`.

## 25. Los contenedores: formateo y condición sin booleano (2026-12-20)

Revisión de los benchmarks más desfavorables. Los peores son los contenedores:
`std::hashmap` paga 1,2x a 1,5x lo de C en `insert`, `lookup` y `update`, y
`hashset` y `dict` hasta 3x lo de Rust. Las cifras de
`benchmarks/containers/RESULTS.md` estaban viejas (114 ns de `insert` a 10 000
miembros frente a 74 ns hoy): el inliner de hojas con referencias ya las había
mejorado.

Dos arreglos, un techo medido, y una lección.

**`string_append_i64` escribe dos dígitos por iteración** (`stdlib/std/string/string.asm`).
El bucle antiguo dividía por diez con el recíproco de 64 bits una vez por
dígito: es una cadena dependiente de ocho ciclos por dígito, y cada dígito se
guardaba con su propio `mov byte`. Ahora toma dos dígitos por vuelta de una
tabla de 100 pares en `.rodata`, dividiendo por cien con el recíproco de 32
bits `0x51EB851F` y `shr edx, 5`, que es exacto para todo `u32` (el de 64 bits
para /100 no existe: `e = 44 > 2^4`, por eso un valor a partir de 2^32 se pela
de uno en uno con el recíproco exacto de diez y luego el bucle rápido termina).
El constructor se queda en RDI, así que no hay `push`/`pop` de R12.
Instrucciones del bucle aislado: 3,41 G → 2,85 G (−16 %). El formateo de
`containers` pasa de 21-24 a 16-17 ns; `dict`, que formatea dos claves por
vuelta, de 48 a 37 ns.

**Un intento revertido, y dónde estaba la divergencia de verdad.** Quitar el
booleano materializado de un `if` cuya comparación no se puede nombrar en una
instrucción (por ejemplo `p[l] as i64 == needle`, donde el lado izquierdo es un
cast de una carga) bajaba el bucle escalar de control de `hashset` de 13 a 10
instrucciones por byte y acortaba la cadena de dependencias, pero los ciclos del
bucle aislado no cambiaban. Se revirtió. La sospecha era que además rompía la
paridad entre los dos ports del peephole; al comprobarlo resultó que **no**: los
dos ports coinciden en cada trozo de `benchmarks/containers` y en los casos
retorcidos que ahora cubre `test_both_peephole_backends_agree_on_the_tricky_shapes`
(productos `mov`+`cmp` con mismo registro, `store`+`load` de un hueco, copias con
`lea`, `push`/`pop` de fuera del marco, `shl`+`sar`).

El texto sí difiere entre las dos configuraciones (358 líneas tras el primer
pase), pero no por el peephole: el código generado antes del peephole es
idéntico byte a byte. La diferencia entra en `eliminate_redundant_xmm_parking`
(`protea/codegen/xmm.py`), que consulta `accel.ast_var_counts` y
`accel.ast_updated_var_names`. Apagar esos ayudantes de uno en uno no reproduce
el texto de la ruta Python, así que falta aislar cuál diverge y en qué caso.
Las dos rutas son correctas —1429 tests con acelerador, 1426 y 5 saltados sin el
`.so`— y el procedimiento queda en `TODO.md`.

**La sonda de `hashmap_find` ya no tiene marcos.** El motivo de los cinco
registros callee-saved era `repe cmpsb`, que necesita RDI, RSI y RCX a la vez, y
el arranque de esa instrucción se paga en cada ranura candidata. Ahora usa sólo
registros volátiles (RDI ranuras, RDX máscara, RSI origen, R8 longitud, R9 hash,
R10 ranura; RAX/RCX/R11 de trabajo), compara cuatro bytes por vuelta con base
fija y la cola byte a byte, y acota el recorrido comparando con la ranura de
partida. `lookup` 63 → 50 ns y `remove` 62 → 50 ns a 10 000 miembros.

**El salto final acepta punteros que no apunten al marco propio.** Sólo con
tipos escalares, `hashmap::find` no podía saltar a `hashmap_find`. Ahora
`_tail_call_target` acepta un puntero calculado desde parámetros, globales o el
montículo (`_tail_pointer_stays_outside_the_frame`) y rechaza `&local`, más de
seis argumentos y registros que el desmontaje restaura; `find` acaba en
`lea rsp, [rbp-16]; pop r12; pop rbx; leave; jmp hashmap_find`. Con la sonda
nueva, `lookup` queda en 50 ns y `remove` en 50, por delante de C.

**La lección: estos bucles no están limitados por instrucciones.** Medido con
`perf stat` sobre el bucle aislado (`taskset -c 0`), las dos versiones del
escaneo de bytes dan los mismos ciclos (≈1,75 G en el núcleo grande) aunque la
nueva tenga un 20 % menos de instrucciones; el formateo aislado también queda
dentro del ruido (0,73-0,79 G frente a 0,76 G). Están limitados por latencia y
número de saltos. Por eso el hueco frente a C se cerró con marcos de llamada y
con la sonda, no con instrucciones. Lo que queda es el hueco de ramas: cada
consulta pasa por `get_or` y `find` porque el inliner no acepta un cuerpo con
bucles y tiendas.

## 26. La última expresión de un `if` usada como sentencia (2026-12-21)

`orb_drift` no podía borrar pistas en el editor: el botón `-` llamaba a
`remove_editor_section`, que devolvía `true` y no cambiaba nada. La causa no
estaba en el juego sino en el parser.

Una rama de `if` se analiza con cola permitida, porque la rama puede ser el
valor de su padre: `fn f() -> i64 { if c { 1 } else { 2 } }` necesita que `1` y
`2` sean el retorno. Pero esa permisión se heredaba sin condición. Cuando el
`if` era una **sentencia**, la última expresión de su rama se marcaba como cola
y el generador la emitía como `ret` de la función. Así:

```protea
while i < sections {
    if i != remove_index { built.push((*score)[masks_at + i]) }
    i += 1;
}
```

compilaba a `if i != remove_index { ret built.push(...) }`: la función volvía con
el resultado de `push` (`true`) y se saltaba todo lo que venía después. Se veía
en el IR: `ret ...__push(...)  ; implicit` dentro del `if`, y ninguna sentencia
posterior. El juego recibía `true` y la tabla quedaba igual, por eso el botón de
quitar una sección no hacía nada y el de añadir sí.

El arreglo está en `parse_block` (`protea/parser.py`): al cerrar un bloque,
`_normalize_tail_positions` deja una cola sólo en el último enunciado, y
`_demote_tails` convierte las colas de los demás en `expr` (valor descartado),
también dentro de las ramas de un `if`, de las ramas de un `match` y de los
bloques anidados. Una cola en posición de valor se conserva: si el último
enunciado es un `if`, sus ramas siguen en posición de valor, de forma recursiva,
que es lo que mantiene funcionando `fn pick(c) -> i64 { if c { 1 } else { 2 } }`.

Pruebas: `tests/test_compiler.py::ImplicitTailInsideStatementTests` cubre las dos
caras (una sentencia después del `if` con `push` sí se ejecuta; un `if` en
posición de cola sigue devolviendo su rama, también anidado). Sin el arreglo, la
primera falla.
