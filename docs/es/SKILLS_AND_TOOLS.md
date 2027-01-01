🌐 [English](../SKILLS_AND_TOOLS.md) | **Español**

# Skills y herramientas

Esta guía cubre las formas de ampliar lo que Pedacito sabe y puede hacer: las 19 skills incluidas,
las skills personalizadas, los servidores MCP con nombre, los hooks JSON y la sobrescritura de prompts. Los ajustes viven en
[CONFIG.md](CONFIG.md); el modelo de confianza detrás de ellos está en [SECURITY.md](SECURITY.md).

## Contenido

- [Skills incluidas](#skills-incluidas)
- [Skills personalizadas](#skills-personalizadas)
- [Bloqueo por nivel y recursos](#bloqueo-por-nivel-y-recursos)
- [Servidores MCP con nombre](#servidores-mcp-con-nombre)
- [Importadores drop-in (`pdc import`)](#importadores-drop-in-pdc-import)
- [Recetas MCP seleccionadas (`pdc mcp add`)](#recetas-mcp-seleccionadas-pdc-mcp-add)
- [Plantillas de prompt slash (`.pedacito/commands/*.md`)](#plantillas-de-prompt-slash-pedacitocommandsmd)
- [Exposición de herramientas respaldada por el corredor](#exposición-de-herramientas-respaldada-por-el-corredor)
- [Codemode MCP (`mcp_code`)](#codemode-mcp-mcp_code)
- [Búsqueda web conectable](#búsqueda-web-conectable)
- [Hooks JSON](#hooks-json)
- [Acción de generación de imágenes](#acción-de-generación-de-imágenes)
- [Formatos de recolección y observaciones grandes (v0.3.3)](#formatos-de-recolección-y-observaciones-grandes-v033)
- [Manifiestos de paquete (`pedacito-package.toml`)](#manifiestos-de-paquete-pedacito-packagetoml)
- [Diagnóstico de skills y evaluación de paquetes](#diagnóstico-de-skills-y-evaluación-de-paquetes)
- [Modo creador y el paquete de auditoría de seguridad](#modo-creador-y-el-paquete-de-auditoría-de-seguridad)
- [Sobrescritura de prompts](#sobrescritura-de-prompts)

## Skills incluidas

Las skills son listas de verificación cortas en markdown. El modelo ve un catálogo de una línea y carga un cuerpo solo
cuando lo necesita; las dos mejores coincidencias de disparadores para una tarea también se inyectan de antemano. Las skills
son texto de prompt: nada en una skill se ejecuta jamás. `pedacito skills list` muestra cada skill
con una insignia de alcance (bundled, user o project).

| Skill | Para qué sirve | Disparadores de ejemplo |
|---|---|---|
| `add-a-test` | Agregar una prueba enfocada para una función que no tiene ninguna | test, tests, coverage, untested, pytest |
| `fix-a-failing-test` | Diagnosticar y corregir una prueba que falla | failing test, failed test, test failure, broken test, assertionerror |
| `refactor-safely` | Renombrar o reestructurar código sin romper a los llamadores | refactor, restructure, signature, callers, extract |
| `review-my-diff` | Revisar los cambios actuales sin confirmar en busca de defectos | review, diff, uncommitted, defect, audit |
| `find-dead-code` | Comprobar si un archivo o función no se usa | dead code, unused, unreferenced, orphan |
| `surgical-symbol-edit` | Reemplazar o insertar funciones y métodos en archivos grandes usando empalmes SYMBOL de cero anclas o rangos LINES sin repetir el código antiguo. | symbol, splice, large file, outline, lines range |
| `frontend-dom-audio-debug` | Verificar y corregir interfaces web, contratos de módulos HTML/JS, renderizado en canvas y fallos silenciosos de Web Audio. | dom, getelementbyid, web audio, audiocontext, es module |
| `safe-multi-file-rename` | Renombrar una función, clase, método o variable en todo el proyecto de forma determinista sin ediciones manuales en varios archivos. | rename, multi-file, usages, identifier |
| `fastapi-rest-endpoint` | Agregar o corregir un endpoint REST de FastAPI con validación de Pydantic y pruebas | fastapi, pydantic, apireouter, testclient, endpoint |
| `canvas-svg-2d-3d` | Depurar y construir renderizado y bucles de animación con canvas/SVG/WebGL | canvas, svg, viewbox, webgl, three.js |
| `sqlite-sql-migrations` | Escribir migraciones de esquema de SQLite seguras y consultas SQL correctas | sqlite, sqlite3, sql, schema, migration |
| `async-concurrency-safety` | Corregir condiciones de carrera, interbloqueos y manejo de subprocesos en asyncio/threading | asyncio, async, await, threading, lock |
| `security-ssrf-xss-hardening` | Endurecer el código contra SSRF, XSS, CSRF, inyección y recorrido de rutas | ssrf, xss, csrf, sanitize, path traversal |
| `i18n-localization-catalog` | Externalizar cadenas de la interfaz y mantener sincronizados los catálogos de traducción | i18n, locale, translate, translation, spanish |
| `parser-lexer-state-machine` | Construir lexers, parsers, AST y máquinas de estados que no puedan entrar en bucle | lexer, tokenizer, parser, ast, rpn |
| `performance-memory-profiling` | Encontrar y corregir cuellos de botella, cachés sin límite y fugas de memoria | lru, ttl, cache, evict, complexity |
| `modern-web-design-ui` | Diseñar sitios web modernos, landing pages y páginas de bio/portafolio con CSS de alta factura | website, webpage, landing page, personal site, bio |
| `desktop-gui-and-games` | Construir GUIs de escritorio y juegos 2D que no instalen nada y nunca cuelguen las pruebas headless | calculator, tkinter, pyqt, pyside, gui |
| `safe-git-commit` | Inspeccionar los cambios y preparar un commit seguro que el usuario pueda ejecutar | commit, git, stage, push, message |

Las skills de proyecto anulan a las del usuario, que a su vez anulan a la biblioteca incluida.

## Skills personalizadas

Crea una desde la línea de comandos:

```bash
pedacito skills add NAME --description "..." --triggers "k1,k2" --body "1. ..."   # este proyecto
pedacito skills add NAME --global ...                                              # tu biblioteca de usuario
pedacito skills draft "Idea de skill en palabras sencillas"    # el modelo la redacta para que la revises
pedacito skills list | show NAME | rm NAME
```

Los archivos se guardan como `.pedacito/skills/NAME.md` (proyecto) o en la carpeta `skills/` junto a tu
configuración (usuario), con frontmatter YAML (`name`, `description` y, opcionalmente, `triggers`).

El frontmatter opcional `tiers:` restringe una skill a ciertos niveles de capacidad del modelo
(`tiny`, `small`, `medium`, `large`, `local-moe`, `hosted`), como lista entre corchetes
(`tiers: [tiny, small]`) o nombres separados por comas. La selección automática omite una skill
cuyos niveles excluyen el nivel del modelo activo, así los modelos de 4B–9B reciben guardrails
procedimentales concisos mientras los mayores/alojados omiten andamiaje redundante; una skill sin
`tiers:` se aplica a todos los niveles, y una carga explícita con `skill` funciona
salvo que las compuertas separadas de nivel/recursos siguientes la marquen como `gated`.
`pedacito tune --from-traces --tier TIER` genera una skill etiquetada por nivel a partir de
trayectorias registradas (diff de simulacro por defecto; `--apply` escribe). Consulta
[USAGE.md](USAGE.md#adaptación-de-modelos-y-el-scorecard-estratificado).

En la GUI abre **Proyecto ▾ → Biblioteca y creador de habilidades…**, completa el formulario o presiona
**✦ Auto-Draft from Description**. Para forzar una skill en la siguiente tarea sin esperar una
coincidencia de disparador, usa **Use in next task** en ese diálogo o, en la TUI, `/skill NAME`. Una skill
fijada acompaña a cada tarea como `skill:NAME` hasta que ejecutes `/pin remove skill:NAME` o `/pin clear`.
Detalles: [USAGE.md](USAGE.md#skills-catálogo-bajo-demanda-e-inyección-manual).

## Bloqueo por nivel y recursos

Las skills pueden declarar compuertas deterministas de nivel/recursos en el
frontmatter: `min_tier` (`tier1`, `tier2`, `tier3`), `min_context_tokens`,
`min_vram_gb`, `min_tool_accuracy`, `min_edit_fidelity` y un `gate_reason`
opcional. Las tres bandas generales son Tier 1 (4B–9B / ≤16K de contexto,
guardrails procedimentales compactos), Tier 2 (14B–35B / 32K–64K, skills de
varios archivos/migración/revisión) y Tier 3 (grandes/frontera / >64K,
orquestación de campañas y auditorías de arquitectura). Se puede aportar una
variante compacta con `compact_body` o un bloque `<!-- compact -->` /
`<!-- /compact -->` dentro del cuerpo.

Cada skill se resuelve a un estado de compuerta: `active` (cuerpo completo),
`compact` (la variante compacta en Tier 1 o cuando se piden skills compactas,
salvo que se desactive) o `gated` (excluida del catálogo y la selección con
**cero tokens de prompt**; su cuerpo nunca se inyecta y fijarla/cargarla se
rechaza hasta que se anule la compuerta). El estado y su motivo determinista (por
ejemplo `requires Tier 2 / >=32K ctx`) se muestran en todas partes:
`pedacito skills list` imprime `Active`, `Compact variant`, `Gated (reason)` o
`Active (override)`; la lista `/skills` de la TUI (alias `/habilidades`) muestra
el mismo estado más el motivo sangrado y la pista de override; el navegador
**Skills library & creator** de la GUI muestra insignias equivalentes y su filtro
también coincide con el texto del motivo; `--json` expone `state`, `variant`,
`reason`, `required`, `observed` y `tokens: 0` en filas bloqueadas.

Para anular una compuerta en un perfil, persístela dentro de
`[profiles.<name>]` sin tocar perfiles hermanos:

```bash
pedacito skills override NAME --enable [--profile NAME] [PROJECT]
pedacito skills override NAME --clear  [--profile NAME] [PROJECT]
```

`--enable` registra la skill en la lista `skill_overrides` de ese perfil y
`--clear` la elimina (la clave se borra cuando la lista queda vacía); se usa el
perfil activo si se omite `--profile`. Se exige exactamente uno de `--enable` o
`--clear`, y una skill o perfil desconocido sale con `2`. En la TUI,
`/skills override NAME` (o `/skills override NAME clear`; alias `/habilidades`)
es un override solo de sesión que nunca escribe la configuración; la GUI ofrece
además botones de override solo de sesión y por perfil.

## Servidores MCP con nombre

Declara servidores como tablas `[mcp_servers.<name>]` y el modelo llega a ellos mediante una sola
acción `mcp_call`:

```toml
enable_mcp = true

[mcp_servers.docs]
command = "python"
args = ["-m", "docs_server"]
trusted = false          # true: las llamadas se ejecutan sin preguntar

[mcp_servers.jira]
url = "http://127.0.0.1:8000/mcp"
```

Las herramientas se podan por tarea (como máximo cuatro firmas coincidentes llegan al prompt) y cada llamada
está sujeta a permiso a menos que el servidor sea `trusted`. Los archivos `.pedacito.toml` del proyecto no pueden
definir servidores hasta que ejecutes `pedacito trust`. Adminístralos en **⚙ Settings → MCP Servers** o
revisa la vista podada con `pedacito mcp list`. Referencia completa:
[CONFIG.md](CONFIG.md#servidores-mcp-con-nombre).

Los servidores MCP 2.0 también pueden llevar `scopes`, una tabla `oauth` (`client_id`,
`authorization_url`, `token_url`) para OAuth 2.1 + PKCE con tokens en el llavero, y
`allow_sampling` / `allow_elicitation` (ambos desactivados por defecto). Las `annotations` de
herramienta (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) se convierten
en un `risk_level`; las herramientas destructivas o de mundo abierto siempre preguntan antes.
Cuando un servidor expone más de cuatro herramientas, el catálogo se reemplaza por una única
acción `tool_search` que trae las mejores coincidencias a demanda. Gestiona el ciclo de vida
con `pedacito mcp status|login|logout|restart`, y sirve las herramientas de solo lectura de
Pedacito (`find`, `outline`, `callers`, `context`, `read`) con `pedacito mcp serve --root .`.

## Importadores drop-in (`pdc import`)

`pedacito import` convierte convenciones de agentes de codificación en archivos `.pedacito/`
inertes. Es de solo lectura por defecto y solo escribe con `--apply`, omite archivos existentes
salvo con `--overwrite`, y nunca activa hooks.

```bash
pedacito import claude        # CLAUDE.md, .claude/commands, .claude/skills, hooks de settings.json, MCP
pedacito import opencode      # AGENTS.md, .opencode/commands, .opencode/skills, MCP de opencode.json
pedacito import mcp           # solo servidores MCP de .mcp.json o claude_desktop_config.json
pedacito import pi            # .pi/prompts, .pi/skills, .pi/instructions.md
pedacito import cursor        # .cursor/rules/*.mdc
```

Dos reglas de seguridad se aplican a cada origen. **Borrado de secretos:** los valores env
integrados de MCP cuyo nombre parece un token/clave/secreto (o cuyo valor ya parece un secreto)
se escriben como cadena vacía con un comentario que te dice que los definas en tu entorno, para
que una importación nunca copie una credencial en bruto. **Confianza:** cada tabla de servidor
MCP importada se escribe con `trusted = false`, y los comandos, skills y hooks importados
permanecen inertes hasta que los revises y (para servidores de proyecto) ejecutes
`pedacito trust`. Los archivos de comandos importados van a `.pedacito/commands/` y las skills
importadas a `.pedacito/skills/`. Véase [USAGE.md](USAGE.md) para la superficie completa de
comandos.

## Recetas MCP seleccionadas (`pdc mcp add`)

`pdc mcp add <receta>` escribe una tabla `[mcp_servers.<name>]` lista para revisar desde una
receta seleccionada sin conexión — sin red, sin escribir ningún token:

```bash
pdc mcp add filesystem    # npx @modelcontextprotocol/server-filesystem .
pdc mcp add github        # npx @modelcontextprotocol/server-github (requiere GITHUB_PERSONAL_ACCESS_TOKEN)
pdc mcp add sqlite        # npx @modelcontextprotocol/server-sqlite --db-path ./data.db
pdc mcp add postgres      # npx @modelcontextprotocol/server-postgres (requiere DATABASE_URL)
pdc mcp add playwright    # npx @playwright/mcp@latest
pdc mcp add fetch         # uvx mcp-server-fetch
```

`--project` escribe al `.pedacito.toml` del proyecto en lugar de a la configuración de usuario;
`--force` reemplaza una tabla de servidor existente; `--dry-run` muestra la receta sin
escribir; y `--list-recipes` imprime las seis recetas. Cada servidor añadido queda
`trusted = false`. Las mismas seis recetas se ofrecen en el selector de recetas de
**Settings → MCP Servers** de la GUI. Usa `pdc mcp test <nombre>` (o
`pdc mcp probe <nombre>`) para sondear las herramientas de un servidor configurado, y
`pdc mcp remove <nombre> [--project] [--dry-run]` para eliminar una tabla de servidor.

## Plantillas de prompt slash (`.pedacito/commands/*.md`)

Los prompts slash personalizados viven en `.pedacito/commands/*.md` (o en los recursos
`commands/` de un paquete). El nombre de cada archivo se convierte en un comando slash
descubrible a través del popup `/` en la TUI y del selector de plantillas `/` en el compositor
de la GUI — por ejemplo `.pedacito/commands/review.md` aparece como `/review`. Una plantilla es
Markdown plano, inyectado en el prompt cuando la invocas; es dato inerte, nunca se ejecuta.
`pdc import` llena esta carpeta desde `.claude/commands` y `.opencode/commands`, y el Modo
creador (`pdc create-skill --kind command`) puede crear una nueva.

## Exposición de herramientas respaldada por el corredor

En una sesión interactiva (GUI, TUI o RPC) el corredor de permisos en vivo puede exponer
herramientas que la configuración dejó desactivadas — `run`, `write`/`append`/`move`/`delete`,
`browser` y `screenshot` — para que puedas aprobar una ad hoc. Las ofertas son solo del
corredor: headless, `safe_mode` y `plan` permanecen a prueba de fallos, y una herramienta
ofrecida de este modo sigue pasando por la misma comprobación de destino, diferencia depurada
y cuarentena de contaminación que una configurada. Véase
[SECURITY.md](SECURITY.md#la-escalada-de-capacidades-respaldada-por-el-corredor-permanece-a-prueba-de-fallos).

## Codemode MCP (`mcp_code`)

Codemode es una acción de recopilación opcional (`mcp_codemode = false` por
defecto). Permite que el modelo encadene y filtre varias llamadas a herramientas
MCP en un solo turno, enviando un fragmento corto de Python en lugar de un
`mcp_call` por paso. Actívalo solo cuando tus servidores con nombre ya funcionen
([Servidores MCP con nombre](#servidores-mcp-con-nombre)):

```toml
enable_mcp = true
mcp_codemode = true            # la fase de recopilación ya ofrece la acción mcp_code
mcp_codemode_max_calls = 8     # llamadas a herramientas que puede hacer un fragmento (1..32)
mcp_codemode_timeout = 20      # segundos que puede ejecutarse un fragmento (1..60)
```

Dentro del fragmento, `mcp.call(servidor, herramienta, args=None)` llama a una
herramienta configurada y `mcp.search(consulta, limit=4)` busca herramientas
coincidentes. Ambas devuelven datos simples, así que un fragmento puede recorrer,
filtrar y combinar resultados:

```python
docs = mcp.search("gestor de incidencias", 2)
issues = mcp.call("tracker", "list_open", {"label": "bug"})
result = [i["title"] for i in issues if "crash" in i["title"]]
```

El fragmento se analiza con `ast` y se compara con una lista blanca de tipos de
nodo. Después lo recorre un pequeño intérprete en `pedacito/mcp_codemode.py`, que
nunca llama a `exec`, `eval` ni `compile`. Se rechazan las importaciones, las
definiciones de clase, `with`, `try`, `async`, `yield`, las lambdas, los
decoradores y los nombres de atributo que empiezan por `_`. El sistema de archivos,
la red y los subprocesos no son alcanzables desde un fragmento. Sobre el objeto MCP
solo se pueden llamar `mcp.search` y `mcp.call`, y las funciones y métodos
integrados que puede usar el fragmento forman una lista explícita.

Cada `mcp.call` sigue la misma ruta que `mcp_call`: el intermediario de permisos (un
servidor no confiable pide permiso primero), la comprobación de contaminación, la
redacción del resultado y las comprobaciones de `enable_mcp` y de servidor
configurado. El límite de llamadas por fragmento y el plazo de reloj se aplican
también a cada llamada. Un fragmento que supera un presupuesto se detiene y se
informa. Como la función es opcional, una instalación por defecto nunca carga el
módulo y el prompt de recopilación no cambia. `mcp_codemode`,
`mcp_codemode_max_calls` y `mcp_codemode_timeout` están controlados por confianza:
el `.pedacito.toml` de un proyecto no puede activarlos hasta que ejecutes
`pedacito trust`. El límite de seguridad se describe en
[SECURITY.md](SECURITY.md#frontera-ast-de-mcp-codemode).

## Búsqueda web conectable

`web_search` corre una pila de proveedores conectables (`searxng` por defecto cuando
`searxng_url` está configurado, más `brave`, `tavily`, `exa`, `google`, `deepseek` y una caída
a DuckDuckGo). Cada petición se ancla contra SSRF, los resultados se filtran por
`web_search_allow_domains` / `web_search_deny_domains` y llevan citas numeradas `[1]`…`[N]`.
Consulta [CONFIG.md](CONFIG.md#búsqueda-web-conectable-web_search).

## Hooks JSON

Los hooks ejecutan tu propio argv (nunca un shell) en eventos como `pre_task`, `post_edit`, `pre_run`
o `post_compact`. Un hook recibe un objeto JSON por stdin y puede responder con
`{"decision": "allow" | "deny", "message": "...", "context": "..."}`; un hook `pre_*` también puede
denegar con el código de salida 2. Los hooks a nivel de proyecto solo se ejecutan después de `pedacito trust`.

```toml
hooks = { post_edit = ["ruff format {file}"], pre_edit = ["./scripts/guard.sh"] }
hook_timeout = 10
```

Consulta [CONFIG.md](CONFIG.md#hooks) para ver la lista completa de eventos y el protocolo.

## Acción de generación de imágenes

`generate_image` es una acción opcional del agente: `prompt` (qué dibujar), `size` opcional (como `1024x1024`) y `file`
(un destino relativo al espacio de trabajo; por defecto `.pedacito/images/`). Aparece en la lista de herramientas del modelo solo cuando hay un
perfil de imagen configurado (`image_profile`, o un perfil `modality = "image"` autodetectado) **y** o bien
`allow_image_gen = true` o bien un intermediario de permisos en vivo (GUI/TUI) puede aprobar cada llamada. Sin perfil de imagen, el esquema de
herramientas no cambia. La escritura usa la misma contención del espacio de trabajo y escritura atómica que cualquier otra escritura de archivos.
Consulta [Generación local de imágenes](CONFIG.md#generación-local-de-imágenes-image_profile-allow_image_gen).

## Formatos de recolección y observaciones grandes (v0.3.3)

El bucle de recolección puede pedir cada paso de búsqueda en uno de tres formatos, según `tool_mode`:

- `grammar` (por defecto): un paso JSON, restringido por el servidor cuando `enforce_json_schema` está activo.
- `native`: el propio canal de llamadas a herramientas del modelo.
- `plain`: palabras simples y breves, por ejemplo `read app.py 1 40` o `grep parse_args`. Conviene a modelos
  pequeños que tropiezan con JSON. `calibrate` lo compara A/B con `grammar` y conserva el formato que
  puntúa mejor.

Cualquier observación por encima de `max_observation_tokens` de `run`, `run_test`, `grep`, `diff`, `git_diff`,
`fetch`, `web_search`, `diagnose` o `serve` se vuelca a `.pedacito/scratch/<id>.log`. El modelo recibe el
inicio, el final, el número de líneas y el nombre del archivo. Después puede usar `read` o `grep` sobre
líneas exactas de ese archivo, y solo sobre archivos `*.log` directos bajo `.pedacito/scratch/`. El modelo
nunca puede escribir en ese directorio. Consulta [Seguridad](SECURITY.md#commits-pull-requests-undo-y-archivos-scratch-v033).

## Manifiestos de paquete (`pedacito-package.toml`)

Cada extensión, skill, conjunto de comandos o paquete de modelos distribuible se declara en un
archivo `pedacito-package.toml` en la raíz del paquete:

```toml
schema_version = 1
name = "acme-lint"
version = "1.2.0"
kind = "extension"          # extension | skill | command | model-pack
description = "Reglas de lint de Acme para Pedacito"
capabilities = ["read_workspace", "run_commands"]
min_pedacito_version = "0.4.0"

[entry_points]
main = "acme_lint/plugin.py"
```

`schema_version` debe ser `1`. `name` acepta letras, dígitos, `.`, `_` y `-`.
`capabilities` solo puede usar `read_workspace`, `write_workspace`, `run_commands`,
`network`, `mcp_server`, `hooks`, `prompts` y `model_profiles`. Cada valor de
`entry_points` debe ser una ruta relativa dentro del paquete: las rutas absolutas
y el recorrido `..` se rechazan antes de cargar nada.

El manifiesto es declarativo; por sí mismo nunca ejecuta código. `load_manifest`
lo valida y calcula el SHA-256 de los bytes originales. `trust_manifest` fija
ese hash en `trusted_packages.json` dentro de la carpeta de estado del usuario, e
`is_manifest_trusted` devuelve `False` en cuanto el archivo cambia por un solo
byte. Un paquete no confiable o malformado se rechaza antes de que pueda
ejecutarse cualquier punto de entrada.

## Diagnóstico de skills y evaluación de paquetes

Dos herramientas de solo lectura muestran cuánto cuestan tus skills y paquetes antes
de que ralenticen una corrida.

**`/skill-doctor` y `pdc skills doctor`** auditan la biblioteca de skills. Cada fila
muestra el ámbito de la skill (incluida, de usuario o de proyecto), su coste en
tokens de prompt, cuántas veces se ha activado, cuándo se activó por última vez y
advertencias como `high_token_cost (>600)`. La TUI imprime la tabla en la
transcripción. La CLI la imprime como texto, o como JSON con `--json`:

```bash
pedacito skills doctor --root . --json
```

Los contadores de activación se guardan en `.pedacito/` y tienen un límite, así que
el archivo de estadísticas no puede crecer sin fin.

**`pdc pkg eval` (también `pdc package eval`)** mide el coste en prompt y el
comportamiento de activación de un paquete antes de instalarlo o publicarlo. El modo
por defecto, `--offline`, es una auditoría local determinista que no necesita
modelo. `--live` ejecuta contra el modelo configurado los ids de tarea indicados con
`--tasks`:

```bash
pdc pkg eval ./mi-paquete --json
pdc package eval mi-paquete --live --tasks tarea-1 tarea-2
```

## Modo creador y el paquete de auditoría de seguridad

El modo creador escribe skills, comandos, hooks y codemods nuevos a partir de una descripción, con
`pedacito create-skill NAME` en la línea de comandos o con `/create-skill` en la TUI. El resultado es
un paquete validado. Las skills y los comandos que solo contienen prompts se auditan, se evalúan y se
recargan. Los hooks y los codemods permanecen inertes hasta que ejecutes `pedacito trust`.

```bash
pedacito create-skill api-review --prompt "Revisa los manejadores REST en busca de autenticación faltante"
pedacito create-skill lint-helper --kind command --prompt "Ejecuta el linter sobre los archivos cambiados" --dry-run
```

`--scope project` (el valor por defecto) escribe en `.pedacito/packages/NAME`. `--scope user` escribe
en el almacén de paquetes del usuario. `--dry-run` valida y previsualiza sin escribir. El modo creador
nunca amplía los permisos del espacio de trabajo. Consulta
[SECURITY.md](SECURITY.md#límites-de-confianza-de-v080) para ver los límites.

El paquete inicial `pedacito-security-audit` es el DAG de revisión que usa `pedacito audit`. Incluye
cuatro agentes y un flujo de trabajo:

- `sec-recon`: reconocimiento de solo lectura de la superficie de ataque y de los puntos de salida.
- `sec-sast`: análisis estático de solo lectura para inyección y ejecución insegura.
- `sec-secrets-deps`: análisis de solo lectura de secretos codificados y de higiene de dependencias.
- `sec-remediator`: aplica las correcciones que selecciones, dentro de un worktree aislado.

Instálalo con `pedacito pkg install pedacito-security-audit --scope project`, o ejecuta
`pedacito audit` (ver [USAGE.md](USAGE.md#auditoría-de-seguridad-con-pdc-audit)). El paquete es
declarativo y de solo lectura hasta que eliges un hallazgo para corregir.

## Sobrescritura de prompts

Cualquier sección de prompt integrada puede reemplazarse por completo con un archivo markdown que lleve su nombre:
`.pedacito/prompts/*.md` en el proyecto, y luego `prompts/*.md` junto a tu configuración de usuario
(por ejemplo `gather.md`, `edit_format.md`, `answer.md`). Una sobrescritura omite la guía integrada de la
sección, así que conserva las instrucciones de formato en las que se apoya el motor. Consulta
[ARCHITECTURE.md](ARCHITECTURE.md) para ver cómo se ensambla el prompt.

`pedacito tune --from-traces` también puede proponer archivos de texto de guardrails (`.md`/`.txt`)
bajo `.pedacito/skills/` o `.pedacito/prompts/` a partir de trayectorias registradas. Solo propone
texto de prompt — nunca `.py` ni código de ejecución — y no escribe nada sin un `--apply` explícito.

## Recetas de proyecto, sensores e importaciones de v0.9.9

- **Recetas de proyecto con justificación:** `pdc recipes promote --problem ... --fix ... --verification-rationale ...` guarda una receta inspeccionable y versionada con etiquetas de nivel/versión de modelo, alcance, requisitos previos, revisión de origen, referencia de rollback y hashes de archivos objetivo en `.pedacito/project-recipes/`. `select`/`suggest` muestran solo recetas activas relevantes para la tarea (cero tokens si están restringidas u obsoletas), y la deriva del repo o las mejoras de modelo las marcan obsoletas hasta que `pdc recipes verify ID` vuelve a capturar su estado. `pdc recipes retire ID --reason ...` retira permanentemente la guía contradicha.
- **Promoción de reglas a sensores:** `pdc rules list` lee reglas recurrentes de `.pedacito/rules.md`, `AGENTS.md` y la memoria del proyecto. `pdc rules promote-sensor "REGLA" --kind pytest|ruff|typecheck` escribe un sensor determinista fail-closed en `.pedacito/sensors/` (nunca reescribe `AGENTS.md` en silencio), y `pdc rules run [ID]` lo ejecuta. Archivos de prueba, configuraciones o herramientas faltantes fallan de forma cerrada en lugar de aprobar.
- **Importaciones en seco con rollback sin conexión:** `pdc import RUTA --dry-run` previsualiza `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, prompts personalizados, comandos y definiciones MCP, mostrando conflictos y ajustes no soportados sin escribir. `--apply` crea primero una instantánea sin conexión; `pdc import --rollback` la restaura. Las credenciales incrustadas y los permisos de ejecución (`allow_shell`, `allow_write`, `auto_route_allow_hosted`) se rechazan o eliminan y nunca se importan en silencio.
- **Proxy de credenciales sustitutas para MCP/herramientas:** El egreso aprobado de alojados/herramientas/MCP recibe credenciales reales solo dentro del proxy de loopback del host; los hijos en sandbox ven manejadores sustitutos opacos en lugar de secretos en bruto, y los hosts no aprobados, redirecciones o manejadores desconocidos fallan de forma cerrada.

## Extensiones, adaptadores LoRA y paridad IDE/MCP de v0.9.10

- **Contratos de capacidades de extensión versionados:** las extensiones son carpetas `pedacito-package.toml` que declaran `runtime`, `version`, `api_version`, `source`, `permissions` y `service_dependencies`; las versiones de API o mínimas de Pedacito incompatibles se rechazan claramente. El descubrimiento solo lee manifiestos (inerte, cero ejecución de código). Gestiona el ciclo de vida sin conexión con `pdc extensions list|discover|install|upgrade|enable|disable|rollback|remove|test|export`, Ajustes → Avanzado → Extensiones o la TUI `/extensions`. Las instalaciones vienen de una ruta local o de un ejemplo incluido (`hello-command`, `word-count-tool`, `status-panel`); las actualizaciones conservan instantáneas para revertir, `extensions.lock.json` es reproducible, `pdc extensions test RUTA` es el banco de pruebas offline y `export` escribe paquetes de flujo saneados. Las extensiones permanecen invisibles en la pantalla de inicio hasta instalarlas/activarlas.
- **Deshilo determinista de efectos:** cada herramienta, hook, oyente, temporizador, panel y limpieza gestionados se registran mediante un `ExtensionContext` y se deshacen en orden inverso de dependencias al descargar, desactivar, revertir, fallar o probar con cero registros residuales. Una extensión que falla o está malformada no puede bloquear el arranque del núcleo ni ampliar permisos; los límites de `PolicyEngine` y del proxy de credenciales sustitutas permanecen inmutables.
- **Adaptadores LoRA locales tipo «driver de dispositivo»:** añade `lora_adapter = "..."` (y opcionalmente `lora_adapter_dirs = [...]` / `PEDACITO_LORA_ADAPTER_DIRS`) a un perfil. Los selectores de perfil de GUI/TUI autodescubren adaptadores compatibles anunciados por el servidor o locales `.gguf` con sondeos solo GET y nunca descargan nada; `pdc profile --lora-adapter NAME` / `--clear-lora-adapter` y la TUI `/profile lora_adapter ...` editan la misma clave mientras se conservan las anulaciones TOML crudas. El adaptador pasa solo a servidores locales compatibles (llama.cpp/llama-server, Lemonade, vLLM), nunca a APIs alojadas ni a transportes nativos Responses/Anthropic/Gemini, y forma parte de la huella de la tarjeta del modelo, por lo que adjuntar/cambiar invalida la calibración hasta recalibrar.
- **Exportación de trayectorias saneada:** `pdc trajectories export [--format jsonl] [--out FILE] [--root PATH] [--json]` convierte capturas `.pedacito/trajectories/*.json` en JSONL determinista y redactado por unión con formato Pedacito (`pedacito.trajectory/1`), listo para entrenamiento con adaptadores externos o de 1.x. La salida predeterminada es `.pedacito/trajectories_export.jsonl`, `--out -` escribe en stdout, las capturas malformadas se omiten y cuentan, y el núcleo mantiene cero dependencias de entrenamiento.
- **Paridad IDE y MCP (`W077/W078`):** `pdc ide status|list|json` autodetecta editores VS Code y Zed instalados, servidores MCP locales y el estado del runtime opcional Node/TypeScript (presente/ausente/incompatible) con guía clara EN/ES; `pdc ide enable editor|mcp|runtime ID` registra una activación explícita persistente (`0o600`) reflejada en Ajustes → Integraciones/MCP y la TUI `/integrations`. La detección nunca descarga, instala, inicia procesos en segundo plano ni amplía permisos, y desactivar/eliminar todo deja intacto el núcleo offline de Python. VS Code obtiene streaming, tarjetas de herramientas, cancelación y recuperación de fallos; Zed obtiene selección de intérprete; el transporte MCP SSE heredado reconecta y el descubrimiento/refresco OAuth (`pdc mcp login|logout|restart`) mantiene un resultado por petición, cero aprobaciones obsoletas y credenciales redactadas.
