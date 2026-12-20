# `match` con rangos frente a cadenas de `if`, C y Rust

Fecha: 2026-12-20. Fuente: `benchmark.p`, `benchmark.c`, `benchmark.rs`
(20.000.000 iteraciones por variante). Binarios: `-O2` en Protea y C, `-O` en
Rust, fijados a un núcleo con `taskset -c 0`.

Cada variante recibe el mismo flujo de enteros de 64 bits (`-100..1199`,
incluyendo el caso por defecto) y devuelve `y * K + banda`, de modo que el
optimizador no puede convertir la función en una tabla constante. `y` también
sale del generador, para que ningún compilador lo propague como constante.
Cada variante corre en **su propio bucle**: la elección de variante ya no está
dentro de la región medida, así que las tres columnas miden la misma forma.

## Resultados

Mediana de siete ejecuciones intercaladas de cada binario, ns por iteración:

| Variante | Protea | C (`cc -O2`) | Rust (`rustc -O`) |
|---|---:|---:|---:|
| `match` con rangos | **7** | 16 | 15 |
| `if x < bound` ascendente | **16** | 15 | 14 |
| `if x <= bound` ascendente | **16** | 15 | 14 |
| `if x > bound` descendente | **16** | 14 | 14 |

Las cuatro variantes producen el mismo checksum (`813546738`), así que el
trabajo útil es idéntico en los tres lenguajes.

`perf stat` sobre el programa completo (80 M iteraciones, cuatro bucles):

| | ciclos | instrucciones | fallos de predicción |
|---|---:|---:|---:|
| Protea | **1,89 G** | 2,61 G | 53,6 M |
| C `-O2` | 2,09 G | 1,90 G | 68,5 M |
| Rust `-O` | 2,00 G | 2,01 G | 59,0 M |

Protea hace más instrucciones que C y Rust y aun así menos ciclos. El `match`
ya no tiene ramas (sección «El despacho sin ramas», abajo) y perdió sus 18 M de
fallos de predicción; los 53,6 M que quedan son del bucle de la cadena de `if`
(0,9 por llamada), que no pasa por esta bajada.

Al empezar esta ronda Protea medía 2,70 G de ciclos y 2,63 G de instrucciones,
así que el bucle y el despacho juntos cuestan ahora un 15 % menos de ciclos.

## Qué cambió

1. **Un `jmp` a un `ret` suelto es ese `ret`.** Todas las ramas de una cadena
   saltaban a una única etiqueta de retorno; si esa etiqueta es un `ret` pelado
   (función sin epílogo), cada brazo vuelve por su cuenta y desaparece una rama
   por llamada. Fue la ganancia más grande de la ronda: 20 → 17 ns de golpe.
2. **Un local `u64` se actualiza en sitio.** Los dos anchos de 64 bits envuelven
   igual y no necesitan normalización, así que
   `state = state * K + C` es `imul` + `add` sobre el propio registro, como en C,
   en vez de pasar por RAX.
3. **Las dos constantes anchas del LCG se cargan una vez** en el prólogo y se
   usan desde su registro, en vez de rematerializarse con `mov r10, imm64` en
   cada vuelta. El presupuesto de constantes ahora cuenta sólo los registros
   realmente libres.
4. **`(x >> k) & mask` sin máscara** cuando el desplazamiento lógico de un valor
   sin signo ya limpió esos bits (`and rax, 2047` tras `shr rax, 54`).
5. **`imul rax, src, imm` de tres operandos** para un factor en registro, en vez
   de `mov` + `imul`.
6. **El escrutinio del `match` se copia con un solo `mov`** desde su registro de
   origen, y el último brazo, si es un comodín, se emite como caída del despacho:
   la cadena termina sin salto.

El despacho bajaba antes cada rango a **dos** comparaciones (límite inferior y
superior). Ahora detecta brazos de rango **contiguos y ordenados** y emite una
comparación por banda, con el salto invertido para caer en la banda siguiente:

```asm
match_ranges:
    cmp r8, -100
    jl  .L_match_ranges_match_test_18      ; por debajo de la primera banda
    cmp r8, 49
    jle .L_match_ranges_match_arm_1
    cmp r8, 199
    jle .L_match_ranges_match_arm_2
    ...
```

El límite inferior de las bandas 2..n ya lo garantiza el fallo del límite
superior anterior, así que sólo la primera banda lo comprueba. Se exige que la
banda sea un único patrón de rango, sin `guard` y no vacío; cualquier otra cosa
(una banda con hueco, un `|`, un `guard`, una banda vacía) parte la cadena y
conserva las dos comparaciones.

