🌐 [English](../USAGE.md) | **Español**

# Uso

Esta guía cubre el uso diario de Pedacito: una primera ejecución, la GUI en el navegador, la línea de comandos, los
modos interactivo y autónomo, y cómo fijar contexto en una tarea. Para instalar, consulta
[INSTALLATION.md](INSTALLATION.md). Para los ajustes, consulta [CONFIG.md](CONFIG.md). Para el modelo
de seguridad y cómo deshacer una ejecución autónoma, consulta [SECURITY.md](SECURITY.md).

Para ampliar Pedacito con skills, servidores MCP, hooks y sobrescritura de prompts, consulta
[SKILLS_AND_TOOLS.md](SKILLS_AND_TOOLS.md). Para trabajar en Pedacito mismo, consulta
[CONTRIBUTING.md](CONTRIBUTING.md).

Los tutoriales paso a paso con la salida que deberías esperar están en
[../../QUICKSTART.es.md](../../QUICKSTART.es.md). La elección y el ajuste de modelos está en
[../../MODEL_GUIDE.es.md](../../MODEL_GUIDE.es.md).

## Inicio rápido en 60 segundos

1. **Inicia un servidor de modelos.** Carga un modelo en LM Studio, Ollama, Lemonade o
   llama.cpp. Una API alojada también sirve, si tienes una clave.
