🌐 [English](../WP9309_LOCAL_BENCHMARKS.md) | **Español**

# WP-9309 G6c — Protocolo de benchmark local

Estado: **implementación + ventanas acotadas de calibración de desarrollo
ejecutadas + WP-9309 REPAIR 2 (hallazgos de diagnóstico D01–D16), REPAIR 3
(hallazgos de revisión independiente R2-F01–R2-F07), el seguimiento posterior
a REPAIR 3 (R3-F01–R3-F03), la actualización consumidora del registro de
acciones de WP-9309 para la telemetría de acciones de producto de WP-9630 y la
reparación offline de bench de G6c-prep (sonda `--version` del comparador +
residuales de la puerta final + política de proveedores de la configuración
aislada) aplicados; la matriz
completa NO se ha ejecutado y G6c completo sigue explícitamente BLOCKED — una
reparación offline no puede certificar la cualificación.** Este documento
describe el ejecutor de benchmark local, su protocolo congelado y cómo leer su
evidencia. **No se reclama aquí ninguna medición de benchmark completa.** El
ejecutor está implementado y validado sin conexión (preflight, freeze, verify,
report y **173** pruebas unitarias offline del ejecutor; **307** en la suite
dirigida de nueve archivos de la §6 del plan = 134 del repo + 173 del ejecutor).
Se ejecutaron ventanas acotadas de calibración de desarrollo en los commits de
calibración de desarrollo (§9 Historial de ejecuciones); la matriz completa
(núcleo 2,208 celdas; mínimo final 2,928 con un comparador externo verificado;
opcional 3,648 con la base publicada v0.9.5) **no** se ha ejecutado. Cada número
que produzca una ejecución acotada o futura debe provenir de recibos en crudo,
nunca de este documento.

Paquete de trabajo: WP-9309 · Puerta: G6c · Ejecutor: `bench/wp9309/run.py`
(versión `wp9309-g6c-5`) · Rama: `wp-9309-r2` en el commit base `02686081`
(v0.9.6-dev), con las correcciones WP-9309 REPAIR 1 (F01–F10), REPAIR 2
(D01–D16), REPAIR 3 (R2-F01–R2-F07) y el seguimiento posterior a REPAIR 3
(R3-F01–R3-F03). La cabeza aceptada pre-reparación fue
`4c6973ec`. La actualización consumidora actual
(`wp-9309-actionlog` en el commit base `2b7541c3`, que integró la telemetría de
acciones de producto de WP-9630) actualiza solo los consumidores de bench/docs:
aquí no se edita código de producto.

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
  instalación — la sección candidate registra la **ruta de la wheel, SHA-256,
  tamaño, versión de los metadatos de distribución, estado
  `direct_url`/editable, origen de importación real, `sys.prefix`, Python,
  SHA-256/versión del archivo del ejecutor, hash de la configuración y commit
  de fuente** (WP9309-D01/D02);
- modelo/GGUF/compañero/plantilla/servidor/backend/args/muestreo/razonamiento/
  herramientas/contexto/endpoint/hardware/driver/SO;
- semillas, programación ordenada, permisos, límites y telemetría;
- identidades de wheels de base;
- un **mapa de identidad de artefacto esperado por brazo**
  (`artifact_identities`: SHA de la wheel candidate; SHAs de las wheels
  v0.9.2/v0.9.5; digestes de binario/perfil/versión/configuración del
  comparador) usado para validar cada recibo contra su propio brazo
  (WP9309-D03);
- las **especificaciones verificadas de entorno/comando/perfil** y el **hash de
  configuración congelado** — execute rechaza la deriva frente a ellos
  (WP9309-D09/D10);
- la identidad exacta del **binario del ejecutor** (versión + SHA-256 del
  archivo).

Los hashes de pesos se calculan solo cuando se configura una ruta GGUF local;
de lo contrario cada nivel se registra con
`weight_hash_status: "unavailable"` (o `"skipped-at-request"`), nunca
fabricado. La **fase final (`final-frozen-candidate`) falla cerrada** ante
hashes de wheel faltantes/no coincidentes, imports candidate editables/de fuente
o no verificados, hashes de pesos omitidos de los **niveles primarios
programados** (el nivel opcional 35B solo se requiere cuando realmente se
programa — no se ejecuta por defecto), metadatos de
servidor/modelo/plantilla/muestreo/razonamiento/herramientas/contexto-efectivo
faltantes, y se rechazan `--force`/`--skip-weight-hashes` en esa fase
(WP9309-D02, WP9309-R2-F07).

El ejecutor de producción **nunca inserta la raíz del repositorio en
`sys.path`** (WP9309-D01): `pedacito` se resuelve solo desde el
site-packages instalado del intérprete, de modo que un árbol editable de fuente
del repo nunca puede opacar la wheel candidate instalada. La evidencia final se
ejecuta desde una copia inmutable del ejecutor fuera del repo/árbol candidate
(p. ej. `python -I <copia>/run.py` desde un cwd neutro); las raíces de repo de
fuente configuradas (`[candidate] source_repo_root`,
`[paths] source_repo_roots`) impulsan las comprobaciones de evidencia fuera del
repo y el registro del commit de fuente. Las aserciones de identidad aislada
del ejecutor/import verifican que el import del candidate resuelve bajo
site-packages y que ninguna ruta de fuente es importable como `pedacito`.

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
    [--v095 /path/to/lh7_eval_095.json] \
    [--human-review /path/to/revision_independiente.json]