El bucle completo, ya con estos cambios:

```asm
.L_loop_match_ranges_while_1:
    imul rbx, r15                 ; state *= K
    add rbx, r14                  ; state += C
    mov rdi, rbx
    shr rdi, 54
    sub rdi, 100                  ; x
    mov rsi, rbx
    shr rsi, 40
    and rsi, 7                    ; y
    call match_ranges
    add r13, rax
    inc r12
    cmp r12, 20000000
    jne .L_loop_match_ranges_while_1
```

(Cuerpo de 2026-12-20, tras las dos reglas de peephole de la última sección: el
valor se construye directamente en el registro de argumento y `y` ya no pasa
por la pila. C escribe lo mismo, sólo que su contador es `sub rcx, 1`.)

## Qué queda frente a C y Rust

El hueco se ha estrechado de ~1,3x a ~1,1x en ciclos. Medido por separado, el
bucle de llamada ya cuesta lo mismo que el de C (2-3 ns por iteración en los dos
lenguajes): toda la diferencia restante está en la función de despacho, que
tiene **ocho** ramas condicionales frente a las **seis** que emite gcc (fusiona
dos bandas) y las cinco más una cola sin ramas de Rust.

Un binario de prueba con sólo la cadena de `if` y su bucle LCG da 16 ns por
llamada en Protea frente a 15 en C (634 M ciclos frente a 619 M, 0,9 fallos de
predicción por llamada en los dos casos). De las ~4 instrucciones por iteración
que quedaban, las dos copias a los registros de argumento y el `store`/`load` de
`y` ya no están (sección siguiente); el resto es el `inc`/`cmp`/`jne` del
contador, que necesita o un registro menos o que los locales nazcan directamente
en `rdi`/`rsi`, algo que hoy se descarta por riesgo de pisarse con el reparto de
argumentos de una llamada.

## Actualización 2026-12-20: el valor nace en el registro de argumento

El bucle tenía tres instrucciones que sólo movían un valor ya calculado. Dos
reglas nuevas del peephole las quitan, y las dos son generales, no específicas
de este benchmark:

1. **Reenvío de un `store` a su recarga.** `mov qword [rbp - 48], rax` seguido
de `mov rsi, qword [rbp - 48]` se queda en `mov rsi, rax`, y si ese slot no
tiene más lectores en el fragmento el `store` desaparece. Nada puede escribir
el registro ni tocar el slot entre las dos instrucciones, una rama o un `call`
cortan la ventana, y el conteo va por dirección de frame (`[rbp - 48]`), no por
el texto completo, para que otro ancho de acceso cuente como lector.
2. **El cálculo termina en el registro de destino.** `mov r9, rbx` / `shr r9, 54`
/ `sub r9, 100` / `mov rdi, r9` pasa a `mov rdi, rbx` / `shr rdi, 54` /
`sub rdi, 100`: si el registro construido muere después de la copia, el destino
no se toca en medio y ninguna línea nombra la familia por otro alias (`al`,
`eax`), el rename no puede cambiar lo que ve una instrucción posterior. Una
instrucción de por medio que construya una dirección (`[rax + ...]`) o un `call`
indirecto por el registro cortan la ventana.

Medido con `perf stat` sobre el programa completo (tres pasadas, `taskset -c 0`):

| | ciclos | instrucciones |
|---|---:|---:|
| antes de la ronda | 2,28 G | 2,29 G |
| sólo reenvío de `store` | 2,27 G | 2,21 G |
| sólo copia final | 2,27 G | 2,21 G |
| las dos + bucle alineado a 32 (estado intermedio) | 2,37 G | 2,05 G |
| **las dos + bucle alineado a 64** | **2,25 G** | **2,05 G** |

Dos lecciones de la tabla. La primera: este bucle no está limitado por
instrucciones (quitar un 10 % de instrucciones no movió los ciclos por sí solo);
lo que manda son los 0,9 fallos de predicción por llamada del despacho. La
segunda: la colocación del bucle pesa más que las tres instrucciones. El mismo
cuerpo de 13 instrucciones cuesta 2,30 G de ciclos alineado a 16, 2,37 G a 32 y
2,24 G a 64, y el cuerpo viejo de 16 instrucciones también baja a 2,245 G con
alineado a 64, así que la ganancia de `align 64` no viene de las reglas. Por eso
`protea/codegen/loops.py` alinea los bucles a 64 bytes: en `benchmarks/calls` el
total queda igual (982-998 M de ciclos en los dos alineados) y en
`benchmarks/arrays` y `benchmarks/math` la diferencia está dentro de ±0,5 %.

