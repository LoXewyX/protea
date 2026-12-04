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

`ARG_REGS` es `rdi, rsi, rdx, rcx, r8, r9` (`protea/codegen.py:328`) y no hay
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

## 2. Parqueo completo de los hogares XMM en cada llamada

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

El `var buffer: u8[32768]` (`lib/std/os/os.p:95`) se materializa en la pila y se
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
- **Etiquetas vacías consecutivas** (`.L_escape_time_else_1:` seguida de
  `.L_escape_time_endif_2:`): ruido, sin coste en ejecución, pero engorda el
  archivo y complica leer el asm.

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

## 11. Detalles de calidad ya correctos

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

## Prioridad sugerida

| # | Cambio | Alcance | Riesgo |
|---|---|---|---|
| 1 | Argumentos/retornos `f64`/`f32` en XMM | `codegen.py` (ABI, prólogo, retorno, `extern`) | alto: afecta a todo el código generado y a los `extern` |
| 2 | Parqueo de hogares sólo si están vivos a través de la llamada | `codegen.py` + `eliminate_redundant_xmm_parking` | medio |
| 3 | Inliner con coste para cuerpos con memoria; `inline` en helpers de `x11` | `optimizer.py`, `lib/std/x11/x11.p` | medio |
| 4 | Asignación de registros para contadores y parámetros en bucles | `codegen.py` | medio |
| 5 | `new(n)` + `push` → almacenes directos | `optimizer.py` | medio |
| 6 | Diagnóstico de arrays de pila grandes; `getenv` sin 32 KiB | `codegen.py`/`semantics`, `lib/std/os/os.p` | bajo |
| 7 | Pase de limpieza del asm (movs, movzx, imul, etiquetas) | post-proceso del texto | bajo |
| 8 | Contracción `a*b+c` a FMA (opt-in) | `codegen.py` + bandera | medio |
| 9 | Carga única de constantes de bucle y pool de bits | `codegen.py` | bajo |
| 10 | CSE local de subexpresiones repetidas | `optimizer.py` | bajo |

Los puntos 6, 7, 9 y 10 son independientes y de bajo riesgo; el 1 es el que más
paga y el que más cuidado exige, porque cambia el contrato entre funciones
generadas y `extern`.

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