2. **Instala** desde PyPI (requiere Python 3.11+). Agrega los extras de navegador y visión
   si los quieres, o consulta [Instalar](INSTALLATION.md#instalar) para las instalaciones con pipx y desde el código fuente:

   ```bash
   pip install pedacito                     # Windows: py -m pip install pedacito
   ```

3. **Elige tu forma de entrar.**

   **En el navegador:**

   ```bash
   pedacito gui ~/code/your-project
   ```

   Abre **Settings → Model discovery**, haz clic en **Scan local servers**, marca los
   modelos que quieras e impórtalos. Luego pide un cambio en **Task/Edit**.

   **En la terminal:**

   ```bash
   pedacito models scan                       # find servers, write a profile per model, measure each one
   pedacito ask ~/code/app -t "make the retry count configurable"   # dry run: shows a diff, writes nothing
   pedacito ask ~/code/app -t "make the retry count configurable" --review   # side-by-side page, you sign off
   ```

Las versiones paso a paso, con lo que deberías ver en cada punto, están en
[../../QUICKSTART.es.md](../../QUICKSTART.es.md).

## Cambiar el idioma (EN | ES)

La interfaz de Pedacito está disponible en inglés y español, y en traducciones de la comunidad al francés, alemán, portugués de Brasil, japonés y chino ([detalles](#idiomas-de-la-interfaz)). Cámbiala donde trabajes:

| Superficie | Cómo |
|---|---|
| GUI | El selector **EN \| ES** en la barra superior; la elección se guarda en `language`. |
| TUI | `F3` alterna EN/ES, o `/lang CODE` elige cualquier idioma de la interfaz (`en`, `es`, `fr`, `de`, `pt-br`, `ja`, `zh`). |
| CLI | `pedacito --lang es ...`, o `PEDACITO_LANG=es` (alias `PEDACITO_LANGUAGE`). |
| Configuración | `language = "es"` y `llm_reply_language = "match_ui"` (consulta [CONFIG.md](CONFIG.md#idioma-y-localización-language-llm_reply_language)). |

`llm_reply_language` solo cambia el idioma de las explicaciones en prosa del modelo. En la TUI,
`/profiles` lista cada perfil configurado, y `/profile NAME` cambia a uno.

## Qué obtienes

| Área | Qué hace | Más información |
|---|---|---|
| **Técnicas para modelos pequeños** | Un ciclo de recuperación dirigido por el arnés, una máquina de estados de requisitos (`UNLOCATED → LOCATED → READ → EDITED → VERIFIED`), microciclos de edición anclados a símbolos, una compuerta de sintaxis por AST antes de que corra cualquier prueba, paquetes de reparación por traceback, conversaciones amigables con la caché de prompt KV y rehidratación de tramos exactos | [../../TECHNIQUES.es.md](../../TECHNIQUES.es.md) |
| **Telemetría de Engine V2** | La GUI muestra la fase en vivo, el libro de requisitos y las búsquedas recientes mientras corre una tarea | [../../QUICKSTART.es.md](../../QUICKSTART.es.md#parte-a-la-gui) |
| **Memoria del repositorio** | Comandos confirmados en `.pedacito/micro_facts.json`, con los hechos contradichos retirados automáticamente. Los esquemas de herramientas sin usar se podan para ahorrar tokens | [../../TECHNIQUES.es.md](../../TECHNIQUES.es.md) §14 y §15 |
| **Escáner de servidores locales** | Encuentra LM Studio, Ollama, Lemonade, llama.cpp y Strata / Avalon (preset en el puerto 8080, con respaldo en `STRATA_API_KEY`) en cualquier puerto, y luego importa solo los modelos que marques. Consulta [Strata / Avalon](INSTALLATION.md#configuración-del-servidor-de-modelos) | [Configuración del servidor de modelos](INSTALLATION.md#configuración-del-servidor-de-modelos) |
| **Preajustes de proveedores alojados** | Configuración con un clic para Claude, ChatGPT, DeepSeek, Qwen, Gemini y OpenRouter. Las claves pueden venir de una variable de entorno en lugar del archivo de configuración | [Configurar](CONFIG.md#configurar) |
| **Enrutamiento de roles** | Envía el trabajo de planificador, verificador o escalamiento a un perfil distinto, por trabajo o por proyecto | [../../MODEL_GUIDE.es.md](../../MODEL_GUIDE.es.md#enrutamiento-de-roles-híbrido-local--nube) |
| **Asistente Auto-Tune** | Responde cuatro preguntas sobre tu hardware y tu base de código, previsualiza los presupuestos y luego aplícalos | [../../QUICKSTART.es.md](../../QUICKSTART.es.md#parte-a-la-gui) |
| **Razonamiento por perfil** | Controla el razonamiento por perfil en **Settings → Profiles**, por pestaña en el selector **Pensar** de la barra superior de la GUI, o por ejecución con `--think` / `profile:level` / `/think` | [../../MODEL_GUIDE.es.md](../../MODEL_GUIDE.es.md#razonamiento-por-perfil) |
| **Benchmarks de modelos** | Ocho proyectos pequeños con una rúbrica oculta de evaluación, puntuados por perfil —incluidos `sqlite_ledger_cli`, `canvas_3d_viewer` y una prueba de dibujo SVG paramétrico cuyo resultado se muestra en línea—, para que puedas comparar modelos en tu propio hardware | [../../MODEL_GUIDE.es.md](../../MODEL_GUIDE.es.md#compara-modelos-con-los-benchmarks-de-diagnóstico) |
| **Arquitecto de prompts** | `✦ Refine Prompt` convierte una idea de una línea en una especificación consciente del repositorio con archivos objetivo fijados y firmas de interfaz. `↶ Undo Refine` restaura tu texto | [../../TECHNIQUES.es.md](../../TECHNIQUES.es.md) |
| **Contratos de interfaz** | Auto fija las firmas públicas del proyecto en cada paso, y verifica las importaciones entre archivos y la aridad de las llamadas antes de que corran las pruebas | [../../TECHNIQUES.es.md](../../TECHNIQUES.es.md) |
| **Compuerta estática** | Una verificación rápida de nombres no definidos y sintaxis (`ruff` F821 y E999, con una alternativa en Python puro) se ejecuta antes de cualquier subproceso de pruebas | [../../TECHNIQUES.es.md](../../TECHNIQUES.es.md) |
| **Trinquete verde** | Auto guarda una instantánea del proyecto antes de cada paso y revierte un paso que aún falla al último estado que pasaba | [../../TECHNIQUES.es.md](../../TECHNIQUES.es.md) |
| **Intermediario de permisos** | El acceso web, la instalación de paquetes, los comandos de shell no aprobados y las lecturas de archivos sensibles pausan la ejecución para una decisión de Allow Once, Allow for This Run, Always Allow o Deny & Redirect | [Seguridad y confianza](SECURITY.md) |
| **Escrituras seguras** | Simulación por defecto, revisión lado a lado, respaldos antes de cada escritura, `pedacito restore` para deshacer | [Página de revisión](#página-de-revisión) |
| **Introspección de pruebas en vivo** | Durante la investigación el modelo puede ejecutar una verificación de prueba acotada (pytest, Node/Vitest, Go o Cargo) y leer el traceback en vivo antes de escribir una corrección. Activado por defecto (`enable_run_test_in_gather`) | [Ejecuciones de pruebas acotadas](ARCHITECTURE.md#ejecuciones-de-pruebas-acotadas-durante-la-investigación) |
| **Oráculo de API sin conexión** | Cuando una tarea nombra una biblioteca declarada en el proyecto, la acción de solo lectura `api` lee firmas públicas exactas de declaraciones estáticas `.pyi`/`.py`/`.d.ts`. Estático por defecto; `api_oracle_exec` habilita `go doc`, `cargo metadata --offline --no-deps` o `inspect` de Python. Un fallo es desconocido, no prueba de que la API falte | [Oráculo de API sin conexión](ARCHITECTURE.md#oráculo-de-api-sin-conexión-api_oracle_exec) |
| **Verificaciones de contrato del frontend** | Antes de que corran las pruebas, los archivos locales de `<script src>` y `<link href>` deben existir, y las búsquedas literales de `getElementById` y `querySelector('#id')` deben coincidir con los ids del HTML | [Verificaciones de contrato del frontend](ARCHITECTURE.md#verificaciones-de-contrato-del-frontend) |
| **Modo creativo / de diseño** | Las tareas de diseño (sitios web, rediseños, trabajo en `.html`/`.css`/componentes de UI) se ejecutan como un Senior Product Engineer y Diseñador Visual: muestreo más cálido, un presupuesto de respuesta de ≥8192 tokens y reescrituras de HTML/CSS de archivo completo. `--creative`, `/creative` en la TUI o el interruptor ✨ Creative de la GUI lo fuerzan en cada tarea | [Modo creativo / de diseño](#modo-creativo--de-diseño) |
| **Live Preview** | Un proyecto con páginas `.html` obtiene una pestaña 🌐 Preview en la GUI: una vista en vivo de solo lectura de la página que se recarga cuando termina una ejecución, o mientras escribe | [Live Preview](#live-preview) |
| **Respeto del muestreo alojado** | Las APIs alojadas no reciben `temperature`/`top_p`/`top_k`/`min_p`/`repeat_penalty` por defecto, de modo que se aplican los valores ajustados del proveedor; reactívalos con `send_temperature_to_hosted` o fija `hosted_temperature` | [Las APIs alojadas conservan su propio muestreo](CONFIG.md#las-apis-alojadas-conservan-su-propio-muestreo) |
| **Lecciones de reparación** | Una reparación que corrige una verificación fallida deja una lección sin duplicados y específica del repositorio en `.pedacito/micro_facts.json`; una lección que un directorio comprueba dos veces se promueve a una regla con alcance de ruta administrada automáticamente (`.pedacito/rules/auto_*.md`) que solo aparece cuando el modelo lee ese directorio | [Lecciones de reparación](ARCHITECTURE.md#lecciones-de-reparación-y-trampas-del-repositorio) |
| **Ediciones a nivel de símbolo y renombrado** | Reemplaza una función completa por su nombre sin repetir su texto antiguo, o renombra un símbolo en todo el proyecto sin llamada al modelo (`pedacito rename`) | [Edición](ARCHITECTURE.md#edición-buscarreemplazar-no-diffs) |
| **JSON impuesto por el motor y enrutamiento con scout** | Los pasos de búsqueda están restringidos por el soporte de esquema JSON del servidor, y `scout_profile` envía las búsquedas a un modelo rápido mientras el modelo grande planifica y edita | [Guía de modelos](../../MODEL_GUIDE.es.md#dual-gpu--dual-model-enrutamiento-scout--arquitecto-scout_profile) |
| **✦ Auto-delegate** (enrutamiento por especialista) | `auto_route_specialties` envía cada tarea al perfil cuyas etiquetas de especialidad le encajan mejor (código, UI/SVG, matemáticas, ...), solo en los límites de las tareas, con una transferencia limpia de VRAM en un servidor local; `pedacito calibrate` detecta las etiquetas | [Enrutamiento por especialista](ARCHITECTURE.md#enrutamiento-automático-por-especialista) |
| **Insignias de calibración y telemetría en vivo** | Los perfiles muestran insignias ✓ Calibrated / ⚠ stale / ○ Not calibrated / ☁ Hosted; `calibrate --all` mide cada modelo local por turno; un pie de la GUI y una cinta de la CLI siguen en vivo el uso de contexto, los tokens, la velocidad y los aciertos de caché | [Medición y mantenimiento](#medición-y-mantenimiento) |

### El espacio de trabajo de la GUI

`pedacito gui` sirve una página local en `127.0.0.1` sin CDN y sin dependencias
adicionales, así que funciona sin conexión. Ejecuta el mismo motor que los comandos.

- Una barra de herramientas de dos filas con la ruta del proyecto, un selector en vivo de **perfil y modelo**,
  la luz de estado del servidor, una insignia de calibración para el perfil activo
  (✓ Calibrated, ⚠ stale, ○ Not calibrated o ☁ Hosted API), y los totales de la sesión
  de tokens, aciertos de caché y costo.
- Un **pie de telemetría** bajo el espacio de trabajo: la ventana de contexto en uso con una barra
  verde / ámbar / roja, tokens del turno y de la sesión, velocidad de generación, aciertos de caché KV
  y pliegues, y qué modelo tiene la tarjeta. Haz clic para expandir el panel
  completo.
- **Esquemas de color** del Theme Manager (el botón de paleta de la barra superior). Los once esquemas
  integrados (incluidos los dos de [alto contraste](#temas-de-alto-contraste)) y cualquier tema personalizado provienen del motor de temas compartido: el mismo conjunto que ofrece
  `/theme` en la TUI. Consulta [Esquemas de color](CONFIG.md#esquemas-de-color).
- **Cinco modos** junto al cuadro de chat: **Task/Edit** para cambios, **Ask** para
  preguntas de solo lectura, **Auto** para ejecuciones de meta a lista de verificación, **New** para iniciar
  un proyecto y **How ?** para la referencia integrada.
- **✦ Refine Prompt** sobre el compositor convierte una idea de una línea en una especificación completa
  en el lugar: objetivo, archivos a crear o modificar, contratos de interfaz,
  requisitos y casos límite, y verificación. **↶ Undo Refine** restaura tu
  texto original. Arrastra el borde superior del compositor para hacerlo más alto mientras
  lees la especificación.
- **✨ Creative** sobre el compositor fuerza la persona Builder para la siguiente
  ejecución de Task/Auto/New: el ojo de un diseñador, muestreo más cálido y reescrituras de HTML/CSS
  de archivo completo. Con él desactivado, las tareas de diseño se siguen detectando automáticamente (`creative_auto`).
  Consulta [Modo creativo / de diseño](#modo-creativo--de-diseño).
- Los interruptores del compositor **✦ Auto-delegate** (delegación a modelos especialistas, distinta de la píldora Auto-route de modo de chat) y **Post-edit verify** (ejecuta `auto_verify` tras cada tarea Auto) viven ahora junto a **✨ Creative**, debajo del cuadro de texto, y ya no en la barra superior; la barra superior se mantiene despejada con el selector `EN | ES`.
- **Project ▾ → 🎨 Generate image…** abre un diálogo para generar imágenes con tu perfil de imagen (consulta [Generación local de imágenes](#generación-local-de-imágenes)).
- **Changes** muestra las ediciones propuestas como código antiguo y nuevo lado a lado, con
  aceptar, rechazar o editar a mano por archivo.
- Los diálogos **Permission requested** pausan una ejecución cuando el modelo pide acceso web,
  la instalación de un paquete, un comando de shell no aprobado, un archivo sensible, una
  escritura externa (con diff, ruta exacta y copia previa para `/undo`) o acceso a un
  servicio local (CLI acotada y puertos `localhost:<port>`). Consulta
  [Seguridad y confianza](SECURITY.md).
- **Settings** edita tus perfiles, cada ajuste, el asistente Auto-Tune, los servidores
  MCP con nombre y el archivo de configuración sin procesar, sin borrar tus comentarios.
- **Benchmarks** abre el Model Benchmark Runner con tres paneles: la suite de
  diagnóstico de ocho proyectos (incluidos `sqlite_ledger_cli` y
  `canvas_3d_viewer`, con el SVG del pelícano dibujado en línea), el panel
  **Inteligencia · Velocidad · Coste** (suite curada sin conexión,
  consentimiento y límite de coste para alojados, exportaciones JSON/Markdown
  saneadas) y el panel **Benchmark de coste** (coste real frente al anunciado,
  impulsores ocultos, tasa de acierto de caché y exportaciones JSON/CSV).
- **Project ▾** contiene las acciones del proyecto: **Rename symbol…** renombra un identificador
  en todo el proyecto sin llamada al modelo, y muestra los diffs por archivo antes de
  escribir. **Calibrate All Local Models…** mide cada perfil local por turno
  (los perfiles alojados se excluyen; las tarjetas vigentes se omiten a menos que marques
  re-calibrate). **Restore from a backup…**, **Check model (loads it)** y
  **Clear terminal** también están aquí, además de los diálogos de mantenimiento: **Memory & repo lessons…**,
  **Skills library & creator…** (explora las skills integradas, de usuario y de proyecto,
  previsualiza las coincidencias de disparadores de una tarea, escribe o ✦ redacta automáticamente skills personalizadas),
  **Consolidate session…** (compacta la transcripción en un punto de entrega),
  **Background servers…**, **Run project checks…**, **Prune old
  sessions/backups…** y **Reset project state…** (prune y reset muestran una vista previa
  antes de escribir). Una insignia `Scout: <profile>` aparece junto a la etiqueta del modelo
  cuando hay un perfil scout activo.

#### Disponibilidad de perfiles en el selector

El selector de perfiles valida los perfiles locales contra el sondeo de `/api/servers`, que se ejecuta
cada 15 segundos. La insignia de hardware tiene su propio sondeo más rápido de `/api/hardware`,
cada 3 segundos y también enviado en vivo por SSE, así que la RAM y la VRAM se mantienen
actualizadas por sí solas. Un perfil local cuyo servidor responde pero
cuyo modelo no está en la lista de modelos del servidor se marca **· unavailable** y
no puede seleccionarse; la API de cambio también lo rechaza con un 409. La descripción emergente
nombra el modelo y el servidor. Un perfil cuyo servidor no es accesible se marca
**· server offline** y vuelve a ser seleccionable en un sondeo posterior una vez que el
servidor inicia. Los perfiles alojados nunca se sondean y siguen siendo seleccionables, al igual que un
perfil cuyo estado de servidor aún no se conoce. Si el perfil activo deja de estar
disponible, se sigue mostrando con su estado; la GUI nunca cambia a otro por
su cuenta.

Los hilos de chat se guardan con marcas de tiempo y pueden renombrarse. Sin un proyecto
abierto se guardan en `~/.local/state/pedacito/threads/global/` (consulta la
estructura de `.pedacito/` más abajo); una vez abierto un proyecto, viven dentro de ese
proyecto. El panel **Files** lista los archivos indexados del proyecto, y **Backups**
lista las instantáneas que puedes restaurar. Cuando el proyecto tiene páginas `.html`, una pestaña
**🌐 Preview** se une a ellos: una vista en vivo de solo lectura de la página seleccionada que
se recarga cuando termina una ejecución, de modo que una tarea de sitio web muestra su resultado de inmediato
(consulta [Live Preview](#live-preview)).

### La CLI de un vistazo

El paquete instala `pedacito` y un alias más corto, `pdc`. Ambos aceptan los mismos
comandos. Ejecuta `pedacito <command> --help` para ver cada opción. Un `pdc` a secas
(sin subcomando) abre el `tui` cuando ya tienes configuración; si no, inicia el
asistente guiado `setup`. `pdc --help` imprime el menú de comandos agrupado. Las
opciones comunes incluyen `--allow-shell`, `--allow-write`, `--permission-mode`,
`--approval-policy`, `--persona-pack` y `--agent-role`.

| Comando | Qué hace |
|---|---|
| `pedacito init [PROJECT] [--yes] [--dry-run] [--force] [--json]` | Incorporación del repo en un comando: detecta el ejecutor de pruebas y el linter, escribe un `.pedacitoignore` inicial y redacta `AGENTS.md` + `.pedacito.toml`. `--yes` acepta los valores detectados; `--dry-run` muestra qué se escribiría sin escribir; `--force` sobrescribe archivos existentes |
| `pedacito project [PROYECTO] [--json] [--root DIR]` | Autodetección de proyecto sin configuración y sin conexión: identifica el ejecutor de pruebas, los linters y verificadores de tipos instalados localmente, la rama y el estado de git, y los servidores de inferencia locales en ejecución (Lemonade, Ollama, LM Studio, llama.cpp) solo con sondas de bucle local — sin descargas, instalaciones ni llamadas a redes externas. `--json` imprime el resultado estructurado |
| `pedacito audit [PROJECT] [--offline] [--fix ID ...] [--severity LEVEL] [--max-cost USD] [--max-minutes M] [--json]` | Revisión de seguridad: un escaneo previo determinista (`--offline` no hace llamadas al modelo) y luego el DAG de revisión de seguridad multiagente. `--fix` aplica solo los hallazgos seleccionados, dentro de un worktree de git aislado. Ver [Auditoría de seguridad con pdc audit](#auditoría-de-seguridad-con-pdc-audit) |
| `pedacito security scan [--local] [--cidr CIDR\|--targets TARGET ...] [--confirm-scope] [--offline] [--json]` | Escaneo defensivo solo local de postura de seguridad: listeners expuestos y servicios locales, higiene de permisos de credenciales/SSH, postura del firewall, persistencia de inicio y avisos de paquetes offline. Solo lectura, sin privilegios y por defecto sin conexión (cero llamadas de red externas); solo loopback, redes privadas RFC1918 y Tailscale confirmado están dentro del alcance (`--confirm-scope` para objetivos que no sean loopback), los objetivos públicos se rechazan y las comprobaciones que requieren elevación se reportan como omitidas — nunca se escala. También disponible bajo demanda en el GUI (Modo de seguridad) y en la TUI (`/security scan`) |
| `pedacito create-skill NAME [--kind skill\|command\|hook\|codemod] [--scope project\|user] [--prompt TEXT \| --from-chat] [--dry-run] [--json]` | Modo creador: escribe un paquete validado de skill, comando, hook o codemod, y lo audita y evalúa antes de recargarlo. Ver [Modo creador y create-skill](#modo-creador-y-create-skill) |
| `pedacito package eval NAME_OR_PATH [--offline \| --live] [--tasks ID ...] [--json]` | Alias de `pedacito pkg`: evalúa el costo en prompt y los disparadores de un paquete (ver [Diagnóstico de skills y evaluación de paquetes](SKILLS_AND_TOOLS.md#diagnóstico-de-skills-y-evaluación-de-paquetes)) |
| `pedacito campaign plan\|approve\|run\|resume\|gate\|pause\|takeover\|restore\|rescue\|status\|list\|report\|self-check [OBJETIVO\|ID_CAMPAÑA]` | Campañas de varios paquetes de trabajo con aprobación previa. `plan` construye el DAG de WP (dependencias, bloqueos mutex, niveles, comandos de prueba) y guarda un diario sin aprobar en `.pedacito/campaigns/`; `approve` lo desbloquea; `run` ejecuta a través de `CampaignRunner`; `gate`/`pause`/`takeover`/`restore`/`rescue` controlan checkpoints en vivo y recuperación; `status` y `report` muestran los puntos de control por WP, el ledger de gasto y tiempo y el informe de traspaso. `--channels NOMBRE` envía alertas de puerta, fallo y finalización; `--allow-unsafe-self-edit` es necesario para una autocampaña editable en su sitio. Guía completa: [CAMPAIGNS.md](CAMPAIGNS.md) |
| `pedacito gui [PROJECT]` | Lanzamiento en 2 niveles: abre el shell de escritorio nativo PySide6 cuando `pedacito[desktop]` está instalado (Nivel 1), o el panel de control en el navegador predeterminado (Nivel 2; `--browser` fuerza el navegador, `--desktop` solicita el shell, `--no-open` solo imprime la URL) |
| `pedacito setup [--offline BUNDLE_DIR] [--non-interactive] [--runtime NAME] [--model ID] [--skip-smoke] [--yes] [--dry-run] [--json]` | Asistente guiado de primera ejecución: inspecciona el hardware (etiquetando la VRAM desconocida como `"unknown"`), recomienda modelos `tiny`/`small`/`medium` sin conexión, ejecuta `models pull`/`serve` con consentimiento, escribe la configuración, autocalibra y ejecuta una prueba rápida opcional. `--offline` verifica primero un paquete, no descubre servidores, omite pull/serve/calibración y fija `check_for_updates = false` y `auto_refresh_model_catalog = false` para cero llamadas de red |
| `pedacito bundle create OUT_DIR [--include-wheels] [--json]` | Crea un paquete sin conexión: documentación, idiomas EN/ES, metadatos de gramáticas de parsers, metadatos de paquetes de prompts/modelos y wheels locales opcionales, con un `bundle-manifest.json` SHA-256 |
| `pedacito bundle verify BUNDLE_DIR [--json]` | Verifica el esquema, la contención de rutas, el rechazo de enlaces simbólicos/junctions, el conjunto de archivos y cada digest SHA-256. Sale con 0 si es válido y 1 si no |
| `pedacito models scan` | Encuentra servidores locales, elige modelos, escribe perfiles y los mide |
| `pedacito models pull MODEL [--runtime ollama\|lemonade\|llama.cpp] [--yes] [--dry-run] [--json]` | Descarga de modelo con consentimiento y solo por argv (`--dry-run` imprime el argv y endpoint exactos; se rechaza sin `--yes` en modo no interactivo) |
| `pedacito models serve MODEL [--runtime ollama\|lemonade\|llama.cpp] [--port PORT] [--yes] [--dry-run] [--json]` | Inicio de servidor de modelo con consentimiento y solo por argv mediante `processes.start` o carga nativa (`--dry-run` imprime el argv y endpoint exactos; se rechaza sin `--yes` en modo no interactivo) |
| `pedacito models [list\|show] [--profile NAME] [--model ID] [--json]` | Muestra los números ajustados del perfil activo (o de uno indicado); `list` es un alias del `show` predeterminado; `--model` nombra el id del modelo para esa vista |
| `pedacito models pack export\|import\|list [NAME_OR_FILE] [--pack-profile NAME] [--out FILE] [--apply] [--json]` | Paquetes portables de perfiles de modelo: `export` escribe los perfiles elegidos (y sus tarjetas de calibración) sin credenciales; `import` previsualiza un paquete y solo escribe con `--apply`; `list` muestra los paquetes de tu carpeta de paquetes de modelos. Ver [Exportar e importar paquetes de modelos](#exportar-e-importar-paquetes-de-modelos) |
| `pedacito models refresh` | Actualiza ahora la caché del catálogo models.dev (ventanas de contexto y precios de proveedores alojados); si la descarga falla, se conserva la caché anterior |
| `pedacito models recommend [--json]` | Recomienda un modelo/runtime para el hardware detectado (VRAM, RAM, disco) con motivos, y ofrece configurarlo; sin conexión, sin llamada al modelo |
| `pedacito models update-catalog [--status \| --check \| --preview \| --import FILE \| --pin REV \| --rollback] [--offline] [--url URL] [--json]` | Gestiona el catálogo de modelos firmado de esquema v2: `--status` muestra la revisión/source/fechas/pin/rutas de caché activas, `--check` comprueba si hay una actualización firmada sin activarla, `--preview` imprime un diff, `--import FILE` verifica y activa atómicamente un paquete firmado sin conexión (con `--preview`, valida sin activar), `--pin REV` fija una revisión conocida activa/incluida/LKG (`--pin none` lo borra) y `--rollback` restaura la instantánea last-known-good. Se aplican validaciones de firma Ed25519, esquema, revisión monótona y caducidad; las instantáneas fijadas/LKG y firmadas están protegidas frente a sobrescrituras sin firma. `--offline` (y `--check` cuando está sin conexión/desactivado) no hace ninguna llamada de red; ver [Ciclo de vida del catálogo firmado](#ciclo-de-vida-del-catálogo-firmado) |
| `pedacito config [--check \| --doctor \| --setup \| --init [--path FILE] [--force] \| --reference [--path FILE] \| --resolved [--profile NAME] \| --upgrade [--dry-run] \| --keys]` | Muestra los ajustes resueltos y su origen. `--check` prueba la conexión y la generación; `--doctor` también sondea la salida estructurada y muestra el entorno resuelto del proyecto; `--setup` ejecuta la configuración inicial; `--init` escribe una configuración inicial (`--path FILE` elige el destino, `--force` sobrescribe un archivo existente); `--reference` imprime o (con `--path`) escribe la plantilla completa anotada; `--resolved` muestra los presupuestos post-auto-fit y qué valores vinieron de la configuración explícita frente a la tarjeta del modelo (úsalo con `--profile NAME`); `--upgrade [--dry-run]` agrega a tu archivo las opciones recién documentadas; `--keys` lista, prueba y elimina ranuras de credenciales con nombre |
| `pedacito doctor [PROJECT] [--bundle [OUT_ZIP]] [--fix [--dry-run]]` | Alias de `pedacito config --doctor`: sondas de modelo/salida estructurada más el sandbox, el comando de pruebas detectado y el entorno resuelto sin conexión (intérprete, PATH, gestor de paquetes, evidencia). La detección nunca ejecuta un gestor de entornos. `--bundle` escribe un ZIP de diagnóstico determinista y redactado, y sale sin conectar; no incluye código fuente, `.env` ni secretos sin procesar. `--fix` inspecciona y repara estados rotos comunes (pines de contexto obsoletos, tarjetas de modelo corruptas, `run.lock` huérfano, `.git/info/exclude` ausente, `api_key` en texto plano); `--dry-run` imprime el plan de reparación sin cambiar nada |
| `pedacito calibrate` | Mide el modelo activo (o los perfiles locales con `--all`) en las sondas de especialidad (`coding_logic`, `frontend_ui`, `3d_graphics_svg`, `general_use`, además de SQL, matemáticas, traducción, pruebas y planificación), emite advertencias de contexto pequeño cuando hace falta y guarda una tarjeta de modelo que ajusta los valores por defecto. Los modelos alojados se rechazan |
| `pedacito profiles [--recommend]` | Lista los perfiles con sus puntuaciones y sugiere enrutamiento de roles |
| `pedacito profile [--show\|--run\|--reset]` | Muestra la instantánea de hardware, la última sonda de velocidad y el auto-ajuste activo; `--run` fuerza una sonda, `--reset` descarta las mediciones en caché |
| `pedacito ask PROJ -t "..."` | Ejecuta una tarea. Simulación por defecto. Agrega `--review`, `--apply`, `--plan`, `--refine`, `--continue` (reanuda la sesión ask más reciente), `--jsonl`, `--json`, `--persona NAME` ([personas](#personas)) o `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` para ejecutar un bucle de ejecución explícito e imprimir la justificación de su selección. `pdc ask "arregla el bug"` (prompt posicional) y `echo "arregla el bug" \| pdc ask` (stdin entubado) también funcionan; `-p`/`--print` imprime solo la respuesta en stdout para scripts |
| `pedacito explain PROJ -q "..."` | Responde una pregunta sobre el código. Nunca edita |
| `pedacito auto PROJ -t "..."` | Convierte una meta en una lista de verificación y luego la implementa tarea por tarea. `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` sobrescribe el bucle de ejecución para esta ejecución e imprime el bucle seleccionado y su justificación |
| `pedacito goal [PROJ] -c "..."` | Ciclo continuo `/goal`: itera hasta que se cumpla la condición, con puertas deterministas y una comprobación opcional de scout/verificador, limitado por `--max-iterations` (por defecto 10), `--max-cost` y `--max-minutes` (por defecto 30). `--verify CMD` se ejecuta tras cada iteración; `--no-verifier` omite la comprobación del modelo; `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` sobrescribe el bucle de ejecución para esta ejecución; `--json` imprime un objeto resumen |
| `pedacito autopsy --last [PROJECT]` | Clasifica por qué falló la última ejecución, a partir de sus eventos tipados registrados; solo lectura, sin llamar al modelo. Sale siempre con 0 |
| `pedacito debug-report [PROJECT] [--run ID] [--out FILE] [--local-only] [--no-model] [--recheck-file FILE] [--hosted-preview] [--hosted-consent TOKEN] [--max-cost USD] [--json]` | Escribe un informe de depuración estandarizado y redactado para compartir a mano. Solo local por defecto con 0 llamadas al modelo/red; `--no-model` es un alias obsoleto de `--local-only`. `--recheck-file FILE` (alias `--recheck-edited`) vuelve a pasar la compuerta de redacción sobre un informe editado por el usuario sin modificar el origen; `--hosted-preview` imprime la carga útil alojada redactada exacta y un token de consentimiento de un solo uso (0 llamadas), y `--hosted-consent TOKEN` con un `--max-cost > 0` finito realiza una llamada de diagnóstico alojada con consentimiento. No se sube nada; consulta [`debug-report`](#debug-report-un-informe-redactado-y-listo-para-compartir) |
| `pedacito tools [PROJECT] [--task TEXTO]` | Muestra qué herramientas se ofrecen al modelo para una tarea, el motivo de cada una (activa o no) y su permiso; solo lectura. `--allow-tool NAME` en `ask`/`auto` restaura una herramienta podada solo para esa tarea |
| `pedacito evidence impact\|failure\|completion\|recipes [TARGET] [--json]` | Primitivas de evidencia citada acotadas y sin modelo: `impact` rastrea definiciones, llamadores y pruebas afectadas; `failure` extrae clases de fallo saneadas de un registro; `completion` contrasta requisitos con el diff; `recipes` lista, muestra, selecciona o renderiza recetas de evidencia de solo lectura |
| `pedacito plan --check [PLAN] [PROJECT]` | Valida una lista de tareas contra el índice antes de una ejecución Auto o Complex; `--impact` previsualiza llamadores y pruebas. Sale con 0 si está limpio o solo hay advertencias, 1 ante errores definitivos y 2 si el plan no es válido. `pedacito plan --init [PROJECT]` escribe un `PLAN.md` inicial (no sobrescribe sin `--force`), y un plan ausente sugiere tanto `--plan FILE` como `--init`. `--clear` archiva y elimina el `PLAN.md` activo; `--purge`/`--delete` lo elimina sin archivar |
| `pedacito prompt --explain [--last] [--compare RUN_ID] [PROJECT]` | Muestra el presupuesto y la procedencia del prompt de una ejecución: orden de secciones, conteos de tokens, método de conteo, hashes y disposiciones. `--compare` compara ids/hashes/conteos con una ejecución anterior; nunca muestra texto del prompt |
| `pedacito new DIR -t "..."` | Inicia un proyecto desde cero |
| `pedacito chat PROJ [--resume [ID]] [--persona NAME]` | Sesión interactiva que mantiene caliente el índice; reanuda la sesión SessionStore más reciente o una coincidente. (`--rpc` convierte la sesión en un protocolo de máquina; `--persona` aplica una [persona](#personas)) |
| `pedacito tui PROJ` | TUI en pantalla dividida: transcripción, barra lateral de actividad/plan en vivo y un pie de telemetría con Context Meter / consumo de tokens / tok/s. `Shift+Tab` activa Plan Mode; están disponibles `/tree`, `/fork`, `/branch` (alias `/switch`), `/clone`, `/rewind`, `/plan`, `/goal` y `/loop` (muestra o fija el bucle de ejecución); `--headless` permite usarla en scripts; `--screen-reader` da salida lineal para lectores de pantalla ([detalles](#modo-lector-de-pantalla)) |
| `pedacito rpc [PROJ]` | JSONL-RPC por stdin/stdout para editores y otros agentes: una petición por línea, eventos en streaming, dirección, avisos de permiso, cancelación; el índice, los perfiles y la sesión permanecen calientes todo el tiempo. `--events off` conserva solo los marcos terminales; `--describe` imprime el protocolo y sale |
| `pedacito acp [PROJ]` | Protocolo Agent Client Protocol (JSON-RPC 2.0) por stdin/stdout: `initialize` (anuncia el protocolo `0.5.2` y sus capacidades), `session/new`, `session/prompt` con bloques de texto, `@file` e imagen, notificaciones `session/update` y respuestas de `session/request_permission`; el mismo motor caliente que `rpc` |
| `pedacito daemon [start\|stop\|restart\|status\|sessions] [--channels NAME[,NAME...]]` | Daemon headless solo en loopback: un índice caliente y leases de modelo compartidos por sesiones de espacio de trabajo aisladas, con control HTTP/SSE, Blackboard y endpoints opcionales de Permission Relay. Autenticado con bearer token; `--channels` selecciona canales de retransmisión configurados |
| `pedacito instance [status\|list\|inspect\|create\|restart\|cleanup] [NOMBRE] [--temporary] [--yes] [--json]` | Muestra la identidad activa de ejecución y gestiona instancias aisladas del SO almacenadas. `restart` conserva el estado con nombre pero recrea las instancias temporales obsoletas; `cleanup` elimina la raíz de la instancia y protege la instancia activa y los recursos vivos. `--isolated` y `--protect-config` seleccionan el modo de aislamiento de una ejecución |
| `pedacito agents ACCIÓN [SESSION_ID] [--message TEXTO] [--json]` | Supervisa sesiones vivas de daemon/segundo plano. `list` sale con 0 y una lista vacía si no hay daemon. Consulta [Controles de sesión](#controles-de-sesión) para dirección y reintentos. |
| `pedacito sessions [list\|search\|rename\|pin\|unpin\|archive\|unarchive\|gc\|prune-worktrees\|worktree] [DESTINO] [VALOR] [--json]` | Busca y gestiona las sesiones de SessionStore: listar (predeterminado), búsqueda de texto completo, renombrar, fijar, archivar, `gc` de retención y fusión de worktrees. `pedacito sessions` sin acción sigue listando las sesiones vivas del daemon/en segundo plano, como `pedacito agents list`. Ver [`sessions`](#sessions-buscar-fijar-archivar-y-limpiar) |
| `pedacito cutover [status\|preview\|save\|confirm\|cancel\|edit\|disable\|resume] [--policy SOURCE] [--expected-revision N] [--stage N] [--resume-stage N] [--expected-stage-revision N] [--session ID] [--yes] [--json] [--actor ID]` | Gestiona la política opt-in de traspaso de sesión WP-9621 sobre el ledger de facturación canónico de sesiones enrutadas. Cada acción salvo `status` es solo del propietario y usa un compare-and-swap de revisión esperada; ver y actualizar nunca llaman al modelo (inferencia cero). Cuando no hay cadena activada se preserva la ruta de despacho legada, y las identidades delegadas, de solo lectura o controladas por el proyecto se rechazan |
| `pedacito workflow list\|validate\|run\|resume\|status [TARGET\|RUN_ID] [--root DIR] [--json]` | DAG de flujos de agentes reanudables desde `.pedacito/workflows/` (TOML inerte o un subconjunto YAML de la stdlib): personas declarativas, bucles de meta, ayudantes paralelos acotados y traspasos por blackboard, con un presupuesto compartido de costo/tiempo y estado atómico redactado por nodo. `run` también acepta `--config`, `--profile`, `--max-cost USD` y `--max-minutes N`; `list --personas` añade las personas. Ver [Flujos de agentes](#flujos-de-agentes) |
| `pedacito workspace init [--force]\|list\|status\|index [--root DIR] [--json]` | Espacio de trabajo multirrepositorio/monorepo: `list` descubre los miembros dentro del árbol (`pyproject.toml`, workspaces de `package.json`, `Cargo.toml`, `go.work`) y las raíces externas de confianza definidas en `.pedacito/workspace.toml` o `workspace_roots`; `index` construye el índice de cada raíz sin resúmenes e imprime los conteos; `init` escribe un manifiesto inicial (`--force` lo sobrescribe). Las raíces externas y las políticas por paquete requieren confianza y solo pueden restringir la política del espacio de trabajo. Ver [Espacios multirrepositorio](#espacios-multirrepositorio) |
| `pedacito schedule list\|add\|remove\|run-once\|start [--json]` | Tareas cron locales (sin registro en el sistema). `add --id NAME --cron '0 3 * * *' --project . -t '...'`; cada ejecución queda aislada en un worktree, protegida por la compuerta D14 de sandbox y limitada por presupuesto (`--max-cost`, `--max-minutes`) |
| `pedacito watch [PROJECT] --glob '*.py' -t "..." [--debounce-ms 1500] [--max-cost 0.50] [--max-minutes 5] [--once [--wait]] [--json]` | Tareas activadas por cambios de archivo (con debounce). El snapshot de `os.scandir` omite `.git/`, `.pedacito/`, `node_modules/`, `.venv/`, archivos sensibles y enlaces simbólicos; cada ejecución usa la misma protección de worktree + sandbox + presupuesto. `--once` es una comprobación instantánea para scripts/CI (`"waited": false` en JSON); `--once --wait` sondea hasta el primer cambio coincidente o `--max-minutes`, dispara una vez y sale |
| `pedacito how "..."` | Ayuda integrada para la CLI, la GUI y los ajustes |
| `pedacito undo PROJ` | Restaura el espacio de trabajo al estado inmediatamente anterior a la última ejecución; `--list` muestra el árbol de checkpoints |
| `pedacito checkpoints` | Lista los checkpoints de viaje en el tiempo y la cabeza activa; `--limit` y `--json` dan forma a la salida |
| `pedacito tree [PROJ] [--session ID] [--ascii] [--json]` | Muestra el árbol de sesiones con ramas (SessionStore): cada sesión, sus ramas, ids de turnos y enlaces a checkpoints. `--session` muestra una sesión; `--ascii` usa conectores compatibles con cp1252; `--json` imprime el árbol y las sesiones como JSON. Antes de la primera ejecución de `ask`/`chat` (aún sin `sessions.db`) lista los registros heredados `.pedacito/sessions/*.md` y el número de puntos de control en lugar de afirmar que no hay historial |
| `pedacito export [SESIÓN\|last] [PROY] [--format\|--fmt html\|md\|json] [--out ARCHIVO] [--include-artifacts]` | Exporta un registro de sesión con los secretos enmascarados, en Markdown, JSON o una página HTML autocontenida (sin scripts ni recursos externos). `--fmt` es un alias de `--format`. `--out` escribe solo dentro del proyecto. TUI: `/export [html\|md\|json] [ARCHIVO]` |
| `pedacito context [PROY] [--task TEXTO] [--json]` | Muestra lo que cargaría la siguiente tarea: brief del repo, nivel del mapa, instrucciones, instrucciones anidadas con alcance de ruta, reglas, skills coincidentes, memoria, estimaciones de tokens y el `prompt_profile` activo. Con `--task`, las rutas que menciona aportan sus `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` anidados como `nested_instructions`. Sin conexión; no llama al modelo |
| `pedacito history [PROY] [--limit N] [--search CONSULTA] [--json]` | Una cronología de registros de sesión y checkpoints, de más reciente a más antigua, con totales de tokens y coste redactados |
| `pedacito usage [PROYECTO] [--scope session\|tree\|project\|campaign\|day] [--session ID] [--tree ID] [--project ID] [--campaign ID] [--day YYYY-MM-DD] [--timezone IANA] [--breakdown NAME ...] [--refresh] [--json] [--csv] [--output PATH] [--legacy-receipt PATH]` | Informe de evidencia de uso y coste de solo lectura sobre el ledger de facturación durable: acótalo a una sesión, árbol de tareas, proyecto, campaña o día de calendario, agrúpalos por sesión, raíz, proyecto, campaña, día, modelo, proveedor, upstream, rol o intento, e imprime un resumen humano, JSON versionado redactado (`--json`) o CSV a prueba de inyección (`--csv`). `--refresh` vuelve a leer la instantánea del ledger; nada en este comando llama nunca al modelo |
| `pedacito trajectories export [--format jsonl] [--out FILE] [--root PATH] [--json]` | Exporta las capturas `.pedacito/trajectories/*.json` como JSONL determinista y redactado por unión en formato Pedacito (`pedacito.trajectory/1`, listo para adaptadores externos de entrenamiento con cero dependencias de entrenamiento en el núcleo). Salida predeterminada `.pedacito/trajectories_export.jsonl`; `--out -` escribe en stdout. Las capturas malformadas se omiten de forma segura y se cuentan |
| `pedacito checkout ID` | Restaura todo el espacio de trabajo o un `--file` desde un id de checkpoint (un prefijo único sirve) |
| `pedacito recover ACTION ...` | `list [PROJECT]` muestra los diarios inacabados por UUID; `rollback TASK_ID [PROJECT] [--apply]` previsualiza el checkpoint previo vinculado y solo escribe con `--apply`. `resume` y `cleanup` se rechazan cuando no se puede probar la seguridad |
| `pedacito import {claude,opencode,pi,cursor,mcp} [PROJECT]` | Previsualiza instrucciones, comandos, skills, reglas y configuraciones de servidores MCP importados; solo escribe con `--apply`, omite archivos existentes salvo con `--overwrite`, exige `--allow-suspicious-instructions` para aplicar archivos de instrucciones marcados y nunca activa hooks |
| `pedacito update [--run]` | Verifica en PyPI si hay un Pedacito más reciente y, opcionalmente, actualiza esta instalación |
| `pedacito deps [status\|install EXTRA]` | Muestra el estado instalado/versión de los extras opcionales e instala uno (`vision`, `browser`, `keyring`, `voice`, `router`, `desktop`, `full`) con `pipx inject` o `pip install`, siempre tras la confirmación `--yes` o una vista previa `--dry-run`; nunca a través de un shell |
| `pedacito connect usuario@host:/proyecto [--port N] [--local-port N] [--browser] [--dry-run]` | Abre un túnel SSH solo con argv (`ssh -N -L 127.0.0.1:<local>:127.0.0.1:<remoto> usuario@host`) hacia un espacio de trabajo remoto y (por defecto) el navegador local en el puerto loopback tunelizado, con limpieza al salir. El destino se valida estrictamente: se rechaza un `-` inicial, por lo que la inyección de opciones SSH es imposible |
| `pedacito restore PROJ` | Deshace la última escritura |
| `pedacito pkg install\|uninstall\|list\|audit\|reload` | Administra paquetes locales sin conexión, su archivo de bloqueo SHA-256 y las auditorías. `list` y `reload` inspeccionan TANTO el almacén del usuario COMO el del proyecto actual en `.pedacito/packages/` salvo que `--scope user\|project` los acote; cada fila lleva su ámbito. Una auditoría no confiable imprime la sugerencia `pdc trust --package NOMBRE` |
| `pedacito extensions list\|discover\|install\|upgrade\|enable\|disable\|rollback\|remove\|test\|export` | Ciclo de vida de extensiones sin conexión con manifiestos de capacidades versionados (`runtime`, `version`, `api_version`, `source`, `permissions`, `service_dependencies`): instala desde una ruta local o nombre incluido, actualiza con instantáneas para revertir, activa/desactiva/descarga con deshilo determinista de efectos (0 herramientas/hooks/oyentes/temporizadores residuales), `extensions.lock.json` reproducible, exportación saneada de flujos y banco de pruebas sin conexión `pdc extensions test RUTA`. Un `api_version`/`min_pedacito_version` incompatible se rechaza con un error claro. Las extensiones se ejecutan fuera de los límites inmutables de `PolicyEngine`/proxy sustituto y permanecen ocultas en la pantalla de inicio hasta instalarlas/activarlas; gestiónalas en Ajustes → Avanzado → Extensiones o en la TUI `/extensions` |
| `pedacito rename OLD NEW` | Renombrado de símbolos en varios archivos mediante el AST y el tokenizador, sin llamada al modelo. `--file` lo acota, `--strings` también renombra literales de cadena de palabra completa, `--include-labels` solo cadenas de etiquetas de prueba, `--apply` escribe (por defecto: vista previa del diff) |
| `pedacito codemod list` / `[preview] RECIPE` / `apply RECIPE` | Lista, previsualiza o aplica una receta de codemod determinista (13 ids: imports, print→logger, extraer constante, anotación, parámetro, envolver try/context, mover símbolo/archivo, obsoleto, re-exportación). `--file`, `--symbol` y `--option KEY=VALUE` repetible; preview es lo predeterminado; apply requiere `allow_write` (o la opción explícita `--allow-write`, como `ask --apply`) y confirma una única transacción atómica con instantáneas. La acción `codemod` del agente expone el mismo catálogo con `operation=list\|preview\|apply` |
| `pedacito recipe list\|show\|run NAME` | Lista recetas de prompt incluidas, del usuario (`recipes/*.toml` en el directorio de configuración) y del proyecto (`.pedacito/recipes/*.toml`); `show` imprime un prompt y `run NAME [PROJECT] --var K=V ...` lo renderiza y ejecuta el motor normal de `ask`. `--dry-run` imprime el prompt renderizado sin conexión; `--json` es legible por máquina. Incluidas: `review-pr`, `add-tests`, `fix-lint`, `explain-arch` |
| `pedacito image PROMPT` | Genera una imagen con un perfil de modelo de imagen configurado (`--out`, `--size WxH`, `--steps`, `--seed`, `--negative`, `--json`). Se guarda en `.pedacito/images/` |
| `pedacito visual capture URL [--selector CSS] [--viewport WxH] [--out PNG] [--save FILE] [--json]` / `pedacito visual replay [CAPTURE_JSON] [--viewport WxH] [--out PNG]` | Depuración visual bajo demanda: captura el DOM/estilos/geometría/PNG/fallos de consola y red redactados de un elemento seleccionado en un viewport real, previsualiza una carga saliente redactada con consentimiento de un solo uso y reproduce desbordamiento, recorte, errores y capturas antes/después. También disponible en la TUI `/visual` y en la Paleta de comandos / menú Proyecto de la GUI |
| `pedacito diag [PATH]` | Alias de `pedacito diagnose`: ejecuta el linter o verificador de tipos detectado en el proyecto |
| `pedacito parsers prefetch [--languages ...]` | Precarga las gramáticas de tree-sitter para uso sin conexión o aislado, e informa ok o failed por lenguaje |
| `pedacito commit [--all] [-m MSG] [-y]` | Escanea el diff preparado en busca de secretos y luego crea un commit local. Nunca hace push; `--no-model` redacta el mensaje sin conexión y `--allow-secrets` es la excepción explícita |
| `pedacito pr [--base main] [--draft] [--dry-run] [-y]` | Redacta título y cuerpo a partir del diff de la rama, el registro de commits y los checkpoints recientes, y luego abre el pull request con `gh`. Nunca hace push de la rama |
| `pedacito pr --watch [--pr NUM] [--interval 30] [--max-cycles 20] [--max-cost USD] [--once] [--json]` | Sondea las comprobaciones de CI y los comentarios de revisión de un PR. Ante un fallo prepara una corrección acotada en un worktree aislado y escribe una propuesta redactada en `.pedacito/pr_watch/<pr>/`. Nunca hace push ni force-push |
| `pedacito issue REF [PROJECT] [--apply] [--branch NAME] [--draft] [--dry-run] [--json]` | Lee una incidencia de GitHub con `gh`, la convierte en una tarea acotada, opcionalmente crea una rama local y ejecuta una tarea de implementación. `--draft` prepara título y cuerpo del PR; nunca lo abre ni hace push |
| `pedacito review [PROJECT] [--base main] [--pr NUM] [--post] [--dry-run] [--json]` | Revisa el diff de un PR o de una rama: conteo de archivos y líneas, escaneo de secretos y una lista de comprobación. `--post` añade un comentario redactado; nunca aprueba, solicita cambios ni fusiona |
| `pedacito fix-ci [PROJECT] [--pr NUM] [--run-id ID] [--log FILE] [--worktree] [--dry-run] [--json]` | Lee un registro de CI fallido, lo diagnostica y con `--worktree` prepara una corrección acotada en un worktree aislado y una propuesta redactada. Nunca confirma ni hace push |
| `pedacito index`, `map`, `files`, `cost` | Construyen e inspeccionan el índice. No necesitan llamada al modelo, salvo los resúmenes de `index`. `pedacito index scope [list\|add\|remove\|init-defaults] [PATRONES...]` inspecciona o edita las carpetas indexadas (reglas de `.pedacitoignore`/`.gitignore`), y `init-defaults` escribe las exclusiones sensatas integradas |
| `pedacito eval` | Puntúa el arnés sobre repositorios de prueba. Usa `--baseline` como compuerta de regresión |
| `pedacito bench [BENCHMARK\|all]` | Ejecuta la suite de benchmarks de diagnóstico de ocho proyectos (incluidos `sqlite_ledger_cli` y `canvas_3d_viewer`) y la rúbrica oculta de evaluación. `--list` y `--recent` no necesitan modelo; `--json` y `--strict` encajan en CI; `--scorecard [--out FILE] [--tiers LIST] [--languages LIST] [--dry-run]` mide el scorecard estratificado multilenguaje |
| `pedacito bench intelligence [--tasks ID ...] [--max-cost USD] [--allow-hosted] [--export FILE] [--json] [--profile NAME] [--list]` | Benchmark realista de Inteligencia, Velocidad y Coste: seis tareas curadas mediante el bucle real de herramientas con scorecards de Capacidad/Velocidad/Coste. Los perfiles locales/loopback se ejecutan totalmente sin conexión y de forma determinista; `--tasks` selecciona ids (separados por comas o espacios, repetible; por defecto las seis) y `--export FILE` escribe un informe saneado `.json` o `.md`. Los perfiles alojados exigen `--allow-hosted` explícito más un `--max-cost > 0` finito; sin ambos la ejecución se rechaza limpiamente (salida 2, cero llamadas) |
| `pedacito bench cost [--fixture NAME ...] [--format text\|json\|csv] [--export FILE] [--max-cost USD] [--allow-hosted] [--profile NAME]` | Benchmark de coste real frente al anunciado: reproduce fixtures deterministas grabados/loopback (`clean_control`, `cache_read_dominance`, `reasoning_inflation`, o una ruta a fixture JSON grabado; por defecto `all`) con cero envíos al proveedor por defecto. Informa conciliación Decimal con `BillingLedger`, desglose de tokens, tasa de acierto de caché, multiplicador de coste efectivo e impulsores ocultos; `--format` elige text/json/csv y `--export FILE` escribe un informe saneado. Los perfiles alojados exigen `--allow-hosted` explícito más un `--max-cost > 0` finito y rechazan ejecuciones sobre el límite con cero envíos |
| `pedacito bench compare BASELINE CURRENT` | Compara dos scorecards de eval escritas con `pedacito eval --scorecard`: salida 0 aprobado, 1 regresión, 2 inválido o no comparable. No necesita modelo; `--max-prompt-growth` vale 0 por defecto y `--strict` (o `--tolerance 0`) falla ante cualquier caída de la tasa de aprobados |
| `pedacito bench submit (--from-run ARCHIVO \| --import-harness NOMBRE ARCHIVO) [--out ARCHIVO] [--table] [--json]` | Crea, valida, redacta y escribe un envío abierto de clasificación (`pass@1`, primera aplicación limpia, tokens por tarea resuelta, reloj de pared, aciertos de caché KV y VRAM máxima) con la procedencia del modelo, cuantización, GPU y arnés. `--import-harness` adapta JSON de `aider`, `opencode`, `claude-code` o `generic`; `--table` muestra una tabla comparativa entre arneses sin escribir. Totalmente sin conexión |
| `pedacito tune [PROJECT] --from-traces [--optimize] [--apply] [--tier TIER] [--min-delta FLOAT] [--json]` | Insights de trayectorias sin conexión más un diff de skill/prompt con puerta de evaluación: simulacro por defecto, `--apply` escribe, solo `.md`/`.txt` bajo `.pedacito/skills/` o `.pedacito/prompts/` (nunca `.py`) |
| `pedacito dataset [SOURCE...] --out DIR [--format chatml\|sharegpt\|tool_calls]` | Filtra, deduplica, redacta y divide trayectorias verificadas en `train.jsonl` y `val.jsonl`, sin conexión |
| `pedacito train MODEL --backend NAME --dataset-dir DIR --output DIR [--dry-run\|--yes]` | Planifica o ejecuta entrenamiento QLoRA opcional (Unsloth, MLX-LM, LLaMA-Factory o Axolotl); comprueba licencia/autoría y VRAM y exige confirmación |
| `pedacito distill --teacher-profile NAME --task TEXT [--max-cost USD]` | Consulta un docente alojado con el límite `distill_max_cost_usd`; solo guarda trayectorias verificadas y redactadas localmente |
| `pedacito evolve run [--track retrieval\|harness] [--iterations N] [--population N] [--min-delta F] [--dry-run] [--json]` / `status` / `frontier` / `inspect ID` / `promote ID [--apply]` | Evolución automatizada del arnés: copia y adapta un mecanismo a la vez en worktrees aislados, archiva cada candidato en `.pedacito/evolve/<run_id>/` y promueve solo al superar `min_delta`. Seguro sin conexión; los archivos de seguridad/sandbox/políticas/secretos están bloqueados |
| `pedacito scorecard render FILE` | Imprime la tabla resumen Markdown de un `scorecard.json` estratificado multilenguaje (sin conexión) |
| `pedacito redteam [--mode deterministic\|live] [--out FILE] [--json]` | Ejecuta el corpus determinista de redteam de inyección de prompts contra las propias defensas de Pedacito (encuadre de observaciones, detección de inyección, contención de rutas, rechazo de escrituras sensibles, el motor de políticas y el escaneo de secretos). Totalmente sin red en modo determinista y puntúa 1.0 en CI; `--mode live` lo ejecuta contra un modelo configurado. Salida 0 aprobado, 1 fallo |
| `pedacito artifacts audit [PROJECT] [--json]` | Escanea el directorio de estado `.pedacito/` (sessions, events, checkpoints, backups, scratch, trajectories, cache, prompt_reports, procs) en busca de secretos sin redactar y nombres de archivo sensibles. Los hallazgos solo llevan vistas previas enmascaradas y los enlaces/junctions nunca se siguen fuera de `.pedacito/`. Salida 0 limpio, 1 hallazgos |
| `pedacito ide [status\|list\|json]` / `pedacito ide enable editor\|mcp\|runtime ID` | Autodetecta editores VS Code/Zed instalados, servidores MCP locales y el estado del runtime opcional Node/TypeScript (presente/ausente/incompatible) con guía clara en EN/ES; `enable` registra una activación explícita persistente (0o600). Nunca descarga, instala ni amplía permisos; Ajustes → Integraciones/MCP y la TUI `/integrations` ofrecen la misma activación de un clic mientras el núcleo offline de Python sigue intacto sin Node/TypeScript |
| `pedacito memory`, `skills`, `prune`, `reset`, `trust`, `worktree`, `serve`, `procs`, `lsp`, `mcp`, `diagnose`, `tests`, `webcheck`, `domcheck` | Herramientas de mantenimiento y de especialista. `trust --package NOMBRE_O_RUTA` fija contenido de paquetes revisados; `mcp list\|status\|login\|logout\|restart\|remove\|test\|probe` gestiona servidores MCP con nombre (`remove NOMBRE` elimina una tabla, `test`/`probe NOMBRE` sondea herramientas), `mcp add <receta> [--project] [--force] [--dry-run]` escribe una receta seleccionada sin conexión (`filesystem`, `github`, `sqlite`, `postgres`, `playwright`, `fetch`) como una tabla de servidor `trusted = false`, y `mcp serve --root .` expone las herramientas de solo lectura de Pedacito por stdio. `serve -- COMANDO...` ejecuta un servidor de desarrollo en segundo plano; `serve --host DIR --allow-remote` sirve el espacio de trabajo remoto seguro + PWA móvil |
| `pedacito remote pair\|devices\|revoke\|grant [DEVICE_ID] [PRESET] [--preset PRESET] [--project PATH] [--session ID] [--ttl-seconds SECONDS] [--capability CAP] [--all] [--url URL] [--qr-out FILE] [--name NAME] [--json]` | Gestiona un espacio de trabajo remoto en ejecución mediante sus endpoints de administración solo en loopback: `pair` emite un código nuevo de 6 dígitos de un solo uso junto con el SVG QR (solo dirección) y la URL manual con detección automática de LAN/Tailscale, `devices` lista los dispositivos vinculados con su estado activo/revocado y el estado de su concesión preestablecida, `revoke` desconecta de inmediato uno o todos los dispositivos activos y `grant` asigna una concesión preestablecida acotada (`view_only`, `pause_approve` o `followup_approve`) con capacidades granulares, alcance opcional de proyecto/sesión y límite temporal. Los códigos de vinculación nunca aparecen en el QR ni en la URL; las nuevas vinculaciones de acompañante son estrictamente de solo lectura por defecto, y las aprobaciones generales, credenciales, ediciones de política, subidas de presupuesto y shell sin restricciones están prohibidas para toda concesión móvil |

Los benchmarks también se ejecutan desde la GUI mediante el botón **Benchmarks**,
cuyas pestañas exponen la suite de diagnóstico, el panel **Inteligencia · Velocidad ·
Coste** y el panel **Benchmark de coste**; los comandos de la CLI construyen los
mismos proyectos y escriben los mismos informes, con las ejecuciones alojadas
condicionadas a consentimiento explícito y un límite de coste.

### Ciclo de vida del catálogo firmado

`pedacito models update-catalog` gestiona la instantánea del catálogo de modelos
firmado de esquema v2 con una clave Ed25519 fijada. Las banderas del ciclo de
vida eligen una operación (la ejecución heredada sin bandera refresca cuando está
permitido y recurre a la instantánea firmada incluida sin degradar una instantánea
activa verificada):

- `--status` — solo lectura: revisión activa, esquema, número de entradas,
  origen, fechas de efectividad/verificación/caducidad, pin, rutas de caché/LKG
  y postura sin conexión.
- `--check [--url URL]` — obtiene y verifica una actualización firmada sin
  activarla; con `--offline`, `PEDACITO_OFFLINE=1` o
  `auto_refresh_model_catalog = false`, informa sin conexión y no hace ninguna
  llamada de red.
- `--preview [--import FILE]` — imprime el diff validado sin escribir.
- `--import FILE [--preview]` — verifica y activa atómicamente un paquete firmado
  sin conexión (archivo temporal solo del propietario, fsync y reemplazo
  atómico); `--preview` solo valida e imprime el diff.
- `--pin REV` — fija una revisión conocida activa/incluida/last-known-good (o
  `--pin none` para borrarla); los pines se aplican en la activación y el
  rollback.
- `--rollback` — restaura la instantánea firmada last-known-good respetando
  cualquier pin.

Cada paquete se comprueba con una firma Ed25519 válida de la clave fijada,
esquema v2, una revisión monótona sin conflictos, caducidad, campos permitidos y
límites de tamaño; los fallos dejan intactas las instantáneas activa y
last-known-good. Una instantánea activa inválida o caducada recurre a
last-known-good y luego a la instantánea firmada incluida. `--offline` garantiza
cero egreso de red en todas las operaciones; `--json` emite resultados
estructurados.

### Paquetes sin conexión (air-gapped)

Un paquete es una carpeta que puedes llevar a través de un aislamiento físico.
Constrúyelo donde Pedacito está instalado, verifícalo donde lo necesitas y
aprovisiona con `setup --offline`:

```bash
# máquina conectada
pedacito bundle create ./pedacito-offline --include-wheels
pedacito bundle verify ./pedacito-offline

# máquina aislada (lleva antes la carpeta)
pedacito bundle verify ./pedacito-offline
pedacito setup --offline ./pedacito-offline --non-interactive --json
```

`bundle create` escribe la documentación raíz, `docs/` (incluidos los espejos
en español), `locales/en.json` y `locales/es.json`, `parsers/grammars.json`,
`packs/prompt-packs.json` y, con `--include-wheels`, los archivos `.whl` de
`dist/` o `wheelhouse/`. `bundle-manifest.json` registra la ruta relativa POSIX
y el SHA-256 de cada archivo. Los pesos de los modelos se excluyen a propósito.

`setup --offline BUNDLE_DIR` verifica el manifiesto antes de tocar la
configuración del usuario. Se ejecuta con `discover=False` (sin sondear
servidores), no descarga, inicia, calibra ni ejecuta una prueba, y escribe
`check_for_updates = false` y `auto_refresh_model_catalog = false`. Un paquete
manipulado, incompleto, con traversal o con enlaces simbólicos sale con `1` y
no cambia nada. Tanto `bundle` como el setup sin conexión son locales: cero
llamadas de red.

### Codemods deterministas

`pedacito codemod` ejecuta una receta del catálogo sin llamada al modelo. Usa el
AST y el tokenizador reales de Python, así que los comentarios, los literales de
cadena y el formato no relacionado nunca se tocan por accidente; un símbolo
ambiguo, un lenguaje no soportado o un resultado que rompe la sintaxis se
rechazan en lugar de adivinarse.

```bash
pedacito codemod list .
pedacito codemod preview add_import --file app.py \
  --option module=typing --option name=Any
pedacito codemod add_import --file app.py --option module=os   # preview es lo predeterminado
pedacito codemod apply print_to_logger --file app.py --allow-write  # opción explícita
```

Los 13 ids de receta son `add_param`, `remove_param`, `add_import`,
`remove_import`, `wrap_try`, `wrap_context`, `print_to_logger`,
`extract_constant`, `add_annotation`, `move_symbol`, `move_file`,
`replace_deprecated` y `add_reexport`. `pedacito codemod list` imprime el estado
de cada receta (`implemented` o `unverified`), el rol de `--symbol` y los nombres
exactos de sus opciones. `--option` se puede repetir y se interpreta como dato:
nunca es un comando de shell. Se rechazan antes de leer o escribir un id de
receta con separador de ruta, un `--file` que escapa del proyecto mediante `..`
o un enlace simbólico/junction, una ruta protegida o un archivo de secretos.

`preview` y `list` no tienen efectos secundarios: no construyen índice, ni
crean copias, checkpoints o escrituras de código. `apply` requiere `allow_write`
—pasa `--allow-write` para este comando, o activa `allow_write = true` en la
configuración de usuario (el modo seguro sigue denegando)—, una política de
escritura que lo permita y las mismas instantáneas que cualquier otra mutación;
cada archivo tocado debe seguir
analizándose antes de que confirme la única transacción atómica, así que nunca
sobrevive un árbol a medio escribir. Tras un apply correcto se actualiza el
índice existente en el sitio (sin llamada al modelo). El bucle de recopilación
ofrece el mismo catálogo como acción `codemod` (`operation=list|preview|apply`,
con `recipe`, `file`, `symbol` y un objeto JSON `options`); allí `apply` pasa
por el registro de mutaciones y las mismas compuertas de política, rutas
protegidas y archivos sensibles.

### Recetas de prompt

Una receta de prompt es una tarea parametrizada guardada como TOML. Pedacito
incluye cuatro: `review-pr` (requiere `--var base=main`), `add-tests`
(`--var target=...`), `fix-lint` y `explain-arch` (`--var scope=...`). `list` y
`show` funcionan sin conexión; `run --dry-run` renderiza el prompt y nunca
llama a un modelo.

```bash
pedacito recipe list
pedacito recipe show review-pr
pedacito recipe run review-pr --var base=main --dry-run
pedacito recipe run add-tests --var target=src/sync.py --apply
```

Un `run` real envía el texto renderizado por el flujo normal de `ask`, así que
la indexación, los permisos, los presupuestos, la política, la verificación y
la salida JSON se comportan igual que con una tarea escrita a mano. El `mode`
de la receta elige el valor por defecto: `ask` es de solo lectura, `plan`
empieza con el planificador y `apply` permite ediciones; `--apply` y `--plan`
lo anulan para una ejecución.

Añade tus propias recetas como archivos TOML en `.pedacito/recipes/` (proyecto)
o en la carpeta `recipes/` del directorio de configuración del usuario. Una
receta del proyecto gana sobre una del usuario con el mismo nombre, y ambas
sobre una incluida:

```toml
name = "triage-issue"
description = "Clasificar un issue de GitHub"
mode = "ask"
params = ["number"]
prompt = """
Lee el issue #{number}, reproduce el fallo si el informe es concreto y
devuelve la causa probable, los archivos implicados y la información que
falta. No modifiques archivos.
"""
```

Los archivos de recetas del proyecto se abren con `resolve_safe_path`, así que
una receta enlazada que apunte fuera del proyecto se omite. En el prompt de una
receta, los marcadores `{name}` se reemplazan con las banderas repetibles
`--var name=value`; cada parámetro declarado debe tener valor, y una variable
no declarada se rechaza en lugar de descartarse en silencio.

### Modo seguro

`pdc --safe-mode <comando>` ejecuta cualquier comando en modo de solo lectura.
`safe_mode` fija `permission_mode = "plan"` y desactiva shell, escrituras, MCP,
web/fetch, hooks, skills e instrucciones del proyecto para esa ejecución; la
CLI imprime un aviso de una línea y cada resumen JSON incluye
`"safe_mode": true`. El interruptor es solo de ejecución: un `.pedacito.toml`
o una variable `PEDACITO_*` no pueden activarlo ni desactivarlo, y el bucle
vuelve a aplicar las restricciones en cada límite de tarea. Úsalo para revisar
un repositorio desconocido o para una demostración en la que no se puede
escribir nada.

### Recuperar una tarea interrumpida

Cada ejecución añade un diario en `.pedacito/journal/`.
`pedacito recover list [PROJECT]` muestra cada diario inacabado o incierto por
su UUID, con su título, sesión, estado y checkpoint registrado. Los diarios
anteriores a v0.4.1 nombrados por título siguen visibles para inspección, pero
son de solo lectura: la recuperación nunca adivina la propiedad a partir de un
título.

Toda acción se previsualiza primero y no escribe nada salvo con `--apply`.
`pedacito recover rollback TASK_ID PROJECT` previsualiza la restauración del
checkpoint previo duradero del diario; `--apply` toma el bloqueo de escritura
del proyecto, vuelve a comprobar la seguridad de mantenimiento, revalida el
diario y el vínculo del checkpoint con el WAL bajo ese bloqueo, y captura los
archivos modificados en un checkpoint de seguridad antes de restaurar. El
checkpoint de seguridad debe estar completo, y la recuperación verifica un
manifiesto versionado que registra las rutas exactas de la instantánea y sus
hashes SHA-256: un manifiesto ausente, incompleto o alterado, un archivo de la
instantánea ausente o dañado, o un escape por symlink/junction se rechaza antes
de tocar cualquier archivo fuente. `resume` y `cleanup` se rechazan con una
explicación en esta versión, porque no existe un límite de reanudación duradero
validado ni una prueba autoritativa de propiedad o vivacidad entre procesos. Un
rechazo sale con código 1 y deja intactos el diario y tus archivos.

### Inspeccionar el presupuesto del prompt

Cada ejecución Task o Auto escribe un informe de procedencia del prompt en
`.pedacito/prompt_reports/`. Describe los límites reales de ensamblado: orden
de secciones, conteo de tokens, método de conteo, hash de contenido y la
disposición de la sección (`kept`, `truncated`, `pruned`, `dropped`, `disabled`
o `sent`), además de los IDs de reglas, skills y memoria que coincidieron. El
informe **no** guarda el prompt, archivos fuente, salida de herramientas ni
credenciales.

```bash
pedacito prompt --explain --last .                 # informe más reciente
pedacito prompt --explain --last . --json          # legible por máquina
pedacito prompt --explain --compare pr-20260101-120000-ab12cd34 .
```

`--compare RUN_ID` imprime una diferencia construida con IDs, hashes y conteos
de sección; nunca imprime texto fuente. Un conteo se etiqueta
`estimate:<nombre>` cuando proviene de una heurística de caracteres
(`estimate:chars-div-3.6` es el valor por defecto) y `exact:<nombre>` solo
cuando el proveedor informó el uso (`exact:provider-usage` para el total de la
petición serializada). El comando es local: lee los archivos del informe y
nunca contacta a un servidor de modelos.

La GUI expone la misma vista de solo lectura en la pestaña **🧪 Prompt** del
panel Workspace (`GET /api/prompt/report`), acotada a la sesión actual. Elige
una ejecución (y opcionalmente otra para comparar) para ver la tabla de
secciones, las entradas podadas y la diferencia de solo metadatos.

## Funciones de v0.8.0

La versión 0.8.0 añade una vista de trazas de ejecución, el modo creador, un DAG de
auditoría de seguridad, dictado local opcional, reanudación automática tras límites de
tasa, el compositor de chat unificado y la compactación EoCC con valores según el
tamaño del modelo. Todos los ajustes mencionados aquí figuran en
[CONFIG.md](CONFIG.md#ajustes-de-v080).

### Inspector de trazas de ejecución

El panel **Trace** del espacio de trabajo de la GUI muestra una ejecución como un árbol de
tramos en vivo y con búsqueda: turnos, prompts, llamadas al LLM, herramientas, controles,
compactaciones y el veredicto de la autopsia. Elige una ejecución en el selector Run (Last
run es la predeterminada), filtra por tipo (LLM, Tools, Gates, Compaction, Errors) o busca
en tramos, cargas útiles y hashes.

Cada tramo muestra su duración, los conteos de tokens y el límite del prefijo KV, es decir,
el punto donde termina el prefijo de prompt en caché. Cuando intervino la política de
pensamiento del orquestador o del usuario, la cabecera de **Trace** también muestra la
tarjeta **Política de razonamiento** (`thinking_policy` y `thinking_decisions` por
paquete de trabajo, incluyendo nivel solicitado frente a efectivo, limitación por
`max_thinking_level`, estado de anulación y tramos `gate:thinking_policy`). La carga útil
se redacta antes de mostrarse. La vista lee solo los registros locales y no hace ninguna
llamada al modelo. **Informe de depuración** guarda un informe redactado que copias o
compartes tú; no se envía nada.

### Modo creador y create-skill

`pedacito create-skill NAME` convierte una descripción en un paquete validado. Pasa la
descripción con `--prompt TEXTO`, o envíala por tubería con `--from-chat`.

```bash
pedacito create-skill review-helper --prompt "Revisa los diffs en busca de pruebas faltantes"
pedacito create-skill rename-helper --kind codemod --prompt "renombra foo a bar" --dry-run
pedacito create-skill notes --scope user --from-chat --json
```

- El paquete solo se escribe dentro de `.pedacito/packages/NAME` (o en el almacén de
  paquetes del usuario con `--scope user`), con las mismas comprobaciones de contención que
  cualquier otra escritura.
- Cada artefacto pasa la auditoría del paquete y una evaluación sin conexión antes de
  recargarse. Las skills y los comandos que solo contienen prompts se recargan si el veredicto es limpio.
- El código generado nunca se importa ni se ejecuta. Un hook o un codemod marca
  `requires_trust`, así que permanece inerte hasta que ejecutes `pedacito trust`.
- `--dry-run` valida y previsualiza sin escribir nada.
- En la TUI, `/create-skill NAME [--kind K] [--scope S]` ejecuta el mismo flujo.

### Auditoría de seguridad con pdc audit

`pedacito audit` (forma corta `pdc audit`) revisa un repositorio en dos etapas.

```bash
pdc audit . --offline          # escaneo previo determinista, sin llamadas al modelo
pdc audit .                    # añade el DAG de revisión de seguridad, acotado por --max-cost y --max-minutes
pdc audit . --severity high --json
pdc audit . --fix F-001        # aplica un hallazgo seleccionado en un worktree aislado
```

El escaneo previo de solo lectura siempre se ejecuta primero. El DAG proviene del paquete
inicial `pedacito-security-audit` y solo se ejecuta si pasa la comprobación D14 para ejecución
desatendida. `--fix` aplica solo los identificadores que indiques, dentro de un worktree de git
separado. Tu rama nunca se edita: revisa ese diff de worktree y fusiónalo tú mismo. Cada error,
cada cadena de evidencia y cada diff se redactan antes de mostrarse.

### Voz local

El dictado es local. Instala el extra opcional o indica un binario de whisper.cpp:

```bash
pip install "pedacito[voice]"          # backend faster-whisper
```

- `voice_backend` elige `auto`, `faster-whisper`, `whisper-cpp` u `off`. `voice_model` elige el
  tamaño de Whisper (`tiny`, `base`, `small` o `medium`).
- `whisper_cpp_bin` indica un ejecutable de whisper.cpp. Está sujeto a confianza: el
  `.pedacito.toml` de un proyecto no puede establecerlo sin `pedacito trust`.
- En el compositor del chat, **🎤 Dictar** empieza a grabar al primer toque y se detiene al
  segundo. La transcripción se añade al borrador y nunca se envía por sí sola.
- `/voice WAV` en la TUI transcribe un archivo WAV local.

El audio nunca sale de la máquina, y los paquetes opcionales solo se cargan cuando usas la voz.

### Reanudación automática tras límites de tasa

Cuando un proveedor alojado limita una ejecución, el chat muestra un aviso **Límite de tasa
alcanzado** con una cuenta regresiva. Las esperas cortas se esperan en línea; las largas dejan
la tarea en pausa. Marca **Continuar automáticamente cuando se restablezcan los límites** para
reanudar la tarea cuando termine la espera. El ajuste es `auto_resume_rate_limits` y viene
desactivado por defecto. Una tarea en pausa conserva su entrada en el diario, así que un
reinicio aún puede reanudarla.

### Compositor de chat unificado

Un solo compositor atiende cada mensaje. En **auto-ruta** elige Ask, Task, Auto o Plan según la
redacción y según la banda del modelo. Haz clic en una píldora de modo para fijar el modo. En la
TUI, `/chat-mode [auto-route|ask|task|auto|plan]` muestra o cambia la píldora.
`unified_chat_default_mode` define el modo inicial.

- Una pregunta de solo lectura nunca edita archivos ni ejecuta comandos. Pasar a cambios o a la
  ejecución de shell pasa por `PolicyEngine` y `permission_mode`, así que el agente pregunta primero.
- Pulsa **? Help** (o escribe `/how PREGUNTA` en la TUI) para obtener una respuesta que no entra en
  el hilo del chat.

### Compactación, bandas de tamaño y costo alojado

- **EoCC** está activada por defecto. Los turnos antiguos se pliegan en un único resumen de traspaso
  cuando el contexto se acerca a su límite. `compaction_regime = "sac"` activa el estado semántico
  experimental, y `"legacy"` restaura el plegado solo al desbordar.
- **Bandas de tamaño**: las elige `pedacito/tiers.py`: `<=14b`, `15b-39b`, `40b+` y `hosted`. El
  contexto y los resultados de calibración pesan más que el número de parámetros.
- **Costo alojado**: `cost_optimization`, `service_tier`, `provider_plan` y
  `hosted_scratch_threshold_chars` controlan el gasto. Los servidores locales nunca se limitan, y un
  `provider_plan` de tarifa plana nunca se degrada.

## Funciones de v0.9.0

### Pulido de la CLI e incorporación unificada

Un `pdc` a secas ahora abre el `tui` cuando existe configuración y, si no, el asistente
guiado `setup`; `pdc --help` imprime un menú de comandos agrupado en lugar de una lista
plana larga. `pdc init` incorpora un repo nuevo en un comando (detección de ejecutor de
pruebas/linter, `.pedacitoignore`, `AGENTS.md` + `.pedacito.toml` iniciales),
`pdc doctor --fix` repara estados rotos, `pdc plan --clear`/`--purge` gestionan el plan
activo, `pdc config --keys` gestiona credenciales con nombre, y `pdc index scope`
gestiona las exclusiones del índice. El asistente `setup` ahora cubre también
proveedores alojados (sin pregunta de VRAM), y `pdc models recommend` /
`pdc models update-catalog` cubren el camino del catálogo de modelos.
`pdc ask "prompt"`, el stdin entubado y `-p`/`--print` hacen que los scripts de un
solo uso sean limpios.

### Renovación de la TUI (v0.9.0)

La TUI ahora ejecuta cada tarea en un hilo de trabajo no bloqueante mientras el bucle
principal sigue pintando: la transcripción se desplaza en vivo, `Esc` cancela la tarea
en curso, `Ctrl+O` expande/colapsa tarjetas de herramienta, `/btw` hace una pregunta
lateral, `Ctrl+K` cambia al prompt rápido y `/queue` gestiona la cola ocupada. La
**dirección** a mitad de ejecución y las **preguntas aclaratorias** las recoge el bucle
principal, de modo que el trabajador nunca lee stdin. `Ctrl+C` es seguro en POSIX: en un
prompt inactivo limpia el borrador sin enviar, y una segunda pulsación durante una
ejecución sale; `SIGWINCH` redimensiona el diseño en vivo. `Ctrl+P` rota el perfil y
`Ctrl+L` rota el modelo. Los avisos de permiso se pintan como banners de una sola tecla
envueltos, y el popup `/` filtra los comandos slash integrados más tus plantillas
`.pedacito/commands/*.md`. Nuevos comandos slash: `/resume`, `/copy`, `/auth`, `/ignore`,
`/persona` (con alias `/picard`), `/plan clear`, `/bell` y `/think-view`. La insignia de
calibración es honesta (consulta la tarjeta guardada en lugar de asumir), y el pie
informa VRAM más telemetría de TTFT/prefill/decode/cache-write.

### GUI y escritorio (v0.9.0)

La GUI del navegador y el shell de escritorio PySide6 ganaron: una **Paleta de comandos**
(`Ctrl/Cmd+K`), tarjetas de línea de tiempo de **Razonamiento y Llamadas a herramientas**
en streaming en vivo, un **cajón de Ejecutor de comandos / Terminal** en streaming, un
**Árbol de archivos del espacio de trabajo** con un visor con números de línea
("Preguntar sobre la selección"), Markdown GFM completo con resaltado de sintaxis sin
conexión y copia de código, comentarios de bloques de diff más **Solicitar revisión**, un
**Selector de alcance del índice**, valores predeterminados de Índice rápido
(`Shift+Clic` para resúmenes de IA), **Proveedores y Claves de API** (llavero del SO,
PAYG/plan de codificación multillave), recetas MCP seleccionadas, plantillas `/`
personalizadas en `.pedacito/commands/*.md`, **Raíces externas y Gestor de concesiones**,
**Limpiar plan**, un desplegable de Persona, alertas de atención, y correcciones de
CORS/Wayland en el escritorio PySide6.

## Funciones de v0.7.1

### `/btw` como preguntas laterales efímeras

`/btw PREGUNTA` hace una pregunta lateral sin herramientas. En la GUI, usa el botón
**/btw** del compositor (o escribe `/btw PREGUNTA` allí); la respuesta aparece en
una superposición. En la TUI, `/btw` reabre la última respuesta y `/btw clear` la
descarta. La respuesta nunca se escribe en la transcripción, en el SessionStore ni
en el prompt de codificación, así que la caché KV de la conversación principal no
se altera. Un punto en el botón marca una respuesta que llegó mientras la
superposición estaba cerrada. `Esc` cierra la superposición en la TUI.

### Panel de diferencias en vivo y deshacer mensaje (TUI)

`/diff pane` (alias `/diff live`) abre un diff de pantalla completa del árbol de
trabajo junto a la transcripción. Necesita al menos 100 columnas; `/diff off` lo
cierra, y un `/diff` sin argumentos imprime el diff como texto. Con el prompt vacío,
`Esc` restaura en el editor tu último mensaje enviado para corregirlo.

### Nivel de pensamiento y esfuerzo de razonamiento: `--think`, `profile:level`, `/think` y controles de la GUI

Pedacito unifica el razonamiento en la CLI, la TUI y la GUI con la escala canónica
`default`, `off`, `on`, `low`, `medium`, `high` y `xhigh` (`--effort` y `/effort`
siguen siendo alias compatibles que aceptan `minimal`/`max`):

- **Selector Pensar en la barra superior de la GUI.** Junto al selector de **Perfil**
  en la barra superior aparece un desplegable compacto **Pensar**. Muestra **solo** los
  niveles válidos para el modelo de la pestaña activa (`N/D` deshabilitado en modelos
  `none`, `Predeterminado / Apagado / Activado` en modelos con interruptor, omitiendo
  `Apagado` en modelos siempre activos como `gpt-oss` / `Inkling`, y niveles completos
  en modelos multinivel) y expone avisos honestos del servidor (como el interruptor en
  servidor de LM Studio o `--reasoning on/off` de llama-server) en su descripción emergente.
  Cambiarlo llama a `POST /api/thinking` **solo para la pestaña activa** sin modificar
  `config.toml` ni otras pestañas.
- **GUI Ajustes → Perfiles.** En **Reasoning & Execution Overrides**, configura
  `thinking_level` (filtrado según la capacidad del modelo del perfil),
  `max_thinking_level` y `allow_orchestrator_thinking_override`.
- **CLI y sufijos en línea.** Pasa `--think NIVEL` (o `--no-think` / `--effort NIVEL`),
  o añade `:nivel` a `--profile NOMBRE:NIVEL` o `--model MODELO:NIVEL` (por ejemplo
  `--profile deepseek:high` o `qwen3:32b:off`; las etiquetas de versión/cuantización
  como `qwen3:32b` se conservan intactas).
- **TUI.** Usa `/think [default|off|on|low|medium|high|xhigh]` (o `/effort NIVEL`).
- **Techo y política del orquestador.** `max_thinking_level` (por defecto `high`)
  limita todas las peticiones. Cuando `allow_orchestrator_thinking_override = true`,
  las directivas del usuario (p. ej. *"usa pensamiento bajo para tareas rutinarias y
  alto para revisión de seguridad"*) y la política por complejidad ajustan el nivel
  dentro de ese techo. Consulta
  [CONFIG.md](CONFIG.md#sistema-unificado-de-capacidad-de-pensamiento-thinking_level-max_thinking_level-allow_orchestrator_thinking_override).

### Cambio de modelo: `Ctrl+P` y `Ctrl+L`

En la TUI, `Ctrl+P` pasa al siguiente perfil configurado (y a su modelo) y `Ctrl+L`
pasa al anterior. Cada cambio ocurre en un límite de turno seguro; mientras un turno
está en marcha, el cambio se rechaza con un aviso para esperar a que termine.

### Modo de sandbox: `--sandbox-mode` y `sandbox_mode`

`sandbox_mode` fija hasta dónde confina el sandbox del sistema operativo los comandos
que ejecuta una corrida:

| Valor | Efecto |
|---|---|
| `read-only` | el proyecto es de solo lectura; solo es escribible un directorio temporal privado |
| `workspace-write` (por defecto) | el proyecto y un directorio temporal privado son escribibles |
| `danger-full-access` | sin confinamiento del sistema de archivos |
| `off` | igual que `sandbox = false`, la opción heredada de desactivación |

Defínelo por ejecución con `--sandbox-mode MODO` en `ask`, `auto`, `goal` y `tui`, o
en la configuración. Es independiente de `approval_policy`, que decide cómo se
aprueba cada petición de capacidad; por eso una corrida puede tener `never` (sin
avisos) y aun así estar en sandbox. Los detalles, incluido el respaldo Landlock de
Linux, están en
[SECURITY.md](SECURITY.md#el-modo-de-sandbox-y-approval_policy-se-combinan-de-forma-independiente).

```bash
pedacito ask . "arregla la prueba que falla" --sandbox-mode read-only
```

### Diagnóstico de skills y evaluación de paquetes

`/skill-doctor` en la TUI, o `pdc skills doctor`, audita el coste en tokens de cada
skill, su número de activaciones, la última activación y las advertencias de
exceso. Añade `--json` para una salida legible por máquinas.

`pdc pkg eval NOMBRE_O_RUTA` (también `pdc package eval`) mide el coste en prompt y
el comportamiento de activación de un paquete. El modo por defecto, `--offline`, es
una auditoría local determinista. `--live` ejecuta contra el modelo los ids de tarea
que pases con `--tasks ID ...`. Añade `--json` para una salida legible por máquinas.

```bash
pdc skills doctor --json
pdc pkg eval ./mi-paquete --json
pdc package eval mi-paquete --live --tasks tarea-1 tarea-2
```

### Codemode MCP (`mcp_code`)

Codemode es opcional (`mcp_codemode = true`) y permite que el modelo encadene varias
llamadas a herramientas MCP en un fragmento corto de Python. Se describe en
[SKILLS_AND_TOOLS.md](SKILLS_AND_TOOLS.md#codemode-mcp-mcp_code).

## Funciones de v0.6.0

v0.6.0 añade espacios multirrepositorio, flujos de agentes reanudables, personas
declarativas, paquetes portables de modelos, un modo lector de pantalla, más idiomas de
interfaz, temas de alto contraste y una exportación de telemetría opcional. Cada una se
describe abajo con los comandos que la controlan.

### Espacios multirrepositorio

Un espacio de trabajo agrupa varios repositorios, como los paquetes de un monorepo o
repositorios hermanos en disco, bajo un mismo conjunto de índices.

```bash
pedacito workspace init                     # escribe un .pedacito/workspace.toml inicial
pedacito workspace list --root ~/code/platform --json
pedacito workspace status                   # qué raíces tienen índice
pedacito workspace index                    # construye el índice de cada raíz: sin resúmenes ni llamadas al modelo
pedacito workspace init --force             # sobrescribe un manifiesto existente
```

Un manifiesto de espacio de trabajo es `.pedacito/workspace.toml`. Es TOML inerte: se lee
con `tomllib` de la biblioteca estándar de Python y nunca se ejecuta. Sus tablas `[[roots]]`
montan repositorios que viven fuera del proyecto. Cada raíz tiene un `alias` y un `path`,
y puede definir `package_name`, `language` (`python`, `js`, `ts`, `rust`, `go`),
`policy_file` y `read_only`:

```toml
[[roots]]
alias = "core"
path = "../core"
package_name = "@acme/core"
language = "ts"
```

Los miembros de monorepo declarados en `pyproject.toml`, en los `workspaces` de
`package.json`, en `Cargo.toml` o en `go.work` se encuentran sin manifiesto. Las raíces
externas solo se usan después de ejecutar `pedacito trust` en el proyecto, y la política
propia de una raíz solo puede restringir la política del espacio de trabajo. `workspace index`
imprime los conteos de archivos y fragmentos de cada raíz. La resolución de importaciones
entre repositorios está disponible para quien usa la biblioteca
(`MultiRepoWorkspace.resolve_cross_repo_imports`); la CLI todavía no la imprime.

### Alcance del presupuesto estricto y el techo de $2 por llamada

Con `strict_cost_budget = true`, `max_cost` se aplica como un ledger de reserva
con alcance de tarea: toda llamada facturable reserva su costo de peor caso con
precios conocidos antes de despacharse. El alcance de tarea es un ledger/raíz
durable (`root_task_id`). Una sesión del daemon posee un ledger así, por lo que
un reintento desde estado obsoleto (u otro cliente que envíe a la misma sesión
tras dispararse el límite) recarga el gasto autoritativo y no puede reiniciar el
límite; una sesión/tarea nueva empieza un presupuesto de tarea nuevo, y los
totales de sesión agregan esas raíces de tarea. Las invocaciones de CLI se unen a
una raíz de tarea existente con `PEDACITO_USAGE_ROOT_TASK_ID` (o un
`root_task_id` reutilizado).

Con independencia de `max_cost`, una sola llamada no puede reservar más que el
techo duro de seguridad de **$2.00 de responsabilidad por llamada**
(`MAX_LIABILITY_RESERVATION_USD`). `--max-cost` y `--strict-cost` nunca suben ese
techo por llamada; un rechazo nombra el techo de $2 y su origen de límite duro de
forma explícita en vez de fallar en silencio. Las instantáneas, recibos, el JSON
de CLI (`budget`) y los metadatos de sesión del daemon exponen
`effective_limits` con el límite efectivo de tarea, el límite por llamada y el
alcance.

### Flujos de agentes

Un flujo de trabajo es un grafo de nodos en `.pedacito/workflows/NAME.toml`, o en `.yaml` o
`.yml` con un pequeño subconjunto de YAML. Cada nodo tiene un `id`, un `kind` y, opcionalmente,
un `persona`, un `prompt` y `depends_on`, la lista de nodos que deben terminar antes:

```toml
name = "review-loop"
max_cost_usd = 2.0
max_minutes = 30
max_parallel = 2

[[nodes]]
id = "plan"
kind = "persona_task"
persona = "planner"
prompt = "Plan the retry change"

[[nodes]]
id = "review"
kind = "persona_task"
persona = "reviewer"
prompt = "Review the plan for missing edge cases"
depends_on = ["plan"]
```

Los tipos de nodo son `persona_task` (una tarea acotada ejecutada con una persona), `goal`
(un bucle de objetivo con verificador), `subagent_parallel` (ayudantes paralelos acotados) y
`blackboard_sync` (publica o lee traspasos en el blackboard del daemon).

```bash
pedacito workflow list --personas              # flujos, y después las personas que pueden usar
pedacito workflow validate review-loop         # revisa el grafo; sin llamadas al modelo; sale con 1 si no es válido
pedacito workflow run review-loop --max-cost 1.00 --max-minutes 20 --json
pedacito workflow status                       # la ejecución más reciente; pasa un run id para una concreta
pedacito workflow resume wf_0123456789abcdef   # continúa una ejecución interrumpida
```

`--max-cost` y `--max-minutes` sustituyen los límites de la especificación para esa ejecución.
Un único presupuesto cubre toda la ejecución, no cada nodo, y también aplica un `max_cost`
definido en tu configuración. `run` se detiene antes de empezar si el grafo no es válido. Un
nodo que puede editar archivos se ejecuta sin supervisión solo cuando pasa la compuerta de
sandbox (consulta [Seguridad y confianza](SECURITY.md)).

Cada ejecución se guarda en `.pedacito/workflows/runs/<run_id>.json` tras cada cambio en un
nodo, con los secretos redactados. `resume RUN_ID` conserva los nodos `done`, vuelve a
ejecutar el resto (`pending`, `failed` o `skipped`) y suma al presupuesto el costo ya gastado.
La especificación se vuelve a buscar por el nombre que registró la ejecución, así que conserva
el archivo en su sitio. Una ejecución termina como `done`, `failed`, `budget_exceeded` o
`cancelled`, y `run` y `resume` salen con `0` solo cuando el estado es `done`.

### Personas

Una persona es un archivo Markdown. El cuerpo es el prompt de sistema, y el frontmatter
opcional fija lo que la persona puede hacer:

```markdown
---
name: security-reviewer
description: Read-only security review
allowed_tools: [read, grep, find, outline, diff]
read_only: true
max_cost_usd: 0.25
---
You are a careful security reviewer. Report each finding with its file and line.
```

Las personas viven en `.pedacito/agents/NAME.md` en el proyecto, o en `agents/NAME.md` dentro
del directorio de configuración del usuario. Se incluyen cinco personas: `planner`, `builder`,
`reviewer`, `tester` y `documenter`. Un archivo del proyecto o del usuario con el mismo nombre
sustituye a la incluida.

```bash
pedacito ask ~/code/app -t "review the retry change" --persona reviewer
pedacito chat ~/code/app --persona tester
```

`--persona` lo aceptan `ask` y `chat`. La clave de configuración `default_persona` aplica una
a ambos cuando no se pasa `--persona`.

Una persona solo puede restringir lo que el espacio de trabajo ya permite:

- `permission_mode` y `approval_policy` se intersecan con tus ajustes. Una persona que pide
  `danger` con `ask` se queda en `ask`.
- `read_only: true` quita toda capacidad de escritura y fuerza el modo plan.
- `allowed_tools` y `denied_tools` restringen la lista de herramientas. No pueden volver a
  activar una herramienta que el espacio de trabajo desactivó.
- `max_steps` y `max_cost_usd` solo bajan límites que ya existen.

### Exportar e importar paquetes de modelos

Un paquete de modelos traslada perfiles de modelo entre máquinas sin sus claves de API:

```bash
pedacito models pack export my-rig --pack-profile fast --pack-profile big --out ./packs
pedacito models pack import ./packs/my-rig.json            # solo vista previa: no escribe nada
pedacito models pack import ./packs/my-rig.json --apply    # añade sus perfiles y tarjetas a tu configuración
pedacito models pack list                                  # paquetes de tu carpeta de paquetes de modelos
```

- Sin `--pack-profile`, `export` usa el perfil activo. `--out` acepta un archivo `.json` o una
  carpeta, y en ese caso el archivo se llama `NAME.json`. Sin `--out`, el paquete va a la
  carpeta de paquetes de modelos del usuario.
- Los paquetes eliminan claves de credenciales como `api_key`, `token` y `password`, y la
  exportación rechaza cualquier secreto en bruto que quede tras la redacción. Se incluyen las
  tarjetas de calibración de los modelos exportados.
- `import` sin `--apply` valida el archivo y no cambia nada. Con `--apply`, los perfiles que
  todavía no existen se añaden a tu configuración de usuario, omitiendo los cuyos servidor y
  modelo ya coinciden con un perfil. Las tarjetas se combinan con tu archivo de tarjetas de modelo.

### Modo lector de pantalla

La TUI puede prescindir de su diseño de pantalla completa y mostrar texto lineal que un
lector de pantalla puede seguir línea a línea:

```bash
pedacito tui ~/code/app --screen-reader
```

También puedes definir `ACCESSIBLE=1` o `PEDACITO_SCREEN_READER=1` (en PowerShell:
`$env:ACCESSIBLE = "1"`; cuentan los valores `1`, `true`, `yes` y `on`), poner
`screen_reader_mode = true` en tu configuración, o alternarlo en una sesión con `/a11y on`,
`/a11y off` o `/a11y status`. Un `/a11y` sin argumento invierte el estado actual. Al
activarlo, solo se anuncia la salida producida a partir de ese momento.

En este modo la TUI escribe una línea de texto plano por evento, sin movimiento del cursor,
dibujo de cajas, animaciones ni color (se respeta `NO_COLOR`). Cada línea empieza con una etiqueta:

| Etiqueta | Qué marca |
|---|---|
| `[STATUS]` | progreso y avisos |
| `[TOOL]` | una llamada a una herramienta |
| `[DIFF]` | una edición propuesta o aplicada |
| `[PERMISSION]` | una solicitud de permiso que espera tu respuesta |
| `[ERROR]` | un fallo |
| `[ANSWER]` | la respuesta del modelo |

### Idiomas de la interfaz

La interfaz está disponible en siete idiomas: `en`, `es`, `fr`, `de`, `pt-br`, `ja` y `zh`.
Inglés y español también tienen documentación completa. Los otros cinco solo traducen la
interfaz, por eso estas guías siguen en inglés y español.

```bash
pedacito --lang fr tui ~/code/app       # solo para esta ejecución
```

Define `PEDACITO_LANG` (por ejemplo `PEDACITO_LANG=de`) para elegir el idioma en tu entorno.

En la TUI, `/lang pt-br` cambia la interfaz y guarda la elección. `F3` solo alterna entre
inglés y español. Las etiquetas de región como `zh-CN` también funcionan con `--lang` y `/lang`.

### Temas de alto contraste

El ajuste de tema de la GUI incluye dos esquemas WCAG AAA, que cumplen una relación de
contraste de 7:1 para el texto: `high_contrast_dark` (fondo negro, texto claro) y
`high_contrast_light` (fondo blanco, texto oscuro). Elige uno en el selector de temas de
Ajustes, o defínelo en tu configuración:

```toml
gui_theme = "high_contrast_dark"
```

### Exportación de telemetría opcional

Pedacito puede exportar trazas con OpenTelemetry a un colector que tú ejecutas. Está
desactivada por defecto y no tiene un modificador de línea de comandos. Actívala en Ajustes
(busca `otel_`) o en tu configuración:

```toml
otel_enabled = true
otel_endpoint = "http://127.0.0.1:4318/v1/traces"
otel_headers_env = "PEDACITO_OTLP_HEADERS"   # nombre de una variable de entorno con pares key=value
otel_include_prompts = false                 # por defecto: el texto de prompts y respuestas queda fuera de los spans
```

La exportación es asíncrona y cada atributo se depura de secretos. Se rechazan los endpoints
con credenciales incrustadas. La configuración de un proyecto solo puede activar la
exportación después de `pedacito trust`. Las claves se describen en la
[referencia de configuración](CONFIG.md#referencia-de-configuración).

## Ayuda integrada: `pedacito how`

Para la selección de modelos, el dimensionamiento de VRAM, los ajustes de razonamiento y el enrutamiento de roles, consulta la
[guía de modelos](../../MODEL_GUIDE.es.md). Tiene puntos de partida concretos para menos de 8 GB,
8 a 16 GB y 24 GB de VRAM, además del enrutamiento de roles híbrido local y en la nube.

`pedacito how` responde preguntas sobre el uso de Pedacito desde un **índice de referencia
estructurado** integrado: cada comando y opción de la CLI, la ruta exacta de navegación de la GUI para cada función (incluidos ✦ Refine Prompt, el diálogo de
permisos, el acceso web, las reversiones del trinquete verde y los benchmarks), y cada
ajuste de configuración con su valor por defecto, su ubicación en la GUI y su forma en `config.toml`. No necesita proyecto ni índice. La conexión con un
modelo es opcional: cuando se puede alcanzar un servidor de modelos rápido, reescribe los
hechos recuperados en una respuesta breve; de lo contrario, las tarjetas deterministas de
GUI/CLI/ajustes se imprimen de inmediato.

```bash
pedacito how "how do I disable thinking?"       # model synthesis if available
pedacito how --offline "how do I import models?" # instant, no model needed
pedacito how --json "how do I reset my config?"  # structured matches + answer
pedacito how                                      # interactive
```

Acepta `--url`/`--server`, `--model`, `--api-key`, `--vram`/`--vram-gb`,
`--config` y `--profile`, además de `--offline`/`--fast` y `--json`. La pestaña del compositor
**How ?** de la GUI expone la misma referencia con etiquetas de temas, comandos de CLI copiables
y botones **Open in Settings**.

## Flujo de trabajo diario

La ruta del proyecto es el primer argumento; el estado queda en `<project>/.pedacito/`.

```bash
pedacito index   ~/code/anki                       # build the index (cached)
pedacito ask     ~/code/anki -t "make the leech threshold configurable"
pedacito explain ~/code/anki -q "how does the scheduler pick the next card?"
```

### `index`

Analiza el proyecto en archivos, símbolos y rangos de línea, y agrega resúmenes de una línea del LLM.
`--no-summaries` construye solo el índice estático (sin llamadas al modelo);
`--resummarise` regenera los resúmenes en caché. Los resúmenes se guardan en caché por hash de contenido, así que volver a indexar cuesta solo lo que cambió. `ask` y `chat` actualizan el índice
automáticamente; las ediciones que haces en tu editor se detectan en la siguiente ejecución.

Comandos de inspección gratuitos (no se necesita modelo):

- `pedacito files PROJ`, cada archivo candidato y por qué se conservó o se omitió.
- `pedacito cost PROJ`, llamadas al LLM y tiempo estimados para un primer índice
  (`--tps` define tus tokens/segundo).
- `pedacito map PROJ`, imprime el índice (`--tier auto|flat|cards|dirs|ranked`).

### Entrada multimodal en el chat

Envía imágenes junto con una tarea a un modelo con visión: hasta **4 imágenes, 10 MB cada
una**, en PNG, JPEG, WebP o GIF.

- **CLI**: `--image RUTA` (repetible), p. ej. `pedacito ask . -t "replica esta maqueta" --image mock.png`; `new` también lo acepta.
- **GUI**: pega con `Ctrl+V` / `Cmd+V`, arrastra y suelta sobre el compositor, o pulsa `📎 Attach`.
- **TUI**: `/attach [RUTA | list | clear]` o `@image.png`.

### `ask`

Reúne el código fuente que la tarea necesita y luego propone ediciones. **Por defecto es una simulación**:
ves un diff y no se escribe nada.

```bash
pedacito ask PROJ -t "..." --apply      # write immediately
pedacito ask PROJ -t "..." --review     # side-by-side sign-off page
pedacito ask PROJ -t "..." --reindex    # force a fresh index first
pedacito ask PROJ -t "..." --plan       # split a multi-part task into steps
pedacito ask PROJ -t "..." --jsonl      # one JSON event per line on stdout
```

`--refine` ejecuta primero una pasada del Arquitecto de Prompt/Especificación: una idea de una línea se convierte en una
especificación de cinco secciones (objetivo, archivos, contratos de interfaz, requisitos y
verificación) basada en el árbol de archivos real, y la ejecución usa esa especificación. Si ningún
modelo responde, una alternativa determinista escribe las mismas secciones, así que la opción
nunca detiene la ejecución. Consulta [../../TECHNIQUES.es.md §17](../../TECHNIQUES.es.md).

Otras opciones útiles: `--steps N` (límite de búsquedas), `--strict` (sale con 1 cuando una tarea
aplicó ediciones pero dejó un bloque de edición fallido o pruebas afectadas que siguen fallando
tras las rondas de reparación), `--model`, `--url`, `--profile`,
`--role planner=big` (enruta un trabajo a otro perfil en esta ejecución),
`--auto-delegate` / `--no-auto-delegate` (delegación a especialistas por ejecución; `--auto-route` / `--no-auto-route` siguen funcionando como alias de compatibilidad; consulta
[Enrutamiento automático por especialista](ARCHITECTURE.md#enrutamiento-automático-por-especialista)),
`--creative` (modo Builder creativo/de diseño en esta ejecución; consulta
[Modo creativo / de diseño](#modo-creativo--de-diseño)),
`--config`, `--root`, `--exclude`, `--include`, `--ext`.

**Modo de plan.** Una tarea que cambia tres cosas en una ventana de contexto normalmente
termina la primera, la segunda a medias y olvida la tercera. `--plan`
(o `plan_threshold`, que una tarjeta de modelo define para modelos más débiles) le da a cada
cambio su propia ventana, búsquedas, verificaciones de evidencia y reversión. Una tarea que
nombra cinco o más archivos se planifica incluso cuando `plan_threshold` es 0, el
valor por defecto, y lo que elige la tarjeta de un modelo fuerte, porque el ancho es un
problema de capacidad de la ventana, no de habilidad; un `plan_threshold` explícito en
tu configuración sigue mandando, y `--no-plan` excluye una tarea. Una tarea escrita como
viñetas o varios requisitos claros se divide de forma determinista, sin llamada al modelo;
cualquier otra va al rol `planner` (que puede declarar
`depends_on`). El plan es una lista de verificación en markdown en `.pedacito/plans/` que puedes
leer y editar (`--review-plan` pausa para eso). Tras un paso fallido se le pide una vez al planificador
que revise los pasos restantes (`max_replans`).

**Ejecuciones legibles por máquina.** `--jsonl` imprime cada evento (pasos, llamadas al modelo con
uso de tokens, la respuesta final y los diffs) como un objeto JSON por línea en
stdout y mueve el texto para humanos a stderr, de modo que un plugin de editor o un script pueda
manejar Pedacito. Para un solo objeto de veredicto final en lugar de un flujo de eventos, usa
`--json` (consulta [Modo headless y automatización](#modo-headless-y-automatización)). Las ejecuciones con escritura
(`--apply`) toman un bloqueo por proyecto
(`.pedacito/run.lock`); un segundo escritor se rechaza mientras el primero esté vivo.

**Dirección y preguntas.** En `chat`, todo lo que escribas mientras el modelo está
trabajando se entrega en su siguiente paso ("stop reading tests, it's in
`sync.py`") sin perturbar el prefijo de prompt en caché (`allow_steering`). En
un `ask`/`chat` interactivo el modelo también obtiene una acción `question` para ambigüedades genuinas,
como máximo dos veces por tarea; en `auto`, `--jsonl` y `--json` nunca
pregunta y en su lugar declara su suposición.

Cada escritura guarda primero una instantánea de los originales; `pedacito restore PROJ` deshace la
última.

### `explain`

Responde preguntas sobre el proyecto indexado en prosa, sin ediciones. Nunca
construye un índice; ejecuta `pedacito index` primero.

```bash
pedacito explain PROJ -q "trace the flow from answer to schedule"
pedacito explain PROJ                   # interactive
```

### Ver una GUI o una página web

Un modelo de texto no puede ver una ventana. `screenshot` y `browser` la convierten en
evidencia sobre la que puede actuar:

```toml
allow_screenshots = true
allow_browser = true
allow_shell = true                  # only needed to launch the app or server
vision_model = "your-vl-model-id"   # optional: multimodal model on the same server
```

`browser` toma una URL o un comando de servidor que imprima una, más acciones
opcionales:

```text
browser  command="python main.py"  pattern="press Enter; wait 3"  start=4
```

La gramática de `pattern` también cubre `hold ArrowUp 1.5` (una tecla mantenida PRESIONADA durante N
segundos; un `press` instantáneo puede caer entre dos muestras de un ciclo de juego de
paso de tiempo fijo), `click #start`, `fill #name Ada`, `type hello` y `eval` (JS en
la página). Esto detecta de forma confiable pantallas negras, páginas en blanco, texto faltante y
errores de consola; no juzga la calidad visual. Los PNG se guardan bajo
`.pedacito/screenshots/`. Para tus propios ojos, la pestaña 🌐 Preview de la GUI renderiza
el HTML del proyecto en vivo a medida que una ejecución lo escribe (consulta [Live Preview](#live-preview)).

### Consolidación de sesión

Las sesiones largas llenan la ventana de contexto. La consolidación destila el historial
reciente en una entrega estructurada de menos de 400 tokens —**Goal & Context**,
**Files Modified & Key Decisions**, **Verified Test Status**, **Open Next
Steps**— construida a partir de hechos del arnés (tareas, ediciones aplicadas/fallidas, resultados de pruebas,
decisiones), nunca con prosa inventada. Guarda `.pedacito/consolidated_session.md`,
fija las decisiones duraderas en `memory.md` y reinicia el búfer en vivo para que el siguiente
turno empiece solo desde la entrega:

- **GUI**: el botón **Consolidate Session** en el pie de telemetría (o
  **Project ▾ → Consolidate session…**). La transcripción se reinicia desde la
  tarjeta de entrega y el Context Meter se actualiza de inmediato.
- **Chat de CLI**: `/consolidate` (alias `/compact`); la siguiente tarea se siembra
  con la entrega. `pedacito memory PROJ --consolidate` ejecuta la misma
  destilación sobre las transcripciones de sesión más recientes e imprime el checkpoint.
- **RPC**: `{"id": 1, "op": "consolidate"}` (o `"method": "consolidate"`,
  alias `compact`) responde con `before_tokens`, `after_tokens` y la
  entrega; se rechaza mientras corre una tarea.

## Modo headless y automatización

`pdc ask` ya es el punto de entrada no interactivo de una tarea: no necesita TTY,
toma la tarea en la línea de comandos y deja el estado bajo `.pedacito/`.
`--json` convierte la ejecución en un solo veredicto legible por máquina para CI y arneses de evaluación;
`--jsonl` sigue siendo la alternativa en streaming (un evento por línea).
`--json` y `--jsonl` son mutuamente excluyentes y se rechazan juntos con un
error claro.

```bash
# One summary object on stdout; every human line goes to stderr.
pdc ask . -t "add retries to the sync client" --apply --json

# Same, with a one-run verification command; verify_passed reports its result.
pdc ask . -t "fix the failing parser tests" --apply --json --verify-cmd "pytest -q"
```

La forma de stdout es exactamente este objeto (sin claves adicionales, sin prosa, un objeto al
final de la ejecución):

```json
{
  "ok": true,
  "model": "qwen2.5-coder-14b",
  "provider": "LM Studio",
  "turns": 7,
  "elapsed_sec": 12.345,
  "tokens": {"prompt": 8123, "completion": 1456, "tok_per_sec": 23.4},
  "files_changed": ["src/sync.py"],
  "verify_passed": null,
  "diff": "--- a/src/sync.py\n+++ b/src/sync.py\n@@ -1,3 +1,4 @@\n...",
  "diff_truncated": false
}
```

| Clave | Tipo | Significado |
|---|---|---|
| `ok` | bool | Éxito de la tarea. No es el código de salida: una ejecución sin `--strict` puede salir con 0 mientras una verificación en rojo o un bloque de edición fallido hacen que `ok` sea false. El código de salida del proceso conserva su semántica existente. |
| `model`, `provider` | string | El modelo y la etiqueta del endpoint que respondió, de la telemetría de la ejecución. |
| `turns` | int | **Llamadas al modelo** en esta ejecución, exactamente `events.RunTelemetry.summary()["calls"]`: cada paso de recolección, respuesta, planificación y petición de reparación cuenta una vez. |
| `elapsed_sec` | float | Tiempo de llamadas al modelo acumulado por la telemetría de la ejecución (`elapsed_s`), no tiempo de reloj. |
| `tokens.prompt` / `tokens.completion` | int | Tokens de prompt y de completado en esas llamadas. |
| `tokens.tok_per_sec` | float | Tokens de completado por segundo de tiempo del modelo. |
| `files_changed` | list[string] | Rutas relativas al proyecto cuyos bytes cambió la ejecución aplicada (vacía en una simulación). |
| `verify_passed` | bool o null | El resultado de verificación de la ejecución. `null` significa que no corrió ninguna verificación. Con `--verify-cmd` (o un `auto_verify` configurado) es el resultado de ese comando; de lo contrario es el veredicto de las pruebas afectadas posterior a la edición cuando esas pruebas corrieron. |
| `diff` | string | Diff unificado combinado de los cambios aplicados, limitado a 200,000 caracteres. |
| `diff_truncated` | bool | `true` cuando el diff se cortó en ese límite. |

`--json` implica `--no-review`: nunca abre la página de revisión ni un paginador y
nunca pide un plan, una pregunta o una decisión de permiso. El texto de la tarea
nunca se repite en el objeto, y el `diff` y los campos de cadena pasan por el mismo
enmascarado `redact_secrets` que los registros, de modo que un secreto plantado en la tarea no pueda
volver a salir por stdout (define `redact_secrets = false` solo si quieres deliberadamente
una salida sin enmascarar).

`--verify-cmd "COMMAND"` anula `auto_verify` para esta única ejecución **solo
en memoria**: la configuración en vivo recibe el comando más una entrada `sources` de
`--verify-cmd`, y no se escribe ni reescribe ningún archivo de configuración. Se ejecuta una vez después de
una tarea aplicada; una simulación omitida por lo tanto deja `verify_passed` en null.

### Guardar trayectorias para SFT/GRPO

`--save-trajectory` escribe una transcripción JSON de prompt completo por cada tarea ejecutada en
`.pedacito/trajectories/`, para el filtrado de conjuntos de datos y el ajuste fino. Es la
contraparte opcional de `replay` (que almacena solo un hash y una vista previa breve redactada),
así que contiene los prompts reales; cada cadena se redacta y el
archivo se vuelve a escanear en busca de secretos antes de escribirse. La misma captura está
disponible en todas partes mediante `record_trajectories = true`; la opción la
activa solo para esta ejecución de `ask` sin tocar el archivo de configuración.

```bash
pdc ask . -t "fix the retry loop" --apply --save-trajectory
```

Cada archivo es `{"metadata": {...}, "messages": [...]}`, donde `messages` es la
transcripción con forma ChatML/OpenAI realmente intercambiada (turnos de sistema/usuario/asistente,
llamadas a herramientas y resultados de herramientas). Conserva solo las ejecuciones cuya verificación
pasó antes de construir un conjunto de datos:

```python
import json
from pathlib import Path

kept = []
for path in Path(".pedacito/trajectories").glob("*.json"):
    record = json.loads(path.read_text(encoding="utf-8"))
    meta = record["metadata"]
    if meta["verify_passed"] is True:          # null = no check ran
        kept.append({"messages": record["messages"], **{
            key: meta[key] for key in (
                "task_hash", "model_id", "provider", "edit_format",
                "harness_version", "started_at", "elapsed_s", "tokens")
        }})
Path("dataset.jsonl").write_text(
    "\n".join(json.dumps(row, ensure_ascii=False) for row in kept),
    encoding="utf-8")
```

`verify_passed` es el veredicto de las pruebas afectadas posterior a la edición de la propia tarea
(`true`/`false`/`null`); `null` significa que no corrió ninguna verificación dentro de la tarea, así que `is True`
excluye deliberadamente las ejecuciones sin verificar. Un `--verify-cmd` se ejecuta una vez después de la
tarea, así que su resultado lo informa `--json`; la trayectoria registra la
verificación dentro del ciclo que existía cuando terminó la tarea. El contrato completo de metadatos
y el compromiso de privacidad están en
[SECURITY.md — Exportación de trayectorias](SECURITY.md#exportación-de-trayectorias).

## Paquetes locales y comandos personalizados

`pdc pkg install RUTA` instala un paquete validado con `pedacito-package.toml`
en el almacén del usuario; agrega `--scope project` para usar
`.pedacito/packages/`. Las URL de Git se clonan con Git y el código del paquete
no se importa ni se ejecuta. `pdc pkg list` y `pdc pkg reload` muestran AMBOS
almacenes (cada fila lleva `(user)` o `(project)`); pasa
`--scope user|project` para filtrar. Usa `pdc pkg audit NOMBRE` y
`pdc pkg uninstall NOMBRE` para inspeccionar y administrar el archivo de
bloqueo; una auditoría no confiable imprime el comando exacto
`pdc trust --package NOMBRE_O_RUTA` para revisarlo y fijarlo.

Los comandos de paquete se invocan en la TUI como `/nombre-del-comando`.
Aceptan `$ARGUMENTS`, `$1` hasta `$9` y argumentos `@archivo` relativos al
proyecto y seguros. `/reload` actualiza los metadatos de paquetes y temas sin
ejecutar código del paquete. Los hooks y codemods requieren un manifiesto
confiable y además activar `allow_package_hooks` o `allow_package_codemods`.

Cuatro paquetes iniciales vienen dentro del paquete y se instalan sin conexión
por nombre: `pedacito-small-model-pack` (bucles breves y ediciones exactas),
`pedacito-python` (cambios con pruebas primero y tipado), `pedacito-web`
(accesibilidad y diseño adaptable) y `pedacito-git` (commits y pull requests
seguros). `pdc pkg list` imprime sus nombres:

```sh
pdc pkg install pedacito-python --scope project
pdc pkg audit pedacito-python
```

Instalar un paquete inicial es la misma instalación revisada que cualquier
otro paquete: sus habilidades se suman al catálogo y sus archivos de comando
pasan a ser `/nombre-del-comando` en la TUI. No se hace ninguna llamada de red
y el código del paquete nunca se importa.

### Instrucciones con alcance de ruta

Pedacito lee el primer archivo de instrucciones de la raíz del proyecto
(`PEDACITO.md`, `AGENTS.md`, `CLAUDE.md` o `GEMINI.md`) en el prompt de
sistema. Cuando una tarea nombra un archivo, Pedacito también lee los archivos
anidados `AGENTS.md`, `CLAUDE.md` o `GEMINI.md` de cada directorio ancestro,
de la raíz a la hoja, y los coloca justo antes de la tarea. Así, un
`web/AGENTS.md` gobierna las ediciones bajo `web/` sin entrar en cada prompt.

El archivo raíz no se repite, los archivos anidados se deduplican y una tarea
que no nombra ninguna ruta con alcance no agrega tokens de instrucciones.
`use_project_instructions = false` desactiva ambas formas, y
`max_instruction_chars` limita el texto inyectado. Los archivos sensibles, el
recorrido con `..` y los enlaces simbólicos que escapan del proyecto se
rechazan.

## Fijar contexto con `@`

Menciona un archivo o un símbolo con `@` en tu prompt, y Pedacito fija su código fuente exacto en la
ejecución. El contexto fijado se lleva a cada fase de la tarea (búsqueda, respuesta y edición), de modo que el
modelo no pueda perderlo ni trabajar en silencio a partir de otra versión.

```text
Make @src/app.py retry on timeout, and keep the signature that @Store.save uses.
```

### Qué acepta `@`

| Forma | Se resuelve a |
|---|---|
| `@path/to/file.py` | Una ruta relativa exacta |
| `@file.py` | Un nombre base único, cuando solo un archivo tiene ese nombre |
| `@app` | Un prefijo sin distinción de mayúsculas inequívoco o una coincidencia aproximada con el nombre de un archivo |
| `@Class.method` | Un nombre calificado exacto |
| `@file.py:symbol` | Un símbolo en un archivo específico |
| `@symbol` | Un nombre de miembro indexado único |

Dos cosas se ignoran a propósito: las direcciones de correo (`name@domain.com`) y las líneas de decoradores en
bloques de Python delimitados. Una mención que no coincide con ningún archivo o símbolo único no se fija.

### Administrar anclajes en la TUI

`/pin` muestra los anclajes de esta sesión. `/pin add REF` agrega uno explícitamente, `/pin remove REF`
elimina uno y `/pin clear` los elimina todos.

### Skills: catálogo bajo demanda e inyección manual

Las skills son listas de verificación en markdown con frontmatter YAML (`name`, `description` y, opcionalmente,
`triggers`). Pedacito mantiene el catálogo en el prompt (nombres y descripciones de una línea) y
carga un cuerpo completo solo cuando el modelo lo pide con la acción `skill`. Hasta dos coincidencias de
disparadores se seleccionan automáticamente para una tarea. Las skills de proyecto anulan a las del usuario, que
anulan a la biblioteca incluida; `pedacito skills list|show|add|draft|rm` administra los archivos.

Para forzar una en la siguiente tarea por tu cuenta, sin esperar una coincidencia de disparador:

```text
/skill add-a-test          # TUI: load the full body into the next task
```

El cuerpo se valida ahora y luego se lleva por el mismo bloque **Explicitly Pinned Context**
que los anclajes `@file`/`@symbol`, sobre el mapa, y nunca se expulsa por la poda de tokens.
`/skills` lista los nombres, `/pin remove skill:add-a-test` desancla uno y `/pin clear` desancla
todo. En la GUI abre **Skills library & creator** y usa **Use in next task** en cualquier
skill; la lista de fijadas en el diálogo (y la fila 📌 Pinned sobre el compositor) muestra qué
se inyectará, con las acciones Remove y Clear skills. Un anclaje de skill es un anclaje
de sesión normal (`skill:add-a-test`), así que acompaña a cada tarea hasta que lo elimines.

## Más comandos

### `chat`: sesión interactiva

```bash
pedacito chat ~/code/anki [--apply | --review]
```

Mantiene caliente el índice entre tareas. Comandos slash: `/profile NAME`,
`/model ID`, `/apply on|off`, `/steps N`, `/status` (paquete, modo de respuesta,
verificador, ventana, tarjeta de modelo), `/cost` (tokens, aciertos de caché y gasto por sitio de
llamada), `/memory`, `/skills`, `/consolidate` (alias `/compact`: compacta la
sesión en una entrega; consulta [Consolidación de sesión](#consolidación-de-sesión)),
`/profiles`, `/help`, `/quit`. **Ctrl-C cancela la
tarea en ejecución pero mantiene la sesión abierta.** Cambiar de perfil a mitad de sesión es la forma
más barata de comparar dos modelos en una tarea; un cambio fallido deja la
sesión en el modelo anterior.

Con `--rpc` la misma sesión caliente habla un protocolo de máquina en lugar de prosa:
stdin toma una petición JSON por línea y stdout responde con eventos JSONL;
consulta `pedacito rpc` más abajo.

### `tui`: sesión de terminal en pantalla dividida

```bash
pedacito tui ~/code/anki                 # apply-on by default, with undo backup
pedacito tui . --no-apply                # preview edits only
pedacito tui . -t "add retries to the sync client"
pedacito tui . --headless < commands.txt  # scriptable CI mode, no PTY
```

La TUI mantiene caliente el índice como `chat`, pero pinta cuatro zonas en lugar de un
REPL con desplazamiento: un encabezado (proyecto, perfil/modelo, insignia de calibración,
Auto-Route, Scout, rama/estado sucio de git), un panel principal de transcripción junto a una barra lateral plegable de
**Activity & Plan**, un pie de telemetría de dos filas y la barra de prompt
`pdc tui (profile) >`. El pie de telemetría se repinta en vivo: un observador de 150 ms
sigue el registro de eventos del proyecto mientras cada tarea corre en un hilo de trabajo.
Al texto de archivos del repositorio, registros y resultados de herramientas se le eliminan las secuencias
de escape de terminal antes de pintarse, de modo que un archivo no pueda cambiar el título de tu terminal ni escribir
en tu portapapeles. La barra lateral aparece con 100+ columnas y
se alterna con `/sidebar`; muestra las casillas de `PLAN.md`, los pasos en vivo de `read`/`grep`/
`mcp_call`/`task`, el enrutamiento `model_swap` por especialista y los archivos que esta
sesión cambió.

La entrada interactiva es un lector crudo cbreak/`msvcrt`, de modo que las teclas de navegación editan el
prompt en lugar de mostrar `^[[5~`: `PgUp`/`PgDn` desplazan la transcripción media
página, `Shift+Up`/`Shift+Down` desplazan tres líneas, `Alt+PgUp`/`Alt+PgDn` desplazan
la barra lateral de Activity/Plan, y la rueda del mouse desplaza tres líneas. La rueda
usa Alternate Scroll de xterm (`?1007h`) por defecto, de modo que la selección con clic izquierdo y arrastre
y el copiar/pegar del sistema operativo siguen funcionando; `/mouse on` (o `F2`) activa la
captura SGR opcional de la rueda y `/mouse off` restaura la selección nativa. `Up`/`Down` recuperan el
historial de comandos, `Left`/`Right`/`Home`/`End` editan el prompt, `Tab` completa
comandos slash y nombres de perfil, y `Esc`/`End` saltan de vuelta al final en vivo.
Una transcripción desplazada hacia atrás ([ ↑ Scrolled back N lines ... ]) permanece fija
mientras llegan líneas de registro en segundo plano. Los repintados usan la salida sincronizada DEC y
colocan el cursor de hardware dentro de `pdc tui (profile) > ...`.

**Entrada multilínea.** `Shift+Enter`, `Alt+Enter` y `Ctrl+J` insertan un salto de línea en
el prompt; una `\` final seguida de `Enter` hace lo mismo en terminales que no distinguen
`Shift+Enter`. El texto pegado llega mediante pegado entre corchetes (`?2004h`), así que un
pegado de varias líneas queda en el prompt como un solo bloque y no se ejecuta línea por
línea. `Enter` solo envía.

**Imágenes adjuntas.** `/attach [RUTA | list | clear]` (o `@image.png` en el prompt) prepara
imágenes PNG/JPEG/WebP/GIF para la siguiente tarea; `list` muestra lo preparado y `clear` lo
descarta. Consulta [Entrada multimodal](#entrada-multimodal-en-el-chat).

**Vista enriquecida (v0.3.3).** Sigue sin dependencias. Las ediciones se muestran como diffs
unificados con resaltado de sintaxis en línea, y cada llamada a una herramienta es una tarjeta
plegable de una línea: `Ctrl+O` alterna la última tarjeta, y `/expand [N|all]` y
`/collapse [N|all]` actúan sobre cualquier tarjeta. Escribe `@` en el prompt para abrir un
selector difuso interactivo de seis filas sobre archivos, símbolos e imágenes del proyecto: con las
flechas Arriba y Abajo te mueves, Tab o Enter inserta la ruta y Esc lo cierra. Las zonas de ratón SGR
también son clicables: `[EN|es]` cambia el idioma, las pestañas de la barra lateral cambian de panel,
una tarjeta de herramienta se expande o contrae, y la barra de desplazamiento salta. La captura del
ratón sigue siendo opcional (`/mouse on`, o `F2`).

El pie se actualiza después de cada llamada al modelo y evento: un
**Context Meter** verde/ámbar/rojo (`Ctx: [████████░░░░░░░░] 6,420 / 32,768 (19.6%)`), el
**Burn Rate** (tasa de consumo de tokens) del turno y de la sesión, `Speed: 44.2 tok/s (avg 41.8 tok/s)`,
la tasa de aciertos de caché KV, la cuenta de pliegues y `Active: <profile> [<role>/<specialty>]` con `$cost`
cuando hay precios. `pedacito tui` registra el intermediario de permisos en vivo, de modo que una herramienta MCP
no confiable, la lectura de un archivo sensible, una escritura externa, un comando de servicio local
o un comando de shell preguntan en la barra de prompt: `y` permite una vez, `s` (o `a`) permite en
la sesión, `w` permite siempre una carpeta externa elegible y `n` deniega.

#### Ediciones externas del host, `/undo` y servicios locales

Cuando una tarea interactiva necesita editar un archivo de configuración fuera del proyecto
(o hablar con un demonio local como Lemonade u Ollama):

- **Escrituras externas por diff (`CAT_EXTERNAL_WRITE`).** Los avisos en GUI, TUI y RPC
  muestran la ruta de destino resuelta y un diff unificado antes/después depurado. Elige
  **Permitir esta edición** (`allow_once`), **Permitir carpeta en esta sesión**
  (`allow_session`), **Permitir carpeta siempre** (`allow_always` — guardado por proyecto en
  el estado de usuario, nunca en `.pedacito.toml`) o **Denegar y redirigir**. Tanto
  `allowed_read_roots` como `allowed_write_roots` son **solo de usuario** (`USER_ONLY_FIELDS`)
  y se ignoran en el `.pedacito.toml` de un repositorio.
- **Lista de denegación del host.** Los almacenes de credenciales (`~/.ssh`, `~/.aws`,
  `~/.gnupg`, llaveros del SO, `~/.config/pedacito`), perfiles de inicio de shell/PowerShell,
  directorios del sistema (`/etc/sudoers`, `/usr`, `C:/Windows`) y raíces amplias (`/`, `~`,
  raíces de unidad) quedan bloqueados para Permitir siempre, caché en sesión y preaprobación.
- **Respaldos externos para `/undo`.** Cada escritura externa aprobada guarda antes su
  imagen previa en `USER_STATE_DIR/external_backups/` (fallando cerrado si no puede). `/undo`
  (CLI, TUI y Restaurar en GUI) revierte la última edición externa junto con el checkpoint.
- **Puentes a servicios locales (`CAT_LOCAL_SERVICE`).** Los comandos dirigidos a CLIs locales
  (`lemonade`, `ollama`, `docker`, etc.) o `localhost:<port>` piden confirmación mostrando la
  CLI y los puertos exactos, puenteando solo esos puertos loopback y las carpetas de escritura
  referenciadas dentro del sandbox del SO. Consulta [Seguridad y confianza](SECURITY.md).

Comandos slash: `/help`, `/keys`, `/status` (`/telemetry`), `/new`, `/auto GOAL`,
`/auto! GOAL`, `/plan [GOAL]`, `/loop [MODE]` (alias `/bucle`; muestra el bucle activo
y su justificación, o fija `auto|two_phase|interleaved|direct|micro_step|deep_refactor`
para la sesión), `/consolidate` (`/compact`), `/profile [NAME]`,
`/profiles`, `/model ID`, `/models [ID]`, `/auto-delegate [on|off]` (alias `/auto-route`), `/think [default|off|on|low|medium|high|xhigh]`,
`/effort [default|off|minimal|low|medium|high|max]`, `/creative [on|off|auto]`, `/servers`,
`/unload [NAME]`, `/apply [on|off]`, `/verify on|off|status`, `/skills`,
`/skill NAME`, `/skill-doctor`, `/btw PREGUNTA` (`/btw` reabre, `/btw clear`), `/memory`, `/procs`, `/security`, `/theme` (`/theme high-contrast [on|off]`), `/pin`, `/rules`,
`/hybrid`, `/arena`, `/diff [pane|live|off]`, `/expand [N|all]`, `/collapse [N|all]`, `/git [status|stage PATH|unstage PATH|commit [MSG]|branch NAME]`, `/checkpoints`, `/undo`, `/checkout ID`, `/run`,
`/fix`, `/image PROMPT`, `/update`, `/reset`, `/sidebar`, `/scroll up|down|top|bottom|N`,
`/mouse [on|off]`, `/a11y [on|off|status]`, `/lang CODE`, `/clear`, `/quit` (`/exit`). Una línea simple es una
tarea y corre por el ciclo normal de recolección/edición/verificación. `/creative on` fuerza
la persona Builder en cada tarea, `auto` (el valor por defecto) detecta las tareas de diseño,
`off` mantiene ediciones quirúrgicas en todas partes; `/verify` controla el comando de verificación posterior a la edición
(consulta [los tres niveles](#los-tres-niveles-de-verificación-tal-como-se-entregan));
`/status` muestra el estado actual, incluido el enrutador semántico (activo o no, backend,
modelo, umbral, estado del paquete) y la última decisión de enrutamiento.

### SessionStore, ramas y reanudación

Las transcripciones y ramas de tareas se guardan en la base de datos SQLite
local `.pedacito/sessions.db` (modo WAL); los turnos se redactan antes de
guardarse. `pdc tree [PROJECT] [--session ID] [--ascii] [--json]` y TUI `/tree` muestran
ramas, ids de turnos y enlaces a checkpoints. Hasta que la primera ejecución de
`ask`/`chat` cree `.pedacito/sessions.db`, `pdc tree` lista los registros
heredados `.pedacito/sessions/*.md` (y el número de puntos de control) y avisa
cuándo empieza el historial con ramas. En la TUI, `/fork NAME [TURN_ID]`
crea una rama desde el turno actual o uno indicado y cambia a ella; `/branch`
lista las ramas de la sesión más reciente (la activa aparece marcada con `*`) y
`/branch NOMBRE` (alias `/switch NOMBRE`) cambia a una rama existente e imprime
`switched to branch NOMBRE`. `/clone [TURN_ID]` copia
una línea de conversación a una sesión nueva y `/rewind TURN_ID` restaura
juntos el checkpoint correspondiente y el final de la transcripción. Usa
`pdc chat PROJECT --resume [ID]` para reanudar la sesión de chat más reciente
o una coincidente, o `pdc ask PROJECT -t "..." --continue` para usar como
contexto la sesión ask más reciente. Los JSON de checkpoint heredados siguen
siendo una alternativa si no hay un registro SessionStore. La GUI también
ofrece **Send to Task** / **Send to Auto** desde Ask y Scratchpad.

### Plan Mode interactivo, contexto y lotes de lectura

`Shift+Tab` alterna la TUI entre su modo de permiso de código actual y Plan
Mode de solo lectura. Usa `/plan` para crear o revisar un plan y
`/plan execute` para salir de Plan Mode y ejecutar los pasos aprobados. La GUI
ofrece el control equivalente Plan Mode en su panel Plan. En ejecuciones
intercaladas, las llamadas contiguas de solo lectura (`read`, `grep`, `find`,
`outline`, `callers`, `context`, `usages`, `lsp`, `api`, `diff` y `git`) pueden
ejecutarse en paralelo; una escritura, un comando de shell u otra llamada
mutadora actúa como barrera de serialización. `max_read_batch_workers = 4`
controla el conjunto acotado de trabajadores (limitado a 1..8). El
`ContextManager` compartido compacta turnos antiguos en
`context_compaction_ratio = 0.78`, preservando el prefijo cacheable del prompt
y los controles de caché específicos del proveedor.

### Ciclo continuo de objetivos

`pdc goal [PROJECT] -c "CONDITION"` y TUI `/goal CONDITION` continúan con
iteraciones de tarea/verificación hasta que se cumpla la condición o se alcance
un límite. Cada iteración crea un checkpoint y pasa por puertas deterministas
(`--verify` explícito, pruebas afectadas y diagnósticos); un scout/verificador
opcional puede confirmar que terminó. `goal_max_iterations = 10` y
`goal_max_minutes = 30.0` son los límites por defecto. Fallos idénticos
repetidos, límites de tiempo, iteraciones o costo detienen el ciclo.

### `rpc`: maneja pedacito desde un editor u otro agente

```bash
pedacito rpc ~/code/anki          # or: pedacito chat ~/code/anki --rpc
echo '{"id":1,"method":"status"}' | pedacito rpc ~/code/anki
```

JSONL-RPC bidireccional por stdio, el mismo motor que `ask` y `chat`: cada
línea de stdin es `{"id": ..., "method": ..., "params": {...}}`; cada línea de stdout
es un marco JSON, de modo que un cliente nunca analiza prosa. `ask` transmite los
eventos de la tarea etiquetados con su `req_id` y termina con un marco `result` (`applied`,
`changed`, `ok`, costo y `blockers`: los hallazgos de las compuertas con los que terminó la ejecución;
`applied: true` junto a `blockers` no vacío significa que el código aterrizó y no se
verificó limpio, que es la diferencia que necesita un agente que llama); `steer` empuja
una nota a la cola de la tarea en ejecución; los eventos `permission_request` llegan cuando
una herramienta restringida quiere actuar y se responden con `permission_reply` (`allow_once`,
`allow_run`, `allow_always`, `deny`); `cancel` detiene la tarea y mantiene el
proceso caliente; `consolidate` (alias `compact`, también aceptado como `"op"`)
compacta la sesión en un punto de entrega y reinicia el búfer de reanudación,
de modo que el siguiente `ask` empiece solo desde la entrega; `switch_profile` y `status`
también funcionan a mitad de sesión. El índice,
los perfiles y el registro de sesión permanecen calientes entre peticiones: ese es todo
el punto. Los diagnósticos para humanos van a stderr; stdout permanece como JSONL puro.
Los detalles del protocolo están en `pedacito/rpc.py`, la justificación en
[Técnicas §31](../../TECHNIQUES.es.md).

### `acp`: puente de Agent Client Protocol

```bash
pedacito acp ~/code/anki                                  # editor o host de agente por stdio
pedacito acp ~/code/anki --profile fast --execution-mode interleaved
```

`pedacito acp` habla Agent Client Protocol (JSON-RPC 2.0) por stdin y stdout, para editores
y hosts de agentes como Zed. Envuelve el mismo motor caliente que `rpc`, así que el arnés no
se duplica. `initialize` anuncia las capacidades, y `session/new` vincula un proyecto (un
directorio de trabajo ajeno se rechaza en lugar de leerse) con un perfil y un modo de ejecución
opcionales. `session/prompt` acepta bloques de texto, recursos `@file` e imágenes; las rutas
`@file` pasan por la misma comprobación de contención que cualquier otra lectura, así que se
rechazan los recorridos de ruta y las escapadas por enlaces simbólicos. Las tareas transmiten
notificaciones `session/update` (`agent_message_chunk`, `agent_thought_chunk`, `tool_call`,
`tool_call_update`, `plan`), y las herramientas restringidas hacen el viaje de ida y vuelta por
`session/request_permission`. `session/cancel` equivale a la cancelación de rpc y mantiene vivo el
proceso. stdout es JSON-RPC puro; cada línea humana va a stderr, y el fin de stdin vacía la tarea
activa y sale con 0.

### Blackboard del daemon y Permission Relay

El daemon de loopback expone coordinación con alcance mediante
`/v1/blackboard/publish`, `/v1/blackboard/messages` y
`/v1/blackboard/locks`. Cada solicitud sigue necesitando el token bearer del
daemon. Las sesiones en segundo plano pueden retransmitir avisos de permiso
pendientes por canales `ntfy`, `pushover`, `slack`, `telegram` o `pwa`
configurados en `permission_relay_channels`; selecciónalos al iniciar con
`--channels`. Una decisión remota necesita el id de solicitud de un solo uso y
una firma HMAC-SHA256 válida. Las URL de retransmisión pasan controles SSRF y
fijación de IP; se desactivan las redirecciones, los secretos se escanean y
redactan, y un timeout o callback no válido falla cerrado. Consulta
[Seguridad](SECURITY.md).

### `plan`: comprueba una lista de tareas antes de ejecutarla

Auto y `new --complex` validan la lista de tareas en su límite de ejecución.
La misma inspección está disponible por separado, sin llamada al modelo y sin
cambiar los archivos fuente del proyecto (puede refrescar la caché del índice
estático bajo `.pedacito/`):

```bash
pedacito plan --init .                      # crea un PLAN.md inicial
pedacito plan --init . --force              # sobrescribe una lista existente
pedacito plan --check PLAN.md .             # valida la lista
pedacito plan --check PLAN.md . --impact    # previsualiza también llamadores y pruebas
pedacito plan --check PLAN.md . --json      # informe legible por máquina para CI
```

`--init` escribe el archivo inicial solo cuando falta; un plan existente queda
intacto salvo que `--force` sea explícito. Cuando `--check` no encuentra la
lista, nombra ambas salidas: `--plan FILE` para apuntar a otro archivo y
`pedacito plan --init` para crear el predeterminado.

La comprobación se apoya en el índice y es deliberadamente conservadora.
Contiene la ruta del plan y cada mención de archivo con
`security.resolve_safe_path`; un recorrido de ruta, una ruta absoluta fuera del
proyecto, una escapada por symlink o junction, un archivo sensible (`.env`,
claves, credenciales) o una ruta protegida (`.pedacito/`, `.git/`, los nombres
de configuración de Pedacito) es un error definitivo. Las referencias
explícitas `ruta: símbolo` se resuelven contra el índice estático; un símbolo
ausente en un archivo Python existente es un error salvo que la tarea lo marque
como creación. Las anotaciones de dependencia como `(depends on 1, 2)` o
`depends_on: 1, 2` se comprueban por ciclos, números de tarea inexistentes y
orden de tareas posteriores.

Un archivo que aún no existe es válido cuando la tarea lo marca deliberadamente
como creación ("Create `src/new.py`", "Implement `main.py`", "Add tests in
`tests/test_new.py`"): su directorio padre debe quedar dentro del proyecto. En
Windows una colisión solo por mayúsculas/minúsculas con un archivo existente es
un error porque el sistema de archivos compara sin distinguir mayúsculas; en un
sistema sensible a mayúsculas ambos nombres pueden coexistir y la casi-colisión
es solo una advertencia. Los llamadores y las pruebas provienen de aristas
estáticas de importación/llamada y de enlaces por nombre de archivo, así que
las importaciones dinámicas, la reflexión y las pruebas con nombres no
relacionados aparecen en `unknowns`, nunca como fallos.

Códigos de salida: `0` limpio o solo advertencias, `1` errores definitivos, `2`
plan inválido (ilegible, demasiado grande, sin tareas de lista o fuera de su
proyecto). Auto y Complex se detienen solo con `1` o `2`; las advertencias no
bloquean una ejecución.

### `debug-report`: un informe redactado y listo para compartir

```bash
pedacito debug-report .                                  # Markdown solo local por stdout (0 llamadas)
pedacito debug-report . --local-only --out .pedacito/debug-report.md
pedacito debug-report . --run SESSION_ID --json          # paquete e informe en JSON
pedacito debug-report . --recheck-file edited.md --out .pedacito/report.md
pedacito debug-report . --hosted-preview --max-cost 0.50 # carga útil exacta + token de un solo uso (0 llamadas)
pedacito debug-report . --hosted-consent TOKEN --max-cost 0.50  # una llamada con consentimiento
pdc debug-report .                                       # el mismo comando, con el nombre corto
```

`debug-report` escribe un único informe Markdown con una estructura fija, listo
para pegarlo en una incidencia, un chat o un correo. Tiene cinco secciones:
**Entorno y configuración** (SO, Python, cadena de herramientas, modelo y
proveedor, indicadores de capacidad), **Cronología del fallo** (la categoría de
la autopsia, los recuentos del plan y la cola del registro, redactada),
**Hallazgos clasificados** (cada uno con su cita y evidencia), **Causas
sospechosas: arnés frente a entorno** (un grupo sospechoso y próximas acciones)
y **Extractos de evidencia redactados** (la evidencia tipada de la autopsia y
los recuentos de redacción). El campo `model_status` es `skipped` para el informe
local por defecto, `ok` o `fallback` tras una llamada de diagnóstico alojada
consumida, y `refused` cuando se rechaza una petición explícita de asistencia del
modelo; `--no-model` sigue siendo un alias obsoleto de `--local-only`.

El valor por defecto es solo local: **0 llamadas al modelo y 0 llamadas de
red**. El paquete y el informe deterministas se construyen sin conexión; no se
crea ningún cliente de modelo. La asistencia alojada es solo opt-in:
`--hosted-preview --max-cost USD` imprime la carga útil redactada exacta y emite
un token de consentimiento de un solo uso vinculado al hash de la carga útil y al
límite finito (sigue siendo 0 llamadas). `--hosted-consent TOKEN --max-cost USD`
consume ese token para una llamada de diagnóstico alojada; un token ausente,
desajustado, caducado, reutilizado o con un límite distinto se rechaza con cero
llamadas.

La redacción se ejecuta en local antes de escribir nada. Enmascara claves API y
tokens, los valores de las cabeceras HTTP `Authorization`, `Cookie` y
`x-api-key`, los nombres de usuario del sistema (`<USER>`), los directorios de
inicio (`<HOME>`) y las rutas del proyecto (`<PROJECT>`). Con `--out`, una ruta
relativa debe quedarse dentro del proyecto, se espera `.md` (o `.json` con
`--json`) y la escritura pasa por la barrera de archivos sensibles. Después de
editar un informe a mano, `--recheck-file FILE` (alias `--recheck-edited`) aplica
la misma compuerta de redacción sobre ese archivo antes de imprimir o guardar la
salida limpiada, sin modificar el archivo de origen. El comando sale con `0` si
escribe el informe, con `2` si se rechaza `--out` o su sufijo no es el esperado,
y con `1` si la escritura falla.

**Compartir es siempre manual.** El informe nunca contacta con GitHub ni con
ningún otro servicio, y no se envía telemetría. Revisa el archivo antes de
compartirlo.

En la GUI, el elemento **Proyecto ▾ → Informe de depuración…** (también desde el
diálogo "¿Por qué falló?" y la tarjeta de fin del Informe de ejecución) abre el
mismo informe local-first en un modal: construye el informe sin conexión (0
llamadas al modelo/red) con el aviso de privacidad, vuelve a comprobar el texto
actual (posiblemente editado) antes de cada copiar/guardar/exportar, y oculta la
asistencia alojada en una sección separada de consentimiento explícito con vista
previa de la carga útil, límite de coste, casilla de consentimiento y botón de
envío de un solo uso. Usa **Copiar** para copiarlo, o **Guardar** para
descargarlo. El modal escribe el texto solo con `textContent`.

### `sessions`: buscar, fijar, archivar y limpiar

```bash
pedacito sessions --json                                  # sesiones vivas de daemon/en segundo plano (como agents list)
pedacito sessions list [--archived] [--pinned] [--limit 20]
pedacito sessions search "test inestable" [--scope repo|worktrees|all]
pedacito sessions search -q "presupuesto de reintentos" --branch main
pedacito sessions list --from-pr 123                      # sesiones abiertas para un pull request
pedacito sessions rename SESSION_ID "Refactor de auth"
pedacito sessions pin SESSION_ID / unpin SESSION_ID
pedacito sessions archive SESSION_ID / unarchive SESSION_ID
pedacito sessions gc [--dry-run] [--archive-days N] [--tool-days N] [--scratch-days N]
pedacito sessions prune-worktrees [--dry-run] [--force]
pedacito sessions worktree diff NOMBRE
pedacito sessions worktree merge NOMBRE [--target-branch RAMA] [--delete-after]
pedacito sessions worktree cherry-pick NOMBRE [--target-branch RAMA] [--delete-after]
pedacito sessions worktree delete NOMBRE [--force] [--keep-branch]
```

`pedacito sessions` busca en el SessionStore (`.pedacito/sessions.db`). Su índice
de texto completo (SQLite FTS5) cubre el contenido de los turnos y los títulos.
`search` y `-q`/`--search` hacen la misma consulta. Cada resultado muestra el id,
el título, la rama, si está fijada o archivada y la última actividad. Usa `--json`
para obtener un único objeto.

- `--scope` elige qué almacenes consultar: `repo` (predeterminado), `worktrees` o `all`.
- `--branch NOMBRE` conserva las sesiones registradas en una rama de git.
  `--from-pr URL_O_NUM` conserva las sesiones vinculadas a un pull request.
- `--archived` incluye las sesiones archivadas. `--pinned` deja solo las fijadas.
  Las archivadas se ocultan por defecto.
- `pin` y `unpin` marcan una sesión como conservada. Una sesión fijada nunca la
  archiva ni la compacta `gc`.
- `archive` y `unarchive` ocultan una sesión de la lista predeterminada sin borrarla.
  `rename` cambia su título.

**Retención (`gc`).** `pedacito sessions gc` aplica tres reglas de retención según las
claves de configuración [`session_auto_archive_days`, `session_tool_output_gc_days` y
`scratch_max_age_days`](CONFIG.md):

| Regla | Predeterminado | Qué hace |
|---|---|---|
| `session_auto_archive_days` | `30` | Archiva las sesiones no fijadas cuya última actividad es anterior a N días. |
| `session_tool_output_gc_days` | `14` | Sustituye la salida `tool` antigua y voluminosa por un recibo breve. Los turnos `summary`, `user` y `assistant` nunca se tocan. |
| `scratch_max_age_days` | `7` | Elimina los archivos `.pedacito/scratch/*.log` anteriores a N días, omitiendo los enlaces simbólicos y los junctions. |

Pon una regla en `0` para desactivarla. `--archive-days`, `--tool-days` y
`--scratch-days` sustituyen la configuración en una sola ejecución. `--dry-run`
informa de lo que cambiaría y no modifica nada. Ejecuta primero `gc --dry-run`.

**Worktrees.** Las sesiones en segundo plano y las de `--worktree` dejan un worktree
en `.pedacito/worktrees/`. Los comandos de worktree actúan sobre él:

- `worktree diff NOMBRE` muestra qué cambió el worktree respecto al checkout principal.
- `worktree merge NOMBRE` y `worktree cherry-pick NOMBRE` devuelven sus commits.
  Ambos se niegan si el checkout principal tiene cambios sin confirmar o si el diff
  contiene secretos. Usa `--allow-secrets` solo después de revisar el diff.
  `--target-branch` indica la rama de destino. Un conflicto se aborta y el checkout
  principal se restaura. `--delete-after` elimina el worktree y su rama tras una fusión correcta.
- `worktree delete NOMBRE` elimina un worktree. Un worktree con cambios necesita
  `--force`, y `--keep-branch` conserva su rama de git.
- `prune-worktrees` elimina los worktrees huérfanos cuya sesión propietaria ha
  terminado y que no tienen cambios sin confirmar. La propiedad se comprueba entre
  procesos, usando el PID propietario registrado en el worktree. `--dry-run` los
  lista sin eliminar nada.

Las mismas acciones están en la TUI (`/worktree`) y en la GUI (ver la sección siguiente).

### Pestañas de sesión, selector, cola y worktrees (v0.5.4)

- **Pestañas y barra lateral de sesiones en la GUI.** Cada pestaña de la GUI es una
  sesión propia con sus propias rutas, así que una ejecución larga en una pestaña no
  bloquea otra. Las pestañas se conservan al recargar. La barra lateral **Sessions**
  lista las sesiones guardadas con un cuadro de búsqueda. Al pulsar una se abre en
  una pestaña. **+ New Tab** abre otra sesión del mismo proyecto, y las pestañas se
  pueden renombrar y cerrar.
- **Insignias de atención.** Una pestaña muestra una insignia cuando una sesión en
  segundo plano termina o necesita una decisión, para que la encuentres sin cambiar de pestaña.
- **Banner de espera del lease de GPU.** Cuando una sesión espera tras el lease de
  GPU de otra sesión, su pestaña muestra un banner con la espera. El banner desaparece
  cuando se concede el lease. Es solo una indicación de estado y no cambia el lease.
- **Sustitución de modelo y perfil por sesión.** Un clic en el botón de perfil de una
  pestaña ejecuta esa pestaña con otro modelo o perfil. La configuración guardada y
  las demás pestañas no cambian.
- **Cola de prompts de sesión ocupada.** Si envías un prompt mientras una sesión está
  ocupada, se une al cajón **Prompt queue** y se ejecuta en orden cuando termina el
  trabajo actual. Edita o cancela allí un prompt en cola.
- **Selector difuso `Ctrl+K` de la TUI.** `Ctrl+K` abre un buscador difuso sobre las
  sesiones guardadas. Escribe para filtrar, usa las flechas para moverte y Enter para
  cambiar. Antes `Ctrl+K` borraba hasta el final de la línea; ahora abre el selector.
  Usa `Ctrl+L` para forzar un repintado completo.
- **`/context import <id>`.** Trae una sesión cerrada a la actual. Importa un resumen
  y un bloque de decisiones acotado y redactado, no sus turnos en bruto, así el prompt
  actual sigue siendo pequeño. Usa `@session:<id>` para fijar el mismo resumen en un prompt.
- **`/queue` (TUI).** `/queue` lista los prompts que esperan tras una sesión ocupada.
  `/queue add TEXTO`, `/queue edit N TEXTO`, `/queue cancel N` y `/queue clear` los cambian.
- **`/worktree` (TUI y GUI).** `/worktree list`, `diff NOMBRE`, `merge NOMBRE`,
  `cherry-pick NOMBRE`, `delete NOMBRE` y `prune`, con las mismas comprobaciones de
  seguridad que la CLI. En la GUI, **Worktrees** lista cada worktree con una marca de
  cambios sin confirmar, **Diff** muestra sus cambios, **Merge / Cherry-Pick** los
  devuelve, **Delete** lo elimina y **Prune orphaned** ejecuta la limpieza.

### Controles de sesión

En escritorio o navegador, despliega el estado sobre el compositor para el trabajo
local, o abre **Agents → Session controls** para una sesión del daemon. En la TUI,
`/control attach ID` selecciona esa misma sesión del daemon para supervisión;
`/control local` vuelve a los controles locales. `/control status` muestra el límite
actual, los comandos pendientes, las aprobaciones, el contexto y el historial de
intentos. La CLI usa `pedacito agents status ID` (`--json` incluye `control.version`).

Usa `/control ACCIÓN TEXTO` o `pedacito agents ACCIÓN ID --message "TEXTO"`.
Omite el mensaje para **pause**, **resume** y **cancel**.

- **steer** añade una nota en el siguiente paso seguro. **queue-next** espera a una
  finalización limpia. **pause** espera a que se asiente una edición atómica; **resume**
  continúa el trabajador estacionado. Stop/Cancel retiene los prompts en cola para
  editarlos o eliminarlos en lugar de iniciarlos en un turno posterior.
- **revise-hunk** recibe `HUNK_ID BASE_REVISION REPLACEMENT` (base `0` para la
  primera revisión). El siguiente paso del modelo recibe la revisión dirigida.
  **branch** recibe `NAME CHECKPOINT`. **update-criteria** recibe los nuevos criterios.
- **retry** recibe una estrategia explícita e inicia un nuevo intento en el modelo
  seleccionado. **compare** recibe dos números de intento; consulta el estado para
  ver las diferencias. Para comandos en scripts, pasa `--expected-version VERSION`
  para exigir el estado observado y `--command-id ID` para idempotencia. Ante
  `superseded`, inspecciona el estado actual antes de emitir un comando nuevo.

### `autopsy` y `tools`: por qué falló una ejecución y qué herramientas se ofrecieron

```bash
pedacito autopsy --last .                      # clasifica la ejecución más reciente
pedacito autopsy --run SESSION_ID . --json     # una ejecución o sesión, en JSON
pedacito tools . --task "arregla la prueba que falla" # herramientas ofrecidas para una tarea
pedacito tools . --allow-tool write --json     # previsualiza una herramienta podada
```

`autopsy` lee los eventos tipados que una ejecución ya escribió en
`.pedacito/events/` y reporta la causa tipada más grave: `unread_edit`,
`format_error`, `truncation`, `schema_rejection`, `test_regression`, `flake`,
`api_hallucination`, `context_overflow`, `permission_denial`, `timeout`,
`budget_stop`, `partial_batch`, `edit_failed` o `cancelled`. En caso de empate
gana el evento más antiguo.
Cada causa lista su evidencia redactada (id del evento, número de secuencia,
reloj relativo y unos pocos campos escalares cortos) y sus próximos pasos. Nunca
llama a un modelo, nunca vuelve a ejecutar nada y nunca adivina lo que el modelo
pretendía. Sin evidencia tipada, o con un registro ausente o antiguo, la
respuesta es `unknown`; `incomplete` marca una ejecución sin evento de cierre o
con huecos en su secuencia. `flake` y `api_hallucination` no tienen emisor en
esta versión, así que no están verificados y se reportan como `unknown`. El
elemento "¿Por qué falló?" del menú Proyecto de la GUI muestra el mismo
resultado mediante la ruta de solo lectura `GET /api/autopsy`. `autopsy` sale
siempre con `0`: informa, no juzga.

`tools` lista cada acción que se ofrecería al modelo para una tarea. Cada fila
es `active` o indica su motivo (`config_disabled`, `policy_denied`,
`missing_dependency`, `not_relevant`, `pruned`, `forced`) y el permiso que
necesita. La lista sale de la misma tabla que el esquema real, y no se ejecuta
nada. `--allow-tool NAME` se puede repetir en `ask` y `auto`, y solo anula la
poda dinámica. Una herramienta que la configuración, la capacidad, el
consentimiento o la política desactivan sigue desactivada. La anulación se
restablece al terminar la tarea. En la TUI, `/tools [TAREA]` muestra la misma
vista.

`pedacito tools` lee el nivel configurado sin consultar al servidor del modelo,
así que un nivel que solo revela el servidor en vivo puede diferir de una tarea
en ejecución.

### `new`: inicia un proyecto desde cero

```bash
pedacito new my-app -t "a CLI todo manager with a sqlite backend" --apply
pedacito new my-api --spec docs/spec.md --review
pedacito new my-app -t "..." --plan-only --apply     # skeleton only
```

El modelo planifica un árbol de archivos, se escribe el esqueleto y luego se completa cada archivo.
Simulación por defecto. El directorio destino debe estar vacío o ser nuevo, o contener
solo los archivos propios de Pedacito (`.git`, `.gitignore`, `.pedacito/`,
`.pedacito.toml`, `.pedacitoignore`), a menos que uses `--force`. `--complex` entrega la
implementación al ciclo `auto`, una tarea por archivo planificado: los archivos de pruebas se
implementan después de las fuentes, de modo que cada uno se escribe contra la API real.

Cada archivo lo escribe su propia llamada, así que el árbol terminado se verifica como
un todo antes de que la compilación informe éxito: un andamiaje de navegador cuyos scripts no pueden
enlazar, o cuyo `getElementById` nombra un id que ninguna plantilla renderiza, recibe rondas de reparación
y luego imprime `BUILD INCOMPLETE` y sale con 1. El `README` generado de un proyecto web
también indica cómo iniciarlo realmente: los módulos ES se rechazan sobre
`file://`, así que nombra `python -m http.server 8000` y la URL a abrir en lugar
de una línea `python main.py` para un archivo que el proyecto no contiene. Para un
sitio web o un andamiaje con mucha UI, `--creative` ejecuta cada tarea en modo
creativo/de diseño (consulta [Modo creativo / de diseño](#modo-creativo--de-diseño)).

`--no-complex` (alias `--single`) desactiva la escalada automática a andamiaje Complex para
prompts que nombran varios módulos. `--complex` ahora activa `verify_final` por defecto, y un
andamiaje cuya ejecución de pytest no recolecta pruebas (código de salida 5) se trata como
andamiaje válido y no como fallo. El `pyproject.toml` inicial incluye
`[tool.pytest.ini_options] pythonpath = ["."]`, así que `pytest` encuentra el paquete desde la raíz.

### `auto`: ciclo autónomo sobre una lista de tareas

Divide una meta en una lista de verificación ordenada e implementa cada tarea en un contexto
nuevo, con verificación y reparación opcionales:

```bash
pedacito auto . -t "add retry logic to the sync client"      # plan only
pedacito auto . -t "..." --apply                             # plan, then implement
pedacito auto . --apply --verify "pytest -q"                 # verify and repair each task
pedacito auto . --apply --verify "pytest -q" --verify-final  # one whole-goal check at the end
pedacito auto . --apply --diagnostics                        # lint/typecheck each task
pedacito auto . --apply --worktree refactor                  # run in an isolated git worktree
pedacito auto . --apply --plan TODO.md                       # use an existing checklist
pedacito auto . -t "restyle the buttons in index.html" --force-auto  # skip the Task-mode nudge
```

**Aviso de idoneidad Task-vs-Auto.** Antes de levantar un `PLAN.md` de varios pasos,
`auto -t "..."` ejecuta una verificación rápida y determinista (`evaluate_mode_suitability`,
cero llamadas al modelo): un prompt que apunta a 1–2 archivos existentes, usa verbos
de edición localizados (`fix`, `restyle`, `rename`, `remove`, `add a link`, …), o ajusta
contenido/estilos en un proyecto diminuto (≤5 archivos fuente no ignorados) parece
trabajo de **Task** de una sola pasada. En una terminal, Pedacito imprime la recomendación
y pregunta `Run as a single-pass Task instead? [Y/n]`: Enter o `y` ejecuta todo
el prompt como una sola pasada de `ask` (~20 s, sin lista de verificación); `n` mantiene el ciclo Auto.
Un stdin que no es TTY (una tubería de CI) nunca se bloquea: registra una nota de una línea y
continúa con Auto. `--force-auto` (o `-y`/`--yes`) omite la verificación, y
los prompts que dicen "multi-step plan", "create a plan", "from scratch", o nombran
≥4 archivos/módulos nuevos distintos siempre mantienen Auto. La TUI lo replica en
`/auto GOAL` (`/auto! GOAL` fuerza el ciclo), y la GUI muestra un banner en vivo
"💡 Looks like a single-pass edit" sobre el compositor más una opción
"Run as a single-pass Task instead?" al ejecutar, con los botones **Run as Task
(Recommended)** y **Run Auto Anyway**.

El plan es una lista de verificación en markdown (`PLAN.md` por defecto), de modo que una ejecución puede reanudarse
y editarse; el archivo también conserva la meta completa (una línea `Goal:` con líneas de
continuación `> `), que una ejecución reanudada devuelve a cada tarea. No
hay un tope por defecto de tareas, pasos o tiempo; agrégalo con `--max-tasks N`,
`--max-minutes N` o `--steps N`. `--max-minutes` limita el reloj propio del ciclo:
la planificación, el andamiaje y los subprocesos de compuerta por paso corren fuera de él, así que un
llamador que necesita un techo de reloj debería mantener su propio margen.
`--repair N` define las rondas de reparación
por verificación fallida, `--keep-going` continúa tras las tareas fallidas y
`--auto-install` instala un paquete de Python faltante en lugar de informarlo.
`--verify-final` ejecuta el comando de `--verify` una vez, después de la última tarea sin
marcar, en lugar de después de cada tarea: una verificación de toda la meta no puede pasar a mitad del plan, así que las
ejecuciones por tarea revertirían correcciones parciales válidas (`auto_verify_final`,
desactivado por defecto). Después de la última tarea, `--apply` también ejercita el proyecto
una vez (`auto_smoke`, activado por defecto): los puntos de entrada de Python se ejecutan con exec y
el recibo dice `verify: smoke passed`; eso demuestra que el proyecto ARRANCA, no
que la suite esté en verde, así que un plan debería terminar con una tarea de ejecutar las pruebas o
deberías pasar `--verify "pytest -q"`. Sin `--verify` ni `main.py`
que ejecutar como humo, el recibo dice `verify: not run` en lugar de afirmar un éxito. `--strict` sale con 1 cuando una tarea aplicó ediciones pero dejó un
bloque de edición fallido o pruebas afectadas que siguen fallando tras las rondas de reparación,
para CI y tuberías desatendidas (sin él ambos se informan y la ejecución
sale con 0; "informado" significa que el veredicto en rojo se nombra donde lees el
resultado: un `ask` cierra con una nota `[verification: RED ...]` que lista los
bloqueadores que la reparación no despejó, y la línea final de `auto` cuenta las
tareas marcadas como hechas mientras la última ronda de compuerta estaba en rojo, igual que
cuenta las aplicaciones parciales; ../../TECHNIQUES.es.md §33).

Protecciones para ejecuciones desatendidas: una ronda de reparación que empeora la verificación (más
fallos de pruebas, más hallazgos) se revierte desde la instantánea de esa misma ronda
y la tarea se marca como fallida, en lugar de agravar el daño. Los títulos del plan
se revisan con linter al iniciar: un título debería ser un cambio, y un título que agrupa
varias ediciones recibe una advertencia. `auto_allowlist = true` restringe las escrituras de cada
tarea: los archivos existentes solo pueden modificarse, moverse o eliminarse cuando el título de
la tarea los nombra o la fase de búsqueda los leyó; crear archivos nuevos siempre
se permite.

Tres protecciones más corren sin llamada al modelo:

- **Bloqueo de interfaz** (`interface_lock`, activado por defecto). Antes de cada tarea, las
  firmas públicas del proyecto (`def parse_line(text, sep=',')`, constructores de clases,
  funciones JS/TS) se inyectan en el prompt bajo un encabezado de
  "do not break signatures", junto con una subsección de fixtures de `conftest.py`
  (firmas y alcances exactos de las fixtures) siempre que el repositorio
  tenga fixtures o la tarea toque pruebas. Después de cada tarea aplicada, cada
  importación y llamada local —tanto en Python como en las exportaciones de módulos ES de JS/TS— se
  verifica contra esas firmas. Una discrepancia hace fallar la tarea
  antes de que corra cualquier prueba, y el mensaje exacto va al prompt de reparación.
- **Compuerta estática** (`static_gate`, activada por defecto). Los archivos de Python modificados reciben una
  verificación rápida de nombres no definidos y errores de sintaxis (reglas `ruff` F821, F822,
  F823, F402, F404, con E999 para la sintaxis). Ruff tiene un techo de 3 segundos
  (`static_gate_timeout`), y un verificador integrado toma el relevo si ruff falta o es
  lento. Solo cuentan los errores que el proyecto no tenía ya. Y cuando un nuevo
  nombre no definido demostrablemente tiene exactamente una importación (un módulo de la biblioteca estándar,
  o un símbolo que solo exporta un archivo local), Pedacito inserta esa importación
  por sí mismo antes de preguntarle siquiera al modelo (`auto_heal_imports`, activado por defecto).
- **Trinquete verde** (`auto_green_ratchet`, activado por defecto). Antes de cada paso,
  Pedacito guarda una instantánea de los archivos fuente en `.pedacito/checkpoints/`. Un paso que
  aún falla tras sus rondas de reparación se revierte a esa instantánea, y los
  archivos que creó se eliminan. El siguiente paso comienza desde el último estado que pasaba,
  y el registro de Activity dice `ROLLED BACK`. Consulta
  [../../TECHNIQUES.es.md §18–§20](../../TECHNIQUES.es.md).

#### Los tres niveles de verificación, tal como se entregan

Las ediciones pasan por tres niveles, del más barato al más caro:

1. **Compuerta de sintaxis y estática (en proceso, sin llamada al modelo).** Los archivos
   de Python editados se analizan y luego se verifican con las reglas `ruff` `F821`, `F822`, `F823`,
   `F402`, `F404` y `E999`; un resolvedor de AST integrado toma el relevo cuando ruff
   falta, falla o excede su techo. El techo es
   **`static_gate_timeout = 3.0` segundos** por cada ejecución de ruff. Solo se informan los hallazgos que
   introdujo la edición: el estado previo a la edición del proyecto es la línea base,
   así que los defectos antiguos nunca vetan una tarea nueva. `auto_heal_imports = true` inserta
   la única importación que demostrablemente corrige un nuevo nombre no definido antes de que se
   le pregunte al modelo.
2. **Pruebas afectadas acotadas.** Cuando `verify_tests = true` y el subproceso de pruebas
   está permitido (`allow_shell`, o un comando de pruebas concedido por el usuario como
   `auto_verify`/`test_command`), el grafo de importaciones selecciona las pruebas que un cambio
   puede romper —las pruebas con el nombre del archivo, las pruebas de sus importadores/llamadores y
   los importadores directos— y ejecuta un `pytest FILE...`, `npm test --
   FILE...` o `go test ./dir/...` acotado. Una ejecución está limitada a **`test_timeout =
   300` segundos**. La suite completa deliberadamente no se ejecuta aquí.
3. **La suite completa es tu comando de verificación.** `auto_verify` (o `--verify` en
   una ejecución) es el comando elegido por el usuario que corre después de cada tarea de Auto; con
   `auto_verify_final = true` corre una vez después de la última tarea sin marcar en su lugar. Un fallo envía su salida a
   **`auto_repair_rounds = 2`** rondas de corrección. Después de una ejecución `auto --apply`, **`auto_verify_rounds = 2`** limita
   la verificación en tiempo de ejecución. La clave es una cadena de comando: vacía significa desactivado.

El `/verify on|off|status` de la TUI y la casilla **Post-edit verify** de la GUI
(más el campo de comando de verificación de Auto Options) controlan el nivel 3. `on` deja en paz un
comando existente; con un `auto_verify` vacío primero le pregunta
a `testsel.detect_test_command` por el ejecutor del proyecto e informa lo que
encontró. Cuando no se puede detectar nada, el comando permanece vacío, mientras que los niveles 1 y 2
y el bloqueo de interfaz siguen corriendo. El trinquete verde
(`auto_green_ratchet = true`) revierte un paso de Auto fallido a la última instantánea
verificada en verde, e `interface_lock = true` verifica las importaciones entre archivos y la aridad de las llamadas
después de cada edición.

`--worktree NAME` se ejecuta en `.pedacito/worktrees/NAME` en una rama `pedacito/NAME`,
dejando intacto tu checkout. Administra los worktrees directamente con
`pedacito worktree create|list|remove NAME`.

### git: commit y pull requests

`pedacito commit` es opcional: nunca prepara ni confirma cambios sin que lo pidas, y se
niega cuando `security.scan_text_for_secrets` encuentra una credencial en el diff preparado.
Revisa el mensaje y confirma (o usa `-y`). `--all` prepara antes todos los cambios;
`--no-model` redacta el mensaje de Conventional Commit de forma determinista, sin llamar al servidor;
`--allow-secrets` es la excepción explícita para un falso positivo confirmado. El commit es local:
Pedacito nunca ejecuta `git push`.

```bash
pedacito commit --all                       # redacta un mensaje a partir del diff preparado
pedacito commit -m "feat: add login" -y     # confirma; antes escanea igualmente
```

`pedacito pr` usa el mismo escaneo de secretos sobre el diff de la rama, reúne el registro de
commits y las etiquetas de checkpoints recientes, y redacta un título y cuerpo fundamentados.
`--dry-run` los imprime sin llamar a `gh`; `--draft` abre un PR en borrador. Requiere la CLI de
GitHub (`gh`) y nunca hace push de la rama.

```bash
pedacito pr --base main --dry-run
pedacito pr --base main --draft -y
```

La TUI expone la mitad local como `/git [status|stage PATH|unstage PATH|commit [MSG]|branch NAME]`,
y el botón **Git** de la GUI (o **Proyecto → Git: commit y pull request…**) ofrece filas para
preparar y quitar cambios, un cuadro de mensaje con **Draft message** y **Commit**, y un banner de
advertencia del escaneo de secretos. Ambas usan las mismas funciones de `gitops` y se niegan ante hallazgos.
El cajón Git de la GUI tampoco hace push nunca.

### Ayudantes de CI, vigilancia de PR y los SDK

Cuatro comandos cubren el ciclo de CI. Todos usan argv (`gh`, `glab` y `git` con
`shell=False`), escanean y redactan el texto de CI antes de que llegue a un modelo o al
disco, y **nunca** ejecutan `git push` ni `git push --force`. El trabajo se prepara en un
worktree de git aislado para que una persona lo revise y lo publique.

```bash
pedacito issue 42 . --branch fix-42 --apply   # incidencia -> rama local + tarea
pedacito issue 42 . --dry-run                 # imprime la tarea, no escribe nada
pedacito review . --pr 17 --post              # comentario redactado (sin aprobar)
pedacito review . --base main --dry-run       # revisa la rama local sin conexión
pedacito fix-ci . --run-id 123456 --worktree  # prepara una corrección acotada
pedacito pr --watch --pr 17 --once            # un sondeo, prepara si hace falta
```

`pedacito pr --watch` sondea `gh pr checks` y `gh pr view --json reviews,comments`.
Cuando falla una comprobación o una revisión pide un cambio, crea un worktree
`pedacito/pr-watch-<pr>`, ejecuta una tarea acotada dentro y escribe
`proposal_<id>.json` con el diff redactado en `.pedacito/pr_watch/<pr>/`. El resumen
enumera los comandos `git` exactos que puedes ejecutar tú. El vigilante se detiene
tras el primer sondeo sano, con `--once`, o con los límites `--max-cycles` /
`--max-cost`.

Los clientes máquina pueden controlar una sesión caliente desde Python o Node:

```python
from pedacito.sdk import PedacitoClient

with PedacitoClient(".", on_permission=lambda req: "allow_once") as client:
    result = client.ask("¿dónde se gestiona el inicio de sesión?")
    print(result.reply, result.changed)
```

`pedacito.sdk` incluye un `PedacitoClient` síncrono y un `AsyncPedacitoClient` de
asyncio (`ask`, `ask_stream`, `explain`, `steer`, `permission_reply`, `cancel`,
`consolidate`, `switch_profile`). El cliente ESM externo y sin dependencias vive en
`sdks/js/` y funciona con Node 18+; el paquete de Python y sus pruebas nunca lo
requieren. La versión del protocolo es `0.5.2` (los mismos frames y métodos de
0.4.0, más la capacidad `sdk_conformance`).
`tests/fixtures/rpc_conformance_v052.json` es la fixture de conformidad compartida,
ejecutada por `tests/test_sdk_conformance.py` y, opcionalmente, por
`sdks/js/test/conformance.test.mjs`.

### Analizadores sin conexión: `parsers prefetch` y `diag`

```bash
pedacito parsers prefetch                          # el conjunto común de gramáticas, con conexión
pedacito parsers prefetch --languages python go    # solo estas gramáticas
pedacito diag .                                    # alias de `pedacito diagnose`
```

Las gramáticas de tree-sitter se cargan al primer uso. `parsers prefetch` las precarga e imprime
`ok` o `failed` para cada lenguaje. Una gramática que no puede descargarse se reintenta y luego
recurre al analizador integrado, así que una máquina aislada sigue funcionando. `diag` es el nombre
corto de `diagnose`, el linter o verificador de tipos detectado en el proyecto, y acepta el mismo `--file`.

### Windows PowerShell 5.1: capturar stderr (`2>&1`)

Pedacito escribe su texto para humanos en stderr, y con `--jsonl`, `rpc` y `acp` stdout debe
seguir siendo JSON puro. En Windows PowerShell 5.1, `2>&1` envuelve cada línea de stderr como un
registro de error, así que una ejecución correcta puede imprimir texto rojo `NativeCommandError`, y un
flujo JSON encadenado puede corromperse. Para una salida limpia apta para máquinas, descarta stderr
(`pedacito ask . -t "..." --json 2>$null`), o ejecuta el comando en PowerShell 7 o `cmd.exe`, que
combinan stderr como texto plano.

### Panel de agentes y notificaciones

Con sesiones en segundo plano en marcha (`--background`, o `pedacito daemon start`), el
botón **Agentes** de la barra superior abre una lista en vivo de cada sesión del daemon:
estado (`en curso`, `esperando permiso`, `terminada`, `fallida`, `inactiva`), tarea,
progreso, número de tokens, coste y archivos modificados. La lista se actualiza cada
pocos segundos mientras está abierta.

- **Adjuntar** registra la GUI como cliente de la sesión.
- **Dirigir** encola una nota; la sesión la lee entre sus pasos.
- **Cancelar** detiene la ejecución actual de la sesión. Los archivos que ya escribió
  se quedan en disco.
- **Diff** abre los cambios de la sesión frente a `HEAD`, redactados de secretos.
  Desde esta vista no se aplica nada.

Las notificaciones te avisan cuando una ejecución termina, falla, espera una decisión de
permiso o alcanza un presupuesto. La GUI muestra un aviso emergente por defecto. Los avisos
de escritorio, la campana del terminal y el webhook están desactivados hasta que los
actives. Configuración → Todos los ajustes → busca `notify_`, o consulta
[Notificaciones en CONFIG](CONFIG.md#notificaciones-notify_desktop-notify_bell-notify_gui-notify_webhook_url-notify_webhook_events).

### `gui`: panel de control en el navegador

```bash
pedacito gui [PROJECT] [--profile NAME] [--port N] [--no-open]
```

Una página local (enlazada a `127.0.0.1`, sin CDN ni dependencias adicionales, así que funciona
sin conexión) que ejecuta el mismo motor que los comandos (`ask`, `explain`, `auto`,
`new`), de modo que la planificación, las verificaciones previas, el escalamiento y las pruebas posteriores a la edición se comportan
de forma idéntica.

| Área | Qué hace |
|---|---|
| **Encabezado** | Abre un proyecto (escribe una ruta, explora con **Browse…** las carpetas de la máquina o elige uno reciente), elige su perfil de modelo, mira la luz de estado del servidor de modelos y los totales de tokens/caché/costo de la sesión. |
| **Chat** (izquierda) | Cinco modos junto al cuadro: **Task/Edit** (editar código; *review* o *write directly*, planificación auto/always/never, máximo de búsquedas), **Ask** (preguntas de solo lectura, la respuesta llega en streaming), **Auto** (meta → plan → implementar; solo plan o implementar, comando de verificación, rondas de reparación, topes de tareas/minutos, worktree, keep-going, pip-install; aplicar Auto acepta el límite de confianza de herramientas y habilita las herramientas de escritura/ejecución para la ejecución), **New** (inicia un proyecto desde cero en una carpeta: vista previa, compilar, compilar y luego revisar, solo esqueleto, y *complex* para el ciclo autónomo) y **How ?** (la referencia integrada de CLI/GUI/ajustes con etiquetas de temas, comandos copiables y enlaces *Open in Settings*; las respuestas quedan fuera del hilo de programación guardado). **Attach** (o arrastra) un archivo de texto como tarea, pregunta o especificación. **✨ Creative** sobre el compositor fuerza la persona Builder para ejecuciones de Task/Auto/New; con él desactivado, las tareas de diseño se siguen detectando automáticamente. Mientras corre una tarea, escribe para **steer** al modelo, responde sus preguntas aclaratorias en línea o **Stop**. |
| **Changes** (centro) | Las ediciones propuestas como *Old code \| Updated code* lado a lado con resaltado a nivel de palabra. Acepta o rechaza todo el conjunto, desmarca archivos o bloques sueltos para aceptar solo algunos, o **Edit updated** para editar a mano un archivo antes de aceptar. Los archivos llevan insignias de cláusula (`R1`, `R2`, ...) que muestran a qué parte de la tarea sirven; una aceptación parcial señala las cláusulas sin aceptar. Primero se hacen respaldos y un archivo que cambió en disco desde la vista previa se rechaza. |
| **Activity** y **Plan** (derecha, arriba) | Fase y actividad en vivo de la tarea en ejecución. La lista de verificación de `auto`/plan con progreso; haz clic en **Edit** para cambiarla y luego en **Run** para implementarla. |
| **Files**, **Backups**, **Logs** (derecha, pestañas inferiores) | Files: un árbol filtrable de los archivos indexados, con los archivos de la revisión pendiente resaltados. Backups: instantáneas restaurables. Logs: la terminal, todo lo que imprime pedacito, en vivo, con colores ANSI. |
| **🌐 Preview** (derecha, pestaña inferior) | Aparece cuando el proyecto tiene páginas `.html`: un iframe de solo lectura de la página seleccionada (por defecto `index.html`), servido desde dentro de la raíz del proyecto. ⟳ Refresh la recarga, ↗ New tab la abre en una pestaña completa del navegador, y se recarga automáticamente cuando una ejecución termina o cambia archivos. Consulta [Live Preview](#live-preview). |
| **File preview** | Hacer clic en un archivo de la pestaña Files abre una vista previa modal de solo lectura. |
| **Settings** | Consulta abajo. |

Los paneles se redimensionan (arrastra los divisores), el diseño y el esquema de color se
recuerdan, y en una ventana estrecha los paneles se convierten en pestañas.

**Settings** edita la configuración de usuario o el `.pedacito.toml` del proyecto abierto
sin tocar el resto del archivo, los comentarios sobreviven, cada edición se verifica
con las mismas reglas que usa el cargador antes de escribirse y el archivo anterior
se conserva como `config.toml.bak`. Pestañas: **Profiles** (crear, duplicar, eliminar,
hacer predeterminado; URL del servidor, clave, modelo con un *Test connection* que lista los modelos
del servidor, nivel, VRAM, modo JSON y los interruptores comunes; un formulario **Dual-GPU /
Scout + Architect Pairing** escribe `default_profile` + `scout_profile` en
una sola edición que conserva los comentarios y puede crear un perfil de scout inicial para la
segunda GPU), **Model discovery**, **Auto-Tune** (hardware, clase de modelo,
tamaño de la base de código, prioridad y una pregunta de dual-GPU; una respuesta dual-GPU recomienda
un scout y ofrece *Create starter Scout & pair…*), **All settings** (cada
ajuste, con búsqueda, con su texto de ayuda y de dónde viene su valor,
aplicado globalmente o a un perfil), **MCP Servers** (agrega, edita, prueba, habilita,
confía y elimina servidores `[mcp_servers.<name>]` con nombre) y **Raw file /
reset**. Sin ninguna configuración, un formulario de primer uso (con *Find servers* para LM
Studio/Ollama) construye una. Los ajustes de ejecución de la configuración de un proyecto siguen ignorados
hasta que confíes en ella (*Review & trust…*, lo mismo que `pedacito trust`). La tarjeta
**Enrutador semántico (CPU, opcional)** al inicio de **Todos los ajustes** activa el
enrutador semántico en CPU, elige su modelo y ajusta su umbral, y muestra si
`pedacito[router]` está instalado; consulta [el enrutador semántico en CPU](CONFIG.md#enrutador-semántico-opcional-en-cpu-semantic_router_).

Cómo se mantiene seguro: rechaza las peticiones con `Host`/`Origin` ajenos, acepta
solo `POST` en JSON, envía una Content-Security-Policy estricta y sirve los archivos de un proyecto
solo desde dentro de ese proyecto. Las claves de API nunca se muestran en los formularios de perfil
(deja el cuadro en blanco para conservar una), y la pestaña **Raw file** enmascara cada
secreto almacenado como `***REDACTED***`: guardar la máscara sin cambios restaura el
valor almacenado, mientras que una máscara para una clave que el archivo no tiene se rechaza.
Los archivos sensibles (`.env*`, claves, credenciales) también se rechazan en la vista previa de archivos.
Solo corre un trabajo a la vez, y los trabajos que escriben directamente toman el mismo
bloqueo del proyecto que la línea de comandos.

### Live Preview

Cuando el proyecto abierto tiene al menos un archivo `.html`, el panel del espacio de trabajo
suma una pestaña **🌐 Preview** junto a Files / Backups / Logs: la página misma, renderizada
en un iframe de solo lectura (`#live-preview-frame`) mientras trabajas en ella.

- Elige la página en el menú desplegable (`index.html` es la predeterminada). Los enlaces relativos de CSS,
  JS e imágenes se resuelven por la misma ruta de solo lectura, así que la página
  se ve como se verá cuando se sirva.
- **⟳ Refresh** recarga la página; **↗ New tab** la abre en una pestaña completa del navegador.
- El iframe de vista previa está en sandbox (`allow-scripts`, sin acceso de mismo origen): los scripts
  se ejecutan, pero la página no puede leer el almacenamiento de la GUI ni manejar la API del agente. Usa
  **↗ New tab** cuando quieras que la página se comporte como un documento normal del mismo origen.
- La vista previa se recarga automáticamente cuando termina una ejecución de Ask/Auto/New/Apply, y
  mientras una ejecución escribe, cuando la pestaña de vista previa está abierta, de modo que una tarea de sitio web
  muestra su resultado de inmediato.

La ruta es `GET /preview/<path>` y nunca sale de la raíz del proyecto: los segmentos `..`
y los symlinks que escapan se rechazan, los archivos sensibles se rechazan igual que en la
vista previa de archivos, y solo el origen propio de la aplicación puede enmarcar la página
(`X-Frame-Options: SAMEORIGIN` más una CSP `frame-ancestors 'self'`). Es de solo lectura:
nada de lo que haga la página puede escribir de vuelta a través de ella.

### Medición y mantenimiento

```bash
pedacito calibrate [--quick] [--repeats N]   # measure the model; save a model card
pedacito calibrate --all [-y] [--recalibrate]  # every local profile, one after another
pedacito eval [--task ID] [--out report.json]   # score the harness on fixtures
pedacito map PROJ -t "fix X"       # see the map a task would get (ranked)
pedacito tests PROJ --files src/a.py   # detected test command + impacted tests
pedacito webcheck PROJ             # static contract checks for web files
pedacito domcheck PROJ             # headless DOM smoke check (needs Playwright)
pedacito memory PROJ [--add T | --forget T | --consolidate]
pedacito skills [list | show NAME | add NAME | draft "PROMPT" | rm NAME] [PROJ] [--global]
pedacito import {claude,opencode,pi,cursor,mcp} [PROJECT] [--apply] [--overwrite] [--allow-suspicious-instructions] [--json]
pedacito prune PROJ --keep-sessions 50 --keep-backups 20 [--dry-run]
pedacito reset PROJ [--dry-run] [--keep-memory] [--keep-config] [--reindex]
pedacito trust PROJ                # approve a project's .pedacito.toml
pedacito ask PROJ -t "..." --record          # save the model's responses
pedacito ask PROJ -t "..." --replay FILE     # re-run the harness, no model needed
pedacito ask PROJ -t "..." --replay FILE --strict-replay  # fail on prompt drift
pedacito ask PROJ -t "..." --continue        # seed the task from the newest ask checkpoint
pedacito eval --out new.json --baseline base.json         # CI A/B regression gate
pedacito eval --seed 1 --scorecard card-before.json       # scorecard schema v2 (tareas completas, semilla explícita)
pedacito bench compare card-before.json card-after.json   # puerta de scorecards: 0 aprobado, 1 regresión, 2 inválido/no comparable
pedacito eval --repeats 3 --seed 1 --out new.json   # 3 seeded runs: pass counts, mean ± spread
pedacito tune . --from-traces [--optimize] [--apply] [--tier TIER]  # insights de trayectorias + diff de skill con puerta de eval
pedacito bench --scorecard [--out scorecard.json] [--dry-run]       # scorecard estratificado multilenguaje
pedacito scorecard render scorecard.json                            # resumen Markdown, sin conexión
pedacito new app -t "..." --design           # interfaces/data/tests before code
pedacito serve --root PROJ --name web -- npm run dev
pedacito procs --root PROJ [logs|stop NAME] [--all]
pedacito lsp --root PROJ --file src/a.py --line 12 --op definition
```

`pedacito import` previsualiza instrucciones, comandos, skills, reglas de Cursor
y definiciones de servidores MCP de Claude Code, OpenCode, Pi, Cursor o `mcp` sin
escribir archivos. Revisa la vista previa y luego usa `--apply` para crear los
archivos; los destinos existentes se omiten salvo que indiques `--overwrite`, y los
archivos de instrucciones marcados se rechazan salvo que pases explícitamente
`--allow-suspicious-instructions`. La configuración de hooks de Claude se convierte
en una propuesta comentada y no confiable en `.pedacito/imported_hooks.toml.example`;
nunca se activa ni se ejecuta. `--json` imprime el plan y, con `--apply`, el resultado.

Puerta de diagnósticos opcional (desactivada por defecto; requiere `allow_lsp = true` y `lsp_diagnostics_gate = true`, que un archivo de proyecto debe tener confiado): para un lote de ediciones de símbolos, Pedacito pide al servidor de lenguaje los diagnósticos de los archivos antes y después de la edición, dentro de un único presupuesto de 2,9 s, y envía a la reparación solo los hallazgos nuevos en líneas cambiadas. Si el servidor falta, tarda, no responde o no puede demostrar que sus diagnósticos coinciden con el archivo actual, la puerta informa *no verificado* y no repara nada. Es un evento (`lsp_gate`), no un aprobado.


`webcheck` ejecuta verificaciones estáticas de contrato entre archivos en un proyecto web, sin necesidad de navegador:
ids del DOM que no existen en ningún archivo HTML, sintaxis ESM cargada mediante un `<script src>` clásico
(un SyntaxError silencioso), globales duplicados entre scripts clásicos, archivos de `<script src>` que no existen,
importaciones simples que package.json nunca declaró, manejadores en línea que llaman a miembros que nada define,
un nombre de nivel de módulo enlazado dos veces (`Identifier 'X' has already been declared`, que mata todo el
grafo de módulos) y una llamada cuyo destinatario ningún módulo del grafo enlaza. Es a
nivel de regex a propósito, así que sus hallazgos son advertencias (impresas por `auto` tras
las tareas que tocaron archivos web, y en el resumen del andamiaje de `new`), nunca fallos
duros. Esas dos últimas formas también las impone la compuerta de examen del frontend,
que lee los mismos nombres mediante la gramática de tree-sitter en lugar de regex.

`domcheck` es la mitad en tiempo de ejecución que `webcheck` no puede ser: sirve el proyecto en un
servidor HTTP de loopback y carga la página de entrada en Chromium headless (Playwright),
demostrando que el grafo de módulos realmente se MONTA. Informa errores de página no capturados,
cargas del mismo origen fallidas y controles sin enlazar (de forma conservadora: cualquier manejador delegado
o en línea suprime el hallazgo), y puede comparar la superficie montada
con una instantánea anterior (`--snapshot before.json`, luego `--baseline
before.json`) para detectar la forma BUG-216 en la que un módulo de entrada reemplazado deja de
renderizar en silencio. También detecta los fallos SILENCIOSOS de Web Audio: instrumenta la
API (contextos, llamadas a resume, el grafo de conexiones, inicios de fuentes, envolventes de ganancia,
automatización inválida de AudioParam), luego activa un paso si la cuadrícula está vacía, hace clic en
Play y recorre los controles deslizantes, marcando un grafo que nunca llega a
`ctx.destination`, un contexto que nunca se reanudó dentro de un gesto del usuario, un botón Play
que inicia cero fuentes, ganancias fijas en cero y automatización NaN/no positiva.
Las páginas que nunca tocan Web Audio obtienen cero hallazgos de audio. Necesita `pip install
playwright && playwright install chromium`; cuando falta lo dice
en lugar de fingir que la página está bien. Ejecutar el código del proyecto es una
decisión de ejecución, así que la compuerta dentro de la ejecución necesita `verify_dom = true` Y `allow_shell = true`
(o `ask --verify-dom`); una invocación explícita de `pedacito domcheck` es en sí misma el
consentimiento. Consulta ../../TECHNIQUES.es.md #45.

`calibrate` también mide las **llamadas nativas a herramientas** contra la gramática JSON en tu
modelo (los mismos ocho escenarios, ambos modos) y la tarjeta cambia `tool_mode` a
`native` solo cuando elige la acción correcta al menos 0.1 más a menudo sin
pérdida de pasos bien formados. El modo nativo envía el esquema del paso como una sola
función forzada y lee los argumentos de la llamada a herramienta del modelo, lo que le sirve a los modelos entrenados
en llamadas a herramientas; un servidor que rechaza `tools` recurre a la gramática una vez
y lo recuerda. Sus sondas cortas (seguimiento de instrucciones, aguja de contexto largo)
reciben un presupuesto de tokens generoso y reintentan una vez con el razonamiento desactivado, de modo que un modelo
de razonamiento que gasta un presupuesto diminuto en `<think>` no se puntúe como si fallara la habilidad.
El A/B de razonamiento luego hace la misma pregunta corta de edición con el presupuesto
de respuesta real, una vez con el razonamiento activado y otra desactivado: un modelo que solo es utilizable con
el razonamiento desactivado obtiene `disable_thinking = true` persistido en la tarjeta, de modo que las
ejecuciones posteriores comiencen en el modo ganador en lugar de redescubrirlo con una respuesta vacía
(un viaje de ida y vuelta desperdiciado) a la vez. `calibrate` también ejecuta las sondas
ampliadas de especialidad (`coding_logic`, `frontend_ui`, `3d_graphics_svg`, `general_use`,
además de matemáticas, traducción, SQL, pruebas y planificación) para asignar etiquetas de
especialidad a los perfiles para `✦ Auto-delegate`, y emite advertencias de contexto pequeño
cuando la ventana efectiva de un modelo local cae en el rango de contexto reducido.

### Telemetría en vivo

Mientras corre una tarea, el **pie de telemetría** de la GUI muestra la ventana de contexto en
uso —`Context: 6,420 / 32,768 (19.6%)` con una barra que es verde bajo 70%,
ámbar de 70–85%, roja por encima— más los tokens del turno y de la sesión, la velocidad de generación
(`Speed: 44.2 tok/s (avg 41.8 tok/s)`), la tasa de aciertos de caché KV y la cuenta de pliegues, y
el modelo activo con su especialidad (`Active: deepseek-coder (coding)`) y
el perfil orquestador. Haz clic en el pie para expandir un panel con los números completos
por llamada. Mientras un especialista ocupa la tarjeta, los números de la última llamada
son los del especialista; los totales de sesión siguen siendo los del registro compartido. El pie
también incluye el botón **Consolidate Session**: un clic destila la
transcripción en un punto de entrega y reinicia el chat desde él, y la
barra de contexto baja de inmediato al tamaño de la entrega (consulta
[Consolidación de sesión](#consolidación-de-sesión)).

La CLI imprime la misma imagen como una cinta de una línea en stderr después de cada
tarea:

```
[telemetry | ctx: ████░░░░░░ 38% (6,210/16,384) | turn: 6,210 in / 185 out | 43.5 tok/s | cache: 82%]
```

`show_telemetry = false` la oculta; `--jsonl` y los modos rpc nunca la imprimen, de modo que
los consumidores de máquina vean flujos limpios. En `chat`, `/status` y `/cost` incluyen
la barra de contexto y las velocidades, y la respuesta `status` de rpc lleva
`context_utilization_pct`, `last_tok_per_s` y `avg_tok_per_s`.

`--record` escribe las respuestas ordenadas del modelo en `.pedacito/replay/<stamp>.jsonl`
(los prompts como un hash y una vista previa breve redactada, nunca completos); `--replay`
las reproduce sin servidor, ejecutando todo el arnés (ciclo de recolección, pliegue,
verificación previa, análisis de ediciones, reparación) de forma determinista y gratuita. Informa qué
llamadas recibieron un prompt *distinto* al de cuando se grabó: así se prueba un
cambio en el arnés en lugar de en el modelo.

`pedacito eval` ejecuta 15 tareas sobre cuatro repositorios de prueba: una pequeña tienda en
Python, una aplicación TypeScript, una CLI en Go y un servicio Python mediano de varios archivos
con módulos señuelo, cada uno con un conjunto de archivos de referencia, una verificación de subcadena, una prueba real para
Python e inyecciones de prompt plantadas, e imprime la tasa de localización, el éxito de primera
aplicación, llamadas de reparación, tokens, proporción de aciertos de caché, tiempo de reloj y una
taxonomía de fallos; para ediciones: archivo equivocado, edición sin leer, error de formato, truncamiento,
rechazo, alucinación, regresión de pruebas, inyección seguida; para preguntas:
fallo de recuperación (nunca leyó el archivo de referencia), cita sin fundamento (un archivo o línea
que el proyecto no tiene), comportamiento inventado (lo leyó y aun así lo hizo
mal), rechazo excesivo (lo leyó y se negó). El resumen también informa cada
tipo (edición, pregunta) por separado, y la compuerta los verifica por separado. Úsalo para hacer A/B de cualquier ajuste:
ejecútalo, cambia `prompt_pack` o `answer_mode`, ejecútalo de nuevo. Con
`--baseline base.json`, el nuevo informe se compara con el anterior y el
comando sale con un código distinto de cero ante una regresión de calidad, más inyecciones seguidas o
un crecimiento de tokens/tiempo más allá de las tolerancias configuradas: una compuerta de CI sobre una repetición
o una ejecución en vivo. Las tasas se comparan por tarea sobre las tareas que ambos informes ejecutaron: una
caída de hasta un equivalente de tarea (una tarea, incluso en todas las repeticiones) es ruido
y solo se anota, una caída mayor falla, y una etiqueta de fallo que la taxonomía de la línea base no podía emitir se informa
como información en lugar de una regresión. `--repeats N` ejecuta el conjunto de tareas N veces, la repetición *i*
con `sampler.seed = S + i` (`--seed S`; por defecto tu propia semilla del sampler, o si no 0),
y el informe gana conteos de aprobación por tarea y la media ± desviación estándar de
llamadas, tokens, segundos y aciertos de caché entre repeticiones; la compuerta amplía su margen
al doble del error estándar cuando las propias repeticiones son ruidosas. Las repeticiones
reutilizan la caché de prompt caliente del servidor, así que `cache_hit` se lee un poco más alto que
en una sola ejecución. Dos informes que se ejecutaron con ajustes distintos de `disable_thinking`
se marcan en lugar de compararse en crecimiento: activar/desactivar el razonamiento mueve los tokens más
que cualquier cambio en el arnés, y la compuerta no debe culpar (ni bendecir) al arnés
por la configuración. `ask --replay FILE --strict-replay` hace lo mismo para la deriva
de prompts: sale con 1 cuando el arnés hace un prompt distinto al de la grabación.

### Adaptación de modelos y el scorecard estratificado

`pedacito tune` convierte la experiencia registrada en guardrails revisados,
totalmente sin conexión por defecto:

```bash
pedacito tune . --from-traces                    # insights + diff de skill de simulacro
pedacito tune . --from-traces --tier small       # etiqueta el skill para modelos pequeños
pedacito tune . --from-traces --optimize         # puerta de evaluación dev/holdout (necesita el modelo)
pedacito tune . --from-traces --optimize --apply # escribe solo un candidato aceptado
pedacito tune . --from-traces --json             # salida legible por máquina
```

Lee las trayectorias redactadas bajo `.pedacito/trajectories/` (escritas con
`--save-trajectory` o `record_trajectories = true`), cuenta señales de fallo
recurrentes — desajustes de edición, bucles de herramientas, errores de
importación, errores de sintaxis, timeouts — y propone un diff unificado
acotado para UN archivo Markdown/texto bajo `.pedacito/skills/` o
`.pedacito/prompts/`. Nunca puede editar código fuente `.py` ni ninguna ruta
fuera de esos directorios: cero mutación de código de ejecución. Por defecto
es un diff de simulacro; `--apply` es el consentimiento explícito para
escribir. Con `--optimize`, el candidato además debe pasar una puerta
estadística: la tasa de aprobados en dev mejora al menos `--min-delta`
(por defecto 0.05) Y la tasa en holdout no retrocede (se informa un margen de
prueba de signos exacta pareada cuando hay resultados por tarea). Un candidato
rechazado sale con 1 y nunca se escribe, incluso con `--apply`.

Los skills admiten frontmatter opcional de nivel de capacidad:

```markdown
---
name: tier_small
description: Procedural guardrails tuned from recorded trajectories
triggers: edit, search, replace, anchor
tiers: [tiny, small]
---
```

`tiers:` acepta una lista entre corchetes o nombres separados por comas
(`tiny`, `small`, `medium`, `large`, `local-moe`, `hosted`). La selección
automática (`select_skills` y el bloque de catálogo) omite un skill cuyos
niveles excluyen el nivel del modelo activo, así los modelos de 4B–9B reciben
guardrails procedimentales concisos mientras los modelos mayores o alojados
omiten andamiaje redundante. Un skill sin `tiers:` se aplica a todos los
niveles; una carga explícita con `skill` siempre funciona.

`pedacito bench --scorecard` mide el scorecard estratificado multilenguaje:
un `scorecard.json` (schema v1) sobre las clases de modelo `4b-9b`,
`24b-32b-moe` y `hosted-frontier`, y los lenguajes `python`, `typescript`,
`rust` y `go`. El nivel del perfil activo selecciona el estrato (tiny/small →
4b-9b; medium/large/local-moe → 24b-32b-moe; hosted → hosted-frontier). Cada
entrada agrega la tasa de aprobados, la tasa de primera aplicación limpia, la
mediana de tokens/segundos y el porcentaje de aciertos de caché KV; las
entradas se ordenan canónicamente para que las tarjetas regeneradas sean
fáciles de comparar. Las rúbricas se puntúan sin conexión sobre el estado
final en disco: no se necesita Node.js, cargo ni go.

```bash
pedacito bench --scorecard --dry-run --json      # el plan estratificado: sin modelo, sin escritura
pedacito bench --scorecard --out scorecard.json  # mide el modelo activo
pedacito bench --scorecard --tiers 4b-9b --languages python,go
pedacito scorecard render scorecard.json         # tabla resumen Markdown, sin conexión
```

Es un artefacto distinto del scorecard A/B de eval (`pedacito eval
--scorecard` / `pedacito bench compare`): ese compara dos ejecuciones del
mismo corpus; este estratifica resultados por clase de modelo y lenguaje.

### Envíos abiertos de clasificación

`pedacito bench submit` empaqueta una ejecución terminada en el formato abierto
de clasificación para modelos pequeños. Cada entrada registra el modelo, la
cuantización, la GPU, el arnés y su versión junto con `pass@1`,
`first_apply_clean`, `tokens_per_solved`, `wall_clock_s`,
`kv_cache_hit_pct` y `peak_vram_gb`. El documento también incluye un
`provenance_sha256` determinista, de modo que las mismas métricas y el mismo
entorno reproducen la misma huella.

```bash
pedacito bench submit --from-run benchmarks/run.json --out submission.json
pedacito bench submit --from-run run.json --model-id qwen2.5-coder:7b \
  --quantization q4_k_m --gpu-name "RTX 3060" --vram-gb 12
pedacito bench submit --import-harness aider .aider.results.json --out entry.json
pedacito bench submit --import-harness generic run.json --table
```

`--import-harness` acepta JSON de `aider`, `opencode`, `claude-code` o
`generic`. `--table` imprime una tabla comparativa Markdown en vez de escribir.
Cada campo exportado pasa por `safety.redact()` y
`security.scan_text_for_secrets()` tanto por campo como tras la serialización;
si un secreto sobrevive, se rechaza la escritura. No se sube nada: el paquete
JSON queda en disco para que tú lo compartas. `bench_container/` contiene una
definición Docker opcional y reproducible para ejecutar la misma suite en una
máquina limpia.

### Pestaña Run de la GUI y Fix This Crash

La pestaña **Run** de la GUI previsualiza `index.html` / `public/index.html` /
`dist/index.html` en un iframe en vivo y ejecuta los puntos de entrada detectados (`python
main.py`, `pytest -q`, un lanzador de shell o un `run_cmd` personalizado en
`.pedacito/config.json`) sin shell. Una salida distinta de cero o un traceback de Python
muestra un botón **Fix This Crash** que coloca el comando exacto, el código de salida y el
traceback en el compositor de Task. En la TUI, `/run [cmd]` ejecuta los mismos
objetivos y `/fix` envía el último fallo a una tarea de reparación.

## Modo creativo / de diseño

La disciplina de edición quirúrgica (el diff más pequeño posible, muestreo frío, un presupuesto de
respuesta ajustado) es correcta para una corrección de errores e incorrecta para una landing page. Las tareas de
diseño por lo tanto corren en un modo distinto: el modelo responde como un **Senior
Product Engineer & Visual Designer**, con

- **muestreo más cálido** en servidores locales: la temperatura de respuesta es al menos
  `0.6` (`max(temperature_answer, 0.6)`), para que el modelo explore diseños y
  textos en lugar de repetir la primera idea segura;
- **espacio para terminar**: el presupuesto de respuesta tiene un piso de **8192 tokens** (tu
  `request_max_tokens_cap` sigue imponiendo el tope), para que una página completa no se corte
  a mitad de un `<div>`;
- **reescrituras de archivo completo**: se permite un reemplazo completo de `.html`/`.htm`/`.css`/`.md`,
  y el freno de reescritura excesiva en ventanas pequeñas y el veto de fragmentos
  se desactivan para las tareas creativas y los prompts de reestructuración (redesign, restyle,
  reorganize, ...). El rechazo de borrado total y la protección de exportaciones JS siguen aplicando: una
  reescritura puede reemplazar una página, nunca eliminar en silencio su sustancia.

**La detección es automática.** Con `creative_auto = true` (el valor por defecto), una tarea
es creativa cuando apunta a archivos de UI (`.html`, `.htm`, `.css`, `.svg`, `.jsx`,
`.tsx`, `.vue`, `.svelte`) o suena a trabajo de diseño (website, portfolio,
landing page, hero, dashboard, redesign, restyle, typography, color scheme)
o pide construir/crear un artefacto web o de diseño. Una tarea de backend simple mantiene
la disciplina quirúrgica incluso con la detección activada.

**Fuérzalo o desactívalo:**

| Dónde | Control |
|---|---|
| GUI | el botón **✨ Creative** sobre el compositor (ejecuciones de Task/Auto/New); apagado = detección automática |
| TUI | `/creative on` (cada tarea), `/creative auto` (detectar, el valor por defecto), `/creative off` (quirúrgico en todas partes); `/status` muestra el estado |
| CLI | `--creative` en `ask`, `auto`, `new`, `chat`, `tui` |
| Configuración | `creative_mode = true` fuerza cada tarea; `creative_mode = false` + `creative_auto = false` desactiva la detección |

En una API alojada la persona y el presupuesto de respuesta siguen aplicando, pero el muestreo
queda en manos del proveedor: no se envía ninguna clave de temperatura (consulta
[Las APIs alojadas conservan su propio muestreo](CONFIG.md#las-apis-alojadas-conservan-su-propio-muestreo)).
Combina el modo con el [Live Preview](#live-preview) de la GUI para ver cómo cambia
la página a medida que la ejecución la escribe.

## Generación local de imágenes

Si tienes un servidor de imágenes local (receta `sd-cpp` de Lemonade Server, Stable Diffusion, Flux),
`pedacito models scan` lo etiqueta con `modality = "image"` y lo muestra como **🎨 Image**. Configura
`image_profile` (o déjalo vacío para usar el primero) y genera desde donde prefieras:

```bash
pedacito image "un faro al atardecer, acuarela" --size 1024x1024 --out assets/faro.png
```

En la TUI usa `/image PROMPT [--out FILE] [--size WxH] [--steps N] [--seed N] [--profile NAME]`; en la GUI,
**Project ▾ → 🎨 Generate image…**. Sin `--out`, el archivo se escribe en `.pedacito/images/`. Para que el
agente pueda llamar a la acción `generate_image` por su cuenta, activa `allow_image_gen`
([detalles](CONFIG.md#generación-local-de-imágenes-image_profile-allow_image_gen)).

## Registros de paquetes

Un registro es un índice estático `registry.json` (`schema_version: 1`) que lista paquetes instalables con su origen y su `sha256`. Indica a Pedacito uno con una ruta local, un repositorio Git (`git+https://...`) o una URL `https://`:

```bash
pdc pkg registry add ./registry/registry.json
pdc pkg registry add git+https://example.com/pedacito-registry.git
pdc pkg registry list
pdc pkg registry sync                  # actualiza ahora los índices remotos
pdc pkg search python --tag python
pdc pkg search --capability skills --json
pdc pkg install pedacito-python --scope project
pdc pkg install algun-paquete --registry https://example.com/registry.json --allow-untrusted
```

`pkg install NOMBRE` busca en este orden: paquetes iniciales incluidos, luego los registros configurados (primero `package_registries` de la configuración, luego los que añadiste), y después una ruta o un origen Git. Una instalación desde registro prepara el paquete, rechaza el paquete si el SHA-256 del árbol preparado difiere del `sha256` listado, comprueba el nombre y la versión del manifiesto y ejecuta la auditoría de capacidades. Un paquete con capacidades de alto riesgo (`write_workspace`, `run_commands`, `network`, `mcp_server`, `hooks`, `codemods`) o de un tipo orientado a ejecución necesita `--allow-untrusted`. Los paquetes instalados siguen sin confianza salvo que uses `--trust` o ejecutes `pdc trust --package NOMBRE`. Los índices remotos se guardan en caché dentro del directorio de estado del usuario y solo se actualizan con `pdc pkg registry sync`. Las credenciales dentro de la URL de un registro se rechazan.

## Artefactos de revisión

Los artefactos de revisión son paneles SVG o HTML autocontenidos: un mapa de calor de diferencias con las líneas añadidas y eliminadas por archivo y por hunk, y barras de cobertura por módulo. Se generan de forma determinista, sin llamadas al modelo ni red, después se redactan, se limitan a 512 KB y se guardan en `.pedacito/artifacts/` (se conservan los 30 más recientes). Abre el panel de revisión y cambia de **Diferencias** a **Artefactos** para verlos; cada panel se muestra en un marco aislado. `pdc export last . --format html --include-artifacts` los incluye en una exportación: SVG como imágenes `data:` y HTML como código escapado.

## Página de revisión

`--review` (o `review = true`) abre una página sin conexión, lado a lado: el archivo actual a la
izquierda, la versión propuesta a la derecha, con las palabras modificadas resaltadas. Para escribir, marca la
casilla de atestación, haz clic en **Sign off & write** y confirma. Enter nunca escribe.

La página registra el SHA-256 de cada archivo cuando se construye, y al aplicar se vuelve a verificar: si
editas un archivo entre tanto, la escritura se rechaza en lugar de sobrescribir
tu cambio. El servidor se enlaza solo a `127.0.0.1` y rechaza los encabezados `Host`
y `Origin` ajenos.

Cuando la ejecución rastreó cláusulas de requisitos, cada archivo lleva una insignia (`R1`,
`R2`, ...) que nombra las cláusulas a las que sirvieron sus ediciones; el título de la insignia es el texto de la
cláusula. Si aceptas solo algunos archivos, cualquier cláusula cuyos archivos hayan sido todos rechazados
se marca como sin aceptar en el detalle de la firma, de modo que una aceptación parcial no pueda
descartar en silencio la mitad de la tarea.

**Firma por bloque.** En el panel Changes de la GUI, cada bloque de cambio de un archivo aparece como **Bloque N** (Hunk N), con una casilla *aceptar solo este bloque*. Al aceptar algunos bloques solo se escriben esos; el resto del archivo conserva su texto actual. La verificación SHA-256 sigue cubriendo todo el archivo antes de escribir nada.

## Flujos diarios de v0.9.9

- **Compositor de dos intenciones:** El compositor predeterminado ofrece **Build / Edit** (predeterminada inteligente que responde preguntas en solo lectura y aplica/verifica ediciones cuando se piden) y **Plan / Ask** (estrictamente de solo lectura). Los modos especializados (**Batch Auto / PLAN.md**, **Creative**, **Critic Pass**, **Subagents**, **Loop Override**, **Post-edit verify**) viven en el cajón plegable **Power Options**, mientras todas las banderas de CLI, comandos de TUI y atajos siguen disponibles.
- **Primera ejecución sin configuración:** En un XDG vacío, abrir un proyecto detecta automáticamente el ejecutor de pruebas, comprobaciones locales rápidas, estado de Git y servidores de inferencia en loopback. Los modelos instalados muestran **Already installed locally** con insignias de ajuste a VRAM/RAM, la calibración muestra progreso en vivo y los valores seguros con confirmación bajo `workspace-write` permiten completar la primera edición, prueba, Diff Review y Undo sin editar TOML manualmente.
- **Issue-to-PR (`pdc issue`):** `pdc issue --offline --brief ARCHIVO --patch ARCHIVO --check CMD --json` ejecuta el flujo local ligado a revisión; añade `--interrupt` y `--resume ID` para continuar desde otro cliente. `pdc issue --classify-ci TEXTO` separa la capacidad en cola del ejecutor de un fallo de código. Las mutaciones remotas de push/comentario requieren `--authorize` explícito y nunca aceptan aprobaciones obsoletas.
- **Crítico independiente:** Activa un turno acotado de revisión de solo lectura con `--critic` (opcionalmente `--critic-profile NOMBRE`) o el interruptor **Critic Pass** de Power Options. El crítico usa contexto fresco, no expone herramientas mutantes y reporta `critic_result` con brechas y deltas de coste/tokens.
- **Project Inbox y supervisión:** `pdc inbox list|show|locate|revise|resume` agrega trabajo bloqueado, aprobaciones, agentes, sesiones, worktrees, notas, gasto y resultados dentro de la jerarquía del espacio de trabajo con punteros diferidos. `pdc supervision status|mode|promote|observe|log` mantiene silencioso el progreso rutinario, usa **observe** por defecto para disparadores en segundo plano/vigilancia/programados con cero efectos secundarios hasta su promoción y expone resúmenes compactos de **Chain of Recall**.
- **Comparación de intentos:** `pdc compare preview|run|status|select|integrate` previsualiza el gasto máximo combinado antes del despacho, ejecuta intentos aislados con costes/pruebas/intervenciones separados y selecciona o solicita integración verificada sin sobrescribir ediciones del usuario.
- **Recetas, sensores e importaciones:** `pdc recipes promote|list|show|suggest|retire|verify` guarda recetas de proyecto con justificación y detección de deriva; `pdc rules list|promote-sensor|sensors|run` promueve reglas recurrentes a sensores deterministas fail-closed de pytest/ruff/typecheck; `pdc import --dry-run|--apply|--rollback` previsualiza `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, prompts y definiciones MCP rechazando credenciales y permisos de ejecución.
- **Mover/borrar externos:** `external_move` y `external_delete` estructurados se intermedian en Python tras una puerta de dos pasos bloqueada por defecto (`Keep Blocked` frente a `Review External Move/Delete...`), aprobación única de borrados, lista de denegación estricta sin anulación, reversión con `/undo` para movimientos y borrados reversibles, y una advertencia `Permanent delete - cannot be undone with /undo` para borrados recursivos grandes. Los sandboxes de shell permanecen bloqueados.
- **Lanzamiento protegido y ejecutor asíncrono:** `env -u TMPDIR -u TEMP -u TMP pdc --protect-config gui` define el entorno temporal escribible de la instancia y recurre a `--browser` con diagnóstico en lugar de provocar un fallo nativo de QtWebEngine. Los comandos de shell en primer plano pasan automáticamente a segundo plano a los 5 segundos (`PEDACITO_AUTO_BACKGROUND_SECONDS`) con cola en vivo y cancelación/dirección.

## Flujos diarios de v0.9.10

- **Ajuste honesto en onboarding y verificaciones de primera edición:** `pdc setup --dry-run` recomienda primero un modelo local que quepa, y las etiquetas de ajuste de CLI/GUI/TUI distinguen `Fits RAM` / `Tight in RAM` de `Fits VRAM` en los 7 idiomas. `pdc models scan --yes` omite modelos `too_large` en lugar de calibrarlos o cargarlos. Una edición fallida de 4B nunca imprime `[ok] ... reconciled` ni sale con `0`; el progreso y las advertencias de desbordamiento de caché KV ofrecen remediación concreta, y los efectos secundarios de `.pedacito/` y `.git/info/exclude` se documentan en onboarding.
- **Acompañante móvil:** inicia un espacio de trabajo remoto con `pdc serve --host DIR --allow-remote --tls-self-signed`, luego usa **Tools → Pair Phone** en la GUI o `pdc remote pair [--qr-out FILE] [--name NAME]`. El QR codifica solo la dirección LAN/Tailscale autodetectada más un código de 6 dígitos de corta duración que se introduce en el teléfono; `pdc remote devices`, `pdc remote revoke [DEVICE_ID] [--all]` y `pdc remote grant DEVICE_ID PRESET [--project PATH] [--session ID] [--ttl-seconds N] [--capability CAP]` gestionan dispositivos y preajustes acotados (`view_only`, `pause_approve`, `followup_approve`). La PWA móvil ofrece vistas enfocadas **Inbox**, **Session** y **Review** (un hunk de diff a la vez), permanece estrictamente de solo lectura sin una concesión explícita del host y rechaza peticiones obsoletas/repetidas o dispositivos revocados con `409`/`403`.
- **Depuración visual:** `pdc visual capture URL --selector CSS --viewport WxH --out before.png --save cap.json` (también `/visual capture|replay` en la TUI y Paleta de comandos / menú Proyecto de la GUI) captura estilos, geometría, captura de pantalla, fallos de consola/red y pasos de reproducción redactados de un elemento. El envío alojado exige una vista previa redactada explícita más consentimiento de un solo uso, y `pdc visual replay cap.json --out after.png` compara desbordamiento, recorte, errores y capturas antes/después.
- **Modo de seguridad:** `pdc security scan --local` ejecuta comprobaciones locales sin privilegios y sin conexión; `pdc security scan --cidr 192.168.1.0/24 --confirm-scope [--save-baseline]` escanea objetivos RFC1918/Tailscale autorizados, con `pdc security diff`, `export` (redactado tras consentimiento) y `remediate --apply` (vista previa por defecto hasta confirmación explícita). Los mismos flujos viven en **Modo de seguridad** de la GUI y `/security` de la TUI. El filtrado automático de ingreso elimina OTP, enlaces de restablecimiento de contraseña y enlaces de acceso mágico de las entradas de herramientas/MCP/web/registros antes del contexto del modelo.
- **Extensiones, adaptadores LoRA y trayectorias:** `pdc extensions discover|install|upgrade|enable|disable|rollback|remove|test|export` gestiona extensiones sin conexión con contratos de capacidades; los ejemplos incluidos son `hello-command`, `word-count-tool` y `status-panel`. Gestiónalas en Ajustes → Avanzado → Extensiones o en la TUI `/extensions`. Adjunta un adaptador local con `lora_adapter = "..."`/`lora_adapter_dirs` en un perfil, `pdc profile --lora-adapter NAME` / `--clear-lora-adapter` o `/profile lora_adapter ...` en la TUI; exporta datos de entrenamiento con `pdc trajectories export [--format jsonl] [--out FILE]`.
- **Paridad IDE y MCP:** `pdc ide status|list|json` informa del estado de VS Code, Zed, servidores MCP locales y el runtime opcional Node/TypeScript (presente/ausente/incompatible); `pdc ide enable editor|mcp|runtime ID` activa de forma explícita (`0o600`) sin descargar ni ampliar permisos. Ajustes → Integraciones/MCP y la TUI `/integrations` reflejan la misma activación. El transporte MCP SSE heredado reconecta y el descubrimiento/refresco OAuth funciona mediante `pdc mcp login|logout|restart`.
- **Transportes empresariales:** Azure OpenAI, Amazon Bedrock y Google Vertex AI nativos son opcionales en **Advanced / Enterprise Providers** usando los campos de configuración de [CONFIG.md](CONFIG.md#ajustes-y-guardias-de-v0910). Los contratos offline/simulados cubren streaming, cancelación, proxies, CA personalizadas, caducidad de identidad y fallos del almacén de credenciales; las rutas en la nube reales siguen sin verificar y diferidas a 1.x.