Tiempo de pared, mediana de siete pasadas intercaladas: 17 / 16 / 16 / 17 ns,
las mismas cifras que antes de la ronda. El reloj de esta máquina no resuelve un
1,8 % de ciclos a 17 ns, así que la mejora se afirma en ciclos e instrucciones,
no en nanosegundos.

Lo que queda: el despacho (ocho ramas contra seis de gcc y cinco de Rust) y los
0,9 fallos de predicción por llamada. El bucle ya tiene la forma de C salvo el
contador.

## Actualización 2026-12-20: el despacho sin ramas

Con el bucle ya igual a C, la diferencia que quedaba eran las ramas del
despacho: ocho bandas más el caso por defecto, con 0,9 fallos de predicción por
llamada sobre un flujo de entrada pseudoaleatorio. Para un flujo así ninguna
rama se predice: cada prueba que se toma es un fallo.

El `match` de este benchmark cumple la condición para no tener ramas: bandas
ordenadas y contiguas, un comodín al final y un cuerpo entero puro por brazo.
Con esa forma se evalúa **cada** valor de banda y se guarda el de la última
banda cuyo inicio alcanza el escrutinio, que para bandas ordenadas y contiguas
es el mismo brazo que elegiría la cadena. Una comparación final devuelve al
comodín los valores por encima de la última banda:

```
match_ranges:
    mov r8, rdi
    imul rax, rsi, 29
    add rax, 9                     ; comodín
    mov r9, rax                    ; selección
    lea rax, [rsi + rsi*2]
    add rax, 1
    cmp r8, -100
    cmovge r9, rax
    lea rax, [rsi + rsi*4]
    add rax, 2
    cmp r8, 50
    cmovge r9, rax
    ...                            ; una vez por banda
    imul rax, rsi, 29
    add rax, 9                     ; comodín otra vez
    cmp r8, 1100
    cmovge r9, rax
    mov rax, r9
    ret
```

`_branchless_range_arms` y `_try_gen_branchless_range_match`
(`protea/codegen/intrinsic_ops.py`) aceptan de 3 a 12 brazos de un solo rango,
sin `guard` ni binding, cuyas bandas continúan la anterior, cada cuerpo entero
y puro, y un comodín al final. Un hueco o un solape conservan la cadena (un
valor del hueco tomaría la banda siguiente); también un cuerpo con llamada o
lectura de memoria, un `guard`, un binding, más de doce bandas, o un escrutinio
que viva en RAX, R10, R11 o RCX, que un cuerpo puro usa como temporal (un
desplazamiento variable usa `cl`).

Coste y medida: cada llamada evalúa los nueve cuerpos en vez de uno, así que las
instrucciones suben (2,05 → 2,61 G) y los fallos de predicción bajan
(71,7 → 53,6 M, que son los del bucle de `if`). El resultado neto:

| | ciclos | instrucciones | fallos | `match` ns/op |
|---|---:|---:|---:|---:|
| cadena de `cmp` (antes) | 2,24 G | 2,05 G | 71,7 M | 17 |
| **cascada de `cmov`** | **1,89 G** | 2,61 G | 53,6 M | **7** |

`match` pasa de 17 a 7 ns por iteración, frente a 16 ns de C y 15 de Rust, y el
programa completo queda en 1,89 G de ciclos: por debajo de C (2,09 G) y de Rust
(2,00 G) por primera vez en este benchmark. Las tres filas de `if` no cambian
(16 ns): son cadenas de sentencias, no un `match`, y esta bajada no las alcanza.

## Reproducir

```
./proteac.py benchmarks/range_match/benchmark.p -O2 -o /tmp/range_match_p
cc -O2 -o /tmp/range_match_c benchmarks/range_match/benchmark.c
rustc -O --edition 2021 -o /tmp/range_match_rs benchmarks/range_match/benchmark.rs
taskset -c 0 /tmp/range_match_p
taskset -c 0 /tmp/range_match_c
taskset -c 0 /tmp/range_match_rs
```

## Recomendación

- Con este cambio, `match` con bandas contiguas y una cadena ascendente de `<`
  generan el mismo número de comparaciones; elegir uno u otro es cuestión de
  legibilidad.
- En código muy caliente siguen mandando las cadenas de `<` sólo por costumbre;
  ya no hay diferencia medible en el despacho.