```

`execute` solo se ha ejecutado en **ventanas acotadas de calibración de
desarrollo** (§9 Historial de ejecuciones), nunca como la matriz completa, y
siempre contra el servidor Lemonade local en loopback con cero llamadas
alojadas/de pago. Las pruebas unitarias offline lo ejercitan con servidores
falsos y clientes guionizados. La matriz completa y la cualificación completa
de G6c siguen sin ejecutarse/sin verificarse.

### Configuración y rutas de evidencia

- Ejemplo de configuración: `bench/wp9309/config.example.toml` — analizado con
  `tomllib` y con su esquema/forma afirmado por las pruebas offline. Lleva la
  sección de wheel candidate/repo de fuente, la sección de modelo/pesos, los
  metadatos de servidor backend/args/plantilla/muestreo/razonamiento/
  herramientas/contexto-efectivo, ejemplos de `[environments.<arm>]` en forma
  de dict completo para brazos de base/comparador, y
  `[comparators.known_paths]` + `[comparators.profiles.<nombre>]`.
- **Comportamiento de rutas de evidencia (alcance honesto):**
  `paths.evidence_root` es la raíz de evidencia permanente configurada; el
  ejecutor exige que la ruta de salida quede **fuera del árbol de trabajo del
  repositorio y fuera de cada raíz de repo de fuente configurada**
  (`_require_outside_repo`). La convención histórica de subruta
  `<artifact-sha256>/<run-id>` es una convención de manejo del coordinador,
  **no** algo que el ejecutor imponga o cree.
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
1..n (caliente). La etiqueta `harness` de cada celda es su **identidad real de
brazo** (`pedacito` candidate; `pedacito-v0.9.2`/`pedacito-v0.9.5` bases;
`pi`/`opencode`/`aider` comparadores) — nunca un "pedacito" general
(WP9309-D10).

- **Desarrollo:** 32 tareas × 4 niveles primarios (Qwen3.5-4B, Qwopus-3.5-9B,
  Qwen3-14B, Qwen3.8-27B) × contextos 8192/16384 × 3 repeticiones con semilla =
  **768 observaciones raíz**, incluyendo **192 construcciones**.
- **LH7:** 30 tareas × niveles × contextos × repeticiones para el brazo
  candidate y los brazos de base v0.9.2 = **1,440 observaciones**. El brazo
  `baseline_v092` se programa **siempre** (720 celdas); cuando su entorno
  aislado no está configurado/verificado, sus celdas se registran BLOCKED, nunca
  fingidas. Un arnés externo verificado añadiría 720 y la base publicada v0.9.5
  otros 720 — los brazos comparador/baseline_v095 se programan **solo cuando**
  están totalmente READY: sonda de producto READY + verificación independiente
  de perfil del bench + una especificación de entorno dict estricta verificada
  (WP9309-D06/D09/D10).
- **Conteos de matriz:** el freeze de desarrollo preservado lleva **2,208**
  celdas (768 dev + 720 LH7 candidate + 720 LH7 `baseline_v092`). El **mínimo
  final con un comparador externo verificado es 2,928** (768 + 1,440 + 720); la
  base publicada v0.9.5 opcional añade 720 → **3,648**.
- **Guardia de despacho de brazo:** cada celda se despacha en su `arm`. Un
  brazo no-candidate sin entorno/comando aislado configurado/verificado emite
  un recibo `attempt-blocked` (`<arm>-arm-unconfigured` / `-unverified`) y el
  **arnés candidate nunca se invoca en su lugar**; un brazo configurado se
  despacha a ese entorno/comando aislado (entorno estricto con allowlist,
  payload sanitizado, HOME/XDG por intento, subprocess matable) y estampa en el
  recibo la identidad de artefacto/wheel SHA **real** de ese brazo (plan §4B,
  WP9309-D03/D04).
- El nivel opcional separado de **35B** y las observaciones de contexto
  **32768** son extensiones presupuestadas por separado, **no ejecutadas por
  defecto**, sin extrapolación desde otros contextos.

### Frío/caliente y límites

- Una tarea activa y un LLM cargado; uso exclusivo de GPU/servidor; ejecución
  serializada (máximo concurrente 1).
- La repetición 0 se ejecuta **en frío**: confirmar descarga y salud vacía,
  cargar el modelo prescrito, verificar salud y contexto real. Las repeticiones
  1 y 2 se ejecutan **en caliente** contra el mismo modelo cargado con espacio
  de trabajo, sesión y estado de perfil por intento nuevos; se registra la
  reutilización observada de prefijo/caché. Sin calentamiento de corpus no
  registrado. El `physical_model_state` del recibo es veraz: `fresh-load` (frío,
  hubo carga), `loaded` (caliente, modelo ya cargado), `reloaded` (celda caliente
  tras reanudación de ventana que forzó una recarga) (WP9309-D10).
- Límites heredados: **180 s** de reloj de pared por intento, **180 s** de tope
  del calificador, como máximo **2** rondas de reparación y **2** reintentos,
  **cero** gasto alojado.
- **Tope de ventana duro (WP9309-D12):** el presupuesto de ventana restante se
  calcula antes de cada intento/reintento y el timeout del watchdog del intento
  se **acota por el tiempo restante**, de modo que un intento nunca puede
  exceder la ventana por el tope completo; cualquier exceso se registra
  explícitamente (marca `window-overrun` + `window_overrun_s`). Los eventos de
  fase de carga/descarga/recarga-en-caliente/preparación-de-espacio/primera-
  inferencia con épocas y duraciones se registran en cada recibo.
- **Watchdog matable (WP9309-D07):** cada intento del arnés se ejecuta en un
  **proceso hijo** forkeado (grupo de procesos propio); en timeout el grupo
  recibe SIGTERM y luego SIGKILL y es **recolección (reaped) antes** de cualquier
  reintento o siguiente celda — un arnés colgado no puede continuar inferencia,
  llamadas de cliente, escrituras de espacio de trabajo ni uso de
  GPU/servidor (el hilo `ThreadPoolExecutor` abandonado de la implementación
  anterior no podía matarse; esa limitación está corregida). Un intento que no
  puede matarse detiene el carril y BLOQUEA el resto en lugar de reintentar. Los
  subprocessos de brazos aislados usan la misma matanza de grupo de procesos.
- Descarga final y comprobación de salud después de cada ventana; `verify`
  comprueba el éxito de descarga del cleanup y la salud vacía, el inventario
  `sha256sums.json` y la evidencia auxiliar del calificador (WP9309-D11).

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
reanudación valida cada recibo contra su **celda de programación**
(brazo/corpus/arnés/nivel/modelo/contexto/repetición/frío-caliente/raíz/celda/
clave de tarea), la **identidad de artefacto esperada de su brazo** (la
comprobación de la wheel candidate nunca se aplica a recibos de
base/comparador), la identidad del manifiesto, el run id y los digestes de
fixture/calificador de la tarea — con validación estricta (fase final) que
rechaza artefactos/digestes nulos en recibos terminados (WP9309-D03/D11). Los
recibos discordantes, de brazo incorrecto, mixtos o corruptos se ponen
**en cuarentena** (`quarantine.jsonl` con razones), nunca se puntúan; los
recibos bloqueados llevan el artefacto de su propio brazo (nunca el del
candidate). Las observaciones interrumpidas retienen su tiempo transcurrido real.
El ejecutor se detiene de inmediato ante tráfico prohibido, modelo equivocado,
exposición del calificador, corrupción de archivos protegidos, pérdida
inexplicable de evidencia, escape del sandbox o un intento inmatable, conservando
la cobertura parcial y marcando las obligaciones restantes como **BLOCKED**. Un
tope de ventana duro dispara una parada limpia, una descarga y `cleanup.json`.

`verify` y `report` validan el manifiesto/la programación ellos mismos (un
manifiesto manipulado nunca impulsa la verificación ni la puntuación), comprueban
el contenido de descarga/salud del cleanup, el inventario sha256 y la evidencia
auxiliar del calificador, reportan líneas malformadas omitidas y recibos
desconocidos/en cuarentena, y calculan la compatibilidad de reanudación en lugar
de asumirla (WP9309-D11).

### Red y aislamiento

Las credenciales de proveedor, las variables de proxy y la **configuración
personal de comparadores (`OPENCODE_*`/`OPENCHAMBER_*`, WP9309-D13)** son
detectadas por la comprobación de aislamiento y eliminadas de la ejecución en
vivo. `GuardedHTTP` impone una **allowlist exacta de endpoint/ruta normalizada**
(se cierra el bypass de prefijo tipo `/api/v1-extra`) y **rechaza toda
redirección** cuyo destino no esté exactamente en la allowlist. **Alcance honesto
(WP9309-D05/D13):** `GuardedHTTP` es una guarda in-process para las llamadas de
plano de control del propio ejecutor; el producto/cliente/pruebas y los brazos
comparador aislados **no** tienen la salida OS impuesta por él — se requiere
control de sandbox/salida externo para eso, y la fase final falla cerrada a menos
que la imposición de bwrap esté independientemente probada. Los subprocessos
holdout/calificador externos de LH7 que el ejecutor controla se ejecutan sin
acceso de red en sandbox `bwrap` desechables con el espacio de trabajo como único
montaje escribible; **la fase final nunca retrocede a calificación sin sandbox**
(un bwrap faltante/inactivo BLOQUEA la celda), y las ejecuciones de
calibración de desarrollo sin bwrap registran la marca honesta
`sandbox_enforced: false`. Los subprocessos de prueba **propios del producto**
se ejecutan dentro de `confinement.run_confined` estricto (WP-9629: bubblewrap
en Linux con una allowlist mínima de solo lectura, que falla cerrado
`confinement-unavailable` sin un backend cualificado — nunca sin sandbox); las
wheels base anteriores a WP-9629 son anteriores a este confinamiento (ver huecos
de producto §7). Los brazos comparador/base
aislados reciben un **entorno estricto con allowlist** (sin variables personales
`OPENCODE_*`/`OPENCHAMBER_*`/proxy/credencial, HOME/XDG desechables forzados por
intento) y solo el **payload de vista del arnés sanitizado** — los campos LH7
protegidos `external_checks`/holdout/rúbrica nunca entran a su espacio de trabajo
(WP9309-D04). Se crean directorios HOME/XDG/perfil por intento bajo el espacio
de trabajo de cada intento; la ruta de configuración in-process de `pedacito` se
congela en el momento de la importación y queda ligada al directorio de la
instancia de ejecución (limitación documentada — WP9309-D12).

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

Desde WP-9630 el producto candidato registra telemetría por acción acotada y
redactada (esquema `pedacito.actions.v1`). Sus filas/resultados de arnés llevan
campos aditivos `action_log`/`action_log_meta`/`timestamps`/`replies`/`changed`/
`first_useful_action`, y el `first_useful_action` de producto registra la
primera acción útil con marcas de tiempo reales de reloj de pared y monótonas:
`kind`, `observed`, `timestamp_epoch`, `timestamp_mono`, `elapsed_s`,
`epoch_lower`/`epoch_upper`, `precision` (`exact` punto de despacho o `bounded`
ventana de respuesta), `action_seq` y `missing_flags`.

**Consumo de la telemetría de producto (preferido).** Cuando una fila de arnés
medida lleva un `first_useful_action` de producto observado, el ejecutor la
consume verbatim tras una validación de cordura básica: se conserva la
precisión `exact`/`bounded` tal como la registró el producto, la marca de
tiempo/cotas de época/elapsed/kind/action_seq de producto viajan en el recibo y
los `missing_flags` de producto se preservan verbatim. La validación de cordura
rechaza (nunca corrige en silencio) las afirmaciones malformadas, no observadas,
con precisión desconocida, que violan el orden de cotas
`lower <= timestamp <= upper`, con `elapsed_s` negativo, con
`epoch_lower`/`epoch_upper` no positivos o fuera de ventana, o con una marca de
tiempo fuera de la ventana del intento (margen `PRODUCT_TS_SANITY_SLACK_S`);
los `missing_flags` malformados (no lista/tupla) se ignoran, nunca provocan un
fallo y nunca se dividen en caracteres; los rechazos se marcan (missing flags
`product-telemetry-*`) y recurren al rastreador del ejecutor. `run_build_task`
expone la telemetría del objeto `BenchmarkResult` (acceso por atributo o
`to_dict`) a la fila de arnés —incluido el `action_log` crudo—, de modo que las
compilaciones se consumen igual que cualquier otra fila con sus conteos de
entradas intactos. El recibo lleva además
un `action_log_summary` aditivo (versión de esquema, meta truncated/dropped/
complete, conteo de entradas y un resumen acotado y redactado de la entrada de
primera acción útil — nunca prompts, respuestas crudas ni secretos); los registros
truncados/parciales conservan sus marcas, ya que el registrador preserva las
acciones más tempranas.

**Respaldo del rastreador del ejecutor (aproximado, nunca exacto).** Una fila
cuenta como portadora de telemetría de producto solo cuando realmente lleva
alguna: un `first_useful_action` no nulo, un `action_log_meta` no vacío o un
`action_log` no vacío. Un diccionario `timestamps` por sí solo **no** es una
marca, de modo que las filas de comparador opencode_adapter válidas (cuyo
contrato exige `timestamps`) y los `BenchmarkResult` vacíos por defecto
(`action_log=[]`/`action_log_meta={}`) se clasifican correctamente **sin**
telemetría de producto — `present: false`, sin marca de malformado. Las filas
sin telemetría de producto — filas antiguas, la ruta de bench de LH7, los brazos
comparadores y los falsos inyectados — conservan la cota solicitud/retorno
predeclarada (WP9309-D08): inferior = el **retorno de la llamada anterior**,
superior = el **tiempo de la solicitud de la primera llamada posterior cuyos
mensajes transportaron primero la observación** (o el retorno de la llamada final
cuando no existe llamada posterior). La primera llamada solo lleva el prompt de
la tarea, de modo que las llamadas portadoras de observación empiezan en la
segunda llamada; un intento de un solo intercambio no tiene retorno de llamada
anterior (inferior queda null con una marca). Todo resultado de respaldo se
sella con `source: "runner-tracker"` y `precision: "approximate"` (con
`first-useful-bound-approximate` cuando existen cotas) — un respaldo nunca se
reclama exacto. El `first_useful_action` del recibo distingue los tres orígenes
explícitamente: `source: "product-action-log"` con `precision "exact"/"bounded"`,
`source: "runner-tracker"` con `precision "approximate"`, o no observado
(`observed: false`, cotas null). Los valores no observables quedan `null` con una
marca de ausencia — nunca fabricados; una fila de desarrollo con un conteo
`steps` entero y sin telemetría sigue honestamente no observable. El contrato del
adaptador comparador OpenCode exige marcas de tiempo en sus filas JSON para que
la temporización de primera acción útil del comparador sea observable cuando ese
brazo se ejecute.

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
  reutilización de caché y memoria. La agregación de primera acción útil es
  **consciente de la precisión**: se prefiere la marca de tiempo exacta de
  producto cuando está presente; las ventanas acotadas de producto y las cotas
  aproximadas del ejecutor usan la cota superior, y cada celda lleva una mezcla
  aditiva `first_useful_precision_counts` (exacta / acotada / aproximada /
  no observada) para que el scorecard nunca difumine los tres orígenes;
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
  pendiente** se registran como pendientes, no verificadas.
  `report --human-review <archivo>` importa **evidencia de revisión de intención
  humana independientemente validada** (firmada/anotada por tarea/raíz con un
  digest de evidencia de 64-hex, revisor independiente declarado, celdas
  desconocidas rechazadas, resoluciones contradictorias rechazadas, **nunca
  auto-aprobada**); una raíz pendiente se verifica **solo** con tal evidencia.
  Sin ella, pendiente sigue pendiente y las métricas LH7 verificadas siguen
  bloqueadas (WP9309-D16). La puerta de congelación final registra esto como un
  **residual no bloqueante** (`gate['residuals']`): la revisión ocurre después
  de los intentos medidos, así que nunca bloquea la congelación final y nunca
  gana una pasada de verificación por sí sola (§7).
- los recibos se **validan (hash, run id, identidad del manifiesto, celda de
  programación, artefacto del brazo, digestes de tarea) antes de puntuar**; los
  recibos corruptos/de otra ejecución/de brazo incorrecto/mixtos se ponen en
  cuarentena y se excluyen, y el conteo de exclusiones, las razones, las líneas
  malformadas omitidas y los recibos desconocidos se muestran en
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
**matriz completa no se ha ejecutado y G6c completo NO está certificado**. Lo
siguiente sigue sin resolver o sin ejecutar y se registra como tal, nunca
fingido:

- **G6c completo NO certificado — BLOCKED.** El veredicto de preflight de
  herramienta está deliberadamente **separado de la puerta de cualificación
  final** (WP9309-D16): un preflight aprobado nunca certifica la cualificación.
  La fase final emite BLOCKED/FAIL ante una wheel candidate/pesos faltantes, una
  base/comparador no verificados, fallo de imposición de bwrap o evidencia
  obligatoria faltante. Con esas entradas reales completas la puerta final puede
  dar PASS: la brecha de precisión de primera acción útil y la revisión de
  intención humana de LH7 pendiente son **residuales no bloqueantes** de la
  puerta (`gate['residuals']`, `final_qualification` del preflight,
  `final_gate_residuals` del inventario de congelación), rastreados por fila/
  scorecard y por `report --human-review` después de los intentos medidos — un
  PASS de congelación nunca reclama métricas LH7 verificadas ni precisión
  exacta de primera acción útil en toda la matriz (reparación offline de bench
  de G6c-prep). Evidencia faltante/insuficiente: el candidate es una
  **instalación editable de código fuente de calibración de desarrollo** (no la
  distribución exacta de wheel congelada G6b/WP-9628); se ejecutaron **0
  observaciones holdout de LH7**; el **candidate final congelado**, la **cohort
  humana R13**, **hardware mayor (Apple Silicon / multi-GPU genuino)**, **un
  comparador externo compatible** y el **corpus protegido ampliado** están todos
  ausentes. No se reclama ninguna pasada de cualificación.
- **Cohort humana R13:** ≥10 nuevos usuarios independientes, objetivo ≥9/10
  completando en 300 s en caliente (frío y LAN por separado). Los benchmarks
  automatizados no pueden aportar evidencia de participantes. Se rastrea por
  separado.
- **Apple Silicon y multi-GPU genuino:** sin resolver. El host probado es Linux
  x86_64 con una RX 7900 XTX discreta de 24 GB más una GPU integrada; los
  gráficos integrados no establecen la cualificación multi-GPU-discreta.
- **Comparador externo sin probar:** los ejecutables de Pi, Aider, Claude y
  DeepSeek están ausentes del PATH. El CLI de OpenCode v2.5.1 incluido en el
  escritorio existe en
  `/home/dave/.var/app/ai.opencode.opencode/config/ai.opencode.desktop/cli/2.5.1-x64/opencode-cli`
  (no en el PATH); sin el cableado `[comparators.known_paths]`,
  `probe_comparators` informa `BLOCKED_UNAVAILABLE`, y con el camino conocido
  pero sin perfil verificado informa `BLOCKED_INCOMPATIBLE`. El bench ahora
  cablea `[comparators.known_paths]`/`[comparators.profiles.<nombre>]` y valida
  perfiles **de forma independiente** de la comprobación de solo declaración del
  producto: ruta del binario/SHA-256/versión, directorios aislados,
  proveedor/modelo loopback exacto, proveedores externos deshabilitados,
  presupuestos/timeouts y el contrato del wrapper
  (`bench/wp9309/opencode_adapter.py`) deben verificar todo antes de programar el
  brazo (WP9309-D04/D06). **Reparación de G6c-prep:** la sonda `--version`
  usaba forzado el no escribible `HOME=/nonexistent-wp9309`, de modo que el
  CLI real de OpenCode v2.5.1 — que crea `$HOME/.local/share/opencode/log` al
  arrancar — fallaba con PermissionDenied y un perfil real nunca podía
  validarse; la sonda ahora se ejecuta contra un árbol HOME/XDG desechable
  escribible recién creado con un entorno mínimo sanitizado (timeout, sin red,
  limpieza) y sigue fallando cerrado ante un binario ausente/no ejecutable/con
  timeout. **Aún no se ha suministrado ningún perfil autorizado por el
  propietario a la evidencia de este repo**, de modo que el comparador sigue
  sin probar; un perfil de solo declaración se rechaza, nunca READY. No se usa
  ningún retroceso alojado.
- **Development vs wheel final:** las mediciones en los commits de calibración
  de desarrollo se etiquetan **calibración de desarrollo**. El candidate en el
  venv actual es una **instalación editable desde el árbol de fuentes del
  repositorio** (marcado en `inventory.json` y BLOQUEADO por la comprobación
  condicional de identidad del candidate); G6c final requiere la distribución
  congelada exacta G6b/WP-9628 en un entorno aislado con la wheel instalada, con
  cualificación fresca. Las wheels de smoke no relacionadas se excluyen.
- **Evidencia preservada vs validación de Repair 2:** los recibos de las
  ventanas pre-Repair-2 (`devcal-483c81a3` etc., ejecutor `wp9309-g6c-1`) llevan
  etiquetas `harness="pedacito"` generalizadas e identidades candidate
  `wheel_sha256: null`; bajo el enlace celda-de-programación/artefacto-de-brazo
  de Repair 2 serían **puestos en cuarentena** en reanudación/verificación/report.
  No son evidencia de cualificación y no se vuelven a puntuar.
- **Brecha de cobertura del corpus ampliado v0.9.3:** el conjunto LH7 heredado
  de 30 tareas no abarca el espacio completo de requisitos v0.9.3
  repositorio-real / lenguajes-diversos / migración / greenfield / ambigüedad /
  UI / escala / ejecución-larga; la brecha se registra.
- **Carriles hosted/hybrid:** sin ejecutar (prohibidos). Cero gasto alojado
  autorizado.
- **Nivel 35B y contexto 32768:** extensiones presupuestadas por separado, no
  ejecutadas por defecto.
- **Objetivo de primera acción útil:** el objetivo «−25% tiempo hasta la primera
  acción útil» ahora es medible para las filas de desarrollo/construcciones del
  candidato mediante la telemetría de acciones de producto de WP-9630
  (`first_useful_action` exacta/acotada, §5), pero el brazo comparador aún
  requiere marcas de tiempo del adaptador y la ruta de bench de LH7 sigue
  marcada como aproximada, de modo que el objetivo aún no es medible en toda la
  matriz. Esta brecha de precisión se registra como un **residual no
  bloqueante** de la puerta final (`gate['residuals']`, `final_qualification`
  del preflight, inventario de congelación) y se rastrea por fila/scorecard
  como una mezcla exacta/acotada/aproximada/no observada; nunca bloquea la
  congelación final y nunca se reclama como resuelta — G6c completo aún requiere
  que la matriz se ejecute de verdad y que la métrica obligatoria se mida antes
  de juzgar el objetivo.

### Huecos de código de producto (reportados por separado; no editados aquí)

Por alcance, el código de producto **no** se modificó. Los dos huecos de
código de producto anteriores están ahora **resueltos por sus WPs de producto**
y se registran aquí como historia; los bloqueos restantes son las verdaderas
entradas externas, no el código de producto:

1. **Marcas de tiempo por paso en el log de pasos del arnés — RESUELTO por
   WP-9630 (`2b7541c3`).** Las filas de `evalrun.run_task`/`run_rubric_task` y el
   `BenchmarkResult` ahora llevan telemetría de acciones acotada
   `pedacito.actions.v1` (`action_log`/`action_log_meta`/`timestamps`/`replies`/
   `changed`/`first_useful_action`), de modo que el tiempo de primera acción útil
   se observa de forma exacta o acotada (no solo aproximada por el ejecutor) para
   las filas de desarrollo del candidato. El bench la consume según §5. Los
   brazos comparadores y la ruta de bench de LH7 aún carecen de telemetría de
   producto y siguen aproximados.
2. **Confinamiento de subprocessos de prueba/calificación dentro del producto —
   RESUELTO por WP-9629 (`14227d21`).** `evalrun._run_tests_status`,
   `benchmarks.run_model_tests`, `run_holdout` y la ruta de prueba de rúbrica se
   ejecutan ahora dentro de `confinement.run_confined` estricto (bubblewrap en
   Linux con una allowlist mínima de solo lectura; **falla cerrado**
   `confinement-unavailable` cuando no existe un backend cualificado — nunca sin
   sandbox). Residuales honestos, registrados y **no** bloqueadores del
   candidato: las wheels base anteriores a WP-9629 (v0.9.2/v0.9.5) son anteriores
   a este confinamiento y siguen sin confinar cuando se miden como comparadores;
   y la **propia** imposición de bwrap del bench para las comprobaciones externas
   holdout de LH7 que controla es separada y sigue fallando cerrado en la fase
   final cuando no está probada (nunca calificación sin sandbox).

Con los dos huecos de código de producto resueltos, la puerta final falla
cerrada ante las verdaderas entradas externas — la wheel/pesos finales y los
metadatos del servidor congelados, un brazo comparador externo verificado,
entornos de base verificados y la prueba de imposición de bwrap propia del bench
— y G6c completo sigue explícitamente **BLOCKED** hasta que la matriz se
ejecute de verdad con esa evidencia. Los dos elementos posteriores a la
ejecución — la precisión de primera acción útil para filas sin telemetría de
producto (brazos comparadores, la ruta de bench de LH7) y la revisión de
intención humana de LH7 — son **residuales no bloqueantes** de la puerta final
(`gate['residuals']`, `final_qualification` del preflight,
`final_gate_residuals` del inventario de congelación): se rastreados por
fila/scorecard y se resuelven después de los intentos medidos (evidencia
independiente de `report --human-review`), nunca debilitando esas marcas, y
mantienen bloqueadas las métricas LH7 verificadas y las afirmaciones de
precisión en toda la matriz hasta que exista evidencia real (reparación
offline de bench de G6c-prep — bloquearlas hacía imposible circularmente la
congelación final). Una reparación de bench offline no puede certificarlas, y
este documento no autocertifica nada.

---

## 8. Declaración de honestidad

Ningún resultado de este documento es una medición de benchmark completa. Las
ventanas acotadas de calibración de desarrollo (§9) son parciales y se etiquetan
como tal; la matriz completa no se ha ejecutado. El ejecutor falla cerrado: las
filas faltantes son BLOCKED, los contadores desconocidos son null, las cero
resoluciones son explícitas, la revisión humana pendiente no es verificada (sin
evidencia de revisión independientemente validada), los brazos de base
bloqueados/no configurados nunca se puntúan como resultados del candidate, los
payloads de comparador/base aislados nunca contienen material protegido, la
calificación sin sandbox se rechaza en la fase final, y ningún agregado esconde
una regresión de modelo pequeño ni un fallo de integridad. La cualificación
completa de G6c sigue BLOCKED donde falta la evidencia requerida, y esta
herramienta recibe solo un veredicto de implementación — **no** autocertificación
de cualificación de benchmark. El estado de preflight de herramienta se informa
siempre separado de la puerta de cualificación final.

---

## 9. Historial de ejecuciones (ventanas acotadas de calibración de desarrollo)

Estas fueron ventanas locales acotadas solo contra el servidor Lemonade en
loopback (cero llamadas alojadas/de pago, sin descargas). Son **parciales** y
**no** son evidencia de cualificación. La matriz completa (mínimo final 2,928
celdas con un comparador externo verificado) no se ha ejecutado.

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
bloqueantes + 5 recomendados). Esos se corrigieron en REPAIR 1 (despacho de
brazo, base git de LH7, validación de recibos pre-puntuación, agregación del
scorecard, eliminación del proxy de llamadas redundantes, stripping de entorno
en vivo, identidad PCI de hardware, tope de reloj de pared, mapeo de bandas de
nivel y verificación cruzada de freeze), cada una con pruebas de regresión
offline. Un diagnóstico de preparación posterior de solo lectura
(WP-9309-readiness-diag) devolvió `NEEDS_REPAIR` con los hallazgos D01–D16;
**REPAIR 2** implementó todos ellos (eliminación de shadowing de ruta de fuente
+ procedencia de wheel, validación de recibos ligada a celda-de-programación/
artefacto-por-brazo, cableado de adaptador/perfil OpenCode, sanitización de
payload/entorno aislado, calificación fail-closed con bwrap, watchdog de proceso
hijo matable, esquema estricto de entorno de brazo, etiquetas de arnés/estado
físico/conteos de programación, tope de ventana restante + eventos de fase +
Muestreo periódico de VRAM + directorios de perfil por intento, allowlist exacta
de endpoint + rechazo de redirecciones + denylist de entorno de comparador,
docs/config corregidos, separación de puerta herramienta/final + importación de
revisión humana) con pruebas offline. Una re-verificación crítica independiente
de Repair 2 devolvió FAIL con los hallazgos R2-F01–R2-F07; **REPAIR 3**
(excepción objetivo autorizada por el propietario bajo el tope de reparaciones
agotado) los corrigió: el watchdog de fork ahora devuelve al padre el
`client.stats`/`tracker.call_times`/`build_log` del hijo (los tokens/llamadas/
primera-respuesta/cotas de primera-acción-útil en vivo ya no se descartan), el
muestreo de VRAM es libre de hilos y del lado del padre (sin fork
multihilo), el brazo OpenCode construye su entorno de intento a través del
contrato del adaptador (OPENCODE_CONFIG llega al hijo; un comparador inmatable
detiene el carril; el adaptador hermano se carga bajo `python -I`), el tope de
ventana restante rechaza un intento que cruza el plazo en lugar de fallar abierto
a 180 s, las comprobaciones de raíz de fuente/import usan ascendencia relativa
de ruta (sin falsos positivos de venvs hermanos), los recibos de emergencia del
comparador llevan `binary_sha256`, y el hashing de pesos final se limita a los
niveles primarios programados. Una re-verificación independiente de Neon de
Repair 3 devolvió **ACCEPT** sobre `991ec4be` con un residual MEDIUM y dos
LOW; un seguimiento objetivo (R3-F01–R3-F03) los corrigió: el sampler compartido
de VRAM se restablece por intento (no se filtra un pico obsoleto entre celdas;
los brazos aislados/no forkeados reciben una lectura única honesta con intervalo
nulo), el volcado de estado incremental es atómico (`temp` + `os.replace`,
recuperación a prueba de eliminación) y `RUNNER_VERSION` se elevó a
`wp9309-g6c-3`. **No se ha ejecutado ninguna matriz en vivo desde
esas correcciones**; la siguiente ventana acotada debe ser re-autorizada por el
coordinador. Ninguna de estas ventanas constituye una pasada de cualificación de
G6c, y estas reparaciones mismas no certifican nada — una re-verificación
independiente fresca del diff de seguimiento precede a la integración.

La telemetría de acciones de producto de WP-9630 se integró en `2b7541c3`. La
actualización consumidora de `wp-9309-actionlog` (ejecutor `wp9309-g6c-4`) enseña
al bench a consumirla honestamente (§5): los valores de `first_useful_action`
de producto observados se consumen verbatim con precisión exacta/acotada tras la
validación de cordura, `run_build_task` expone la telemetría del `BenchmarkResult`,
el scorecard cuenta la mezcla de precisión por celda y las filas sin telemetría
conservan el respaldo aproximado del ejecutor con marcas de `source`/`precision`
explícitas. Este es un cambio consumidor solo de bench/docs — no se edita código
de producto, no se ha ejecutado ninguna matriz en vivo y G6c completo sigue
**BLOCKED**. Sigue una revisión crítica independiente; nada aquí es
autocertificación.

Una revisión independiente de Neon Medium de la actualización consumidora
(`42932555`) devolvió FAIL con cinco hallazgos (AL-F01–AL-F05); **REPAIR 1**
(pre-aprobado por el propietario) los corrigió todos: las filas de comparador
opencode_adapter válidas y los `BenchmarkResult` vacíos por defecto ya no se
clasifican por error como telemetría de producto (malformada) (`timestamps` no
es una clave de marca; un portador sin `first_useful_action`, sin
`action_log_meta` no vacío y sin `action_log` no vacío decae a
`present: false`); `run_build_task` expone el `action_log` crudo (y
`extract_product_telemetry` recurre al objeto de resultado anidado cuando la
fila omite el log), de modo que los recibos de compilación conservan sus conteos
de entradas; la puerta de preparación y la documentación ya no afirman el hueco
de confinamiento de subprocessos dentro del producto que WP-9629 (`14227d21`)
ya resolvió (residuales honestos conservados: wheels base anteriores a WP-9629,
la propia imposición de bwrap del bench); `validate_product_first_useful` es
inmune a fallos con `missing_flags` malformados (solo lista/tupla — nunca un
fallo, nunca una división en caracteres) y valida que `epoch_lower`/
`epoch_upper` sean positivos y estén dentro de la ventana del intento; y
`build_scorecard` solo confía en `precision: "exact"` cuando proviene de
`source: "product-action-log"`. Se añadieron once pruebas de regresión (168
ejecutor / 302 dirigidas). Sigue una re-verificación independiente; nada aquí es
autocertificación.

Dos bloqueadores demostrados durante la preparación offline de G6c
(`reference/v096-runs/run-001/bench/g6c-prep/`) fueron corregidos por esta
reparación (ejecutor `wp9309-g6c-5`): **(A)**
`opencode_adapter.probe_binary_version()` forzaba el no escribible
`HOME=/nonexistent-wp9309`, de modo que el CLI real de OpenCode v2.5.1 — que
crea `$HOME/.local/share/opencode/log` al arrancar — fallaba con
PermissionDenied, `validate_profile` rechazaba el perfil real y el brazo
comparador externo nunca podía programarse; la sonda ahora se ejecuta contra un
árbol HOME/XDG desechable escribible recién creado con un entorno mínimo
sanitizado (timeout, sin red, limpieza) y sigue fallando cerrado ante un
binario ausente/no ejecutable/con timeout. **(B)** `final_readiness_gate()`
listaba incondicionalmente la brecha de precisión de primera acción útil y la
revisión de intención humana de LH7 pendiente como entradas bloqueantes
faltantes — ambos son elementos posteriores a la ejecución (mezcla de precisión
por fila/scorecard; evidencia independiente de `report --human-review` después
de los intentos medidos), de modo que bloquear con ellos hacía imposible
circularmente la congelación del candidate final; ahora se devuelven como
residuales no bloqueantes explícitos (`gate['residuals']`,
`final_qualification` del preflight, `final_gate_residuals` del inventario de
congelación), mientras la puerta sigue fallando cerrada ante las entradas reales
(identidad de la wheel candidate, pesos hasheados, metadatos del servidor,
entornos de base verificados, comparador verificado, prueba de bwrap). Una
sonda posterior offline con el CLI real contra un servidor loopback falso
determinista también corrigió la configuración aislada generada: emitía TANTO
`enabled_providers=[proveedor]` COMO `disabled_providers=["*"]`, que el
OpenCode v2.5.1 real rechazaba con `Model unavailable` / `provider.no-route`;
ahora se omite `disabled_providers` — los proveedores externos siguen
deshabilitados solo vía `enabled_providers`, que v2.5.1 resuelve como denegar
`*` y luego permitir el proveedor — y una ejecución real `--standalone` contra
el servidor falso funciona (2 turnos -> 2 solicitudes, fila capturada). Se
añadieron cinco pruebas de regresión en total (173 ejecutor / 307 dirigidas).
No se ejecutó ningún benchmark en vivo ni se cargó ningún modelo; G6c completo
sigue **BLOCKED** hasta que exista la evidencia real. Sigue una revisión
crítica independiente; nada aquí es autocertificación.