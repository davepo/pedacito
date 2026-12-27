🌐 [English](README.md) | **Español**

# <img src="pedacito/gui/static/icons/pedacito.png" alt="" width="32" height="32" align="absmiddle" /> Pedacito

[![PyPI](https://img.shields.io/pypi/v/pedacito)](https://pypi.org/project/pedacito/)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)
[![AGPL-3.0-only](https://img.shields.io/badge/License-AGPL--3.0--only-green)](LICENSE)
![Local-First](https://img.shields.io/badge/Local--First-yes-brightgreen)
![EN / ES](https://img.shields.io/badge/Docs-EN%20%2F%20ES-orange)

**Pedacito** (`pdc`) es un **arnés de programación con IA, local primero, y orquestador multimodelo** diseñado desde cero para GPUs locales (desde modelos densos de 4B hasta modelos MoE dispersos de 35B+), servidores de inferencia en LAN/Tailscale y modelos alojados de frontera opcionales — todo en **Python 3.11+ puro sin Node.js**.

A diferencia de los agentes pensados para la nube que añaden modelos locales como un extra, Pedacito corta tu código en piezas AST con límites precisos, autocalibra la caché KV y los niveles de razonamiento de tu servidor, y te permite combinar GPUs locales con modelos de frontera opcionales bajo límites de gasto explícitos — con **cero desvío silencioso a la nube**.

### Por qué Pedacito

- **Pensado primero para GPUs locales, listo para frontera cuando tú decides:** El doble bucle `execution_mode = "auto"` mantiene la fiabilidad de los modelos locales de 4B–14B con ediciones `two_phase` y desbloquea uso de herramientas `interleaved` en streaming + pensamiento nativo para modelos locales MoE de 27B–35B+ y proveedores alojados (OpenAI, Gemini, DeepSeek, Mistral, Qwen, OpenRouter). Validado de extremo a extremo en proyectos multiarchivo completos: **$0.00** 100% local en GPU doméstica y **$1.44** en total en una campaña híbrida 35B-local + frontera.
- **Una sola instalación, todas las interfaces (sin Node.js):** Lanzamiento directo con `pdc` (asistente `setup` la primera vez, `tui` no bloqueante en pantalla dividida cuando ya está configurado), `pdc init` en un comando, autorreparación con `pdc doctor --fix`, **app de escritorio nativa PySide6** (`pedacito[desktop]`) o GUI web sin compilación (Paleta de comandos `Ctrl+K`, tarjetas en vivo de Razonamiento y Herramientas, Ejecutor de comandos en streaming, Árbol de archivos/visor, comentarios por hunk + **Request Revision**, Cockpit de Campañas), CLI de un comando, daemon y puentes `rpc`/`acp`.
- **Seguro, fundamentado y sin conexión por defecto:** Permisos interactivos en 4 niveles con broker (`run`/`write`/`browser`/`screenshot`), sandboxes del SO en Linux, macOS y Windows (`win_restricted`), escaneo de secretos salientes, Compuerta de Alucinaciones Materiales Fundamentada en Código, valores en `.git/info/exclude` sin ensuciar `.gitignore`, credenciales con nombre en el llavero del SO, **5 Paquetes de Persona EN/ES**, voz local opcional (`pedacito[voice]`) y 7 idiomas de interfaz (EN, ES, FR, DE, PT-BR, JA, ZH) con documentación completa en EN y ES.

![Espacio de trabajo de la GUI de Pedacito v0.9.0: barra superior unificada con icono Frameless Ocean & Mint, Paleta de comandos (Ctrl+K), selector de pensamiento, revisión de diff lado a lado con comentarios por hunk, paneles Activity/Plan/Files y telemetría en vivo](docs/assets/gui-workspace.png)

![TUI de Pedacito v0.9.0 en pantalla dividida: transcripción en vivo con diffs integrados junto a la barra lateral Activity & Plan, nivel de pensamiento, medidor de contexto y selector EN|ES](docs/assets/tui-split.png)

## Inicio rápido en 30 segundos

```bash
pip install pedacito                 # CLI, TUI y GUI web base (Windows: py -m pip install pedacito)
pip install "pedacito[desktop]"      # app de escritorio nativa independiente opcional (PySide6)
pdc                                  # inicio directo: asistente de configuración si es nuevo, o TUI si ya está configurado
pdc init                             # incorporación de repo en un comando (.pedacitoignore, AGENTS.md, .git/info/exclude)
pdc gui ~/code/your-project          # app de escritorio nativa (o panel de control en navegador)
pdc ask "where is login handled?"    # CLI de un solo comando, desde la carpeta del proyecto
```

Primero inicia un servidor de modelos (LM Studio, Ollama, Lemonade o llama.cpp) — o añade una clave de API alojada durante el asistente `pdc`. Luego, en la GUI abre **Settings → Model discovery → Scan local servers**, o ejecuta `pdc models scan` / `pdc doctor --fix`.

> [!TIP]
> ¿Prefieres español? Elige `ES` en el menú de idioma de la GUI, presiona `F3` en la TUI o ejecuta
> `pdc --lang es gui`. Consulta [Idioma y localización](docs/es/CONFIG.md#idioma-y-localización-language-llm_reply_language).

## Documentación

| Guía | Qué cubre |
|---|---|
| [Instalación](docs/es/INSTALLATION.md) | pip, pipx, extras, servidores de modelos, servidores de inferencia en GPU, actualización |
| [Uso](docs/es/USAGE.md) | GUI, CLI, TUI, ejecuciones autónomas, anclaje con `@`, cambio de idioma |
| [Configuración](docs/es/CONFIG.md) | Archivos de configuración, reglas, temas, perfiles, idioma, cada ajuste |
| [Arquitectura](docs/es/ARCHITECTURE.md) | Motor, administrador del ciclo de vida de servidores, `local-moe`, enrutamiento híbrido, límites |
| [Skills y herramientas](docs/es/SKILLS_AND_TOOLS.md) | 19 skills incluidas, skills personalizadas, servidores MCP, hooks, sobrescritura de prompts |
| [Campañas](docs/es/CAMPAIGNS.md) | DAGs de paquetes de trabajo plan-first, aislamiento en worktree, Cockpit en vivo, alertas |
| [Seguridad](docs/es/SECURITY.md) | Escaneo de credenciales, sandbox, checkpoints, reportes |
| [Contribuir](docs/es/CONTRIBUTING.md) | Entorno de desarrollo, pruebas, mapa de módulos, reglas de docs y locales |
| [QUICKSTART.es.md](QUICKSTART.es.md) | Primeras ejecuciones paso a paso con la salida esperada |
| [MODEL_GUIDE.es.md](MODEL_GUIDE.es.md) | Cómo elegir, combinar y ajustar modelos |
| [TECHNIQUES.es.md](TECHNIQUES.es.md) | Cómo Pedacito logra que los modelos pequeños funcionen bien |

**Propiedad de la documentación.** `docs/` (INSTALLATION, ARCHITECTURE, USAGE, CONFIG, SKILLS_AND_TOOLS, SECURITY y CONTRIBUTING) es la referencia canónica de ajustes, comandos y garantías. Las tres guías de la raíz, [QUICKSTART.es.md](QUICKSTART.es.md), [MODEL_GUIDE.es.md](MODEL_GUIDE.es.md) y [TECHNIQUES.es.md](TECHNIQUES.es.md), siguen siendo las guías canónicas orientadas a tareas: primeras ejecuciones, combinación y ajuste de modelos, y técnicas para modelos pequeños. El README es el índice, y [CHANGELOG.md](CHANGELOG.md) es el historial. La nueva prosa de referencia va en `docs/`, los nuevos tutoriales van en las guías de la raíz, y cada conjunto enlaza al otro en lugar de copiar texto.

Ejecuta `pdc --help` para ver todos los comandos, o `pdc how "tu pregunta"` para la ayuda integrada.
Gestiona instancias de ejecución aisladas del SO con `pedacito instance` y las
banderas `--isolated` / `--protect-config`.
Los clientes de máquina pueden controlar una sesión caliente por stdio: `pedacito rpc`
habla JSONL-RPC delimitado por saltos de línea, y `pedacito acp` habla Agent Client
Protocol sobre JSON-RPC 2.0 para editores y anfitriones de agentes.
La evidencia de uso y coste de solo lectura vive en `pedacito usage`, y la
cadena de traspaso de sesión WP-9621 solo del propietario se gestiona con
`pedacito cutover`.

## Novedades en 0.9.8

- **Bucles de ejecución y autoselector (WP-9801):** Bucles `direct`, `micro_step` y `deep_refactor`, selección determinista de `execution_mode="auto"` con justificación visible, anulaciones explícitas con `--loop` / `/loop` / GUI y trinquete de seguridad de edición para 4B con mensajes de dry-run/auto-fit.
- **Compuertas de skills y disponibilidad por niveles (WP-9802):** Compuertas declarativas de skills/recursos de Nivel 1/2/3, variantes compactas, exclusión con cero tokens, estado transparente y anulación por sesión/perfil en CLI, TUI y GUI y en los 7 idiomas.
- **Tarifas honestas y precios de DeepSeek (WP-9806A):** Precios distintos para DeepSeek Flash vs Pro, tarifas persistidas/resueltas con procedencia tanto en tarjetas de modelo como en perfiles de modelo, rechazo por límite estricto de estimaciones de host no verificadas y tarifas visibles en GUI/TUI/CLI EN/ES y en los 7 idiomas.
- **Catálogo de modelos firmado fuera de banda (WP-9806B):** Actualizaciones de catálogo firmadas y versionadas por esquema con status/check/preview/apply/pin/offline-import/rollback, activación atómica, reversión al último estado conocido bueno y cero egreso en operaciones solo locales.
- **Benchmark real de inteligencia, velocidad y coste (WP-9803):** `pdc bench intelligence` y el panel Benchmarks de la GUI con tarjetas de puntuación Ability/Speed/Cost, suite sin conexión, consentimiento/límite estricto para servicios alojados y exportaciones saneadas.
- **Benchmark de coste real frente al anunciado (WP-9804):** `pdc bench cost` y la vista Cost Benchmark de la GUI con conciliación Decimal `BillingLedger`, desglose de tokens, proporción de aciertos de caché, multiplicador de coste efectivo y rechazo estricto al superar el límite.
- **Diagnóstico estructurado de fallos, informes de error redactados y pulido de instalación limpia (WP-9805A/B):** Clasificación de fallos solo estructurada con cero llamadas predeterminadas al modelo y control de prosa larga, redacción de secretos/rutas privadas con reverificación tras editar, corrección de pistas dry-run de `pdc doctor`/`config --init`/`ask`, pulido de GUI y escritorio a 780x380 y envoltorio local hermético de pytest.
- **Endurecimiento del arnés Fast-Track de dogfooding (WP-9800):** Casos §2F v0.9.8 deterministas/GPU/SH-Interactive, guardia triple contra OOM en GPU única (cero temporizadores de autorreanudación, bloqueo de GPU de borrador + comprobaciones de VRAM vacía en `/api/v1/health`, bloqueo sin conexión de Lemonade, frontera R13 ciega solo para 4B), garantías de primer pintado DOM/PNG no en blanco y `cost_ledger.py`.
- **Estado de versión preliminar:** Este es un candidato de versión preliminar; la cualificación de dogfooding del Plan 11 y la aprobación del propietario siguen pendientes. Consulta el registro de cambios para ver las notas completas y los límites conocidos.

Consulta el [registro de cambios](CHANGELOG.md) para ver la lista completa de paquetes de trabajo y notas de compatibilidad.

<details>
<summary>Versiones anteriores (v0.3.0 – v0.9.7)</summary>

## Novedades en 0.9.7

- **Vinculación de políticas y despacho alojado (WP-9701):** Autoridad explícita de perfiles, integridad de vinculación del cliente, no filtración de proveedores y consistencia de nivel alojado, con UX de fallo previo al despacho e indicador de política visible.
- **Recuperación de sondas y generación de imágenes (WP-9702):** Enrutamiento corregido de sondas de imagen y clasificación de modelos, errores completos en la generación de imágenes y registro de eventos para resultados de sondeo y generación.
- **Incorporación, nombres y proveedores (WP-9703):** Perfiles de incorporación con nombre de modelo, importaciones que conservan los valores predeterminados, redescubrimiento de proveedores alojados con reutilización de credenciales endurecida y presets de proveedores actualizados (entra Mistral, sale el preset de Anthropic).
- **Higiene de watchdog, eventos y transcripciones (WP-9704):** Estado preciso de espera humana en el watchdog, tiempo de inactividad honesto, pares de eventos `run_start`/`run_finish` emparejados con atribución de modelo/perfil y redacción local de transcripciones que conserva las rutas del usuario y oculta secretos.
- **Organización de sesiones (WP-9705A/B):** Carpetas de sesión, etiquetas, fijar/archivar, búsqueda y GC segura en la CLI `pdc sessions` y el navegador TUI `/sessions`, además de barra lateral agrupada de workspace/sesiones, acciones de organización, limpieza de worktrees, migración aditiva de esquema v4→v5 y textos de interfaz en 7 idiomas en la GUI.
- **Higiene de licencia y documentación (WP-9706):** Avisos de licencias previas limpiados de la documentación, catálogos y textos de interfaz, con una guardia de higiene que fija declaraciones consistentes AGPL-3.0-only.
- **Arnés rápido de dogfooding (WP-9707):** Preflight compartido Fast-Track y despachador de etapas, compuerta Gate 0 de usabilidad de instalación limpia con fallo rápido, carriles paralelos no-GPU y GPU/visuales, y el corredor de autoalojamiento SH-Interactive de Etapa 1 con resultados BLOCKED honestos.
- **Estado de versión preliminar:** Este es un candidato de versión preliminar; la cualificación final de dogfooding del Plan 09 y la aprobación del propietario siguen pendientes. Consulta el registro de cambios para ver las notas completas y los límites conocidos.

Consulta el [registro de cambios](CHANGELOG.md) para ver la lista completa de paquetes de trabajo y notas de compatibilidad.

## Novedades en 0.9.6

- **Economía alojada y facturación estricta:** Calibración de capacidades y economía de modelos alojados integrada en el despacho, la delegación y las puertas, política de caché con fecha y cualificación de Nivel 1, optimización universal de tokens y contexto alojados, y contabilidad estricta de facturación con libro decimal y repetición de v0.9.4 — con reautorización del proveedor por envío y aislamiento de rutas.
- **Evidencia de uso y veredictos de finalización:** Evidencia de uso y coste de solo lectura con consumidores CLI/RPC/daemon/SDK y linaje de campaña, además de veredictos de finalización independientes con un almacén de veredictos fail-closed renderizado en las superficies de campaña.
- **Traspaso de sesión solo del propietario:** La cadena opt-in `pedacito cutover` llega con traspaso portable, autoridad fail-closed y libros aislados por sesión en las superficies machine, CLI, SDK, RPC, TUI y GUI.
- **Ediciones, contexto, salidas y presupuestos:** Anclas ligadas a revisiones con commits escalonados y Undo selectivo, contexto local adaptativo con razonamiento de herramientas, clasificación centralizada de salidas con puerta de envío serializada, y asignaciones de finalización protegidas con traspaso local clasificado por confianza.
- **Supervisión, rescate y endurecimiento red-team:** Supervisión desatendida determinista con recuperación de jornada de trabajo, un contrato de rescate con alcance de un solo uso y explícito para ejecuciones híbridas, y regresiones indirectas de inyección de prompt de extremo a extremo en todos los límites.
- **Integridad de publicación y CI:** Manifiesto de integridad de artefactos con validador de reconciliación de evidencia, comprobaciones pre-push compartidas y ensayo de publicación, comprobaciones de portabilidad, y promoción de bytes exactos Opción 1A con digestos aprobados por el propietario.
- **Estado de versión preliminar:** Esta versión preliminar incluye únicamente un corredor de benchmarks G6c parcial; los benchmarks P1 alojados, R13/hardware y la cualificación final siguen pendientes. Consulta el registro de cambios para ver las notas completas y los límites conocidos.

Consulta el [registro de cambios](CHANGELOG.md) para ver la lista completa de paquetes de trabajo y notas de compatibilidad.

## Novedades en 0.9.5

- **Aislamiento de instancias y protección de configuración a nivel de SO:** Ejecuta instancias aisladas de prueba o construcción en paralelo con `pdc instance` (`create`, `list`, `inspect`, `restart`, `cleanup`) y las banderas `--isolated` / `--protect-config`, con indicadores visibles de identidad en CLI, TUI, GUI y escritorio.
- **Incorporación guiada y recuperación:** `pdc setup`, el descubrimiento y `pdc doctor` ofrecen recomendaciones explicadas de modelos locales, recuperación ante fallos que conserva configuraciones personalizadas en reintentos e informes honestos de calibración parcial.
- **Calibración de capacidades versionada:** Las comprobaciones iniciales acotadas son rápidas y sin conexión por defecto, mientras que las sondas profundas opcionales miden contexto útil, fidelidad de herramientas/JSON, ediciones y latencia con respaldo conservador ante cambios de metadatos.
- **Habilidades acotadas, recetas y ejecución para modelos pequeños:** Herramientas acotadas de impacto de cambios, extracción de fallos y evidencia de finalización respaldan cuatro recetas integradas, junto con controles medidos de ejecución y recuperación para modelos pequeños.
- **Alias de comandos en español:** Los alias canónicos en español funcionan de forma uniforme en la ayuda de CLI y TUI y en el autocompletado con barra.
- **Compatibilidad:** Sin cambios incompatibles de configuración; los almacenes SQLite, registros y trazas de v0.9.4 se cargan sin problemas y los cinco interruptores de optimización de v0.9.3 siguen en `false` por defecto.

Consulta el [registro de cambios](CHANGELOG.md) para ver la lista completa de paquetes de trabajo y notas de compatibilidad.

## Novedades en 0.9.4

- **Continuidad de tarea raíz y memoria con alcance:** Las tareas largas conservan su objetivo raíz tras compactaciones y reinicios, con registros de memoria con alcance (`inspect_entry`, `verify_record`, `contradict_record`), evidencia ligada a revisiones y deshacer multi-ejecución integrados en el escritorio.
- **Planificación consciente del hardware y delegación:** La telemetría y el despacho de planificación se adaptan al hardware local, la integración de parches de subagentes detecta conflictos con verificación del padre y la comparación de delegación frente a línea base opera bajo una política predeterminada.
- **Control compartido, dirección y diseños compactos:** Criterios versionados con ramas vinculadas a checkpoints, revisiones de hunks de solo adición y reintento explícito en GUI, TUI y CLI, junto con diseños compactos en escritorio y terminal que priorizan acciones en vivo y contexto.
- **Servicios de diagnóstico:** Huellas de compatibilidad versionadas, preservación de metadatos `chat_template` del perfil (inspeccionados como texto, nunca renderizados) e informes JSON deterministas para descubrimiento, doctor y calibración — integrados en una nueva vista de diagnósticos en la GUI en los 7 idiomas de interfaz.
- **Compatibilidad:** Sin nuevas banderas opcionales ni ajustes de usuario; los cinco interruptores de optimización de v0.9.3 siguen en `false` por defecto, y los almacenes SQLite, registros y trazas de v0.9.3 se cargan sin problemas.

Consulta el [registro de cambios](CHANGELOG.md) para ver la lista completa de paquetes de trabajo y notas de compatibilidad.

## Novedades en 0.9.3

- **Proyectos grandes:** El árbol de archivos y el visor solo muestran la parte visible de listas y archivos grandes. Pedacito detecta espacios de trabajo de pnpm, Nx y Turborepo sin ejecutar scripts del proyecto.
- **Escritorio y terminal:** Los perfiles se agrupan en locales, alojados y de imagen. Los nombres largos tienen más espacio, la barra de herramientas se adapta a ventanas pequeñas y la TUI redistribuye los caracteres anchos al cambiar de tamaño. Usa `/models` para ver los perfiles y `/clear` para reiniciar la conversación.
- **Revisión y recuperación:** Reordena las solicitudes en cola, abre Agentes y Traza en ventanas independientes y elige si quieres crear un PR en borrador. `pdc autopsy` distingue las ejecuciones sin cambios.
- **Ajustes opcionales:** La ejecución adaptativa, la recuperación por dependencias, el presupuesto de contexto, la recuperación de fallos y el margen de inferencia están **desactivados por defecto**. Consulta los [cinco ajustes](docs/es/CONFIG.md#ajustes-de-v093) antes de activarlos.
- **Licencia:** Pedacito se distribuye bajo [AGPL-3.0-only](#licencia).

Consulta el [registro de cambios](CHANGELOG.md) para ver las notas de compatibilidad y los cambios en las pruebas de rendimiento.

## Novedades en 0.9.2

**v0.9.2** es un lanzamiento de **estabilización, fiabilidad en superficies reales y presupuestos alojados estrictos** — corrigiendo casos límite diarios en GUI, escritorio PySide6, TUI, CLI, seguridad y GPU local, manteniendo 100% Python 3.11+ puro sin Node.js:

| Función | Resumen | Enlace a la documentación |
|---|---|---|
| **GUI, Escritorio, ImageGen, Ajustes y Salida** | Clasificación autoritativa de modelos de imagen y control de visión por metadatos del servidor, errores deterministas de ImageGen con cargas en frío cancelables, estado de apertura de proyecto, diffs de checkpoints paginados, pestañas y ventanas emergentes SSE sin fugas, diseño móvil vertical/horizontal y nativo corregido, guardado de ajustes CAS con bloqueo y botón Reintentar, confirmaciones destructivas y salida inequívocas en los 7 idiomas y pila centralizada de modales. | [USAGE.md](docs/es/USAGE.md) |
| **Integridad de Edición, Recuperación, Git y TUI** | Preparación honesta en Diff Review y seguridad atómica con destinos externos, checkpoints pre-ejecución fail-closed con retención de ramas en GC, identidad de rutas sensible al sistema de archivos y protección de punteros Git-LFS, reanudación duradera y servidores Linux `bwrap` desacoplados, Stop cooperativo con pausa/reanudación de límites de tasa entre superficies, indexación SQLite perezosa con vigilante con reintentos, vinculación de vista previa `stage_all` en Git, estado del Runner por workspace, notificaciones privadas y TUI limpia en transcripciones, streaming y `Ctrl-C`. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md) |
| **Seguridad, Políticas, PWA Remota, MCP y SDKs** | Redacción de tokens `Authorization` en MCP, revalidación fail-closed de políticas gestionadas y concesiones a mitad de sesión en todas las superficies, respaldos de configuración `0o600`, precarga segura de PWA remota sin 429 con CSRF persistente al recargar, cancelación ACP dirigida por sesión, invalidación MCP entre pestañas, paridad de protocolo en SDKs Python/JS, `pdc daemon restart` y reinicio seguro de GUI tras actualizar. | [SECURITY.md](docs/es/SECURITY.md) |
| **Contabilidad de Costos Estricta y Recibos Duraderos** | Cotizaciones inmutables por intento tras el enrutamiento, límites estrictos aplicados atómicamente entre reintentos y procesos concurrentes, reconciliación duradera de pasivos tras fallos, recibos legibles por máquina por tarea (`--receipt`), distinción entre cero explícito y precio desconocido y aislamiento estricto de nivel alojado. | [CONFIG.md](docs/es/CONFIG.md) |
| **Bucle GPU Local, CLI y Pulido Multiplataforma** | Delegación multirol 4B/9B con instrucciones reales y `subagent_patchback` limpio, seguimiento de evidencia en lecturas por rango, protección contra bucles de prosa, preflight universal de presupuesto de contexto, leases de GPU seguros ante suspensión con plazos monótonos, comprobaciones TS/JS rápidas sin red, `history`/`export` unificados en `SessionStore`, preservación de claves TOML desconocidas, comandos `.pedacito/commands/*.md` + `$ARGUMENTS` y CI de GitHub Actions en Node.js 24. | [MODEL_GUIDE.es.md](MODEL_GUIDE.es.md) |

## Novedades en 0.9.1

**v0.9.1** es un lanzamiento de **endurecimiento profundo, orquestación multimodelo en una sola GPU y pulido de uso diario** en almacenamiento, fiabilidad, paridad de escritorio/TUI y pruebas reales desatendidas — manteniendo 100% Python 3.11+ puro sin Node.js:

| Función | Resumen | Enlace a la documentación |
|---|---|---|
| **Delegación multirol de primera clase y cambio en GPU única** | Delegación multirol `task` con `SubagentScheduler` (`explore`, `general`, `verifier` con `profile` y `evidence_scope` disjunto), `subagent_patchback` verificado por políticas que conserva ediciones previas sin confirmar, leases de GPU por dispositivo entre procesos (`ModelLeaseManager`), coincidencia exacta de IDs HuggingFace/GGUF con cuantización (soportando fragmentos e infijos como `-Exp-`) y un interruptor **Subagentes** junto a **✦ Auto-delegar** en el compositor. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md) |
| **Resistencia, reintentos alojados y resiliencia de herramientas** | Reinicio por tarea del límite `RunBudget` entre tareas del bucle Auto (evitando timeouts de subproceso a los 15 minutos en sesiones desatendidas largas), reintentos y cooldowns alojados unificados (con paridad de cancelación a mitad de cuenta atrás entre daemon y GUI), recuperación automática de plugins faltantes de `pytest` (`-o addopts=`) en `run_test`/`run`, recuperación de fallos `<tool_call>` de Qwen4 y limpieza de XML en la prosa del chat. | [USAGE.md](docs/es/USAGE.md) |
| **Nombres de sesión, anidamiento, estado y pulido de GUI** | Títulos de sesión limpios automáticamente, registros `.pedacito/sessions/*.md` con slug legible, etiquetas serializadas `[sub-01 · rol · modelo]` para subagentes anidados bajo su sesión padre en un bloque plegable, indicadores de estado en vivo y persistidos (`●` / `⇄` / `⏸` / `✓` / `■` / `✕` / `○`) tanto en la barra lateral como en las pestañas de sesión, indexación bajo demanda sin fricción en Ask, pestañas `+ Nueva pestaña` limpias, botón `#sendBtn` reactivo, etiquetas de persona consistentes para Detener/Confirmar/Aprobar en los 5 paquetes y botones elevados claros/oscuros. | [USAGE.md](docs/es/USAGE.md) |
| **Endurecimiento SQLite, escritorio PySide6, TUI y extras completos** | Migraciones SQLite en todas las etiquetas, seguridad FTS5/BM25, corrección de actualización incremental en rutas cortas 8.3 de Windows, paridad de escritorio PySide6, bucle TUI sin bloqueos con Ctrl+C/señales/portapapeles seguros, `pedacito[full]` ampliado a los 6 extras de usuario (`vision`, `browser`, `keyring`, `voice`, `router`, `desktop`) y verificación estática automatizada de módulos ES en CI para Linux, macOS y Windows. | [INSTALLATION.md](docs/es/INSTALLATION.md) |

## Novedades en 0.9.0

**v0.9.0** ofrece una **experiencia diaria donde todo "simplemente funciona"**, **paridad de doble bucle local + alojado**, **5 Paquetes de Persona EN/ES integrados**, la **Compuerta de Alucinaciones Materiales Fundamentada en Código**, **Eval Harness v3**, **Composición RLM Acotada** y evolución automatizada del arnés a nivel de código con **`pdc evolve`**, manteniendo la instalación núcleo en Python 3.11+ puro sin Node.js:

| Función | Resumen | Enlace a la documentación |
|---|---|---|
| **Experiencia diaria "simplemente funciona" (GUI, TUI y CLI)** | Ejecución directa de `pdc` (`tui`/`setup`), `pdc init` en un comando, autorreparación `pdc doctor --fix`, permisos interactivos en 4 niveles con broker (exponiendo `run`/`write`/`browser`/`screenshot` para disparar modales reales de aprobación), **Paleta de comandos (`Ctrl+K`)**, **tarjetas de Razonamiento y Llamadas a herramientas** en streaming en línea, **cajón de Ejecutor de comandos / Terminal** en streaming, **Árbol de archivos del workspace y visor numerado**, Markdown GFM completo + resaltado de sintaxis sin conexión, comentarios en bloques diff + **Request Revision**, **Clear Plan** (`pdc plan --clear`, GUI, `/plan clear` en TUI), **selector Index Scope** y desconflito no intrusivo en `.git/info/exclude`, y TUI renovada no bloqueante (`Esc` cancela, `Ctrl+C` seguro, redimensión `SIGWINCH`, `/resume`, `/copy`, `/auth`, `/ignore`, `/persona`). | [USAGE.md](docs/es/USAGE.md) |
| **Doble bucle local + alojado y autocalibración en 2 niveles** | `execution_mode = "auto"` (mantiene `two_phase` en modelos locales de 4B–14B y desbloquea `interleaved` en streaming con pensamiento y herramientas nativas de Gemini/Responses/Anthropic en modelos capaces o alojados) sobre `LLMClient.chat_turn()` unificado. Añade **autocalibración en 2 niveles** (microsonda automática Tier-0 de ~6s + Tier-1 `pdc calibrate`), `arch_library.json` guiada por datos + descubrimiento local multinivel de razonamiento (`Qwen4` `off/low/high/xhigh`, `Qwen3.8` `off/low/medium/xhigh`, sondeo en vivo de `supported levels:` en la plantilla de chat de `llama-server`), telemetría multiplataforma de VRAM y TTFT/prefill/decode separados, y **credenciales con nombre por proveedor** (`api_key_ref`, `billing_mode`, interfaz del llavero del SO). | [MODEL_GUIDE.es.md](MODEL_GUIDE.es.md) |
| **5 Paquetes de Persona EN/ES integrados** | Capas estilísticas y de flujo de trabajo libres de marcas (**El Capitán / The Captain**, **El Audaz / The Maverick**, **La Estratega / The Fixer**, **El Taller / The Atelier**, **El Alquimista / The Alchemist**) con indicaciones de `<40` tokens y paquetes de usuario en `~/.config/pedacito/personas/`, separados de los roles restrictivos de capacidad `AgentPersona` (`pedacito/personas/{roles,packs}`). | [TECHNIQUES.es.md](TECHNIQUES.es.md) |
| **Compuerta de Alucinaciones Materiales Fundamentada en Código** | Verificación en dos etapas (`pedacito/grounding_gate.py`) que combina comprobación determinista en milisegundos de rutas, símbolos, líneas, pruebas y métricas con un juez opcional en Etapa 2. Clasifica hallazgos en **Materiales** frente a **Menores**, bloquea la autoaceptación desatendida ante marcas materiales y se integra en `ask`, `audit`, `review`, informes de entrega de Campañas y `scorecard.json`. | [TECHNIQUES.es.md](TECHNIQUES.es.md) |
| **Eval Harness v3, Composición RLM Acotada y `pdc evolve`** | **Eval Harness v3** agrega Pooled Criterion Pass Rate denso, Hallucination-Gated All-Pass Rate, Near-Pass (`0`/`<=1`/`<=2`), barras de fiabilidad a 3 intentos, contabilidad de costo en 5 cubetas, divisiones estratificadas y matrices de transferencia entre modelos y con razonamiento desactivado. La **Composición RLM Acotada** (`pedacito/rlm_exec.py`) habilita `sub_query`/`map_chunks`/`chunk_text` de solo lectura dentro del sandbox AST de `mcp_codemode` más trayectorias de currículo de descomposición en 3 etapas. **`pdc evolve`** automatiza la evolución a nivel de código del arnés con archivo en disco (`.pedacito/evolve/`), frontera de Pareto precisión-vs-contexto, compuerta `min_delta` y bloqueos de seguridad no anulables. | [TECHNIQUES.es.md](TECHNIQUES.es.md) |

## Novedades en 0.8.6

**v0.8.6** consolida **v0.8.1–v0.8.6** en un lanzamiento unificado: controles unificados de pensamiento y razonamiento entre proveedores locales y alojados, escrituras externas por diff y sandbox dinámico para servicios locales, Modo Campaña plan-first con Cockpit en vivo en la GUI, enrutamiento semántico solo en CPU y mejoras de arquitectura modular y confianza de edición:

| Función | Resumen | Enlace a la documentación |
|---|---|---|
| **Controles unificados de pensamiento y razonamiento (v0.8.6)** | Registro de capacidades en 3 capas (tarjeta verificada → sonda en vivo → BD de familia/proveedor), adaptadores de cable entre servidores/proveedores (Lemonade, Ollama, llama.cpp, LM Studio, vLLM, MLX-LM, Gemini, DeepSeek, Qwen, Anthropic, OpenAI) con 0 errores HTTP 400, selector dinámico por pestaña en GUI con visibilidad limitada por techo, `/think` en TUI, `--think`/`--effort`/`profile:level` en CLI y política de orquestador dirigida por el usuario. | [CONFIG.md](docs/es/CONFIG.md) |
| **Escrituras externas por diff, servicios locales y GUI en 2 niveles (v0.8.5)** | Broker de aprobación por diff `CAT_EXTERNAL_WRITE`, lista de denegación estricta del host, `allowed_write_roots` solo de usuario, copias previas para `/undo`, montajes y puertos loopback dinámicos `CAT_LOCAL_SERVICE` en el sandbox del SO y lanzamiento limpio de GUI en 2 niveles (escritorio `PySide6` o navegador predeterminado; se retiran `pywebview` y `--app`). | [SECURITY.md](docs/es/SECURITY.md#escrituras-externas-por-diff-y-lista-de-denegación-del-host) |
| **Modo Campaña plan-first y Cockpit en vivo (v0.8.4)** | DAGs de paquetes de trabajo respaldados por índice, aislamiento con worktrees de git y checkpoints/VirtualWorkspace sin git, enrutamiento híbrido por paquete, paquetes de revisión sin bucles de herramientas, `CampaignJournal` resistente a fallos, Cockpit de Campaña en la GUI con Pausar/Tomar el control/Reanudar y alertas por `--channels`. | [CAMPAIGNS.md](docs/es/CAMPAIGNS.md) |
| **Enrutamiento semántico solo en CPU (`pedacito[router]`, v0.8.3)** | Enrutador de embeddings estáticos `model2vec` EN/ES con carga diferida (cero VRAM de GPU), límite de seguridad asesor en 3 niveles y benchmark de enrutamiento de 260 prompts EN/ES. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md) |
| **Arquitectura, confianza de edición y alto contraste (v0.8.1–v0.8.2)** | Descomposición modular en paquetes (`tools/`, `edits/`, `llm/transports/`, `gui/routes/`, `loop/phases/`), consolidación de `SessionStore`, WAL de revisión atómico, compuertas de verificación conscientes de creación y seguras ante parámetros flecha, traspaso de VRAM de Lemonade para generación de imágenes y conmutador universal WCAG AAA de alto contraste en los 7 locales de la interfaz. | [CONTRIBUTING.md](docs/es/CONTRIBUTING.md) |

## Novedades en 0.8.0

**v0.8.0** añade un inspector de trazas de ejecución, el modo creador y un DAG de auditoría de
seguridad, dictado local opcional y reanudación automática tras límites de tasa, compactación EoCC
con bandas de modelo según el tamaño, minimización del costo alojado, un compositor de chat
unificado y paridad de documentación y de idiomas en las siete lenguas de la interfaz. El núcleo
sigue siendo Python puro 3.11+:

| Función | Resumen | Enlace a la documentación |
|---|---|---|
| **Inspector de trazas de ejecución (v0.8.0)** | El panel Trace de la GUI muestra una ejecución como un árbol de tramos en vivo (turnos, prompts, llamadas al LLM, herramientas, controles, compactaciones, autopsia), con marcadores de prefijo KV y cargas útiles redactadas. Solo lee registros locales. | [USAGE.md](docs/es/USAGE.md#inspector-de-trazas-de-ejecución) |
| **Modo creador y `pdc audit` (v0.8.0)** | `pedacito create-skill` escribe una skill, un comando, un hook o un codemod validado, auditado y evaluado antes de recargarse. `pedacito audit` ejecuta un escaneo previo determinista y luego el DAG de revisión de seguridad; `--fix` aplica solo los hallazgos seleccionados dentro de un worktree aislado. `pedacito package eval` es un alias de `pedacito pkg eval`. | [USAGE.md](docs/es/USAGE.md#modo-creador-y-create-skill) |
| **Voz local y reanudación tras límites de tasa (v0.8.0)** | El dictado opcional `pedacito[voice]` y `/voice` funcionan por completo sin conexión; `whisper_cpp_bin` está sujeta a confianza. `auto_resume_rate_limits` reanuda una tarea alojada limitada cuando termina su espera. | [USAGE.md](docs/es/USAGE.md#voz-local) |
| **EoCC, SAC y bandas de tamaño (v0.8.0)** | EoCC pliega los turnos antiguos en un resumen de traspaso determinista con un prefijo `messages[0:2]` byte a byte idéntico. `tiers.py` define las bandas `<=14b`, `15b-39b`, `40b+` y `hosted`, y separa los parámetros totales y activos de los MoE. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#eocc-y-sac) |
| **Minimización del costo alojado (v0.8.0)** | `cost_optimization`, `service_tier`, `provider_plan` y `hosted_scratch_threshold_chars` conservan la caché caliente, vuelcan la salida prolija y nunca limitan un plan de tarifa plana. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#escalera-de-costo-alojado) |
| **Compositor de chat unificado (v0.8.0)** | Un solo compositor envía cada mensaje a Ask, Task, Auto o Plan, con píldoras de modo, `/chat-mode` y el cajón **? Help**. Las preguntas de solo lectura nunca editan archivos en silencio. | [USAGE.md](docs/es/USAGE.md#compositor-de-chat-unificado) |
| **Documentación, idiomas y coherencia de versión (v0.8.0)** | Los 14 ajustes nuevos están documentados y reflejados en EN y ES. Los siete catálogos de la interfaz comparten el mismo conjunto de claves. La versión es `0.8.0`. | [CONFIG.md](docs/es/CONFIG.md#ajustes-de-v080) |
| **Paridad de calibración, benchmark y escritorio (v0.8.0)** | Sincronización automática de calibración, scorecards estratificados de benchmark, paridad de endpoints Tailscale/LAN y pulido de la app de escritorio nativa en Windows, macOS y Linux. | [USAGE.md](docs/es/USAGE.md#funciones-de-v080) |

## Novedades en 0.7.0

**v0.7.0** añade curación de trayectorias y ajuste fino/destilación opcional, herramientas abiertas de clasificación para modelos pequeños, caché KV de prefijo persistente y optimizaciones de inferencia, endurecimiento de escritorio en Linux, sincronización en vivo de calibración en Ajustes, mejoras en `how` con modelos alojados y acceso externo de solo lectura controlado por permisos — manteniendo una instalación base en Python puro sin dependencias de ML ni WebView:

| Función | Resumen | Enlace a la documentación |
|---|---|---|
| **Datasets, entrenamiento y destilación (v0.7.0)** | `pedacito dataset` filtra, deduplica, redacta y divide trayectorias verificadas (`chatml`, `sharegpt`, `tool_calls`). `pedacito train` planifica/ejecuta QLoRA mediante extras opcionales (`unsloth`, `mlx`, `llama_factory`, `axolotl`) con compuertas de licencia, VRAM y eval. `pedacito distill` ejecuta destilación con tope de gasto (`distill_max_cost_usd`) en trayectorias locales verificadas. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Clasificación abierta de modelos pequeños (v0.7.0)** | `pedacito bench submit` empaqueta envíos redactados (`pass@1`, primera aplicación limpia, tokens/resuelto, tiempo, % acierto KV, VRAM pico, `provenance_sha256`), importa JSON de `aider`/`opencode`/`claude-code`/`generic` con `--import-harness`, renderiza `--table` sin conexión e incluye `bench_container/`. | [USAGE.md](docs/es/USAGE.md#envíos-abiertos-de-clasificación) |
| **✦ Auto-delegate (enrutamiento por especialista)** | `auto_route_specialties` opcional envía cada tarea al perfil de modelo cuyos `specialties` le encajan mejor, cambiando en los límites de las tareas. Actívalo con `--auto-delegate` / `--no-auto-delegate` (`--auto-route` / `--no-auto-route` siguen funcionando como alias) o con el comando TUI `/auto-delegate` (alias `/auto-route`). Es distinto de la píldora Auto-route de modo de chat. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#enrutamiento-automático-por-especialista) |
| **Caché KV persistente y optimización (v0.7.0)** | `kv_cache_persist` opcional guarda/restaura slots KV de llama.cpp (`<sha256[:16]>.bin` sobre `messages[0:2]`). `draft_model`/`draft_profile` y `prefix_affinity_routing` opcionales añaden decodificación especulativa con telemetría y enrutamiento por afinidad; `pedacito profile --advise` recomienda `-ngl`, `-ctk`/`-ctv`, `-fa` y `--n-cpu-moe` sin conexión. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#caché-kv-de-prefijo-persistente-y-optimización-de-inferencia-v070) |
| **Escritorio en Linux reforzado (v0.7.0)** | `pedacito[desktop]` incluye el backend QtWebEngine en Linux, con una sonda previa con diagnósticos claros, menú contextual Qt reforzado y respaldo automático al navegador. | [INSTALLATION.md](docs/es/INSTALLATION.md#instalar) |
| **Calibración en vivo e `inkling` (v0.7.0)** | Ajustes en la GUI sincroniza el estado de calibración en vivo, añade el selector **Calibrar múltiples** en los 7 idiomas de interfaz y suma preajustes de familia/GGUF para `inkling`. | [CONFIG.md](docs/es/CONFIG.md#caché-kv-de-prefijo-persistente-y-decodificación-especulativa) |
| **Síntesis `how` alojada y diseño (v0.7.0)** | `pedacito how` omite el sondeo local `/models` para proveedores alojados/nativos, normaliza prefijos `models/` y corrige el diseño flex de `#howPane` / `#composer`. | [USAGE.md](docs/es/USAGE.md#ayuda-integrada-pedacito-how) |
| **Lectura externa de solo lectura (v0.7.0)** | `CAT_EXTERNAL_READ` controla lecturas externas explícitas (`read`/`find`/`grep`) mediante `allowed_read_roots` solo de usuario (`USER_ONLY_FIELDS`) o el Broker de Permisos en GUI/TUI/RPC, aplicando guardias de archivos sensibles y symlinks. | [SECURITY.md](docs/es/SECURITY.md#carpetas-externas-de-solo-lectura) |
| **Edición externa de configs del host y servicios locales (v0.8.5)** | `CAT_EXTERNAL_WRITE` controla escrituras fuera del árbol (como configuraciones de apps del host) con aprobación por diff en GUI/TUI/RPC, lista de denegación estricta del host, `allowed_write_roots` solo de usuario y copias previas para `/undo`; `CAT_LOCAL_SERVICE` acota dinámicamente CLIs locales y puertos `localhost:<port>` en el sandbox del SO, junto con el lanzamiento de GUI en 2 niveles (`PySide6` o navegador predeterminado). | [SECURITY.md](docs/es/SECURITY.md#escrituras-externas-por-diff-y-lista-de-denegación-del-host) |

## Novedades en 0.6.0

**v0.6.0** es una versión de plataforma. Pasa el índice del proyecto a SQLite con búsqueda FTS5, añade workspaces multirepo, personas declarativas de agentes y workflows reanudables, extensiones para editores sobre ACP, telemetría opcional, política de equipo gestionada, packs de modelos compartidos, más idiomas de interfaz, temas de alto contraste y un modo para lectores de pantalla:

| Función | Resumen | Enlace a la documentación |
|---|---|---|
| **Índice SQLite con FTS5 (v0.6.0)** | El índice del proyecto vive en `.pedacito/index.db`, un almacén SQLite WAL con búsqueda de texto completo FTS5 sobre los fragmentos. Se mide con un benchmark de 100k archivos, y un watcher AST incremental solo reindexa los archivos que cambian. Un `.pedacito/index.json` heredado se detecta y se reconstruye en `index.db`. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#arquitectura-de-v060) |
| **Workspaces multirepo y monorepo (v0.6.0)** | `pedacito workspace init\|list\|status\|index` indexa los miembros dentro del árbol (pyproject.toml, workspaces de package.json, Cargo.toml, go.work) y las raíces hermanas externas desde `.pedacito/workspace.toml` (confiado con `pedacito trust`) o desde el ajuste `workspace_roots`. Los símbolos y los imports se resuelven entre repositorios. | [USAGE.md](docs/es/USAGE.md#funciones-de-v060) |
| **Personas y DAGs de workflows (v0.6.0)** | `--persona NAME` en `ask` y `chat` carga una persona en Markdown, que solo puede restringir permisos, herramientas y presupuestos. `pedacito workflow list\|validate\|run\|resume\|status` ejecuta especificaciones de `.pedacito/workflows/` con checkpoints atómicos por nodo, un presupuesto compartido y reanudación. Los nodos que modifican archivos requieren un sandbox del sistema operativo activo. | [USAGE.md](docs/es/USAGE.md#funciones-de-v060) |
| **Campañas (v0.8.4)** | `pedacito campaign plan\|approve\|run\|resume\|gate\|pause\|takeover\|restore\|rescue\|status\|list\|report\|self-check` convierte una meta multiparte en un DAG aprobado de paquetes de trabajo con checkpoints por paquete, bloqueos mutex, presupuestos y diarios seguros ante fallos en `.pedacito/campaigns/`. `run --channels NAME` retransmite alertas de compuerta, fallo y finalización a los canales configurados; las campañas de autoalojamiento editables en el sitio requieren `--allow-unsafe-self-edit`. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Extensiones de editor sobre ACP (v0.6.0)** | Las extensiones ligeras de VS Code y Zed envuelven `pedacito acp` (JSON-RPC 2.0). `extensions/acp-registry/pedacito.json` es la entrada del registro ACP. Nada del TypeScript forma parte del paquete wheel de Python. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#arquitectura-de-v060) |
| **OpenTelemetry opcional (v0.6.0)** | Desactivado de forma predeterminada. Con `otel_enabled`, Pedacito exporta trazas OTLP/HTTP JSON depuradas, de forma asíncrona y con el mejor esfuerzo. El endpoint no puede llevar credenciales, las cabeceras salen de la variable de entorno indicada en `otel_headers_env`, y el texto de los prompts solo se envía con `otel_include_prompts`, igualmente depurado para quitar secretos. | [CONFIG.md](docs/es/CONFIG.md#ajustes-de-v060) |
| **Política de equipo gestionada (v0.6.0)** | El archivo de política del administrador fija un límite superior inmutable que la política del proyecto, del workspace y de la persona no pueden superar. Pedacito nunca lo escribe. Se lee de `PEDACITO_MANAGED_POLICY` o de la ruta del sistema (`%PROGRAMDATA%\pedacito\managed_policy.toml` en Windows), y está limitado a 1,000,000 bytes. | [SECURITY.md](docs/es/SECURITY.md#confianza-y-seguridad-de-v060) |
| **Packs de modelos compartidos (v0.6.0)** | `pedacito models pack export\|import\|list` mueve perfiles de modelo y tarjetas de calibración entre equipos. Usa `--pack-profile NAME` (repetible), `--out FILE` al exportar y `--apply` al importar. Las credenciales y las claves secretas se eliminan al exportar. | [USAGE.md](docs/es/USAGE.md#funciones-de-v060) |
| **Locales comunitarios de la interfaz (v0.6.0)** | La interfaz añade catálogos en **FR, DE, PT-BR, JA y ZH**. Cubren solo las cadenas de la interfaz; la documentación completa sigue en EN y ES. Elige idioma con `--lang`, `/lang`, `PEDACITO_LANG` o el ajuste `language`. | [CONTRIBUTING.md](docs/es/CONTRIBUTING.md#locales-comunitarios-frente-a-espejos-de-docs) |
| **Temas de alto contraste (v0.6.0)** | Los temas de GUI `high_contrast_dark` y `high_contrast_light` (`gui_theme`) alcanzan un contraste de texto WCAG AAA de 7:1 o superior. | [CONFIG.md](docs/es/CONFIG.md#ajustes-de-v060) |
| **TUI para lectores de pantalla (v0.6.0)** | `pdc tui --screen-reader`, `ACCESSIBLE=1`, `PEDACITO_SCREEN_READER=1` o `screen_reader_mode` dan una salida lineal: sin marco, sin dibujos de caja, sin color ANSI, compatible con cp1252, con las etiquetas `[STATUS]`, `[TOOL]`, `[DIFF]`, `[PERMISSION]`, `[ERROR]` y `[ANSWER]`. `/a11y on\|off\|status` la activa o desactiva en una TUI en ejecución. | [USAGE.md](docs/es/USAGE.md#funciones-de-v060) |

## Novedades de la 0.5.4

**v0.5.3** y **v0.5.4** se publican juntas en una sola versión, la **0.5.4**. Incluye búsqueda y retención de sesiones, fusión de worktrees, telemetría de espera de leases de GPU, cola de prompts para sesiones ocupadas, pestañas de sesión multisesión en la GUI, el selector `Ctrl+K` de la TUI, correcciones de verificación del bucle Auto y reportes de depuración compartibles:

| Área | Qué cambió | Referencia |
|---|---|---|
| **Búsqueda y gestión de sesiones (v0.5.4)** | `pdc sessions` añade `search` (`-q`/`--search`, `--scope`, `--branch`, `--from-pr`), `rename`, `pin`/`unpin`, `archive`/`unarchive`, y `--archived`/`--pinned`. El SessionStore v2 con SQLite FTS5 indexa turnos y títulos ya redactados. | [USAGE.md](docs/es/USAGE.md#sessions-buscar-fijar-archivar-y-limpiar) |
| **Retención de sesiones (v0.5.4)** | `pdc sessions gc` archiva automáticamente las sesiones antiguas no fijadas (`session_auto_archive_days`, predeterminado `30`), compacta la salida voluminosa antigua de herramientas (`session_tool_output_gc_days`, predeterminado `14`) y poda los logs scratch antiguos (`scratch_max_age_days`, predeterminado `7`). `0` desactiva cada regla. | [CONFIG.md](docs/es/CONFIG.md) |
| **`@session:<id>` y `/context import` (v0.5.4)** | Importa el resumen y las decisiones redactados de una sesión cerrada, no sus turnos en bruto, así el prompt sigue siendo pequeño y se conserva el prefijo de la caché KV. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#v054-búsqueda-de-sesiones-ciclo-de-vida-de-worktrees-y-gui-multisesión) |
| **Fusión y poda de worktrees (v0.5.4)** | `pdc sessions worktree diff\|merge\|cherry-pick\|delete` y `pdc sessions prune-worktrees`, `/worktree` en la TUI y controles de Worktrees en la GUI. Las fusiones se rechazan con un checkout sucio o secretos en el diff. La poda elimina solo worktrees cuyo PID propietario está muerto. | [SECURITY.md](docs/es/SECURITY.md#almacén-de-sesiones-ciclo-de-vida-de-worktrees-y-cola-de-prompts-v054) |
| **Banner de espera del lease de GPU (v0.5.4)** | `ModelLeaseManager` informa del estado de espera y de los eventos `lease_waiting`, que se muestran como banner en la GUI y la TUI hasta que se concede el lease. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#v054-búsqueda-de-sesiones-ciclo-de-vida-de-worktrees-y-gui-multisesión) |
| **GUI multisesión y cola de prompts (v0.5.4)** | Pestañas de sesión persistentes y una barra lateral con insignias de atención, sustitución de modelo o perfil por sesión con un clic, y una cola de prompts para sesiones ocupadas (cajón en la GUI, `/queue` en la TUI). | [USAGE.md](docs/es/USAGE.md#pestañas-de-sesión-selector-cola-y-worktrees-v054) |
| **Selector `Ctrl+K` de la TUI (v0.5.4)** | `Ctrl+K` abre un selector difuso de sesiones (sustituye la antigua combinación que borraba hasta el final de la línea). `Ctrl+L` sigue repintando. | [USAGE.md](docs/es/USAGE.md#pestañas-de-sesión-selector-cola-y-worktrees-v054) |
| **Diagnósticos del sandbox en Windows (v0.5.3)** | `_run_windows_sandboxed()` propaga ahora los errores de arranque (`_err`) y nombra el binario faltante o builtin de shell en `CreateProcessAsUserW` `winerror 2`, respetando los plazos de ejecución antes de despachar. | [SECURITY.md](docs/es/SECURITY.md#el-sandbox-del-sistema-operativo) |
| **Fiabilidad de verificación en `auto`** | `_infer_task_checks()` ignora la prosa arrastrada de investigaciones/fallos previos y restaura `verify_tests`/`verify_dom` tras cada tarea; `_evidence_hint()` y `planner.generate_tasks()` restringen tareas visuales cuando `allow_browser`/`allow_screenshots` están apagados; los fallos de evidencia post-edición pasan por `procedural_rerun()` y retiran bloqueos de entorno como no verificados. | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#visión-general-del-motor) |
| **Reporte de depuración compartible (`pdc debug-report` y GUI)** | Recolecta estado acotado de `.pedacito/` y sondeo local de herramientas, redacta secretos, cabeceras de autenticación, usuarios y rutas de inicio, ejecuta una rúbrica opcional segura para modelos 4B en 4 categorías y exporta un Markdown estandarizado de 5 secciones por CLI o desde el modal **Reporte de depuración** en la GUI (**Copiar Markdown** / **Guardar .md** — envío estrictamente manual, cero auto-envío). | [USAGE.md](docs/es/USAGE.md#debug-report-un-informe-redactado-y-listo-para-compartir) |

## Novedades de la v0.5.2

Lanzamiento consolidado que reúne **v0.5.0** (arquitectura modular y rendimiento de arranque), **v0.5.1** (sesiones persistentes, Plan Mode, ciclo de objetivos, blackboard y compuertas multi-lenguaje) y **v0.5.2** (SDKs, flujos de CI, MCP 2.0, búsqueda web, modo taint, registros estáticos, artefactos de revisión, app de escritorio, PWA remoto seguro, adaptación de modelos y scorecard estratificado):

| Función | Qué obtienes | Más información |
|---|---|---|
| **Núcleo modular y arranque más rápido (v0.5.0)** | `config`, `llm`, `loop`, `cli` y `tui` divididos en subpaquetes internos detrás de shims 100% compatibles, más vistas nativas ES en `gui/static/views/` sin compilación ni Node.js. Carga diferida estricta (`tree-sitter`, `requests`, `playwright`, `Pillow`, `keyring`, `PySide6`), caché en rutas calientes, checkpoints en un solo paso, puertas de calidad y techos de `perf_budget.json`. | [CONTRIBUTING.md](docs/es/CONTRIBUTING.md#mapa-del-código) |
| **SessionStore, Plan Mode y ciclo de objetivos (v0.5.1)** | `SessionStore` persistente en SQLite con ramas y árbol, Plan Mode interactivo (`pdc plan`, `/plan`, panel Plan en GUI), plegado en `context_manager`, lotes de lectura concurrentes, `goal_loop` (`pdc goal`), aprobaciones `auto-classified`, blackboard del daemon, retransmisión de permisos `--channels` y compuertas deterministas multi-lenguaje (Python, TS/JS, Rust, Go). | [USAGE.md](docs/es/USAGE.md#sessionstore-ramas-y-reanudación) |
| **SDK de Python y JS + conformidad (v0.5.2)** | `pedacito.sdk` incluye `PedacitoClient` síncrono y `AsyncPedacitoClient` asyncio sobre `pedacito rpc`; `sdks/js/` es un cliente ESM externo sin dependencias para Node 18+. El protocolo `0.5.2` conserva todos los frames de 0.4.0 y añade `sdk_conformance`, verificado con una fixture compartida y versionada. | [USAGE.md](docs/es/USAGE.md#ayudantes-de-ci-vigilancia-de-pr-y-los-sdk) |
| **Ayudantes de CI y vigilante de PR (v0.5.2)** | `pdc issue`, `pdc review`, `pdc fix-ci` y `pdc pr --watch` junto con recetas para GitHub Actions y GitLab CI. `pr --watch` sondea comprobaciones y comentarios de revisión, prepara correcciones acotadas en un worktree aislado y escribe `.pedacito/pr_watch/<pr>/proposal_<id>.json` sin ejecutar nunca `git push`. | [USAGE.md](docs/es/USAGE.md#ayudantes-de-ci-vigilancia-de-pr-y-los-sdk) |
| **MCP 2.0, búsqueda web y modo taint (v0.5.2)** | MCP `2025-03-26` con OAuth 2.1 + PKCE y refresco en keyring, carga diferida `tool_search` (≤4 herramientas activas), anotaciones de riesgo, sampling/elicitation opcionales y `pdc mcp serve`. `web_search` conectable (`searxng`, `brave`, `tavily`, `exa`, `google`, `deepseek`, `ddg`) con fijación SSRF + citas y cuarentena `taint_mode` para observaciones no confiables. | [SECURITY.md](docs/es/SECURITY.md#mcp-20-búsqueda-web-conectable-y-cuarentena-de-contaminación-v052) |
| **Registros estáticos y artefactos de revisión (v0.5.2)** | `pdc pkg search` y `pdc pkg registry list\|add\|remove\|sync` verifican el SHA-256 del árbol y la auditoría de capacidades antes de instalar. Los artefactos interactivos HTML/SVG (`diff_heatmap`, `coverage`, `diagram`) se renderizan en un iframe con origen opaco en la GUI y se incrustan con `pdc export --include-artifacts`. | [USAGE.md](docs/es/USAGE.md#registros-de-paquetes) |
| **Aplicación de escritorio autónoma (v0.5.2)** | `pip install "pedacito[desktop]"` y `pdc gui` abren el shell nativo PySide6 (QtWebEngine) en Windows, macOS y Linux con selectores nativos de archivos/carpetas, rutas de arrastrar y soltar y ventanas emergentes; `pdc gui --browser` fuerza el navegador y hace fallback automático si no está disponible. | [INSTALLATION.md](docs/es/INSTALLATION.md#instalar) |
| **Espacio de trabajo remoto seguro y PWA móvil (v0.5.2)** | `pdc serve --host DIR --allow-remote --tls-self-signed` sirve la GUI/PWA web por TLS con vinculación de 8 caracteres de un solo uso, tokens HMAC de corta duración, CSRF, límite de tasa por IP y solo lectura por defecto; `pdc connect usuario@host:/proyecto` abre un túnel SSH solo con argv. | [SECURITY.md](docs/es/SECURITY.md#espacio-de-trabajo-remoto-seguro-y-pwa-móvil) |
| **Adaptación de modelos y scorecard estratificado (v0.5.2)** | `pdc tune --from-traces` analiza trayectorias redactadas para proponer diffs en `.md`/`.txt` de skills o prompts (sin mutar código `.py`) protegidos por validación estadística holdout; `pdc bench --scorecard` y `pdc scorecard render` generan `scorecard.json` estratificado por niveles (`4b-9b`, `24b-32b-moe`, `hosted-frontier`) en Python, TS/JS, Rust y Go. | [USAGE.md](docs/es/USAGE.md#adaptación-de-modelos-y-el-scorecard-estratificado) |

Notas completas: [CHANGELOG.md](CHANGELOG.md#v052--2026-11-29).

## Novedades de la v0.4.2

| Función | Qué obtienes | Más información |
|---|---|---|
| **Provisión de extras opcionales** | `pedacito deps` muestra el estado instalado/versión de cada extra opcional e instala uno (`pedacito deps install vision --yes`), con `pipx inject` o `pip install`, siempre tras confirmación y nunca a través de un shell. El diálogo de Ajustes lista los mismos extras con una vista previa. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Carpeta de proyectos por defecto** | `default_projects_dir` hace que `pedacito new NAME`, el `/new` de la TUI y el navegador de carpetas de la GUI abran los proyectos nuevos en un solo lugar. | [CONFIG.md](docs/es/CONFIG.md) |
| **Recalibración solo de obsoletos** | Un botón **Recalibrar solo los obsoletos** y chips compactos en las tarjetas de perfil (Fresco/Obsoleto/Sin calibrar, tok/s, % edición limpia) vuelven a medir solo los modelos locales cuya tarjeta falta o está obsoleta. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Programador de cron local** | `pedacito schedule` ejecuta tareas locales con sintaxis cron (`list`, `add`, `remove`, `run-once`, `start`) desde un `schedules.json` por usuario. Cada ejecución va en un worktree aislado, con la puerta D14 del sandbox y con presupuesto. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Observador de archivos con antirrebote** | `pedacito watch` ejecuta una tarea cuando cambian archivos que coinciden, con un antirrebote configurable. El instantáneo `os.scandir` omite `.git/`, `.pedacito/`, `node_modules/`, `.venv/`, archivos sensibles y enlaces simbólicos, y cada ejecución pasa por el mismo guardia de worktree, sandbox y presupuesto. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Personas de agente y DAG de flujos** | `pedacito workflow list\|validate\|run\|resume\|status` ejecuta DAG inertes de TOML/YAML desde `.pedacito/workflows/` con personas declarativas en `.pedacito/agents/*.md`, ayudantes paralelos acotados y traspasos por blackboard. `--persona NAME` aplica una persona a `ask`/`chat`; una persona solo puede reducir permisos, herramientas y presupuestos. El estado se redacta y se reanuda por nodo bajo un presupuesto compartido de costo y tiempo. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Espacios multirrepositorio y monorepo** | `pedacito workspace init\|list\|status\|index` descubre miembros de monorepo dentro del árbol (`pyproject.toml`, `package.json`, `Cargo.toml`, `go.work`) y raíces externas de confianza en `.pedacito/workspace.toml`, indexa cada raíz por separado y resuelve importaciones y símbolos entre repositorios mediante claves `alias::rel`. Las políticas por paquete solo pueden restringir la política del espacio de trabajo. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Notificaciones de escritorio y webhook** | `notify_desktop`, `notify_bell`, `notify_gui` y `notify_webhook_url` avisan de eventos de finalizado, fallo, permiso y presupuesto (redactados, solo herramientas de escritorio). | [CONFIG.md](docs/es/CONFIG.md) |
| **Recetas de prompt** | `pedacito recipe list\|show\|run` ejecuta las recetas incluidas `review-pr`, `add-tests`, `fix-lint` y `explain-arch`, o las tuyas en `.pedacito/recipes/*.toml`; `--var K=V` rellena marcadores y `--dry-run` imprime sin conexión. | [USAGE.md](docs/es/USAGE.md#recetas-de-prompt) |
| **Evidencia acotada y recetas** | `pedacito evidence impact\|failure\|completion\|recipes` produce evidencia citada y de solo lectura sobre `pedacito/evidence-v1`: impacto de cambios, extracción saneada de fallos, comprobaciones de finalización y recetas de evidencia seleccionables. El agente recibe las mismas primitivas como acciones con compuerta. | [USAGE.md](docs/es/USAGE.md) |
| **Paquete de diagnóstico redactado** | `pedacito doctor --bundle [OUT_ZIP]` escribe un ZIP de diagnóstico determinista con el entorno, el sandbox, los extras, la instantánea del perfilador y los últimos cinco eventos, todo redactado; no incluye código fuente, `.env` ni secretos sin procesar. | [SECURITY.md](docs/es/SECURITY.md) |
| **Modo seguro** | `pdc --safe-mode <comando>` fuerza permisos de plan y desactiva shell, escrituras, MCP, web, hooks, skills e instrucciones del proyecto; los archivos de configuración y `PEDACITO_*` no pueden debilitarlo. | [CONFIG.md](docs/es/CONFIG.md#modo-seguro-safe_mode---safe-mode) |
| **Prompts ligeros y compactación en reposo** | `prompt_profile = "lean"` mantiene pequeños el prompt de sistema y el esquema de herramientas (unos 490 a 830 tokens frente a un presupuesto de 1 450 tokens en la puerta de calidad); `idle_compact_seconds` compacta el contexto de las sesiones inactivas. | [CONFIG.md](docs/es/CONFIG.md) |
| **Configuración guiada y paquetes sin conexión** | `pdc setup` ejecuta un asistente guiado de primer uso; `pdc models pull` y `pdc models serve` requieren consentimiento explícito. `pdc bundle` crea un paquete air-gapped y `pdc setup --offline` instala desde él. | [INSTALLATION.md](docs/es/INSTALLATION.md#paquete-sin-conexión-air-gapped) |
| **Vista de agentes y ejecuciones en segundo plano** | `pdc agents` y `pdc sessions`, junto con la Vista de agentes de la GUI, listan las sesiones activas. `--background` ejecuta una tarea en su propio worktree, limitada por `max_parallel_sessions`. | [USAGE.md](docs/es/USAGE.md#panel-de-agentes-y-notificaciones) |
| **Sistema de paquetes v1** | `pdc pkg` gestiona paquetes con lockfile y auditoría de capacidades. `pdc trust --package` fija un manifiesto. Los comandos personalizados aceptan `$ARGUMENTS` y `@file`, `/reload` los recarga, y se incluyen cuatro paquetes iniciales. | [USAGE.md](docs/es/USAGE.md#paquetes-locales-y-comandos-personalizados) |
| **Importadores e instrucciones anidadas** | `pdc import` simula en seco la configuración de Claude, OpenCode, Pi y Cursor. Los `AGENTS.md`, `CLAUDE.md` y `GEMINI.md` con alcance por ruta se aplican a los archivos que tienen debajo. | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Exportación, contexto e historial** | `pdc export --format html\|md\|json` escribe exportaciones redactadas; `pdc context` y `pdc history` son comandos nuevos. | [SECURITY.md](docs/es/SECURITY.md#exportación-de-trayectorias) |
| **Puertas de calidad continuas y cadena de suministro** | `python scripts/quality_gate.py --all` revisa código muerto, tiempo de arranque y presupuestos de prompt en CI. `pdc redteam` ejecuta una suite determinista de red team. Las versiones publican un SBOM CycloneDX mediante un flujo Sigstore/SLSA. | [CONTRIBUTING.md](docs/es/CONTRIBUTING.md#controles-continuos-de-calidad) |

## Novedades de la v0.4.0

| Función | Qué obtienes | Más información |
|---|---|---|
| **Sesiones aisladas** | Las sesiones concurrentes de un mismo proceso no comparten configuración, índice, eventos, permisos ni presupuestos | [ARCHITECTURE.md](docs/es/ARCHITECTURE.md#aislamiento-de-sesiones-daemon-y-subagentes-paralelos-v040) |
| **Modos de permisos y aprobaciones** | `permission_mode` (plan, ask, accept-edits, workspace-write, danger) y `approval_policy`; el `.pedacito/policy.toml` de un proyecto solo restringe, y solo si el proyecto es de confianza | [SECURITY.md](docs/es/SECURITY.md#higiene-de-artefactos-sensibles-confianza-de-política-y-aprobaciones-v040) |
| **Sandbox de Windows** | Los comandos se ejecutan en un Job Object con token restringido (`win_restricted`); las ejecuciones desatendidas sin sandbox se rechazan | [SECURITY.md](docs/es/SECURITY.md#pilar-3-ejecución-con-mínimos-privilegios) |
| **Daemon de sesiones** | `pedacito daemon` es un servicio de loopback protegido por token con repetición de eventos por sesión | [USAGE.md](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Subagentes paralelos** | `subagent_max_parallel` acota los subagentes concurrentes; los roles de solo lectura siguen siendo de solo lectura | [CONFIG.md](docs/es/CONFIG.md) |
| **Manifiesto de paquete** | `pedacito-package.toml` declara lo que necesita un paquete de extensión o habilidad | [SKILLS_AND_TOOLS.md](docs/es/SKILLS_AND_TOOLS.md#manifiestos-de-paquete-pedacito-packagetoml) |
| **Inspector del presupuesto del prompt** | `pedacito prompt --explain --last` y la pestaña **Prompt** de la GUI muestran el orden, conteo de tokens, método de conteo, hash y estado de cada sección de la petición. Los informes guardan hashes/conteos, nunca el texto del prompt; `--compare RUN_ID` compara ids/hashes/conteos | [USAGE.md](docs/es/USAGE.md#inspeccionar-el-presupuesto-del-prompt) |
| **Informe de depuración para compartir** | `pedacito debug-report` (y `pdc debug-report`) escribe un único informe Markdown estandarizado y redactado: entorno, cronología del fallo, hallazgos clasificados, causa sospechosa (arnés o entorno) y evidencia redactada. Las claves, cabeceras de autenticación, nombres de usuario y rutas de inicio se enmascaran en local. El modal **Proyecto ▾ → Informe de depuración…** de la GUI ofrece Copiar Markdown y Guardar .md. No se envía nada automáticamente; lo compartes tú | [USAGE.md](docs/es/USAGE.md#debug-report-un-informe-redactado-y-listo-para-compartir) |

Notas completas: [CHANGELOG.md](CHANGELOG.md#v040--2026-11-26).

## Novedades de la v0.3.3

| Función | Qué obtienes | Más información |
|---|---|---|
| **Puente Agent Client Protocol** | `pedacito acp` habla JSON-RPC 2.0 por stdio para editores y hosts de agentes: `session/new`, `session/prompt` con bloques de texto, `@file` e imagen, eventos `session/update` en streaming y `session/request_permission`. Envuelve el mismo motor caliente que `rpc`, que gana `--events` y `--describe`. | [Puente ACP](docs/es/USAGE.md#acp-puente-de-agent-client-protocol) |
| **Daemon de sesiones headless** | `pedacito daemon` mantiene un índice caliente y los leases de modelo en un servidor HTTP/SSE solo en loopback con sesiones de espacio de trabajo aisladas, autenticación bearer, adjuntar/separar, enrutamiento de permisos y revisión, y cierre/reposo limpio. `pedacito daemon status` sale con 0 sin conexión. | [La CLI de un vistazo](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **Supervisión en segundo plano** | `ask`/`auto`/`new --background` envía la tarea al daemon (aislada en worktree por defecto, limitada por `max_parallel_sessions`) e imprime al instante el id de sesión; `pedacito agents` y `pedacito sessions` supervisan las sesiones vivas con list/attach/steer/cancel/diff. | [La CLI de un vistazo](docs/es/USAGE.md#la-cli-de-un-vistazo) |
| **TUI enriquecida sin dependencias** | Diffs en línea con resaltado de sintaxis, tarjetas plegables de llamadas a herramientas (`Ctrl+O`, `/expand`, `/collapse`), un selector difuso `@` para archivos, símbolos e imágenes, y zonas de ratón SGR clicables para el cambio de idioma, las pestañas de la barra lateral y la barra de desplazamiento. | [`tui`](docs/es/USAGE.md#tui-sesión-de-terminal-en-pantalla-dividida) |
| **Endpoints locales, LAN y Tailscale** | Una sola regla de localidad cubre loopback, `.local`, RFC 1918, Tailscale/CGNAT (`100.64.0.0/10`), link-local y ULA de IPv6. Las tarjetas locales sin temperatura calibrada se marcan como obsoletas para recalibrar. | [Endpoints locales](docs/es/CONFIG.md#endpoints-locales-lan-y-tailscale) |
| **Mejoras para modelos pequeños y MoE disperso** | `tool_mode = "plain"` (pasos de búsqueda en palabras simples, comparados A/B por `calibrate`), un enrutador `proactive_escalation` opcional, `best_of` probado en sombra y un verificador previo al cierre en modo intercalado. La salida grande de herramientas se vuelca a `.pedacito/scratch/`, que el modelo puede leer pero nunca escribir. | [Configuración](docs/es/CONFIG.md#referencia-de-configuración) |
| **Git guiado, reforzado** | `pedacito commit` y `pedacito pr` ejecutan un escaneo previo de secretos antes de cada commit y PR, nunca hacen push ni force-push, y los comparten `/git` en la TUI y el cajón Git de la GUI. `undo` se niega a rebobinar más allá de un HEAD de git movido sin `--force`. | [Git y pull requests](docs/es/USAGE.md#git-commit-y-pull-requests) |
| **Ejecuciones fiables y pulido de la CLI** | Checkpoints previos a la ejecución para árboles divergentes, `restore --checkpoint`, respaldo offline de tree-sitter con `parsers prefetch`, `pedacito diag`, `models --profile/--model`, `new --no-complex`, semántica honesta de lotes parciales y un límite duro `--max-minutes`. | [Analizadores sin conexión y diag](docs/es/USAGE.md#analizadores-sin-conexión-parsers-prefetch-y-diag) |
| **Codemods deterministas** | `pedacito codemod list/preview/apply` ejecuta una de 13 recetas de AST/tokenizador (imports, print→logger, constante, anotación, parámetro, try/context, mover símbolo/archivo, obsoleto, re-exportación) sin llamada al modelo. Preview es lo predeterminado y no escribe; apply requiere `allow_write` y confirma una única transacción atómica con instantáneas. El agente recibe el mismo catálogo como acción `codemod` con compuertas. | [Codemods deterministas](docs/es/USAGE.md#codemods-deterministas) |
| **GUI reforzada** | Aprobación de revisión por bloque parcial con procedencia por bloque, tarjetas de hilo persistentes, traspasos deterministas con `/compact`, un diseño adaptable a pantallas estrechas y desconexiones de cliente silenciosas. | [Página de revisión](docs/es/USAGE.md#página-de-revisión) |
| **Nota de Windows PowerShell 5.1** | En PowerShell 5.1, `2>&1` envuelve las líneas de stderr como registros de error; usa `2>$null` para una salida JSON limpia. | [stderr en Windows](docs/es/USAGE.md#windows-powershell-51-capturar-stderr-21) |

## Novedades de la v0.3.2

| Función | Qué obtienes | Más información |
|---|---|---|
| **Ejecución intercalada** | `execution_mode` elige `two_phase`, `interleaved` o `auto`. Las ejecuciones intercaladas mantienen una sola conversación agéntica con herramientas nativas (OpenAI `tool_calls`, Anthropic `tool_use`, respaldo JSON y XML `<tool_call>` de Qwen3.5/3.8 / Strata), y las ejecuciones en seco se preparan en un espacio de trabajo en sombra. Defínelo por ejecución con `--execution-mode`, o en vivo con `/mode` en la TUI. | [Configuración](docs/es/CONFIG.md) |
| **Gemini y OpenAI Responses nativos** | `gemini_native` (activado por defecto) usa `generateContent` de Google; `openai_responses` usa `/v1/responses` para los modelos de razonamiento o3, o4 y GPT-5. | [Configuración](docs/es/CONFIG.md) |
| **Catálogo de tres niveles y llavero** | Los metadatos del proveedor, una caché de 24 h de `models.dev` y una tabla integrada proporcionan ventanas de contexto y precios. `pedacito models refresh` fuerza una actualización. `api_key_keyring` lee tu llavero del sistema cuando está instalado `pedacito[keyring]`. | [Configuración](docs/es/CONFIG.md) |
| **Onboarding y coexistencia Strata / Avalon** | Un preset de un solo paso en el puerto 8080, un campo de clave API en el escaneo, respaldo con `STRATA_API_KEY`, insignia **API key required** y auto-evict síncrono Lemonade ↔ Strata en GUI, TUI y CLI. | [Configuración del servidor de modelos](docs/es/INSTALLATION.md#configuración-del-servidor-de-modelos) |
| **Insignia RAM/VRAM en vivo y panel de emparejamiento** | La insignia de hardware de la GUI se actualiza cada 3 segundos y se envía en vivo. La VRAM local se detecta automáticamente en reinicios y escaneos locales, manteniendo los perfiles LAN independientes del cliente. El panel Dual-GPU / Scout + Architect Pairing empieza plegado. | [Espacio de trabajo de la GUI](docs/es/USAGE.md) |
| **Revisión por bloque y reglas de shell por proyecto** | Acepta bloques individuales en el panel Changes. **Permitir en este proyecto** guarda una regla de shell estrecha (`shell_allowlist_by_project`) solo para el proyecto actual. | [Página de revisión](docs/es/USAGE.md#página-de-revisión) |
| **Git guiado y pull requests** | `pedacito commit` escanea el diff preparado en busca de secretos y crea un commit local, y `pedacito pr` redacta un título y cuerpo fundamentados y lo abre con `gh`. Ninguno hace push. `/git` en la TUI y el cajón **Git** de la GUI usan el mismo escaneo previo. | [Git y pull requests](docs/es/USAGE.md#git-commit-y-pull-requests) |
| **Calibración GGUF, temperaturas y oscilación creativa** | La calibración infiere familias base de modelos ajustados desde encabezados GGUF/runtime (o caché de HF Hub en LAN), añade selector Rápida/Completa en la GUI, muestra las temperaturas calibradas en Ajustes/`config --check` y añade `creative_temperature_delta`. | [Configuración](docs/es/CONFIG.md) |

## Novedades de la v0.3.1

| Función | Qué obtienes | Más información |
|---|---|---|
| **GUI, TUI y documentación bilingües EN / ES** | Cambia la GUI con el selector EN/ES de la barra superior, la TUI con `F3` o `/lang`, y la CLI con `--lang es` o `PEDACITO_LANG`. `llm_reply_language` controla el idioma de las explicaciones del modelo. Cada guía tiene una edición en español. | [Idioma y localización](docs/es/CONFIG.md#idioma-y-localización-language-llm_reply_language) |
| **Paquetes locales y comandos personalizados** | Administra paquetes locales con `pdc pkg install RUTA`, `pdc pkg audit NOMBRE`, `pdc pkg list` y `pdc pkg uninstall NOMBRE`. El código de los paquetes no se importa; los manifiestos revisados se fijan con `pdc trust --package NOMBRE_O_RUTA`. La TUI admite plantillas de comandos de paquetes como `/NOMBRE` y recarga los metadatos con `/reload`. | [Paquetes locales](docs/es/USAGE.md#paquetes-locales-y-comandos-personalizados) |
| **Perfilado avanzado del sistema y auto-ajuste** | `pedacito profile` muestra una instantánea de RAM/VRAM independiente del fabricante, con una fuente para cada número (sysfs de Linux, `nvidia-smi` de NVIDIA, `vm_stat` de macOS, `winapi` de Windows), una sonda de prefill/generación en caché y el ajuste del perfil activo. `auto_tune = true` (opcional) adapta el contexto, los presupuestos de recuperación y el tiempo límite a la memoria libre; si falta telemetría, se abstiene, y las configuraciones existentes no cambian. | [Perfilado del sistema y auto-ajuste](docs/es/CONFIG.md#perfilado-avanzado-del-sistema-y-auto-ajuste) |
| **Auto-actualización consciente del contexto** | Una verificación de versiones discreta y desactivable: una sola petición GET anónima a PyPI al iniciar (tiempo límite de 2 s, en caché por 24 h), un banner descartable en la GUI con actualización en streaming y Restart, `pdc update --run` y el `/update` de la TUI. El comando coincide con tu método de instalación (pipx, venv, pip --user o git para copias editables). `check_for_updates = false` mantiene Pedacito totalmente sin conexión. | [Actualización](docs/es/INSTALLATION.md#actualización) |
| **Generación local de imágenes** | `pedacito image` y `/image` en la GUI/TUI generan imágenes en un Lemonade Server local, con calibración para modelos de imagen. | [Generación local de imágenes](docs/es/USAGE.md#generación-local-de-imágenes) |
| **Entrada multimodal de imágenes** | Envía PNG/JPEG/WebP/GIF a un modelo con visión: `--image RUTA`, pegar/arrastrar/`📎 Attach` en la GUI, `/attach` en la TUI (4 imágenes, 10 MB cada una). | [Entrada multimodal](docs/es/USAGE.md#entrada-multimodal-en-el-chat) |
| **Caché de prompts nativa de Anthropic** | `anthropic_native = true` (por defecto) usa `/v1/messages` con marcadores `cache_control` explícitos, TTL `5m`/`1h`, razonamiento, herramientas e imágenes nativos. | [Caché de prompts alojada](docs/es/CONFIG.md#caché-de-prompts-alojada) |
| **Compositor multilínea en la TUI** | `Shift+Enter`, `Alt+Enter`, `Ctrl+J` o una `\` final añaden saltos de línea; el pegado entre corchetes conserva los bloques pegados. | [`tui`](docs/es/USAGE.md#tui-sesión-de-terminal-en-pantalla-dividida) |


## Novedades de la v0.3.0

| Función | Qué obtienes | Más información |
|---|---|---|
| **Administrador de VRAM entre servidores** | Trata todos tus servidores de modelos locales como un solo conjunto. Muestra qué modelos están residentes, los carga y descarga mediante la API de cada runtime, y expulsa a los demás servidores antes de una ejecución. | [Administrador del ciclo de vida de servidores](docs/es/ARCHITECTURE.md#administrador-del-ciclo-de-vida-de-servidores) |
| **Strata local-moe** | Los servidores de mezcla de expertos por niveles (Strata, Avalon) tienen su propio perfil de ejecución: presupuestos de respuesta mayores, un tiempo límite de 10 minutos y un solo stream a la vez. | [Nivel local-moe](docs/es/ARCHITECTURE.md#perfiles-de-ejecución-y-el-nivel-local-moe) |
| **Streaming SSE** | Los tokens llegan en vivo mediante server-sent events, con un panel de razonamiento en vivo, un latido por llamada y un Stop casi instantáneo. | [Telemetría en vivo](docs/es/USAGE.md#telemetría-en-vivo) |
| **Security Guard** | Busca secretos antes de cualquier petición a un servicio alojado (`sk-`, `pypi-`, `ghp_`, claves de AWS y Google, claves privadas PEM), mantiene los archivos sensibles fuera del alcance del modelo, pregunta antes de acciones riesgosas y ejecuta los comandos en un sandbox del sistema operativo. | [Guía de seguridad](docs/es/SECURITY.md) |
| **Temas personalizados** | Esquemas de color de diez tokens compartidos por la GUI y la TUI. Once preajustes (incluidos `high_contrast_dark` y `high_contrast_light`), tus propios esquemas guardados y un anclaje por proyecto. | [Esquemas de color](docs/es/CONFIG.md#esquemas-de-color) |
| **Anclaje con `@`** | Escribe `@file.py` o `@Class.method` en un prompt para fijar ese código exacto en cada fase de la ejecución. | [Fijar contexto](docs/es/USAGE.md#fijar-contexto-con-) |
| **Árbol de checkpoints** | Cada ejecución genera un checkpoint. Inspecciona cada cambio como un diff unificado y luego vuelve atrás con `pdc undo` o `pdc checkout`. `pedacito tree` muestra el árbol de sesiones con ramas. | [Checkpoints y reversión](docs/es/SECURITY.md#pilar-4-registro-de-auditoría-inmutable-y-viaje-en-el-tiempo) |
| **Enrutamiento híbrido** | Un modelo arquitecto potente planifica una tarea y un editor local rápido la implementa. En una sola GPU, el servidor del arquitecto se expulsa entre las dos etapas. | [Enrutamiento híbrido](docs/es/ARCHITECTURE.md#enrutamiento-híbrido-un-arquitecto-planifica-un-editor-implementa) |

</details>

## Contribuir

Los issues y pull requests son bienvenidos; por favor abre un issue antes de un PR grande. Consulta
[docs/es/CONTRIBUTING.md](docs/es/CONTRIBUTING.md). El sitio web del proyecto es
[pedacito.dev](https://www.pedacito.dev), y puedes contactar al mantenedor en
contact@pedacito.dev. Reporta los problemas de seguridad de forma privada, como se describe en
[docs/es/SECURITY.md](docs/es/SECURITY.md#reportar-una-vulnerabilidad).

## Licencia

Copyright © 2026 Dave Posocco. Pedacito se distribuye bajo la
[Licencia Pública General Affero de GNU, versión 3 únicamente](LICENSE) (`AGPL-3.0-only`).
Si modificas Pedacito y permites que otras personas interactúen con tu versión
modificada a través de una red, debes ofrecerles de forma destacada y gratuita
el código fuente correspondiente. Consulta la sección 13 de la licencia. Consulta los [avisos de terceros](THIRD_PARTY_NOTICES)
para las bibliotecas incluidas.
