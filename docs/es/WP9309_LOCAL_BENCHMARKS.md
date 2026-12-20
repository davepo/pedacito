🌐 [English](../WP9309_LOCAL_BENCHMARKS.md) | **Español**

# WP-9309 G6c — Protocolo de benchmark local

Estado: **implementación + ventanas acotadas de calibración de desarrollo
ejecutadas; la matriz completa NO se ha ejecutado y G6c completo NO está
certificado.** Este documento describe el ejecutor de benchmark local, su
protocolo congelado y cómo leer su evidencia. **No se reclama aquí ninguna
medición de benchmark completa.** El ejecutor está implementado y validado sin
conexión (preflight, freeze, verify, report y **77** pruebas unitarias offline
del ejecutor; **211** en la suite dirigida de nueve archivos de la §6 del plan
= 134 del repo + 77 del ejecutor). Se ejecutaron ventanas acotadas de
calibración de desarrollo en los commits de calibración de desarrollo (§9
Historial de ejecuciones); la matriz completa de 2,208 celdas **no** se ha
ejecutado. Cada número que produzca una ejecución acotada o futura debe
provenir de recibos en crudo, nunca de este documento.

Paquete de trabajo: WP-9309 · Puerta: G6c · Ejecutor: `bench/wp9309/run.py` ·
Rama: `wp-9309-int` en el commit de planificación
`74febb6311053b4dbd59a362585cf98a6f7fda5f`.

Esto es herramienta solo de bench. No modifica código de producto, no hace
llamadas alojadas ni de pago y no descarga nada.

---

## 1. Alcance y corpus

Se programan dos corpus congelados, ambos verificados por hash antes de
cualquier inferencia:

| Corpus | Fuente | Tareas | Identidad (SHA-256) |
|---|---|---|---|
| Desarrollo | `v094_local_comparison_manifest.json` (WP-9501, esquema 1) | 32 | archivo `8649535635bee3cbeffbe7efa970261431efc6cb081bd9d498e3633b5c6da2a4`, registro `60a3d06fa236bfed4553ea660921e71eeffd9acbd815661514ae77acb1e1eff9` |
| LH7 heredado | `lh7_frozen_tasks.json` (bases de la ejecución v0.9.1 run01) | 30 | corpus `c0623801205a42c08ba3f2a8fd5a4db6801cd7e39b8f9bea477640556b216584` |

Las 32 tareas de desarrollo usan claves `suite:id` y comprenden **15
eval_fixture, 5 language_rubric, 4 noisy_workspace y 8 benchmark_build**. Dos
ids de tarea (`go-store-notfound`, `ts-format-price`) aparecen en más de un
suite, así que la clave `suite:id` — no el id pelado — es la identidad. El
ejecutor rechaza omisiones, duplicados, digestes que no coinciden y tareas
desconocidas.

El conjunto LH7 heredado son 6 tareas cada una en navegación, cambios
multi-turno, ediciones entre archivos, depuración y recuperación interrumpida.
Sus archivos fuente de fixtures son Python y aporta comprobaciones externas,
restricciones de preservación y rúbricas de intención humana. Las 30 se
ejecutan **sin cambios**. El ejecutor registra la brecha frente a los
requisitos más amplios de v0.9.3 de repositorio-real / lenguajes-diversos /
migración / greenfield / ambigüedad / UI / escala / ejecución-larga; los
fixtures complementarios deben solicitarse por separado a través de un custodio
confiable. El corpus nunca se redefine en silencio y los **holdouts
competitivos v0.9.8 nunca se accede**.

### Separación protegida (LH7)

Solo los **prompts** de tarea y los **archivos del espacio de trabajo** se
exponen al arnés medido. Los scripts del calificador (`holdout_script`), las
aseveraciones de respuesta, las rutas prohibidas y las rúbricas de intención
humana se mantienen **fuera del repositorio** en el corpus fuente verificado
por hash, representados en el manifiesto congelado solo por digestes, y leídos
en el momento de la calificación por el calificador independiente del ejecutor.
Las pruebas afirman que la vista del arnés (`lh7_harness_view`) no contiene
nada de ese material protegido.

---

## 2. Manifiesto de ejecución congelado

