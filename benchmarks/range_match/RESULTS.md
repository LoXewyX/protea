# `match` con rangos frente a cadenas de `if`

Fecha: 2026-12-14. Fuente: `benchmark.p` (20.000.000 iteraciones por variante).
Binario: `proteac.py benchmarks/range_match/benchmark.p -O2 -o /tmp/range_match`,
fijado a un núcleo con `taskset -c 0`.

Cada variante recibe el mismo flujo de enteros de 64 bits (`-100..1199`,
incluyendo el caso por defecto) y devuelve `y * K + banda`, de modo que el
optimizador no puede convertir la función en una tabla constante. El tiempo
incluye el bucle, la generación del número aleatorio y el `if` que elige la
variante, así que los valores absolutos no son el coste de una sola
comparación; lo que importa es la diferencia entre variantes medidas en el
mismo binario.

## Resultados

Cinco ejecuciones consecutivas, ns por iteración:

| Variante | Ejecuciones | Mediana |
|---|---|---|
| `match` con rangos | 24, 23, 23, 23, 23 | **23** |
| `if x < bound` ascendente | 20, 20, 20, 20, 20 | **20** |
| `if x <= bound` ascendente | 20, 20, 20, 20, 20 | **20** |
| `if x > bound` descendente | 21, 21, 21, 21, 21 | **21** |

Las cuatro variantes producen el mismo checksum (`708649103`), así que el
trabajo útil es idéntico.

## Por qué el `match` es más lento

El backend actual baja cada rango a **dos** comparaciones (límite inferior y
límite superior) más el salto al siguiente patrón:

```asm
match_ranges:
    cmp r8, -100
    jl  .L_match_ranges_match_next_pattern_21
    cmp r8, 49
    jg  .L_match_ranges_match_next_pattern_21
    jmp .L_match_ranges_match_arm_1
```

Una cadena de `if` ascendente sólo necesita **una** comparación por banda:

```asm
if_lt:
    cmp rdi, 50
    jl  .L_if_lt_arm_1
    cmp rdi, 200
    jl  .L_if_lt_arm_2
```

Con bandas contiguas y ordenadas, el límite inferior ya lo garantiza el fallo
de la banda anterior; comprobarlo otra vez es trabajo redundante. De ahí la
diferencia de ~13 % en este microbenchmark, no una diferencia del lenguaje.

## Recomendación

- En código caliente con bandas contiguas, usar la cadena ascendente de `<` /
  `<=` que genera una comparación por banda.
- Reservar `match` con rangos para código frío o cuando la legibilidad de las
  bandas compense el coste (selección de rareza, mensajes, configuración).
- La solución de fondo es del compilador: detectar brazos de rango contiguos y
  ordenados y bajar el conjunto a una cadena de un solo límite, o a una
  búsqueda binaria cuando hay muchas bandas. Eso permitiría escribir `match`
  sin pagar el segundo `cmp`.