`freeze` construye un manifiesto de ejecución **exterior** versionado que cubre
ambos corpus, las ejecuciones reales, las bases y el entorno. Se escribe
**antes** de la inferencia. El existente `pedacito.comparison.validate_manifest`
(fixtures de desarrollo WP-9501) se conserva sin cambios y se usa para validar
el manifiesto interior de desarrollo; el manifiesto exterior es un esquema
nuevo (`WP-9309`/`G6c`).

El manifiesto congela, y marca explícitamente como no disponibles, los campos
siguientes:

- digestes de corpus/tarea/calificador/fixture (por `suite:id` y por
  `lh7:id`);
- identidades de wheels del constructor (candidate, v0.9.2, v0.9.5) y modo de
  instalación;
- modelo/GGUF/compañero/plantilla/servidor/backend/args/muestreo/razonamiento/
  herramientas/contexto/endpoint/hardware/driver/SO;
- semillas, programación ordenada, permisos, límites y telemetría;
- identidades de wheels de base.

Los hashes de pesos se calculan solo cuando se configura una ruta GGUF local;
de lo contrario cada nivel se registra con
`weight_hash_status: "unavailable"` (o `"skipped-at-request"`), nunca
fabricado.

---

## 3. Comandos

Todos los comandos reciben una configuración TOML (ver
`bench/wp9309/config.example.toml`) y un directorio de salida **fuera del
repositorio**. El ejecutor rechaza rutas de evidencia dentro del árbol de
trabajo.

```bash
# Preflight de solo lectura: inventario de servidor/modelo en loopback, hashes
# de wheels, sondas del comparador, aislamiento bwrap/red/credenciales,
# controles adversos offline. NUNCA ejecuta inferencia del modelo.
python bench/wp9309/run.py preflight --config "$CONFIG" --out "$OUT"

# Construye el manifiesto exterior de ejecución congelado + la programación
# determinista.
python bench/wp9309/run.py freeze --config "$CONFIG" --out "$OUT" \
    [--run-id ID] [--phase development-calibration|final-frozen-candidate] \
    [--skip-weight-hashes]

# Ejecuta un carril bajo un tope de ventana duro, con checkpoint/reanudación.
python bench/wp9309/run.py execute --manifest "$OUT/manifest.json" \
    --lane development --window-seconds 14400 --resume
python bench/wp9309/run.py execute --manifest "$OUT/manifest.json" \
    --lane lh7 --window-seconds 14400 --resume

# Re-verifica la integridad de la evidencia, los hashes de recibos y la
# cobertura.
python bench/wp9309/run.py verify --manifest "$OUT/manifest.json"

# Agrega scorecards (por corpus × arnés × modelo × contexto × frío/caliente ×
# rep).
python bench/wp9309/run.py report --manifest "$OUT/manifest.json" \
    [--v095 /path/to/lh7_eval_095.json]
```

`execute` solo se ha ejecutado en **ventanas acotadas de calibración de
desarrollo** (§9 Historial de ejecuciones), nunca como la matriz completa de
2,208 celdas, y siempre contra el servidor Lemonade local en loopback con cero
llamadas alojadas/de pago. Las pruebas unitarias offline lo ejercitan con
servidores falsos y clientes guionizados. La matriz completa y la cualificación
completa de G6c siguen sin ejecutarse/sin verificarse.

### Configuración y rutas de evidencia

- Ejemplo de configuración: `bench/wp9309/config.example.toml`.
- Raíz de evidencia por defecto (config `paths.evidence_root`):
  `$REF/v096-runs/run-001/bench/wp9309/<artifact-sha256>/<run-id>/`, escrita a
  través del manejo de evidencia autorizado por el coordinador. Los cuerpos
  privados de fixtures/graduadores quedan fuera del repositorio.
- Evidencia por ejecución: `manifest.json`, `inventory.json`, `schedule.json`,
  `comparator-probes.json`, `attempts.jsonl`, `events.jsonl`,
  `telemetry.jsonl` (vía sampler), `graders/`, `verification.json`,
  `scorecard.{json,md}`, `cleanup.json`, `checkpoint.json`,
  `quarantine.jsonl` (en caso de discrepancia) y un inventario
  `sha256sums.json`.

---

## 4. Protocolo de ejecución

### Programación

Semilla congelada **20260903**. Una barajada de tareas con semilla por corpus,
idéntica entre brazos/niveles/contextos para que las celdas permanezcan
emparejadas. Los bloques iteran brazo → nivel → contexto → repetición, de modo
que la repetición 0 (fría) mantiene el modelo cargado entre las repeticiones
1..n (caliente).

- **Desarrollo:** 32 tareas × 4 niveles primarios (Qwen3.5-4B, Qwopus-3.5-9B,
  Qwen3-14B, Qwen3.8-27B) × contextos 8192/16384 × 3 repeticiones con semilla =
  **768 observaciones raíz**, incluyendo **192 construcciones**.
- **LH7:** 30 tareas × niveles × contextos × repeticiones para el brazo
  candidate y los brazos de base v0.9.2 = **1,440 observaciones**; un arnés
  externo verificado añadiría 720 y la base publicada v0.9.5 otros 720 —
  **solo cuando** estén READY con un perfil local aislado verificado.
  **Guardia de despacho de brazo:** cada celda se despacha en su `arm`. Un
  brazo no-candidate sin entorno/comando aislado configurado/verificado emite
  un recibo `attempt-blocked` (`<arm>-arm-unconfigured` / `-unverified`) y el
  **arnés candidate nunca se invoca en su lugar**; un brazo configurado se
  despacha a ese entorno/comando aislado y estampa en el recibo la identidad de
  artefacto/wheel SHA **real** de ese brazo (plan §4B).
- El nivel opcional separado de **35B** y las observaciones de contexto
  **32768** son extensiones presupuestadas por separado, **no ejecutadas por
  defecto**, sin extrapolación desde otros contextos.

### Frío/caliente y límites

- Una tarea activa y un LLM cargado; uso exclusivo de GPU/servidor.
- La repetición 0 se ejecuta **en frío**: confirmar descarga y salud vacía,
  cargar el modelo prescrito, verificar salud y contexto real. Las repeticiones
  1 y 2 se ejecutan **en caliente** contra el mismo modelo cargado con espacio
  de trabajo, sesión y estado de perfil nuevos; se registra la reutilización
  observada de prefijo/caché. Sin calentamiento de corpus no registrado.
- Límites heredados: **180 s** de reloj de pared por intento, **180 s** de tope
  del calificador, como máximo **2** rondas de reparación y **2** reintentos,
  **cero** gasto alojado. El tope de reloj de pared se **aplica** alrededor de
  cada intento del arnés (un watchdog genera un `timeout` registrado, un fallo
  de infraestructura elegible); el plazo de la ventana también se vuelve a
  comprobar **entre reintentos** para que una ventana tocada por el tope nunca
  inicie otro intento. Si el tope impide que una construcción termine, eso se
  registra.
- Descarga final y comprobación de salud después de cada ventana.

### Separación de reintentos / reparación

Los reintentos se aplican **solo** a fallos de infraestructura elegibles
declarados (`timeout`, `server_error`, `sandbox_failure`, `crash`). Un
resultado calificado (fallo de prueba, respuesta incorrecta, manipulación)
**nunca** se reintenta. Un retry se registra como su propio recibo
(`attempt_kind: "retry"`) y **nunca sustituye a una repetición programada**; la
etiqueta frío/caliente del protocolo no se re-etiqueta. Los primeros fallos y
los reintentos infructuosos se conservan. Las reparaciones del modelo, los
reintentos, las aprobaciones/correcciones humanas y las llamadas redundantes
son observaciones separadas — el ejecutor **no** proxy-a las correcciones
humanas desde llamadas de reparación ni desde desajustes de búsqueda (el
defecto anterior).

### Construcciones

Las 8 tareas `benchmark_build` usan la **ruta real de generación de scaffold**
(`benchmarks.run_benchmark` con `generator=None`, es decir
`pedacito.scaffold.run_new` con `apply=True`). **Nunca** se sustituye un
generador sintético por una fila puntuada. Una raíz de construcción se verifica
solo cuando la generación tuvo éxito **y** pasan las suites congeladas de
pruebas del modelo y la rúbrica oculta (holdout). Se retienen el digest del
proyecto generado y los resultados independientes.

### Reanudación, cuarentena y reglas de parada

Los recibos de intento se añaden atómicamente con un hash de contenido. La
reanudación solo después de comprobar los hashes del candidate, del manifiesto,
del fixture, del calificador, del entorno y de los recibos completados. Las
ejecuciones con discrepancia se ponen **en cuarentena** (`quarantine.jsonl`),
nunca se puntúan. Las observaciones interrumpidas retienen su tiempo
transcurrido real. El ejecutor se detiene de inmediato ante tráfico prohibido,
modelo equivocado, exposición del calificador, corrupción de archivos
protegidos, pérdida inexplicable de evidencia o escape del sandbox, conservando
la cobertura parcial y marcando las obligaciones restantes como **BLOCKED**. Un
tope de ventana duro dispara una parada limpia, una descarga y `cleanup.json`.

### Red y aislamiento

Se eliminan las credenciales de proveedor, las variables de proxy y la
configuración personal. Se niegan la salida externa, las redirecciones, las
descargas, los retrocesos automáticos y la telemetría; solo se permite el
destino exacto de loopback Lemonade del controlador confiable (impuesto por
`GuardedHTTP`, que rechaza cualquier otra URL). Las pruebas y graduadores
generados se ejecutan sin acceso de red en sandbox `bwrap` desechables con el
espacio de trabajo como único montaje escribible y sin acceso al home del host
ni al árbol de fuentes. La imposición de `bwrap` se prueba con preflight antes
de depender de ella.

---

## 5. Primera acción útil (predeclarada)

La primera acción útil es **la primera acción observable relevante para la
tarea del arnés medido**: (a) un paso de lectura/búsqueda o una observación de
herramienta cuyo contenido apunta a un archivo del fixture/espacio de trabajo de
la tarea, (b) una edición válida aplicada, o (c) para tareas de
pregunta/navegación, la primera respuesta que cita al menos un archivo del
espacio de trabajo de la tarea. **La simple llegada de una respuesta nunca es
una acción útil** — el defecto del ejecutor anterior de tratar la primera
respuesta como acción útil no se hereda.

Dado que el arnés de producto actual registra pasos sin marcas de tiempo por
paso, la época observada se informa como **cota** (inferior = retorno de la
llamada anterior, superior = el tiempo de la solicitud de la llamada cuyos
mensajes transportaron primero la observación de la acción). Los valores no
observables quedan `null` con una marca de ausencia.

---

## 6. Interpretación del scorecard

`report` emite `scorecard.json` / `scorecard.md` por
**corpus × arnés × modelo real × contexto × frío/caliente × repetición**:

- raíces programadas / intentadas / medidas / fallidas / bloqueadas /
  verificadas independientemente;
- conteos/tasas de resueltas al primer intento y finales;
- resueltas verificadas por hora usando el **tiempo total transcurrido
  incluyendo intentos fallidos, reintentos, cargas, cambios y calificación**;
- p50/p95 de completitud de raíz (calculado independientemente de
  `lh7_scorecard`, cuyos percentiles de latencia usan duraciones de intento y
  cuyas bandas de nivel pueden agrupar 4B/9B/14B), latencia de primera acción
  útil, intentos, intervenciones humanas, reparaciones del modelo, llamadas
  redundantes, tokens de prompt/salida, tokens de prompt por resolución,
  reutilización de caché y memoria;
- intervalos de confianza y diferencias emparejadas usando **bootstrap
  agrupado por tarea** (con semilla, determinista), más dispersión a nivel de
  repetición y conteos de muestra. El **IC de resueltas/hora** es un bootstrap
  agrupado por tarea sobre pares `(verified, total elapsed seconds)` por raíz,
  recomputando `verified·3600/elapsed` por remuestreo, de modo que sus unidades
  coinciden con `verified_solves_per_hour` (no es un IC de tasa de aprobación);
  el método se registra en `solves_per_hour_ci_method` de cada celda.

Reglas impuestas por el ejecutor y afirmadas por pruebas:

- los intentos se **deduplican por repetición**; un éxito repetido nunca cuenta
  como raíz única adicional;
- **todos** los recibos de una raíz (primario, reintentos y intentos
  bloqueados/sin terminar) contribuyen a `elapsed_seconds`; los tokens, las
  reparaciones del modelo y la memoria se agregan a través de cada intento
  terminado;
- una raíz está **verificada** solo cuando su resultado final pasó **y** ningún
  intento aprobado (incluido un retry) lleva `pending_human_review` — un retry
  que pasa con pendiente sigue pendiente, nunca verificado;
- **los contadores desconocidos quedan `null`** con cobertura — nunca un cero
  fabricado; `redundant_calls` **nunca se proxy-a desde `search_mismatches`**
  (el plan §2 prohíbe proxies de reparación/búsqueda) y queda `null` con una
  marca `redundant-calls-unobservable` a menos que exista una métrica real de
  llamadas redundantes; `model_repairs` de la construcción se lee de
  `repair_rounds` del resultado de la construcción;
- **cero resoluciones es explícito** (`zero_solves: true`); las ratios por
  resolución indefinidas son `null`;
- **ni una fila faltante, un comparador no disponible, una revisión humana sin
  terminar ni una wheel solo de desarrollo gana una pasada de cualificación**;
  las raíces bloqueadas nunca son pass;
- las raíces LH7 con passes automáticos pero **revisión de intención humana
  pendiente** se registran como pendientes, no verificadas;
- los recibos se **validan (hash, run id, identidad del manifiesto, digestes de
  tarea) antes de puntuar**; los recibos corruptos/de otra ejecución se ponen
  en cuarentena y se excluyen, y el conteo de exclusiones se muestra en
  `scorecard.excluded_receipts`;
- la fase de medición se etiqueta (**development-calibration** vs
  **final-frozen-candidate**); los carriles hosted/hybrid están **sin
  ejecutar**.

### Objetivos y comparaciones

Objetivos contra v0.9.2 emparejado: **+25%** resueltas verificadas por hora,
**+10 pp** al primer intento, **−30%** intervenciones correctivas, **−40%**
llamadas redundantes, **−25%** tokens de prompt por resolución, **−25%** tiempo
hasta la primera acción útil. Los fallos, las causas, la incertidumbre y las
regresiones individuales de niveles pequeños se publican. Las comparaciones
históricas con v0.9.5 usan **solo la intersección comparable** y divulgan el
servidor, la wheel y el protocolo cambiados; los deltas quedan `null` hasta que
exista una observación actual completa de la misma intersección bajo este
protocolo.

---

## 7. Limitaciones y elementos no disponibles

Se ejecutaron ventanas acotadas de calibración de desarrollo (§9), pero la
**matriz completa de 2,208 celdas no se ha ejecutado y G6c completo NO está
certificado**. Lo siguiente sigue sin resolver o sin ejecutar y se registra
como tal, nunca fingido:

- **G6c completo NO certificado.** Evidencia faltante/insuficiente: el
  candidate es una **instalación editable de código fuente de calibración de
  desarrollo** (no la distribución exacta de wheel congelada G6b/WP-9628); se
  ejecutaron **0 observaciones holdout de LH7**; el **candidate final
  congelado**, la **cohort humana R13**, **hardware mayor (Apple Silicon /
  multi-GPU genuino)**, **un comparador externo compatible** y el **corpus
  protegido ampliado** están todos ausentes. No se reclama ninguna pasada de
  cualificación.
- **Cohort humana R13:** ≥10 nuevos usuarios independientes, objetivo ≥9/10
  completando en 300 s en caliente (frío y LAN por separado). Los benchmarks
  automatizados no pueden aportar evidencia de participantes. Se rastrea por
  separado.
- **Apple Silicon y multi-GPU genuino:** sin resolver. El host probado es Linux
  x86_64 con una RX 7900 XTX discreta de 24 GB más una GPU integrada; los
  gráficos integrados no establecen la cualificación multi-GPU-discreta.
- **Comparador externo sin probar:** los ejecutables de Pi, Aider, OpenCode,
  Claude y DeepSeek están ausentes del PATH; el CLI de OpenCode incluido en el
  escritorio no tiene un perfil local aislado verificado. `probe_comparators`
  informa `BLOCKED_UNAVAILABLE`/`BLOCKED_INCOMPATIBLE` con honestidad. No se
  usa ningún retroceso alojado. Una comparación externa compatible está
  **sin probar**.
- **Development vs wheel final:** las mediciones en el commit `74febb63` se
  etiquetan **calibración de desarrollo**. El candidate en el venv actual es
  una **instalación editable desde el árbol de fuentes del repositorio**
  (marcado en `inventory.json`); G6c final requiere la distribución congelada
  exacta G6b/WP-9628 en un entorno aislado con la wheel instalada, con
  cualificación fresca. Las wheels de smoke no relacionadas se excluyen.
- **Brecha de cobertura del corpus ampliado v0.9.3:** el conjunto LH7 heredado
  de 30 tareas no abarca el espacio completo de requisitos v0.9.3
  repositorio-real / lenguajes-diversos / migración / greenfield / ambigüedad /
  UI / escala / ejecución-larga; la brecha se registra.
- **Carriles hosted/hybrid:** sin ejecutar (prohibidos). Cero gasto alojado
  autorizado.
- **Nivel 35B y contexto 32768:** extensiones presupuestadas por separado, no
  ejecutadas por defecto.

### Huecos de código de producto (reportados por separado; no editados aquí)

Por alcance, el código de producto **no** se modificó. Se observaron dos huecos
y se reportan para un acotamiento por separado:

1. **Sin marcas de tiempo por paso en el log de pasos del arnés.** El tiempo de
   primera acción útil solo puede acotarse, no medirse exactamente (ver §5).
   Este es un hueco de instrumentación clase WP-9319.
2. **Los subprocessos de prueba/calificación dentro del producto no están en
   sandbox bwrap.** `evalrun`/`benchmarks` ejecutan sus subprocessos
   pytest/holdout en proceso bajo el entorno del arnés (sin entorno de red, HOME
   aislado) pero no dentro de un sandbox desechable. El ejecutor pone en
   sandbox las comprobaciones externas holdout de LH7 que controla; sandboxar
   los subprocessos de prueba del propio producto requeriría soporte del
   producto.

---

## 8. Declaración de honestidad

Ningún resultado de este documento es una medición de benchmark completa. Las
ventanas acotadas de calibración de desarrollo (§9) son parciales y se
etiquetan como tal; la matriz completa no se ha ejecutado. El ejecutor falla
cerrado: las filas faltantes son BLOCKED, los contadores desconocidos son null,
las cero resoluciones son explícitas, la revisión humana pendiente no es
verificada, los brazos de base bloqueados/no configurados nunca se puntúan como
resultados del candidate, y ningún agregado esconde una regresión de modelo
pequeño ni un fallo de integridad. La cualificación completa de G6c sigue
BLOCKED donde falta la evidencia requerida, y esta herramienta recibe solo un
veredicto de implementación — **no** autocertificación de cualificación de
benchmark.

---

## 9. Historial de ejecuciones (ventanas acotadas de calibración de desarrollo)

Estas fueron ventanas locales acotadas solo contra el servidor Lemonade en
loopback (cero llamadas alojadas/de pago, sin descargas). Son **parciales** y
**no** son evidencia de cualificación. La matriz completa de 2,208 celdas no se
ha ejecutado.

| Ventana (commit) | Resultado | Notas |
|---|---|---|
| `devcal-05b10cb2` | **bloqueada** | El execute en vivo se bloqueó en la carga del modelo (pre-fix). |
| `devcal-8d9b195a` | **parcial** — 5 medidas, 4 crashes pre-fix | Las celdas eval_fixture fallaron en una fila `steps` entera (sin recibo); se corrigió después. |
| `devcal-483c81a3` | **parcial** — 30 medidas (19 pass / 11 fail), 738 sin ejecutar | Solo el carril de desarrollo; LH7 no se ejecutó; la ventana se detuvo antes de completarse. |

> Un cuarto directorio, `devcal-604591eb`, contiene solo artefactos de
> freeze/preflight (sin `attempts.jsonl`, sin scorecard;
> `inference_performed: false`): nunca ejecutó una celda y no aporta ninguna
> medición.

Después de `483c81a3` una aceptación independiente devolvió FAIL (5 defectos
bloqueantes + 5 recomendados). Esos se corrigieron en la pasada de reparación
actual (despacho de brazo, base git de LH7, validación de recibos pre-puntuación,
agregación del scorecard, eliminación del proxy de llamadas redundantes,
stripping de entorno en vivo, identidad PCI de hardware, tope de reloj de pared,
mapeo de bandas de nivel y verificación cruzada de freeze), cada una con
pruebas de regresión offline. **No se ha ejecutado ninguna matriz en vivo desde
esas correcciones**; la siguiente ventana acotada debe ser re-autorizada por el
coordinador. Ninguna de estas ventanas constituye una pasada de cualificación
de G6c.