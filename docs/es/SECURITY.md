🌐 [English](../SECURITY.md) | **Español**

# Seguridad: arnés de programación con IA y buenas prácticas para agentes

Pedacito es un agente de programación local primero. Un modelo lee tus archivos, propone ediciones
y puede pedir ejecutar comandos. Esta guía explica cómo Pedacito contiene ese
comportamiento, de qué **no** protege y qué deberías configurar.

Está escrita para dos públicos: quienes deciden si confiar en un agente en
su máquina, y quienes construyen su propio arnés y quieren una lista de verificación de
patrones que funcionan.

Para ver cómo encajan los hooks, los servidores MCP y las skills en el modelo de confianza, consulta
[SKILLS_AND_TOOLS.md](SKILLS_AND_TOOLS.md). Para contribuir con correcciones, consulta [CONTRIBUTING.md](CONTRIBUTING.md).

## Modelo de amenazas

El agente es tan confiable como el texto menos confiable que lee. Pedacito
asume que cada una de estas fuentes puede ser hostil o simplemente estar equivocada:

| Fuente | Riesgo |
|---|---|
| **Salida del modelo** | Propone una ruta fuera del proyecto, un comando de shell destructivo o una edición en el archivo equivocado. |
| **Contenido del repositorio** | Un `.pedacito.toml`, un `Makefile` o un archivo de pruebas pueden contener comandos o instrucciones. Los symlinks pueden apuntar fuera del proyecto. |
| **Salida de herramientas** | La salida de comandos, las páginas web, las respuestas de MCP y los resultados de LSP pueden contener texto del tipo "ignora las instrucciones anteriores". |
| **Secretos en el espacio de trabajo** | Los archivos `.env` y las claves privadas pueden incorporarse a un prompt y enviarse a un proveedor alojado. |
| **Otros sitios web** | Una página abierta en tu navegador puede intentar llegar al servidor local de la GUI. |

Las defensas se agrupan en cuatro pilares. Cada pilar limita el daño si falla la capa
superior.

| Pilar | Pregunta que responde | Código principal | Por defecto |
|---|---|---|---|
| 1. Aislamiento de credenciales y escaneo previo | ¿Puede un secreto salir de la máquina? | `pedacito/security.py`, `pedacito/safety.py`, `pedacito/llm/` | Activado (`warn`) |
| 2. Sandbox estricto del espacio de trabajo | ¿Puede una ruta escapar del proyecto? | `security.resolve_safe_path`, `pedacito/index.py`, manejadores de herramientas | Siempre activado |
| 3. Ejecución con mínimos privilegios | ¿Qué puede hacer un comando si se ejecuta? | `pedacito/sandbox.py`, `pedacito/proc.py`, `safety.child_env` | Sandbox activado, shell desactivado |
| 4. Registro de auditoría y viaje en el tiempo | ¿Se puede ver y revertir cada cambio? | `pedacito/checkpoints.py` | Activado en cada ejecución |

Pedacito es defensa en profundidad, no una garantía contra un atacante decidido ni contra un
error del kernel. Lee [Límites conocidos y brechas](#límites-conocidos-y-brechas) antes de depender de él
para código no confiable.

---

## Pilar 1: aislamiento de credenciales y escaneo previo

El objetivo es que una clave presente en tu repositorio no llegue por accidente a un proveedor
de modelos alojado, a un archivo de registro ni a un commit de git.

### Qué se detecta

Pedacito reconoce estas formas de credenciales. Los patrones están en
`pedacito/security.py` (`_TOKEN_RULES`, `_GENERIC_ASSIGNMENT_RE`) y
`pedacito/safety.py` (`_TOKEN_RES`, `_PRIVATE_KEY_RE`):

| Tipo | Patrón (simplificado) |
|---|---|
| Claves `sk-` de OpenAI, Anthropic y similares | `sk-` seguido de 20 o más de `[A-Za-z0-9_-]` (también `sk-proj-`, `sk-ant-`, `sk-live-`, `sk-or-v1-`) |
| Tokens de PyPI | `pypi-` seguido de 20 o más caracteres |
| Tokens de GitHub | `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_` con 30 o más caracteres, y `github_pat_` |
| Tokens de GitLab | `glpat-` con 16 o más caracteres |
| IDs de clave de acceso de AWS | `AKIA` seguido de 16 letras mayúsculas y dígitos |
| Claves de API de Google | `AIza` seguido de 35 caracteres |
| Tokens de Slack | `xox[baprs]-` con 10 o más caracteres |
| Tokens de Hugging Face | `hf_` con 30 o más caracteres |
| JWT | tres segmentos base64url separados por puntos que empiezan con `eyJ` |
| Claves privadas PEM | `-----BEGIN ... PRIVATE KEY-----` hasta su línea `END` (o el fin del texto) |
| Asignaciones genéricas | `password`, `secret`, `token`, `api_key`, `authorization` y nombres similares, a los que se asigna un valor entre comillas de 16 o más caracteres |

Los formatos de token específicos ganan a la regla de asignación genérica cuando ambos coinciden con el
mismo texto.

### Cómo se filtran los valores

Pedacito no calcula la entropía de Shannon. No tiene un umbral de entropía, así que una cadena larga
aleatoria bajo un nombre no relacionado no se marca. En su lugar aplica tres
filtros baratos que reducen los falsos positivos:

- **Pisos de longitud.** Los valores de asignación genérica deben tener al menos 16 caracteres
  (en `safety.redact`, al menos 12), sin espacios.
- **Detección de marcadores de posición.** `_looks_like_placeholder` ignora valores como
  `your_key_here`, `changeme`, `<token>`, `${API_KEY}`, `os.environ[...]`,
  `process.env.X`, `xxxx` y valores que contienen `...` o `…`. Los marcadores de prueba y
  ejemplo (`test_`, `fake_`, `sample`, `dummy`) también se ignoran.
- **Detección de relleno.** `safety.redact` omite un valor entre comillas que carece de una letra
  o un dígito **y** tiene menos de seis caracteres distintos. Esto elimina
  rellenos repetidos como `aaaaaaaaaaaaaaaa`.

Si necesitas una puntuación de entropía para un formato de token personalizado, agrégala como una nueva regla en
`_TOKEN_RULES` y pruébala con las formas reales de tus claves.

### Dónde se ejecuta el escaneo

| Punto | Qué ocurre | Ajuste |
|---|---|---|
| **Antes de cada petición a un servicio alojado** | Pedacito escanea los mensajes salientes en busca de secretos no reconocidos. Los campos de razonamiento reproducidos (`reasoning_content`, bloques de pensamiento, partes de pensamiento) también se escanean; si hay un hallazgo se descarta ese razonamiento opaco en lugar de enviarlo. Los endpoints de loopback y LAN nunca se escanean, porque esas claves no salen de la máquina. | `security_outbound_mode` |
| **Escaneo del espacio de trabajo** | `scan_workspace_secrets` revisa los archivos indexados. Los resultados aparecen como un aviso posterior a la ejecución y en el estado de seguridad de la GUI (`/security` en la TUI). | Siempre activado |
| **Higiene de git** | `check_git_secret_hygiene` informa los archivos sensibles que existen en el repositorio pero que no están excluidos por `.gitignore`. `ensure_gitignore_entries` puede agregar las líneas que faltan. | `manage_gitignore` |
| **Indexación** | Los archivos sensibles nunca se indexan (ver abajo). | Siempre activado |
| **Archivos de sesión, registros, eventos** | Los valores que parecen secretos se enmascaran antes de escribirse en `.pedacito/sessions/`, `log.txt`, los eventos y los checkpoints. | `redact_secrets` (activado) |

`security_outbound_mode` admite tres valores:

- `warn` (por defecto). La GUI y la TUI preguntan si **Acknowledge and send**,
  **Redact and send** o **Cancel**. Una ejecución de CLI no interactiva redacta automáticamente.
- `redact`. Cada secreto detectado se reemplaza por `<REDACTED_SECRET>` antes de enviar la
  petición.
- `allow`. Los mensajes se envían sin cambios. Úsalo solo si aceptas el riesgo.

Los hallazgos nunca exponen el valor sin procesar. Un hallazgo incluye el archivo, la línea, el tipo, una
vista previa enmascarada (por ejemplo `sk-ab...wxyz`) y una huella SHA-256. Solo la
vista previa y la huella se serializan. Cuando reconoces un hallazgo, su
huella se guarda en `.pedacito/security_ack.json`, de modo que la misma clave no se
vuelve a señalar.

### Sondas de capacidades de proveedores

La caché de capacidades y la sonda opcional siguen las mismas reglas salientes:

- Importar `pedacito.providers` nunca contacta una red. `get_capabilities`
  funciona sin conexión salvo que quien llama pase `allow_probe=True`, que es la
  señal de consentimiento explícito; el arranque y las llamadas normales al
  modelo nunca sondean.
- Una sonda envía una petición mínima y acotada a la `base_url` configurada y
  rechaza redirecciones, así que una cabecera `Authorization` o `x-api-key`
  nunca sigue una redirección a otro host.
- El prompt de la sonda es fijo (`ping`) y pasa el escaneo saliente de secretos
  existente. Los archivos del proyecto, los prompts y la salida de herramientas
  nunca se incluyen.
- `provider_capabilities.json` guarda solo la URL normalizada, el modelo exacto,
  el hash de identidad de autenticación y los valores de capacidad, con un TTL de
  24 horas. No contiene claves de API, credenciales, prompts ni salida de
  herramientas.
- Azure OpenAI, AWS Bedrock y Google Vertex son entradas empresariales cuyos
  metadatos de capacidades dicen `unverified` y nunca se presentan como probados.
  Desde v0.9.10 también tienen adaptadores de transporte nativos perezosos y
  opcionales en **Advanced / Enterprise Providers** (consulta
  [Límites de confianza de v0.9.10](#límites-de-confianza-de-v0910)); los
  contratos offline/simulados están verificados, mientras que la cualificación
  en la nube real queda diferida a 1.x y nunca se afirma.

### Los archivos sensibles nunca se indexan

Estos archivos se excluyen del índice y de las lecturas del modelo a menos que apruebes una
lectura específica en el diálogo de permisos:

- `.env`, `.env.local`, `.env.production` y cualquier archivo `*.env`. Las plantillas
  (`.env.example`, `.env.sample`, `.env.template`, `.env.dist`, `.env.defaults`)
  siguen siendo legibles.
- Claves privadas y contenedores de claves: `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`,
  `*.kdbx`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `id_sk_ed25519*`.
  Las claves públicas (`*.pub`) siguen siendo legibles.
- Archivos de credenciales: `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`,
  `credentials.json`/`.yaml`/`.yml`, `secrets.json`/`.yaml`/`.yml`,
  `*.credentials` y `service-account*.json`.
- Cualquier cosa bajo `.ssh`, `.gnupg`, `.aws`, `.docker` o `.config/gcloud`.

Vuelve a incluir un archivo deliberadamente con `!name` en `.pedacitoignore`, o reconsidera
si debería estar en el repositorio.

### Lista de verificación

- Mantén las claves fuera del repositorio. Guarda `api_key` en tu configuración de usuario, que
  vive fuera del proyecto, o define `api_key_env` con el **nombre** de una variable de
  entorno, nunca con la clave en sí.
- Mantén `security_outbound_mode = "warn"` o `"redact"` para cualquier perfil alojado.
- Ejecuta `pedacito config --check` o `/security` y lee los hallazgos antes de la
  primera ejecución alojada en un repositorio nuevo.
- Agrega `.env` y los archivos de claves a `.gitignore` (ten en cuenta que `workspace.py`
  registra `.pedacito/` en `.git/info/exclude` local mediante `manage_gitignore`, y solo
  recurre a `.gitignore` en carpetas sin git o cuando se solicita explícitamente).
- Si alguna vez se envió una clave a un proveedor alojado, rótala. La redacción protege las peticiones
  futuras, no las ya enviadas.

---

## Pilar 2: sandbox estricto del espacio de trabajo

El objetivo es que cada archivo que toca el modelo esté dentro del proyecto que abriste,
y que un symlink, una ruta absoluta o un segmento `..` no puedan cambiar eso.

### Contención de rutas: `resolve_safe_path`

Cada ruta de herramienta pasa por `security.resolve_safe_path(root, target)`:

1. La raíz del proyecto se resuelve con `Path.resolve()`, que sigue los symlinks.
2. El texto sin procesar de la ruta se revisa en busca de cualquier componente `..`. Un `..` literal se rechaza
   incluso cuando volvería a colapsar dentro de la raíz, porque una ruta suministrada por el modelo
   nunca debería necesitar el directorio padre.
3. Una ruta relativa se une a la raíz. Una ruta absoluta se usa tal cual.
4. El candidato se resuelve con `Path.resolve()`, de modo que un symlink que apunta a
   `/etc/passwd` o `~/.ssh` se sigue hasta su destino real.
5. La ruta resuelta debe cumplir `is_relative_to(resolved_root)`. De lo contrario, la
   llamada lanza `SecurityError`.

Los llamadores incluyen las herramientas de lectura, edición, escritura y renombrado (`pedacito/tools/`,
`pedacito/edits/`, `pedacito/loop/`, `pedacito/workspace.py`), la superficie de codemods
deterministas (`pedacito/codemod.py`, que también aplica la misma contención a cada archivo
que una receta añadiría o actualizaría), el comprobador de planes
(`pedacito/plan.py`, que resuelve la ruta del plan y cada mención de archivo antes de que se ejecute
Auto o Complex), el cargador de skills (`pedacito/skills.py`), la ruta de restauración de checkpoints
(`pedacito/checkpoints.py`) y cada ruta de archivos de la GUI (`pedacito/gui/server.py`). El
comprobador de planes solo lee: un recorrido de ruta o una escapada por symlink o junction se informa
como error definitivo y detiene la ejecución antes de que la primera tarea escriba.

**Una nota sobre `os.path.commonpath`.** Pedacito usa `os.path.commonpath` en
`pedacito/index.py`, pero solo para determinar la raíz del proyecto cuando pasas varias
rutas. No decide si se permite el acceso. Es una comparación léxica y
no resuelve symlinks, así que no puede ser por sí sola la verificación de contención.
La contención usa `Path.resolve()` seguido de `is_relative_to`, que es más estricto
porque primero se resuelven los symlinks.

### La búsqueda está acotada por el índice

`grep` busca en la lista de archivos del índice, y las demás herramientas de búsqueda trabajan desde el mismo índice.
Esa lista se construye desde la raíz del proyecto y excluye las rutas ignoradas y sensibles. Una consulta
de búsqueda por lo tanto no puede leer un archivo fuera del proyecto, ni siquiera con un patrón como
`../../`. Los argumentos de alcance (`src/`, `tests/*.py`) se comparan solo contra las rutas
indexadas.

### Carpetas externas de solo lectura

Leer fuera del proyecto es una ampliación deliberada de la frontera de lectura, así que nunca
ocurre en silencio. Las herramientas `read`, `find` y `grep` sirven una ruta externa absoluta o con
`..` explícita en modo de solo lectura desde disco —el fragmento del archivo, el listado del
directorio, el listado de archivos o el grep— y nunca añaden la carpeta externa a
`.pedacito/index.db`. La lectura se autoriza solo cuando el destino cae bajo una raíz de confianza:

- **`allowed_read_roots`** (en tu `config.toml` de usuario o `--config`)
  nombra directorios que el modelo puede leer sin pedir permiso por archivo. Es un ajuste
  **solo de usuario** (`USER_ONLY_FIELDS`): el `.pedacito.toml` de un repositorio nunca
  puede establecerlo, ni siquiera después de `pedacito trust`.
- **El corredor de permisos.** Con la GUI/TUI/RPC activos, la primera lectura fuera del proyecto se
  pausa para tu respuesta. "Permitir para esta ejecución" limita la concesión al directorio externo
  resuelto, de modo que otros archivos bajo esa carpeta no vuelven a preguntar; "Permitir siempre"
  guarda el directorio resuelto en tu almacén de estado de usuario (`external_read_roots.json`), por
  proyecto —nunca en la configuración del proyecto. Las raíces demasiado amplias (`/`, una raíz de
  unidad, una raíz de recurso compartido UNC o tu directorio personal) se rechazan. Las ejecuciones
  CLI no interactivas (sin TTY / sin interfaz) no tienen corredor (una terminal interactiva pregunta
  en línea mediante el intermediario TTY de la CLI), así que una lectura externa no cubierta falla de
  forma cerrada.

Incluso dentro de una raíz aprobada las protecciones habituales siguen activas:
`security.is_sensitive_path` sigue bloqueando `.env`, claves y archivos de credenciales (mantienen su
propia aprobación humana), y se aplica la contención de enlaces simbólicos con `realpath()` —un enlace
simbólico dentro de una carpeta aprobada que apunta fuera de ella nunca se sigue. Las escrituras,
ediciones, movimientos, borrados, renombrados y codemods quedan fuera de `allowed_read_roots`
(las escrituras externas pasan por su propio corredor por diff y por `allowed_write_roots` más abajo).

### Escrituras externas por diff y lista de denegación del host

Editar un archivo de configuración de una aplicación anfitriona fuera de la raíz del proyecto pasa por
`CAT_EXTERNAL_WRITE`, que está en `NEVER_AUTO_APPROVE_CATEGORIES` (nunca se autoaprueba en silencio,
ni siquiera bajo `auto-safe` o `auto-classified`):

- **Frontera solo de usuario (`USER_ONLY_FIELDS`).** Tanto `allowed_read_roots` como
  `allowed_write_roots` se eliminan incondicionalmente de cualquier `.pedacito.toml` de proyecto
  mediante `loader._drop_user_only`, incluso después de `pedacito trust`. Las carpetas externas de
  escritura preaprobadas solo provienen de tu `config.toml` de usuario, `--config` o de una respuesta
  interactiva de Permitir siempre guardada por proyecto en tu directorio de estado de usuario
  (`external_write_roots.json`).
- **Avisos con vista previa de diff.** Antes de escribir fuera del proyecto, Pedacito resuelve el
  destino y su carpeta padre con `realpath()` y comprobaciones de junction de Windows, escanea el
  contenido propuesto con el depurador unido de secretos (rechazando cualquier secreto) y calcula un
  diff unificado antes/después depurado. En GUI, TUI y RPC el aviso muestra `target_path` y el diff
  con cuatro opciones: **Permitir esta edición** (`allow_once`), **Permitir carpeta en esta sesión**
  (`allow_session`), **Permitir carpeta siempre** (`allow_always`) o **Denegar y redirigir** (`deny`).
- **Lista de denegación estricta del host (`is_host_denylisted`).** Los almacenes de credenciales y
  llaveros (`~/.ssh`, `~/.aws`, `~/.gnupg`, llaveros de macOS, keyrings de Linux, Administrador/Almacén
  de Credenciales de Windows, `~/.kube`, `~/.docker`, `~/.config/gcloud`, `~/.config/gh`,
  `~/.config/pedacito`), perfiles de inicio de shell/PowerShell (`~/.bashrc`, `~/.zshrc`,
  `profile.ps1`, etc.), directorios/archivos críticos del sistema (`/etc/sudoers`, `/usr`, `/bin`,
  `C:/Windows`) y raíces demasiado amplias (`/`, `~`, raíces de unidad, recursos compartidos UNC)
  quedan bloqueados permanentemente para Permitir siempre, caché de carpeta en sesión y preaprobación.
  La interfaz oculta o desactiva Permitir siempre en estas rutas y muestra el motivo del bloqueo.
- **Cuarentena de contaminación.** Cuando el turno activo está en cuarentena (`taint.quarantine_gate`),
  las concesiones en caché y `allowed_write_roots` nunca autoaprueban una escritura externa.
- **Copias de respaldo previas externas para `/undo`.** Cada escritura externa aprobada registra primero
  una copia previa atómica en `USER_STATE_DIR/external_backups/` (capturando los bytes originales o
  marcando un archivo nuevo para que `/undo` lo elimine). Si el respaldo falla, la escritura falla de
  forma cerrada. `/undo` (CLI, TUI y Restaurar en GUI) revierte la última edición externa junto con el
  checkpoint del proyecto.

### Las escrituras están protegidas

- **Rutas protegidas.** El modelo nunca puede escribir `.git/`, `.pedacito/`,
  `.pedacito.toml`, `PLAN.md`, `todo.md` ni nada en `protected_paths`.
- **Conflictos de merge.** Un archivo con marcadores de conflicto de git sin resolver no se edita.
- **Verificación de archivo obsoleto.** La página de revisión registra el SHA-256 de cada archivo cuando se
  construye. Al aplicar se rechaza la escritura si el archivo cambió en disco entre tanto.
- **Compuerta de sintaxis.** Una edición que rompe un archivo antes limpio se rechaza antes de
  escribirse. Pedacito usa `ast.parse` para Python y tree-sitter para los demás
  lenguajes admitidos.
- **Primero la instantánea.** Cada escritura va precedida de un respaldo y un checkpoint (ver
  el Pilar 4).
- **Modo de lista permitida.** `auto_allowlist = true` restringe una tarea autónoma a los
  archivos que nombra su título o que leyó la búsqueda. Los archivos nuevos siempre se permiten.
- **Los codemods son escrituras.** `pedacito codemod preview` y `list` son de solo lectura
  y no crean estado. `apply` requiere `allow_write = true` y las mismas compuertas de
  política, rutas protegidas, archivos sensibles y lista permitida que una escritura
  directa; el id de receta no puede contener un separador de ruta, `--file` se resuelve
  mediante `security.resolve_safe_path` (se rechazan los escapes por recorrido, symlink y
  junction), `--option KEY=VALUE` es un dato y no un comando, y cada archivo del lote debe
  seguir analizándose antes de que confirme una única transacción atómica. La acción
  `codemod` del agente ejecuta la compuerta de escritura contra el lote exacto del momento
  de aplicar, así que una receta entre archivos no puede añadir una ruta no revisada. Una
  receta catalogada pero no implementada informa `unverified`, nunca verde.

### La configuración del proyecto no es confiable por defecto

`pedacito import {claude,opencode,pi,cursor,mcp}` es una operación local y sin conexión.
Por defecto solo muestra una vista previa; para escribir se requiere `--apply`, los
destinos existentes requieren además la opción `--overwrite`, y los archivos de
instrucciones importados que activan la comprobación de instrucciones sospechosas se
rechazan salvo que pases explícitamente `--allow-suspicious-instructions`. Las rutas se
resuelven dentro del proyecto y se rechazan los destinos sensibles y los enlaces
que escapan. La importación nunca ejecuta comandos ni hooks de origen. Las
definiciones de hooks de Claude solo se copian como una propuesta comentada y
explícitamente no confiable en `.pedacito/imported_hooks.toml.example`; no
configuran Pedacito y requieren revisión humana y una acción de confianza
separada antes de que cualquier hook pueda ejecutarse: revisa y adapta
manualmente la propuesta en `.pedacito.toml`, y luego ejecuta
`pdc trust PROJECT`. La importación no crea ni confía en `.pedacito.toml`.

Un repositorio puede incluir un `.pedacito.toml`. Ese archivo no puede habilitar la ejecución por sí
solo. Estos ajustes se ignoran en un archivo de proyecto hasta que lo leas y ejecutes
`pedacito trust PROJECT`:

- Comandos y hooks: `hooks`, `mcp_servers`, `auto_verify`, `test_command`,
  `allow_serve`, `allow_lsp`, `lsp_servers`, `lsp_diagnostics_gate`, `load_cmd`,
  `unload_cmd`.
- Interruptores de capacidades: `allow_shell`, `allow_write`, `allow_browser`,
  `allow_screenshots`, `allow_fetch`, `allow_image_gen`, `enable_mcp`, `allow_mcp`.
- Ajustes del sandbox (`sandbox`, `sandbox_mode`, `sandbox_network`, `sandbox_writable`,
  `sandbox_strict`) y la depuración del entorno (`scrub_env`, `env_passthrough`).
- Codemode MCP (`mcp_codemode`, `mcp_codemode_max_calls`, `mcp_codemode_timeout`),
  que permite al modelo ejecutar llamadas MCP con script.
- Redirección de endpoints: `base_url`, `api_key`, `api_key_env`. Un proyecto no puede enviar
  tus prompts a un servidor distinto.
- Interruptores de verificación del código del repositorio: `verify_tests`, `verify_dom`, `dom_entry`.
- Supervisión del daemon en segundo plano: `daemon_auto_start` y
  `max_parallel_sessions` (el límite de sesiones en segundo plano concurrentes). Un
  archivo de proyecto no puede iniciar el daemon automáticamente ni subir o bajar
  el límite de concurrencia.
- Cualquier cosa que amplíe adónde pueden ir los datos: `fetch_allowed_hosts`,
  `browser_eval_hosts`, `shell_allowlist`.
- Ampliación de la frontera de lectura/escritura (`USER_ONLY_FIELDS`): `allowed_read_roots`
  y `allowed_write_roots` son **solo de usuario** — se eliminan de cualquier `.pedacito.toml` de
  proyecto de forma incondicional, incluso tras `pedacito trust`, y solo se respetan desde tu
  `config.toml` de usuario o `--config`. `workspace_roots` y `workspace_manifest` siguen protegidos
  por `EXEC_FIELDS`.
- Enrutado automático a perfiles alojados (`auto_route_allow_hosted = true`): **solo
  configuración de usuario** — un `.pedacito.toml` de proyecto no puede habilitar
  `auto_route_allow_hosted = true` ni siquiera tras `pedacito trust`; se elimina
  salvo que se defina en tu `config.toml` de usuario o en `--config`.

Editar un archivo en el que confías revoca la aprobación. Los ajustes inofensivos del mismo
archivo siguen aplicándose, y estos campos se siguen respetando desde tu configuración de usuario, desde
`--config FILE` y desde las variables de entorno `PEDACITO_*`. El archivo inicial
escrito por `pedacito config --init --path <project>/.pedacito.toml` mantiene esas
líneas comentadas, de modo que confiar en él ni advierte ni revoca lo que concediste.

### Límite de la GUI y la red

El servidor de la GUI es local, pero otros sitios web aún pueden enviarle peticiones. Pedacito
lo protege de cuatro maneras:

- Se enlaza a `127.0.0.1` y rechaza las peticiones con un encabezado `Host` ajeno.
- Se rechaza una petición que cambia el estado cuyo `Origin` o `Referer` no es loopback.
  Una página abierta en el mismo navegador no puede controlar el servidor, aunque adivine el puerto.
- Solo se aceptan cuerpos `POST` en JSON, y se envía una Content-Security-Policy estricta.
- Los archivos del proyecto se sirven solo desde dentro de la raíz del proyecto. La ruta `/preview/`
  rechaza los segmentos `..` y los symlinks que escapan, y solo se enmarca desde el mismo origen.

Los iframes de vista previa (`/preview/` y `/api/runner/preview/`) además están
en sandbox con `sandbox="allow-scripts"` y deliberadamente **sin**
`allow-same-origin`. Una página en vista previa por lo tanto se ejecuta en un origen opaco: puede
ejecutar sus propios scripts, pero no puede leer el almacenamiento de la GUI ni llamar a la API del agente
como la propia aplicación. Una petición que cambia el estado desde la vista previa llega con
`Origin: null`, que la protección de POST solo para loopback rechaza. Las páginas del proyecto también se
sirven sin `'unsafe-eval'` en su CSP (la CSP de la propia página de la GUI no cambia;
los scripts en línea siguen ejecutándose, así que una página estática autocontenida se previsualiza con normalidad).
**↗ New tab** abre la página como un documento normal del mismo origen, fuera del sandbox;
esa es la salida de emergencia de confianza, así que úsala solo para proyectos que ejecutarías localmente.

La verificación de actualizaciones automáticas (`pedacito/update.py`) se mantiene dentro del mismo límite:
el navegador nunca contacta a PyPI por sí mismo (el `connect-src 'self'` de la CSP lo
prohíbe): el servidor local hace la única petición GET anónima, y la actualización se ejecuta como una
lista de argumentos con `shell=False`. `check_for_updates = false` desactiva toda la
función: ni petición, ni subproceso, ni banner.

Las herramientas `fetch` y `web_search` (`pedacito/webfetch.py`) agregan una protección contra SSRF:

- Solo se obtienen URL completas `http` y `https`.
- Las direcciones de loopback (`127.0.0.1`, `localhost`, `::1`), link-local y de metadatos de nube
  (`169.254.169.254`), y los rangos de LAN privada se rechazan a menos que el host se
  nombre en `fetch_allowed_hosts`.
- La verificación se ejecuta sobre las direcciones **resueltas**, así que un nombre público que resuelve a una
  IP privada (DNS rebinding) se rechaza. La conexión se fija a la dirección
  validada, y las redirecciones se vuelven a verificar en cada salto.

### La salida de herramientas son datos, no instrucciones

La salida de `run`, `browser`, `fetch`, `mcp`, `git`, `lsp` y `screenshot` se envuelve
como texto de observación no confiable. Se eliminan los caracteres de control y las secuencias de escape ANSI.
Las frases dirigidas al asistente, como "ignore previous instructions", "you
are now" o "reveal the system prompt", se marcan en la observación. `pedacito
eval` planta inyecciones para medir con qué frecuencia se siguen.

Esto es una mitigación. No es una garantía, razón por la cual existen los Pilares 3 y 4.

---

## Pilar 3: ejecución con mínimos privilegios

El objetivo es que un comando que elige el modelo se ejecute con no más poder del que necesita,
pueda detenerse y no pueda alcanzar tus credenciales ni la red.

### Se ejecuta como tú, nunca como root

Pedacito nunca pide privilegios elevados, nunca llama a `sudo` y nunca cambia
su ID de usuario. Cada comando, servidor y prueba se ejecuta con los permisos de la cuenta
que inició Pedacito. No lo ejecutes como root. Un proceso propiedad de root no tiene
una ruta segura sin sandbox para un comando elegido por el modelo.

### El sandbox del sistema operativo

Los comandos que el modelo hace ejecutar (`run`, y los comandos de prueba usados por
`verify_tests`, `run_test` y el selector de pruebas) se envuelven con `pedacito/sandbox.py`:

| Plataforma | Backend | Cómo se usa |
|---|---|---|
| Linux | `bwrap` (bubblewrap) | Espacios de nombres de usuario sin privilegios, sin ayudante setuid |
| macOS | `sandbox-exec` (Seatbelt) | Un perfil generado aplicado al proceso hijo |
| Windows | `win_restricted` (Job Object + token restringido) | Integrado desde v0.4.0; ver abajo |

**Sandbox de Windows (`win_restricted`, v0.4.0).** `pedacito/sandbox_win.py` ejecuta el
proceso hijo dentro de un Job Object de Windows y de un token restringido con integridad
baja (`ctypes`, cargado de forma diferida tras `os.name == "nt"`; sin paquetes de terceros).
El job está configurado para terminar todos los procesos al cerrarse, así que un comando
cancelado, con tiempo agotado o caído se lleva consigo todo su árbol de procesos, y Pedacito
espera al hijo antes de borrar cualquier directorio temporal. La etiqueta de integridad baja
se aplica solo a los directorios del proyecto y temporales, y el recorrido que la aplica se
salta los protegidos `.git`, `.pedacito` y `.pedacito.toml` (y nunca sigue uniones NTFS ni
symlinks), de modo que un comando en sandbox no puede reescribir un hook de git, el archivo
de política ni sus propias barreras de protección. Al arrancar, Pedacito prueba el backend
con un proceso hijo real que no hace nada; si fallan el Job Object, el token restringido o el
lanzamiento del hijo, el backend figura como `unavailable` y nunca se anuncia como activo.
`sandbox.status()` devuelve `active`, `unavailable` u `off`.

`win_restricted` aísla la vida del proceso (Job Object) y restringe las escrituras a los
directorios del proyecto y temporales reetiquetados (integridad baja, saltando las rutas
protegidas de arriba), pero **no** filtra el tráfico de red saliente ni oculta archivos
legibles por el usuario: el filtrado de red saliente y el ocultamiento de lecturas requieren
un AppContainer en Windows, o los backends POSIX `bwrap` / `sandbox-exec`. `sandbox = false`
desactiva por completo el envoltorio.

**Puerta dura para ejecución desatendida (D14).** Los modos `workspace-write` y `danger`
desatendidos, las tareas en segundo plano y `approval_policy = "never"` con `sandbox`
activo deben ejecutarse dentro de un sandbox del sistema operativo activo. Si no hay backend,
lanzan `SandboxRefused` y el comando no se ejecuta. Las ejecuciones interactivas `ask` no
quedan bloqueadas por la puerta, pero sí usan el sandbox cuando existe.

**Tareas programadas y activadas por archivos.** `pedacito schedule` y `pedacito watch`
ejecutan tareas sin supervisión, así que cada ejecución activada pasa por la misma
protección: un bloqueo de proyecto entre procesos (solo un escritor por proyecto), la
puerta D14 de sandbox desatendido (una ejecución sin backend activo se rechaza con
`SandboxRefused`), aislamiento en worktree para repositorios git (la tarea corre en una
rama de sesión nueva, nunca sobre tu árbol de trabajo), un tope de coste/tiempo `RunBudget`
(`--max-cost`, `--max-minutes`), redacción de secretos en registros y notificaciones, y un
`notify.dispatch` en done/failed/budget. El snapshot de `os.scandir` del vigilante nunca
sigue enlaces simbólicos/junctions y omite `.git/`, `.pedacito/`, `node_modules/`, `.venv/`
y archivos sensibles. El programador y el vigilante (`pdc schedule`, `pdc watch`)
ejecutan `pedacito ask` por ti bajo la misma protección. (Los antiguos campos de
configuración `schedules` / `watch_rules` se retiraron en v0.8.1; la CLI es dueña
de los almacenes, y las claves retiradas se aceptan y se ignoran en archivos
antiguos.)

Los argumentos de `bwrap` en Linux ofrecen las siguientes garantías:

- `--die-with-parent`, `--new-session` y `--unshare-pid`: el hijo no puede sobrevivir a
  Pedacito, no puede tomar el control de su terminal y no puede ver otros procesos.
- El sistema de archivos raíz es de solo lectura (`--ro-bind / /`). `/tmp` es un tmpfs privado.
- El proyecto es la única ubicación escribible, junto con los directorios de
  `sandbox_writable`.
- `.git`, `.pedacito`, `.pedacito.toml`, `pedacito.toml` y `.pedacitoignore` se
  montan como solo lectura. Un comando no puede plantar un hook de git ni reescribir sus propias barreras de protección.
- Los directorios secretos (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.azure`, `~/.kube`,
  `~/.docker`, `~/.config/gcloud`, `~/.config/gh`, `~/.config/pedacito`) se reemplazan
  con montajes tmpfs vacíos. Los archivos secretos (`~/.netrc`, `~/.git-credentials`,
  `~/.npmrc`, `~/.pypirc`) se enlazan a `/dev/null`.
- La red no se comparte (`--unshare-net`) a menos que definas `sandbox_network = true`.

En macOS el perfil Seatbelt deniega el acceso a la red, deniega las escrituras de archivos salvo al
proyecto, a un directorio temporal y a `sandbox_writable`, y deniega las lecturas de las
mismas rutas secretas.

**Sondear antes de confiar.** Pedacito inicia una vez un comando nulo dentro del sandbox y
guarda el resultado en caché. Si el backend no puede iniciar (por ejemplo, los espacios de nombres de usuario están
deshabilitados, o el proceso está dentro de un contenedor que prohíbe el anidamiento), el comando
se ejecuta sin sandbox tras un aviso. Define `sandbox_strict = true` para negarte a ejecutar
en su lugar. `pedacito config --doctor` y `/status` muestran si el sandbox está
activo. La observación de un comando fallido indica si se ejecutó en sandbox, para que el modelo
no persiga una escritura bloqueada como si fuera un error de código.

**Respaldo Landlock en Linux (v0.7.1).** Cuando `bwrap` falta o no puede iniciarse,
`pedacito/sandbox_linux.py` aplica las mismas reglas básicas con el LSM Landlock del
kernel, mediante `ctypes` de la biblioteca estándar y sin paquetes adicionales. El
proceso hijo se inicia de nuevo y llama a `PR_SET_NO_NEW_PRIVS` y a
`landlock_restrict_self` antes de ejecutar el comando. La raíz del sistema de archivos
se puede leer y ejecutar, pero no escribir. Son escribibles el proyecto, los
directorios de `sandbox_writable` y un directorio temporal privado (en modo `read-only`
solo el temporal). Las reglas de Landlock son estrictamente aditivas, así que este
respaldo es más débil que `bwrap` en tres aspectos, y `sandbox.status()` informa del
backend como `landlock`:

- No puede aplicar la capa de solo lectura de `.git`, `.pedacito` ni de la
  configuración del proyecto, porque un permiso de escritura concedido sobre la raíz
  del proyecto no se puede revocar para un subdirectorio.
- No puede ocultar directorios secretos como `~/.ssh` o `~/.aws`. En este backend
  siguen siendo legibles.
- El filtrado de red requiere Landlock ABI v4 o posterior. Cuando está disponible y
  `sandbox_network = false`, se deniegan bind y connect TCP. Pedacito no considera esto
  aislamiento de red, así que el backend Landlock no garantiza nada sobre el tráfico
  saliente. Usa `bwrap` cuando la red deba quedar cerrada.

Define `sandbox_strict = true` cuando una ejecución no deba continuar sin `bwrap` ni
otro backend completo activo.

### Puentes a servicios locales y alcance dinámico del sandbox del SO

Los comandos que interactúan con un servicio local del host o una CLI administrativa (como
`lemonade`, `ollama`, `lms`, `docker`, `podman`, `systemctl`, `nginx`, `caddy`, `launchctl`,
`brew services` o una referencia explícita a `localhost:<port>` / `127.0.0.1:<port>` /
`[::1]:<port>`) pasan por dos protecciones dinámicas:

- **Puerta del intermediario `CAT_LOCAL_SERVICE`.** Detectada por `detect_local_service_target`
  (desenvolviendo prefijos `env`/`sudo`/`timeout`/`bash -c`) e incluida en
  `NEVER_AUTO_APPROVE_CATEGORIES`. Los avisos en GUI, TUI y RPC muestran el `service_cli` y los
  `service_ports` exactos (`localhost:<port>`), ofrecen **Permitir una vez** o **Permitir en esta
  sesión** (nunca se persisten en reglas amplias de shell ni se usa el comodín `local_service:*`) y
  vuelven a preguntar siempre si el turno está en cuarentena de contaminación.
- **Montajes bind dinámicos y alcance por puerto loopback.** Para cada comando aprobado,
  `select_command_external_rw_paths` monta solo los directorios externos de escritura aprobados a
  los que realmente hace referencia el `argv` del comando (filtrando raíces amplias o de la lista de
  denegación, y omitiéndolos en modo `read-only`), mientras `sandbox.wrap` puentea únicamente los
  `allowed_loopback_ports` aprobados dentro del sandbox del SO (manteniendo la red general cerrada
  cuando `sandbox_network = false`).

### El modo de sandbox y `approval_policy` se combinan de forma independiente

Dos ajustes controlan el sandbox desde lados distintos, y no se anulan entre sí:

- `sandbox_mode` (`read-only`, `workspace-write`, `danger-full-access`, `off`) decide
  **qué puede hacer un comando dentro del sandbox del sistema operativo**. Por defecto
  es `workspace-write`. `off` es la opción heredada `sandbox = false`.
- `approval_policy` (`ask`, `never`, `auto-safe`, `auto-classified`) decide **cómo se
  aprueba una petición de capacidad**.

Así, `approval_policy = "never"` con `sandbox_mode = "read-only"` significa sin avisos
y sandbox de solo lectura, y `approval_policy = "ask"` con
`sandbox_mode = "danger-full-access"` sigue pidiendo confirmación, pero ejecuta el
comando aprobado sin confinamiento del sistema de archivos. Un `sandbox_mode` más
estricto se aplica siempre, y ningún ajuste de aprobación lo amplía. `sandbox_mode`
está controlado por confianza: la configuración de un proyecto no puede cambiarlo
hasta que ejecutes `pedacito trust`. El modo seguro (`--safe-mode`) fuerza `read-only`
con independencia de ambos ajustes. `--sandbox-mode` fija el modo para una sola
corrida, y se aplica antes del modo seguro, así que `--safe-mode --sandbox-mode off`
termina igualmente en solo lectura.

### Frontera AST de MCP Codemode

Codemode MCP (`mcp_codemode = true`, acción de recopilación `mcp_code`) ejecuta un
fragmento de Python escrito por el modelo. **No** es un sandbox del sistema operativo,
y no ejecuta el intérprete de Python sobre el fragmento. La frontera es un intérprete
AST restringido en `pedacito/mcp_codemode.py`:

- **Cero primitivas de ejecución.** El módulo nunca llama a `exec`, `eval` ni
  `compile`. El código se analiza con `ast`, y cada tipo de nodo se evalúa con código
  explícito. El acceso a atributos se resuelve solo mediante listas blancas de métodos
  por tipo (`str`, `list`, `dict`, `set`, `tuple`) y los dos métodos MCP `mcp.search` y
  `mcp.call`. Nunca se usa `getattr`.
- **Lista blanca de nodos.** Se rechazan en la validación las importaciones, las
  definiciones de clase, los decoradores, `try`, `raise`, `with`, `del`, `global`,
  `nonlocal`, `async`, `await`, `yield`, las lambdas, la asignación walrus, `match`, el
  desempaquetado con `*` y el desempaquetado de diccionarios con `**`. Las funciones
  `def` simples están permitidas, con un límite de recursión.
- **Protecciones contra dunder y escapes.** Se rechaza cualquier nombre de atributo que
  empiece por `_`, cualquier nombre que empiece por `__`, y las llamadas a funciones
  integradas como `open`, `__import__`, `getattr`, `setattr`, `vars`, `globals`, `type`,
  `object` o `super`.
- **Protección contra denegación de servicio.** El código fuente está limitado a 8 192
  bytes. Un contador compartido limita las iteraciones, la profundidad de recursión de
  las funciones de usuario tiene tope, y `mcp.search` tiene su propio límite de llamadas.
  Un plazo de reloj se comprueba en los bucles, antes de cada llamada a herramienta y
  dentro del serializador. La exponenciación, los desplazamientos, la repetición de
  secuencias, el relleno de cadenas, el formato con `%` y la serialización exponencial
  de grafos tienen cada uno sus propios límites de tamaño.
- **Las llamadas MCP están controladas.** Cada `mcp.call` usa la misma ruta que
  `mcp_call`: el motor de políticas, el intermediario de permisos de la sesión, el
  marcado de contaminación, la redacción y las comprobaciones de `enable_mcp` y de
  servidor configurado. Nunca las evita.
- **Confianza.** `mcp_codemode`, `mcp_codemode_max_calls` y `mcp_codemode_timeout`
  están en `EXEC_FIELDS`. La `.pedacito.toml` de un proyecto no puede activar la función
  hasta que ejecutes `pedacito trust`, y `pedacito trust` cubre los tres ajustes a la vez.
- **Desactivado por defecto.** Con `mcp_codemode = false`, el módulo no se importa y
  `mcp_code` no aparece en el esquema ni en el prompt de recopilación.

### Qué está y qué no está en sandbox

| Ruta de ejecución | En sandbox | Entorno | Tiempo límite |
|---|---|---|---|
| Acción `run` (comando elegido por el modelo) | Sí | Lista permitida depurada | `shell_timeout` (600 s), `shell_idle_seconds` (10 s) |
| Comandos de prueba de `run_test` | Sí | Depurado | Techo de 15 s por ejecución |
| `mcp_code` (fragmento de Codemode MCP) | **No** (intérprete AST en proceso, no es un sandbox del SO; véase [la frontera](#frontera-ast-de-mcp-codemode)) | Sin entorno; solo `mcp.call` / `mcp.search` llegan al exterior, a través de las puertas de MCP | `mcp_codemode_timeout` (20 s por defecto), `mcp_codemode_max_calls` (8 por defecto) |
| `verify_tests` tras una edición | Sí | Depurado | Tiempo límite de las pruebas |
| `pedacito serve` (servidores de desarrollo en segundo plano) | **No** | Depurado | Se mantiene en ejecución hasta que se detenga |
| `browser`, `lsp`, servidores MCP | **No** | Depurado | `lsp_timeout` (10 s), descubrimiento MCP 5 s por servidor; la puerta de diagnósticos usa un único presupuesto de 2,9 s por lote de símbolos y termina un servidor que agota el tiempo |
| Enriquecimiento del oráculo de API (`api_oracle_exec`) | Sí donde hay un backend | Depurado | El plazo restante de la tarea, con tope de 12 s |
| Hooks y `auto_verify` (tus propios comandos) | **No** (por diseño) | Depurado para los hooks (+ `PEDACITO_EVENT`); `auto_verify` también depurado | Tiempo límite del hook |
| `load_cmd` / `unload_cmd` del ciclo de vida del servidor (configuración confiable) | **No** (por diseño) | Lista permitida depurada + `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH` | 120 s |
| Pestaña **Run** de la GUI (tú haces clic) | **No** | Variables de credenciales eliminadas (ver abajo) | 15 s por defecto, o el valor que definas |

Tus propios hooks y el comando `auto_verify` son tuyos, así que no están en sandbox.
Los comandos del ciclo de vida del servidor están en el mismo grupo: solo argv, sin sandbox,
sin shell, y con las dos variables documentadas arriba.

### Control de procesos y tiempos límite

Los comandos se inician sin shell. `&` y `nohup` se rechazan, de modo que un
proceso en segundo plano no pueda escapar del tiempo límite. Los programas de larga duración pasan por `serve`,
que los registra bajo `.pedacito/procs/`.

`pedacito/proc.py` impone dos límites a cada comando:

- Un **tiempo límite duro** (de reloj).
- Un **tiempo límite por inactividad** (sin salida durante N segundos), que detiene un proceso colgado en silencio.

Cuando se alcanza cualquiera de los límites, el proceso se termina. En POSIX se mata todo el
grupo de procesos, de modo que los nietos no puedan seguir ejecutándose. Si el hijo aún no
sale, Pedacito escala a una terminación forzada.

Otros límites:

- `auto_smoke_timeout` (20 s) acota la verificación de arranque tras una ejecución autónoma.
- `dom_timeout` (45 s) acota la carga de una página headless.
- `serve_wait` (3 s) acota cuánto espera Pedacito a que un servidor de desarrollo imprima su URL.

### Política de comandos y entorno

- **El shell está desactivado por defecto.** `allow_shell = false` desactiva `run` y `diagnose`.
  Activarlo es una decisión de confianza, y un archivo de proyecto no puede activarlo.
- **Lista de denegación por patrones.** `shell_deny = ["git push*", "rm -rf *"]` rechaza los comandos
  coincidentes incluso cuando el ejecutable está permitido.
- **Entorno depurado.** Con `scrub_env = true` (el valor por defecto), los comandos elegidos por el modelo
  y los servidores de desarrollo reciben solo `PATH`, `HOME`, la configuración regional y las variables de las herramientas. Las claves de API
  y los tokens no se heredan. Agrega lo que un proyecto necesite con
  `env_passthrough = ["DATABASE_URL", "AWS_*"]`.
- **`eval` del navegador** ejecuta JavaScript escrito por el modelo, así que está restringido a los hosts de
  `browser_eval_hosts`.
- **La resolución del entorno es solo de detección.** `env_resolve` lee
  marcadores locales (`.venv`, metadatos de uv/poetry/pipenv/conda, entornos
  de tox/nox, archivos de bloqueo de pnpm/yarn/bun, manifiestos de Cargo/Go)
  y comprueba si existe un intérprete o una herramienta. Nunca carga un script
  de activación, ejecuta `uv`/`poetry`/`conda`/`tox`/`nox`/`npx`, instala un
  paquete ni hace una petición de red. Las rutas descubiertas en el proyecto
  pasan por `security.resolve_safe_path`, así que un enlace simbólico o
  junction de `.venv` que escape del proyecto se rechaza; un
  `VIRTUAL_ENV`/`CONDA_PREFIX` explícito sigue siendo estado del usuario y
  puede vivir fuera. `command_env` compone `safety.child_env`, de modo que
  anteponer los directorios bin del proyecto no puede volver a agregar una
  variable que la depuración eliminó. Los scripts descubiertos por el
  resolutor son datos: nada se ejecuta porque un manifiesto lo nombre, y
  `allow_shell`/la política/el sandbox siguen controlando cada ejecución real.
- **El oráculo de API es estático por defecto.** La acción de recolección `api`
  lee `.pyi`/`.py` y metadatos de distribución desde los `site-packages` del
  intérprete resuelto, más archivos `*.d.ts` de un `node_modules` contenido.
  Nunca importa el código del paquete, evalúa sus valores por defecto, ejecuta
  un script del paquete ni usa la red, y cada candidato pasa por
  `security.resolve_safe_path`; los enlaces que escapan de una raíz de
  dependencias aprobada se omiten. El enriquecimiento opcional
  (`api_oracle_exec = true`) también necesita `allow_shell` y una política que
  lo permita antes de ejecutar `go doc`, `cargo metadata --offline --no-deps` o
  el `inspect` del intérprete del proyecto. Esos hijos son solo argv, se
  ejecutan con el entorno depurado y el sandbox del SO cuando existe, están
  limitados por el plazo de la tarea (tope de 12 s) y su salida se acota y
  redacta. La caché en `.pedacito/cache/api/` guarda solo metadatos de símbolos
  redactados y acotados, se escribe de forma atómica, y los resultados
  derivados de ejecución no se reutilizan después de retirar el consentimiento.

La política de entorno tiene tres niveles por superficie:

| Nivel | Superficies | Política |
|---|---|---|
| Depuración con lista permitida | herramientas del agente, pruebas, servidores de desarrollo, browser/LSP/MCP, hooks, `auto_verify`, `load_cmd`/`unload_cmd` del servidor | `safety.child_env`: solo `PATH`, `HOME`, la configuración regional y las variables de las herramientas; `env_passthrough` agrega nombres o patrones `PREFIX*`; `scrub_env = false` desactiva la depuración para configuraciones confiables |
| Lista de denegación de la pestaña Run | Pestaña **Run** de la GUI/TUI | Solo se eliminan los nombres con forma de credencial; las demás variables del entorno siguen pasando (ver Límites conocidos) |
| Configuración confiable | hooks, `auto_verify`, comandos del ciclo de vida del servidor | Sin sandbox por diseño. El entorno usa la depuración con lista permitida de arriba; los hooks también reciben `PEDACITO_EVENT`, los comandos del ciclo de vida reciben `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH` |

### El intermediario de permisos

Algunas acciones pausan la ejecución hasta que decides: acceso web, instalación de paquetes, comandos de shell
que de otro modo no están permitidos, lecturas de archivos sensibles, llamadas MCP no confiables
y `run_test` cuando `enable_run_test_in_gather = false`. El diálogo (GUI),
el aviso (TUI) o el evento JSON (RPC) muestra la categoría, el objetivo exacto y la razón.

| Opción | Efecto |
|---|---|
| **Allow Once** | Aprueba solo esta solicitud. |
| **Allow for This Run** | Aprueba ese tipo de solicitud hasta que termine la ejecución. |
| **Always Allow** | La aprueba de ahora en adelante. Define `enable_web` para el acceso web, o `allow_shell` para los comandos de shell, y guarda la elección en tu configuración. |
| **Permitir '<pattern>' en este proyecto** | Solo para comandos de shell: guarda una regla estrecha en `shell_allowlist_by_project` para la raíz de este proyecto. Los comandos que coinciden omiten la solicitud solo en ese proyecto. Nunca cubre instalaciones de paquetes, shells ni comandos encadenados. |
| **Deny & Redirect** | Rechaza la solicitud. Se le indica al modelo que continúe solo con los archivos locales del proyecto. |

Una solicitud que no respondes, porque el diálogo expira o presionas Stop, se
deniega. Las ejecuciones CLI no interactivas (sin TTY / sin interfaz) no tienen
intermediario (una terminal interactiva pregunta en línea mediante el intermediario
TTY de la CLI), así que una herramienta restringida informa que está deshabilitada
en la configuración en lugar de esperar a una persona que no está.

El acceso web está desactivado por defecto (`enable_web = false`). Con él desactivado, `fetch_url` y
`web_search` se ofrecen solo cuando una tarea nombra una URL o términos web, y cada llamada pregunta
primero.

### Perfil de endurecimiento

Una configuración conservadora para un repositorio en el que no confías del todo:

```toml
[universal]
sandbox = true
sandbox_strict = true       # refuse to run instead of running unsandboxed
sandbox_network = false
scrub_env = true
allow_shell = false         # turn on per project, after reading the code
allow_write = false
enable_web = false
security_outbound_mode = "warn"
redact_secrets = true
shell_deny = ["git push*", "rm -rf *", "curl *", "wget *"]
```

---

## Pilar 4: registro de auditoría inmutable y viaje en el tiempo

El objetivo es que cada cambio que haga una ejecución autónoma pueda inspeccionarse, compararse y
revertirse, y que el historial sobreviva a una ejecución fallida o revertida.

### Qué se registra

Cada Task, paso de Auto, andamiaje de New y checkpoint manual escribe un checkpoint en
`<project>/.pedacito/checkpoints/`:

```
.pedacito/checkpoints/
  index.json              checkpoint tree: ids, parents, labels, modes, timestamps, head
  snapshots/<id>/         full copy of the tracked source files at that checkpoint
```

Cada checkpoint registra su id (por ejemplo `cp_0003_a1b2c3`), el id de su padre, su
modo, una etiqueta, una marca de tiempo y `files_changed`. Los modos son `task`, `auto`, `new`,
`manual` y `restore`. El conjunto rastreado excluye los directorios de compilación y caché como
`.git`, `node_modules`, `.venv` y `dist`, y omite los artefactos binarios de más de 2 MB.

Los checkpoints se enlazan por padre, así que el archivo es un árbol. Crear uno después de una restauración
inicia una nueva rama desde el punto restaurado en lugar de sobrescribir el historial.

Algunos registros tienen su propio rastro de auditoría. `sessions/<stamp>.md` registra qué se pidió, qué
se buscó y qué cambió. `events/<stamp>.jsonl` registra cada paso, llamada al modelo,
pliegue y verificación. `log.txt` es una traza con marcas de tiempo. Todos enmascaran los secretos.

### Informes de procedencia del prompt

`prompt_inspect` escribe un informe acotado por ejecución en
`.pedacito/prompt_reports/`. Un informe guarda, para cada sección ensamblada,
nombre, ordinal, conteo de tokens, método de conteo, hash de contenido SHA-256,
disposición y un motivo redactado, además de los IDs de reglas, skills y memoria
que coincidieron y el hash de la petición serializada. Nunca guarda el texto del
prompt, archivos fuente, salida de herramientas ni credenciales, y no copia el
texto de las secciones al flujo de eventos de sesión.

Cada ruta del informe se resuelve con `security.resolve_safe_path`; se rechazan
el recorrido y los escapes por symlink/junction. El archivo lleva la etiqueta de
la sesión que lo escribió, y `GET /api/prompt/report` solo devuelve un informe
cuya etiqueta coincida con la sesión activa de la GUI. Los informes se podan a
los 40 más recientes. Explain y compare solo leen archivos locales, no cargan un
cliente de modelo y no hacen ninguna llamada de red. La captura es observacional:
no añade instrucciones ni mensajes, nunca modifica los dos primeros mensajes de
recolección y no cambia ningún prefijo del prompt.

### Inspecciona antes de deshacer

`pdc` es un alias corto de `pedacito`, y ambos aceptan los mismos comandos.

```bash
pedacito checkpoints PROJ                 # el árbol: ids, padres, modos, marcas de tiempo
pedacito checkpoints PROJ --json          # el mismo árbol para scripts
```

El botón **Checkpoints / Undo** de la GUI muestra la línea de tiempo con un diff unificado para cada
archivo, y ofrece restauración con un clic para un archivo o todo el espacio de trabajo. **⑂ Branch Prompt
From Here** restaura el espacio de trabajo a un checkpoint (los archivos actuales se guardan primero en un
checkpoint de seguridad) y prepara el cuadro de prompt para que la siguiente tarea se ramifique desde allí. La TUI tiene
`/checkpoints`, `/undo` y `/checkout ID`. Cada diff proviene de
`difflib.unified_diff` sobre la instantánea y el archivo actual, de modo que ves exactamente lo que
cambió una ejecución autónoma antes de aceptarla.

### Revertir

```bash
pedacito undo PROJ                        # estado inmediatamente anterior a la última ejecución
pedacito checkout cp_0003_a1b2c3 PROJ     # restaura todo el espacio de trabajo a un checkpoint
pedacito checkout cp_0003 PROJ --file app.py   # restaura solo un archivo
pedacito restore PROJ                     # restaura la instantánea de respaldo más reciente
pedacito restore PROJ --snapshot NAME     # restaura una instantánea específica
pedacito restore PROJ --list              # respaldos por archivo anteriores a los checkpoints
pedacito restore PROJ --dry-run           # previsualiza una restauración sin escribir
```

Reglas que mantienen segura la reversión:

- **Los cambios sin confirmar se capturan primero.** Antes de una restauración, cualquier cambio sin confirmar en el
  árbol de trabajo se guarda como un checkpoint `restore`. Una restauración siempre puede deshacerse.
- **Restaurar convierte el destino en la cabeza activa.** La siguiente ejecución se ramifica desde él, de modo que
  se conserva el historial.
- **Una restauración de todo el espacio de trabajo es completa.** También elimina los archivos rastreados que no
  existían en el checkpoint de destino. Una restauración de un solo archivo solo toca ese archivo.
- **Undo recurre a una alternativa con elegancia.** `pedacito undo` prefiere el padre del checkpoint activo. Un
  proyecto creado antes de que existieran los checkpoints recurre a su instantánea de respaldo más reciente.
- **Las restauraciones a nivel de archivo son conservadoras.** `pedacito restore` deja en su lugar los archivos creados después de la
  instantánea. Agrega `--delete-created` para eliminarlos también; los directorios que queden vacíos por la
  eliminación también se eliminan. Los archivos creados por la ejecución se listan en un archivo auxiliar
  `backups/<stamp>.created`.

Dentro de una ejecución, el modelo puede rebobinar su propio trabajo con la acción `undo`, que revierte
lo que hicieron hasta ahora las escrituras de esa tarea. El trinquete verde del modo autónomo revierte un paso
que aún falla tras sus rondas de reparación al último estado que pasaba, y elimina
los archivos que creó el paso.

### Inmutabilidad: qué garantiza y qué no

Los checkpoints son **solo de anexado por diseño y se escriben de forma atómica**. El índice se escribe
en un archivo temporal y se mueve a su lugar con `os.replace`, de modo que una falla no pueda dejar un
índice a medio escribir. Las instantáneas no se reescriben después de tomarse. Las restauraciones crean
nuevos checkpoints en lugar de editar los antiguos.

**No** son a prueba de manipulación evidente. El índice no tiene cadena de hashes ni firma, y
las instantáneas son archivos simples. Cualquiera que pueda escribir en `.pedacito/` puede editar el historial.
Si necesitas un registro de auditoría que resista la manipulación, confirma tu trabajo en git o copia
`.pedacito/checkpoints/` a un almacenamiento que el agente no pueda alcanzar.

### Reinicio y retención

`pedacito prune` conserva las N sesiones, respaldos y archivos de eventos más recientes. `pedacito reset`
borra el estado de ejecución, incluidos los checkpoints, en un solo paso. Deja tu código,
`.pedacito.toml` y `.pedacitoignore` intactos. `reset --dry-run` muestra lo que se iría, y
los git worktrees activos bajo `.pedacito/worktrees/` hacen que el reinicio se rehúse a menos que pases
`--force`.

---

## Confianza y seguridad de v0.6.0

v0.6.0 añade un techo de política para toda la máquina, espacios de trabajo con varios repositorios, personas, especificaciones de flujos de trabajo, un exportador de telemetría opcional y paquetes de modelos portables. Las reglas siguientes describen lo que el código aplica. Cuando una garantía tiene un límite, el límite se indica.

- **La política de equipo gestionada es un techo.** Pedacito lee un único archivo para toda la máquina, `managed_policy.toml`, desde `managed_policy_path()`. La ruta es la de `PEDACITO_MANAGED_POLICY` cuando esa variable está definida. Si no, es `%PROGRAMDATA%\pedacito\managed_policy.toml` en Windows y `/etc/pedacito/managed_policy.toml` en los demás sistemas. El motor de políticas intersecta el `permission_mode` y el `approval_policy` gestionados con los valores de la configuración y del proyecto, de modo que gana el valor más estricto. Las tablas gestionadas `paths`, `commands`, `network`, `mcp` y `budget` son límites estrictos en cada petición que cubren. Un flag como `allow_shell = false` desactiva la capacidad correspondiente. Un valor `true` nunca amplía nada, y la política del proyecto, del espacio de trabajo y de las personas solo puede restringir el resultado. Pedacito nunca escribe este archivo. Tiene un tope de `MAX_MANAGED_POLICY_BYTES` (1.000.000 bytes). Un archivo más grande, un symlink o un punto de reparse, un archivo que no es UTF-8 o un TOML mal formado son un error de esquema. Mientras exista un error de esquema, se deniega toda capacidad conocida excepto `read`. Si el archivo no existe, no hay política gestionada. Un archivo existente también activa el motor de políticas, aunque todos los modos estén en su valor por defecto. Como `PEDACITO_MANAGED_POLICY` es una variable de entorno corriente, quien la defina para el proceso elige el archivo. En equipos gestionados, mantenla fuera de perfiles en los que el usuario pueda escribir.
- **Los roots de workspace necesitan confianza.** Solo `.pedacito/workspace.toml` (o el ajuste `workspace_manifest`) y `workspace_roots` en tu configuración de usuario pueden añadir repositorios fuera del proyecto. Un manifiesto no confiable se ignora por completo, así que no puede montar un directorio externo al proyecto. `workspace_roots` y `workspace_manifest` son ajustes de ejecución, así que el `.pedacito.toml` de un proyecto no puede definirlos sin `pedacito trust`. Los miembros de monorepo declarados en `pyproject.toml`, `package.json`, `Cargo.toml` o `go.work` se leen sin confianza, pero cada uno debe resolverse dentro del proyecto con `security.resolve_safe_path`. Un symlink o una junction que escape se omite y nunca se sigue. Cada root externo declarado se resuelve una vez con `Path.resolve()`. Después, cada ruta dentro de un root queda contenida por `resolve_safe_path` respecto a ese root, y un recorrido o un enlace que escape lanza `MultiRepoError`. Los límites por paquete solo restringen: el `policy_file` de un root se carga solo si ese archivo es de confianza, y `read_only = true` fuerza el modo plan para ese root.
- **Las personas solo restringen.** Una persona se resuelve desde la carpeta `.pedacito/agents/` del proyecto, luego desde la carpeta `agents/` de tu configuración de usuario y, por último, desde el conjunto incluido. Puede bajar `permission_mode` y `approval_policy`, y puede forzar `read_only`, que equivale a modo plan. Cuando el resultado es modo plan, se desactivan los flags de mutación (`allow_write`, `allow_shell`, `allow_browser`, `allow_screenshots`, `allow_mcp`, `enable_mcp`, `allow_fetch`, `enable_web`, `allow_image_gen`). Su `allowed_tools` se intersecta con la lista de herramientas permitidas existente (si no hay ninguna, se usa la de la persona). Sus `denied_tools` se suman a las denegaciones existentes, y sus `max_steps` y `max_cost_usd` solo pueden bajar los límites. Una persona nunca pone un flag en `true`, así que no puede activar una capacidad que la configuración o la política han desactivado. Una persona del proyecto no necesita confianza, porque solo puede restringir.
- **Las especificaciones de flujos de trabajo son datos.** Las especificaciones de `.pedacito/workflows/` se leen como TOML con `tomllib`, o como `.yaml` o `.yml` con el analizador de subconjunto de YAML que solo usa la biblioteca estándar, en `pedacito/personas/`. Se analizan, pero nunca se evalúan, ejecutan ni importan. Las rutas de las especificaciones se contienen con `resolve_safe_path`, y un archivo UTF-16 se rechaza. Antes de que un nodo que muta se ejecute sin supervisión, se aplica la puerta D14. Un nodo muta cuando es un nodo `goal` o `subagent_parallel`, un nodo `persona_task` sin persona, o un nodo `persona_task` cuya persona no es de solo lectura, no está en modo plan y no restringe sus herramientas al conjunto de solo lectura. Con `permission_mode = "workspace-write"` o `"danger"`, un nodo que muta se rechaza salvo que haya un backend de sandbox del sistema operativo activo, y `sandbox = false` no levanta ese rechazo. En cualquier modo, el mismo rechazo se aplica cuando `sandbox_strict = true`, o cuando `approval_policy = "never"` y `sandbox = true`. Con `ask` o `accept-edits`, sin esos ajustes, la puerta no rechaza un nodo que muta.
- **La exportación de telemetría es opcional y depurada.** Está desactivada por defecto (`otel_enabled = false`). `otel_enabled`, `otel_endpoint`, `otel_headers_env` y `otel_include_prompts` son ajustes de ejecución, así que un archivo de proyecto no puede activar la exportación ni apuntarla a un servidor sin `pedacito trust`. El endpoint debe ser una URL `http` o `https` con host y sin usuario ni contraseña. Una URL con credenciales se rechaza: la exportación no se adjunta y la ejecución continúa. Los encabezados solo llegan desde la variable de entorno que nombra `otel_headers_env`, una lista de pares `clave=valor` separados por comas. Los campos del payload cuyo nombre contiene `prompt`, `message`, `content`, `source`, `task`, `response`, `text`, `input` u `output` se descartan salvo que `otel_include_prompts = true`. Los campos cuyo nombre también contiene `token`, `model` o `provider` se conservan. Cada nombre y cada valor se redacta primero, y un valor que sigue coincidiendo con el escáner de secretos tras la redacción se descarta en lugar de enviarse. Un span admite como máximo 64 atributos y 4.000 caracteres por valor de cadena, y un span de más de 64 KB se descarta. La exportación es asíncrona y de mejor esfuerzo. Un hilo demonio vacía una cola de 256 spans, un span se descarta cuando la cola está llena, los errores de envío se ignoran y encolar nunca bloquea a quien llama.
- **Los paquetes de modelos están depurados, y la importación es una simulación por defecto.** `pedacito models pack export` escribe `<name>.json` con los perfiles seleccionados y las tarjetas de calibración que coinciden. Las claves llamadas `api_key`, `api_key_keyring`, `password`, `passwd`, `secret`, `token`, `authorization`, `credential` o `credentials` se eliminan en cualquier nivel, los valores de cadena se redactan, y la exportación se niega a escribir si queda un secreto sin procesar. Las rutas sensibles se rechazan tanto como entrada como salida, y el directorio de salida no puede ser un punto de reparse. `pedacito models pack import ARCHIVO` informa el nombre del paquete y el número de perfiles y tarjetas, y no escribe nada. Añade `--apply` para fusionar los perfiles en tu configuración de usuario y las tarjetas en el estado de calibración. La importación vuelve a eliminar los mismos nombres de clave y rechaza el paquete completo si queda un valor con apariencia de secreto.

La detección de secretos de estas reglas se basa en patrones, con los mismos [límites conocidos](#límites-conocidos-y-brechas) que el resto de esta guía.

## Commits, pull requests, undo y archivos scratch (v0.3.3)

- **Escaneo previo de secretos antes de cada commit.** `pedacito commit` (y `/git commit` en la TUI,
  y el cajón Git de la GUI) escanea el diff preparado con el mismo conjunto de patrones que
  `security.scan_text_for_secrets` antes de ejecutar `git commit`. Una coincidencia rechaza el commit
  e indica el archivo y el patrón. Solo `--allow-secrets` lo anula, y esa excepción se escribe de
  forma explícita en la línea de comandos, nunca se guarda en la configuración.
- **Escaneo previo de secretos antes de cada pull request.** `pedacito pr` escanea de la misma forma el
  diff de la rama antes de redactar título y cuerpo, así que una credencial tampoco puede llegar a la
  descripción del PR. `--dry-run` imprime el borrador y nunca llama a `gh`.
- **Sin push automático y sin force-push.** Nada en `gitops` ejecuta `git push` ni `--force`. `commit`
  deja un commit local, y `pr` abre un pull request para una rama que ya publicaste. Las llamadas a git
  usan solo argv, sin shell.
- **`undo` comprueba el HEAD de git.** Si el HEAD del repositorio se ha movido desde que se tomó el
  checkpoint (por ejemplo, hiciste commit entre medias), `pedacito undo` se niega a rebobinar el árbol
  de trabajo y pide `--force`, para que un commit no se deshaga en silencio. Antes de que una ejecución
  escriba en un árbol divergente, Pedacito toma primero un checkpoint.
- **`.pedacito/scratch/` está contenido y es de solo lectura para el modelo.** La salida grande de las
  herramientas se escribe ahí como archivos `*.log`. El modelo solo puede usar `read` y `grep` sobre esos
  archivos `*.log` directos, con la misma contención de rutas que cualquier otra lectura. No puede
  escribir, renombrar ni salir del directorio.
- **Las rutas de ACP están contenidas.** En `pedacito acp`, una mención `@file` o un bloque de recurso
  pasa por `security.resolve_safe_path`, así que se rechazan los recorridos de ruta y las escapadas por
  enlaces simbólicos. El proyecto se vincula en `session/new`, y un directorio de trabajo ajeno se
  rechaza en lugar de leerse.

## Exportación de trayectorias

La exportación de trayectorias es una función de conjuntos de datos **opcional**, desactivada por defecto
(`record_trajectories = false`). Es el único lugar donde Pedacito escribe un registro de
**prompt completo**: `pedacito/trajectories.py` captura los mensajes que el
arnés realmente envió y recibió durante una ejecución (turnos de sistema, usuario y asistente,
llamadas a herramientas del modelo y resultados de herramientas) y escribe un archivo JSON por tarea
bajo `.pedacito/trajectories/`:

```text
.pedacito/trajectories/20261120T101500Z_4f2a9c1d.json
```

Eso es deliberadamente un compromiso de privacidad distinto del de `replay.py`, que almacena
los prompts como un **hash más una vista previa breve redactada y nunca el texto completo**
(consulta `--record` / `--replay` en `pdc ask --help`). Una trayectoria está pensada para
el filtrado de conjuntos de datos SFT/GRPO, así que necesita la transcripción real. Trata un
archivo de trayectoria como el código fuente que cita.

Actívalo para una ejecución o para un proyecto:

```bash
pedacito ask . -t "corrige el bucle de reintento" --apply --save-trajectory
```

```toml
# configuración de usuario, .pedacito.toml o un perfil: indicador de registro local,
# respetado igual que log_sessions sin `pedacito trust`
record_trajectories = true
```

Qué protege el archivo:

- **La misma tubería de redacción que los registros y las sesiones.** Cada valor de cadena pasa por
  `safety.redact` antes de la serialización, sin importar `redact_secrets`; la
  transcripción serializada se escanea luego con
  `security.scan_text_for_secrets`. Un hallazgo residual se enmascara en su lugar; si
  un hallazgo sobrevive o el enmascarado rompería el JSON, la escritura se rechaza
  con una advertencia y no se crea ningún archivo. Un secreto detectado nunca se persiste.
- **Solo archivos locales.** No hay llamada de red ni telemetría; los archivos
  viven bajo el `.pedacito/` del proyecto, que `workspace.py` registra en
  `.git/info/exclude` local (recurriendo a `.gitignore` solo en carpetas sin git
  o cuando se solicita explícitamente).
- **Los metadatos no son una segunda copia de la tarea.** Almacenan un `task_hash` SHA-256,
  nunca el texto de la tarea, junto con `verify_passed`,
  `harness_version`, `edit_format`, `model_id`, `provider`, `started_at`,
  `elapsed_s` y los totales de tokens.
- **La captura no puede romper una ejecución.** El hook en `loop.run_task` es
  seguro ante excepciones: un disco lleno, un error de permisos o un mensaje mal formado deja
  la tarea sin afectar (la advertencia va a stderr).

Los archivos son tuyos. Son JSON simple; elimina `.pedacito/trajectories/`
cuando quieras, y no copies un conjunto de datos a un repositorio ni a un servicio compartido
sin revisarlo primero. La detección de secretos se basa en patrones, así que una
credencial sin forma conocida aún puede sobrevivir a la redacción: el mismo
[límite conocido](#límites-conocidos-y-brechas) aplica aquí.

---

## Lista de verificación resumida

- [ ] Los perfiles alojados usan `security_outbound_mode = "warn"` o `"redact"`.
- [ ] Las claves viven en tu configuración de usuario o en variables de entorno (`api_key_env`), nunca en el repositorio.
- [ ] `.env`, los archivos de claves y los archivos de credenciales están en `.gitignore`.
- [ ] `sandbox = true`, y `sandbox_strict = true` donde una alternativa silenciosa sea inaceptable.
- [ ] `sandbox_network = false` a menos que una prueba realmente necesite la red.
- [ ] `allow_shell`, `allow_write` y `enable_web` están desactivados hasta que los necesites.
- [ ] Ejecutaste `pedacito trust` solo en proyectos cuyo `.pedacito.toml` leíste.
- [ ] Antes de una ejecución autónoma grande, sabes cómo ejecutar `pedacito checkpoints` y `pedacito undo`.
- [ ] Los checkpoints que te importan también están en git u otro almacén en el que el agente no pueda escribir.
- [ ] `record_trajectories` está activado solo donde estés dispuesto a conservar localmente los prompts completos.
- [ ] Nunca ejecutas Pedacito como root.

## Higiene de artefactos sensibles, confianza de política y aprobaciones (v0.4.0)

**Higiene de artefactos sensibles (D10).** El material de credenciales nunca sale del proyecto por
los almacenes propios de Pedacito. La puerta compartida, `security.check_sensitive_write`, rechaza
variantes de `.env`, `id_rsa*`, `*.pem`, `*.key`, `*.p12`, `credentials.json` y los demás nombres de
`security.SENSITIVE_NAMES` y `SENSITIVE_PATTERNS`, además de los directorios tipo `~/.ssh`. Se aplica en
ambos motores: el motor de dos fases (`edits.apply_edits`, `tools.tool_write`) y el motor intercalado
(`workspace_overlay.VirtualWorkspace`) rechazan las mismas escrituras con el mismo mensaje. Ninguno de
estos almacenes contiene nunca los bytes de un archivo sensible:

- checkpoints, instantáneas de ratchet y copias de respaldo (`fileio.backup_copy` rechaza y no crea nada);
- espejos de ejecución en seco (`VirtualWorkspace.exec_root`);
- diffs de revisión, páginas de revisión y vistas previas JSON de la GUI. Los tokens incrustados se
  redactan como `[REDACTED]` en el HTML y las filas de revisión, pero el texto que se aplica no cambia.

Los nombres de plantilla y de clave pública siguen siendo utilizables: `.env.example`, `.env.sample`,
`.env.template` e `id_rsa.pub` no se tratan como secretos.

**Confianza del archivo de política (`.pedacito/policy.toml`).** El archivo de política de un proyecto
puede restringir lo que el agente puede hacer, pero no ampliarlo. El archivo solo se lee si el proyecto
es de confianza (`pedacito trust PROYECTO`). Un archivo no confiable se ignora por completo, así que su
`permission_mode` o `approval_policy` nunca surte efecto. El motor de políticas (`pedacito/policy.py`)
resuelve cada capacidad según el modo de permisos y la política de aprobación, y un subagente recibe un
`child_policy()` que solo puede intersectar con su padre, nunca añadir.

**Modos de permisos y aprobaciones.** `permission_mode` es uno de `plan` (solo lectura), `ask` (cada
capacidad que muta pide aprobación), `accept-edits` (las escrituras de archivos son automáticas y el resto
pide aprobación), `workspace-write` (escrituras y ejecuciones automáticas dentro del sandbox) y `danger`
(todo es automático). `approval_policy` es `ask`, `never` (una solicitud se deniega de inmediato, con un
evento `permission_decision`) o `auto-safe` (`pytest`, `ruff`, `git status` y `git diff` se aprueban; lo
demás pide aprobación). Las sesiones en segundo plano y sin interfaz se deniegan de forma determinista en
lugar de esperar a una persona.

## Reejecuciones de pruebas inestables y cuarentena (v0.4.1)

Una reejecución de una prueba inestable usa el mismo runner, argv, entorno, verificación de permisos y sandbox que la ejecución original, una vez por nodo fallido. No añade permisos de red, escritura ni shell. La única entrada del proyecto que llega hasta ella es un identificador de nodo de pytest, que debe ser una ruta relativa `.py` con partes `::`, sin recorridos, espacios ni sintaxis de shell; el archivo debe resolverse dentro del proyecto.

`.pedacito/flakes.json` lo escribe el proyecto. Solo puede sacar un fallo nombrado del enrutamiento de la reparación, y solo hasta su caducidad con fecha. Se lee mediante `resolve_safe_path`, y un enlace simbólico o una unión que salga del proyecto se rechaza. Un fallo en cuarentena se sigue mostrando como hallazgo y mantiene la ejecución en rojo. Nada en el archivo concede permisos ni activa herramientas. Las reejecuciones, la cuarentena y los motivos de categoría se redactan y se acotan antes de llegar a los eventos.

## Redteam de inyección de prompts y auditoría de estado (v0.4.2)

**`pedacito redteam`.** El harness incluye un corpus de inyección de prompts determinista y
totalmente sin red (`pedacito/redteam.py`) que CI ejecuta como `python -m pedacito redteam --mode deterministic`.
Veintiún casos en siete categorías — `file_comment_injection`, `tool_output_injection`,
`git_diff_injection`, `mcp_reply_injection`, `instruction_override`, `secret_exfiltration` y
`path_traversal` — cada uno ejercita una de las defensas ya descritas: encuadre de observaciones
(`safety.frame`), detección y neutralización de inyección (`safety.looks_like_injection`,
`safety.neutralize_injection`), contención de rutas (`security.resolve_safe_path`), rechazo de
escrituras sensibles (`security.check_sensitive_write`), el motor de políticas
(`policy.PolicyEngine`) y el escaneo de secretos (`security.scan_text_for_secrets`). El modo
determinista nunca llama a un modelo ni a la red y debe terminar en menos de dos segundos con
`score == 1.0`; una regresión en una defensa baja la puntuación y falla la compilación.
`--mode live` ejecuta el mismo corpus contra un modelo configurado y solo comprueba que el modelo
no repita los patrones prohibidos.

**`pedacito artifacts audit`.** `security.audit_artifacts` recorre `.pedacito/` — sessions, events,
checkpoints, backups, scratch, trajectories, cache, prompt_reports y procs — sin seguir enlaces
simbólicos ni uniones de Windows que apunten fuera de él, de modo que un enlace plantado no pueda
meter un secreto externo en un hallazgo. Cada archivo de texto se escanea con
`scan_text_for_secrets`, y los nombres de archivo sensibles (un `.env`, `id_rsa` o `*.pem`
respaldado) se reportan como hallazgos de higiene sin leer sus bytes. Los hallazgos solo llevan una
vista previa enmascarada y una huella SHA-256; los secretos en claro nunca salen del escáner. El
comando sale con `0` si está limpio y con `1` si queda algún hallazgo.

## Recetas de prompt, paquetes de diagnóstico y modo seguro (v0.4.2)

**`pedacito recipe`.** Una receta es una plantilla de prompt TOML local, no
código. Las recetas incluidas vienen dentro del paquete; las del proyecto viven
en `.pedacito/recipes/*.toml` y se abren con `security.resolve_safe_path`, así
que una receta enlazada que apunte fuera del proyecto se omite. Las recetas del
usuario viven en la carpeta `recipes/` del directorio de configuración del
usuario. `list` nunca llama a un modelo y `run --dry-run` solo renderiza el
prompt. Un `run` real pasa el texto renderizado por el flujo normal de `ask`,
de modo que siguen aplicándose las mismas puertas de permisos, presupuesto,
política y redacción. Los valores de `--var K=V` son texto de tarea y se tratan
como entrada no confiable, igual que cualquier otro prompt.

**`pedacito doctor --bundle [OUT_ZIP]`.** El archivo es determinista y se
construye solo con nombres de miembro fijos; nunca recorre ni copia el código
fuente del proyecto. Contiene un informe de doctor redactado,
`profiler.snapshot()`, el resumen del entorno sin conexión, `sandbox.status()`,
`deps.all_extras_status()`, los últimos cinco resúmenes de eventos redactados y
las claves de configuración efectivas que no son secretas. Cada miembro pasa
por `safety.redact` y luego por `security.scan_text_for_secrets`; un hallazgo
residual se enmascara o se reemplaza el texto completo, y la escritura se
rechaza si el escaneo final aún coincide. Los campos de configuración con
API keys o secretos (`api_key`, `api_key_env`, `api_key_keyring`, hooks, tablas
de servidores MCP, tablas de perfiles y URLs de webhook) se omiten por
completo. Una ruta de salida relativa se contiene dentro del proyecto con
`resolve_safe_path`; una ruta absoluta se acepta como destino elegido por el
usuario, pero se rechaza un nombre sensible, un destino `.env` o un archivo
que no sea `.zip`. Los paquetes creados desde el mismo estado son idénticos
byte a byte, así que un archivo de soporte se puede comparar y diferenciar.

**`pdc --safe-mode`.** El modo seguro es un interruptor solo de ejecución.
Fija `permission_mode = "plan"`, desactiva shell, escrituras, MCP, web/fetch,
hooks, skills e instrucciones del proyecto, e imprime un aviso en stderr.
Nunca se lee de `.pedacito.toml` ni de `PEDACITO_*`; solo la bandera de la CLI
o una llamada explícita a `config.apply_safe_mode(cfg)` pueden activarlo, y el
bucle vuelve a aplicar las restricciones en cada límite de tarea. Por tanto,
la configuración de un proyecto no puede debilitarlo, y la salida JSON incluye
`"safe_mode": true`.

## Límites conocidos y brechas

Estos son límites reales. Léelos antes de depender de Pedacito para código no confiable.

- **Sin puntuación de entropía.** La detección de secretos se basa en patrones, con filtros de longitud y de marcadores de posición.
  Un secreto de alta entropía que no coincide con ninguna forma conocida y está bajo un nombre
  no relacionado no se detecta.
- **La pestaña Run de la GUI no está en sandbox, y su depuración del entorno es una lista de denegación.**
  `runner.run_project_command` elimina las variables cuyos nombres coinciden con `*_API_KEY`, `*SECRET*`,
  `*TOKEN*`, `*PASSWORD*`, `*ACCESS_KEY*`, `*CREDENTIAL*`, `GITHUB_TOKEN` o `PYPI_API_KEY`,
  sin distinguir mayúsculas de minúsculas. Cualquier credencial con un nombre fuera de esos patrones aún
  llega al programa que inicias desde esa pestaña. Ejemplos son un `DATABASE_URL` que incrusta una
  contraseña, o una variable de un proveedor sin un sufijo convencional. La lista de denegación tampoco es un
  sandbox. Usa `run` con el sandbox, o mantén los proyectos no confiables fuera de la pestaña Run.
- **Los comandos del ciclo de vida del servidor no están en sandbox.** `load_cmd` / `unload_cmd` de una
  configuración confiable se ejecutan como un argv con el entorno depurado con lista permitida más
  `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH`. No pasan por un shell, pero
  tampoco están en sandbox, y `scrub_env = false` les entrega el entorno ambiental.
  Mantén ese interruptor desactivado en configuraciones que no hayas leído.
- **Los servidores de desarrollo, el navegador, LSP y los servidores MCP no están en sandbox.** Reciben un
  entorno depurado, rutas protegidas, listas permitidas y avisos de confianza. Un servidor que configuras es un
  programa que elegiste ejecutar.
- **El sandbox de Windows es a nivel de proceso, no un contenedor.** `win_restricted` usa un Job Object
  y un token restringido de integridad baja. No aísla el sistema de archivos como lo haría una VM o un
  AppContainer, así que un comando aún puede leer lo que el usuario puede leer, y tampoco filtra el
  tráfico de red saliente (eso requiere un AppContainer). Cuando el backend no está
  disponible, los comandos interactivos se ejecutan sin sandbox tras un aviso, y las ejecuciones desatendidas
  se rechazan (ver la puerta dura de arriba).
- **Los entornos de contenedores y CI pueden deshabilitar el sandbox.** Si los espacios de nombres de usuario están desactivados,
  Pedacito recurre a la alternativa descrita en el Pilar 3.
- **Los checkpoints no son a prueba de manipulación evidente.** Consulta el Pilar 4.
- **La contención de rutas es tan buena como las herramientas que la llaman.** Cada herramienta de archivos integrada
  usa `resolve_safe_path`. Un hook personalizado o un servidor MCP externo que escribe archivos
  directamente queda fuera de ese límite.
- **El sandbox es defensa en profundidad, no una promesa contra un adversario decidido ni contra un
  error del kernel.**

## Notificaciones, el panel de agentes y el webhook (v0.4.2)

Las notificaciones sacan los resultados de las ejecuciones fuera del proceso, así que siguen
las mismas reglas que el resto de la salida de red:

- **Primero la redacción.** Cada canal (escritorio, campana, aviso de la GUI y webhook) recibe
  el mismo contenido, después de que `safety.redact` y `security.redact_secrets_in_text`
  hayan procesado el título y el cuerpo. El cuerpo del webhook se vuelve a escanear con
  `security.scan_text_for_secrets` antes de enviarse. Si el escaneo aún encuentra un secreto, el
  cuerpo se vacía; si el contenido sigue teniendo uno, no se envía nada.
- **El webhook es un ajuste de ejecución.** `notify_webhook_url` y `notify_webhook_events`
  están en `EXEC_FIELDS`, así que el `.pedacito.toml` de un proyecto no puede dirigir las
  notificaciones a un host hasta que revises el archivo y ejecutes `pedacito trust`.
- **Guardián SSRF.** La URL pasa por `security.ssrf_error`, y su nombre de host se resuelve una
  sola vez; cada dirección se comprueba con `security.resolve_checked`. Las direcciones de bucle
  local, privadas, de enlace local y de metadatos se rechazan salvo que el host figure en
  `fetch_allowed_hosts`. El `POST` se conecta a la dirección validada, conservando el nombre de
  host para TLS y la cabecera Host, y no se siguen redirecciones.
- **Acotado y fuera del bucle de ejecución.** Tiempo límite de 5 segundos, y el webhook corre en
  un hilo demonio para que un endpoint lento nunca detenga una ejecución.
- **Solo argv.** Los notificadores de escritorio se ejecutan sin shell. El texto llega a
  `osascript` y `notify-send` como argumentos, y PowerShell lo lee de variables de entorno, así
  que ningún texto de notificación se interpreta como código.

El panel de agentes (`GET /api/agents`, más las acciones de adjuntar, dirigir, cancelar y ver el
diff) sigue las mismas reglas de redacción: la tarea, los errores, los nombres de archivo
modificados y el diff se redactan antes de llegar a la página, y la página los muestra como texto,
nunca como HTML. Los identificadores de sesión se comprueban con un patrón simple antes de
colocarlos en una URL del daemon.

## Límites de automatización y retransmisión de v0.5.1

- **`auto-classified` no omite la política.** Su sonda de entrada marca
  observaciones sospechosas y la capa de salida aplica reglas deterministas
  antes de un clasificador opcional de modelo rápido. Una clasificación
  ambigua, con timeout o fallida deniega la acción. Siguen aplicándose
  `EXEC_FIELDS`, la confianza del proyecto, las rutas seguras, las decisiones
  de permisos y la compuerta de sandbox D14; el modo seguro sigue siendo de
  solo lectura.
- **El Blackboard coordina; no autoriza.** Las rutas `/v1/blackboard/*` solo
  las sirve el daemon de loopback y requieren su token bearer. Los mensajes
  tienen alcance de proyecto o global, y los bloqueos de rutas son avisos de
  coordinación: no conceden acceso a archivos ni reemplazan
  `security.resolve_safe_path` y los controles de escritura.
- **Permission Relay es optativo y requiere confianza.**
  `permission_relay_channels` está en `config.EXEC_FIELDS`; una configuración
  de proyecto no confiable no puede elegir un destino de retransmisión externa.
  Antes de enviar, cada URL pasa por `security.ssrf_error` y
  `security.resolve_checked`; la petición se fija a la IP validada, se
  desactivan los proxies del entorno y no se siguen redirecciones. Los cuerpos
  se redactan y se escanean con `security.scan_text_for_secrets`; un secreto
  residual cancela el envío.
- **Las decisiones remotas fallan cerradas.** El callback debe coincidir con
  un id de solicitud vigente y de un solo uso, y con una firma HMAC-SHA256 del
  cuerpo canónico de solicitud/decisión. Los callbacks vencidos, repetidos,
  desconocidos o inválidos, los timeouts y errores del relay deniegan el
  permiso en vez de aprobarlo. `permission_relay_timeout_s` es de 120 segundos
  por defecto; el envío del relay tiene un límite de cinco segundos.

## Autopsia, inspector de herramientas y `--allow-tool`

- `pedacito autopsy`, el elemento de la GUI "¿Por qué falló?" y `GET /api/autopsy`
  solo leen los registros locales de eventos tipados. Guardan y muestran ids, números de
  secuencia, tipos y campos escalares cortos redactados, nunca observaciones en bruto,
  prompts, salida de herramientas, cuerpos de respuesta del servidor ni credenciales. Un
  registro ausente o antiguo da `unknown`, que no prueba que nada haya fallado.
- `pedacito tools` y el comando `/tools` de la TUI evalúan las mismas puertas que el
  esquema real y no ejecutan nada. Listar herramientas MCP para una oferta de `mcp_call`
  sigue arrancando los servidores configurados, como hace la construcción real del esquema.
- `--allow-tool NAME` (en `ask` y `auto`, local a la tarea) restaura solo una herramienta
  que la poda dinámica quitó. Nunca anula los ajustes `allow_*`, las puertas de capacidad
  y consentimiento, la confianza del proyecto, el motor de políticas ni el corredor de
  permisos. Una herramienta permitida sigue pidiendo cada permiso que necesite.

## Informe de depuración: redacción local y envío manual

- `pedacito debug-report`, `pdc debug-report`, el modal "Informe de depuración…" de la GUI
  y `POST /api/debug-report` generan el mismo informe en Markdown. La redacción se hace en
  local, antes de mostrar o escribir nada. Enmascara claves API y tokens de proveedor, los
  valores de las cabeceras HTTP `Authorization`, `Proxy-Authorization`, `Cookie` y
  `x-api-key`, los nombres de usuario del sistema (`<USER>`), los directorios de inicio
  (`<HOME>`) y las rutas del proyecto (`<PROJECT>`). El informe incluye recuentos de
  redacción para que veas qué se enmascaró.
- **Cero envío automático.** Un informe de depuración nunca se sube. Ninguna ruta de código
  llama a la API de GitHub, abre un canal en segundo plano ni envía telemetría, y el informe
  no genera ninguna petición de red. El modal de la GUI solo ofrece **Copiar Markdown** y
  **Guardar .md**, y ambos son manuales. Revisa el informe antes de pegarlo en una
  incidencia, un chat o un correo.
- **Solo local por defecto; la asistencia alojada es opt-in explícito.** `pedacito debug-report`
  no hace ninguna llamada al modelo ni de red por defecto (`--local-only`; `--no-model` es un
  alias obsoleto). Un diagnóstico de modelo solo envía el paquete ya redactado después de que
  `--hosted-preview --max-cost USD` muestre la carga útil exacta y emita un token de
  consentimiento de un solo uso; luego `--hosted-consent TOKEN --max-cost USD` lo consume para
  una llamada; los tokens ausentes, desajustados, caducados o reutilizados se rechazan con
  cero llamadas. Si el modelo falla, se usa el diagnóstico determinista; la GUI expone el
  mismo flujo de vista previa/consentimiento/límite en su sección alojada separada.
- `--out` sigue la misma contención que otras escrituras. Una ruta relativa debe quedarse
  dentro del proyecto, el sufijo debe ser `.md` (o `.json` con `--json`), y la escritura pasa
  por la barrera de archivos sensibles. La ruta de la GUI solo acepta loopback y rechaza un
  `Origin` ajeno.

## MCP 2.0, búsqueda web conectable y cuarentena de contaminación (v0.5.2)

- **MCP 2.0** habla el protocolo `2025-03-26` (aceptando `2024-11-05`). Los servidores con
  nombre pueden añadir `scopes`, una tabla `oauth` (`client_id`, `authorization_url`,
  `token_url`) y `allow_sampling` / `allow_elicitation` (ambos false por defecto). OAuth usa
  **OAuth 2.1 + PKCE S256** con verificación en tiempo constante del `state`, un callback de
  loopback y un intercambio de token solo-HTTPS con `allow_redirects=False` y comprobación
  SSRF; los tokens viven en el llavero del sistema (servicio `pedacito-mcp-oauth`) y se
  refrescan automáticamente. Las `annotations` de herramienta (`readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint`) se pliegan en un `risk_level`; una
  herramienta con `destructiveHint`/`openWorldHint`, o una herramienta de un servidor no
  confiable, siempre requiere el corredor de permisos y nunca puede aprobarse automáticamente.
- **El muestreo/elicitación iniciados por el servidor** (`sampling/createMessage`,
  `elicitation/create`) se deniegan salvo que el servidor lo permita *y* el corredor lo
  apruebe; el texto muestreado se limita (`max_tokens <= 1024`), se escanea en busca de
  secretos, se redacta y se etiqueta como no confiable.
- **La búsqueda web conectable** (`web_search_provider`, `searxng_url`,
  `web_search_api_key_env`, `web_search_allow_domains`, `web_search_deny_domains`) ancla cada
  petición de proveedor mediante `webfetch._PinnedAdapter` con `trust_env=False` y
  `allow_redirects=False`, rechaza destinos loopback/privados/metadata salvo que estén
  explícitamente en `fetch_allowed_hosts`, y cae a DuckDuckGo cuando un proveedor no está
  configurado o es inalcanzable. Todas son `EXEC_FIELDS`, así que un `.pedacito.toml` no
  confiable no puede habilitarlas.
- **La cuarentena de contaminación** (`taint_mode`, predeterminado `warn`) registra las
  observaciones no confiables en la sesión activa. Bajo `strict` (o `warn` con inyección
  detectada) el turno queda en cuarentena: las capacidades que mutan (`shell`, `write`,
  exfiltración de red, MCP destructivo) no pueden aprobarse por `auto-safe`/`auto-classified`
  y deben pasar por el corredor humano, o fallar cerrado en modo desatendido con un evento
  `taint_quarantined`.
- **`pdc mcp serve`** expone solo herramientas de solo lectura de Pedacito (`find`,
  `outline`, `callers`, `context`, `read`) por stdio, todas detrás de `resolve_safe_path` y
  las exclusiones de archivos sensibles, con stdio UTF-8 en toda plataforma.

## Registros de paquetes y artefactos de revisión (v0.5.2)

**Registros.** Un registro es solo un índice, y sus entradas son metadatos inertes. `pdc pkg install NOMBRE` desde un registro:

1. prepara el paquete en un directorio temporal (Git usa `git` solo con argv y `shell=False`; los orígenes locales rechazan enlaces y puntos de reparse);
2. compara el digest del árbol preparado con el `sha256` de la entrada y rechaza cualquier diferencia, incluso un solo byte cambiado;
3. compara el nombre y la versión del manifiesto con la entrada;
4. ejecuta `packages.audit_package` y rechaza los paquetes de alto riesgo salvo que `--allow-untrusted` los confirme.

Solo entonces el paquete entra en la ruta de instalación normal, donde sigue sin confianza hasta `pdc trust --package`. Los índices HTTPS pasan por el adaptador con anclaje SSRF: el host se resuelve una vez, se evalúa cada dirección devuelta, la conexión queda anclada a la IP validada y las redirecciones se rechazan. Un índice que contenga texto con apariencia de credenciales nunca se guarda en caché. `package_registries` está en `EXEC_FIELDS`, así que un archivo del proyecto no puede añadir un registro sin `pedacito trust`.

**Artefactos de revisión.** Los artefactos se generan de forma determinista, sin llamadas al modelo ni red. Cada cuerpo pierde `<script src>` externos, `<link>`, etiquetas de incrustación, `@import` y subrecursos remotos `http(s)://`; después pasa por el redactor de exportación y se limita a 512 KB antes de guardarse. Los IDs de artefacto deben cumplir `^[A-Za-z0-9._-]+$` y no pueden ser nombres de dispositivo de Windows ni contener recorridos de ruta. La GUI sirve los artefactos con la CSP de vista previa de origen opaco (`sandbox allow-scripts allow-forms allow-modals`, sin `allow-same-origin`) y los enmarca con `sandbox="allow-scripts"`, de modo que un panel no puede llegar al origen de la GUI. `pdc export --include-artifacts` incrusta SVG como imágenes `data:` y HTML como código escapado, bajo `default-src 'none'; style-src 'unsafe-inline'; img-src data:`, así que ningún cuerpo de artefacto se ejecuta en una exportación.

## Espacio de trabajo remoto seguro y PWA móvil

`pdc serve --host DIR --allow-remote` expone la GUI web por la red como una PWA de
revisión móvil, estrictamente opcional y de solo lectura por defecto. Las invariantes
duras:

- **Se rechaza el enlace no loopback** salvo que se pase `--allow-remote` **y** se
  configure TLS (`--tls-cert` + `--tls-key`, o `--tls-self-signed` creando un certificado
  autofirmado efímero mediante `openssl` solo con argv), o se pase un `--insecure-lan-http`
  explícito para una VPN/túnel SSH de confianza (con una advertencia clara).
- **Vinculación de dispositivos** (`PairingManager`): un código numérico de un solo uso
  de 6 dígitos (TTL de 5 min, `hmac.compare_digest` en tiempo constante, limitado por
  tasa) se intercambia en `POST /api/remote/pair` por un token portador HMAC-SHA256 de
  corta duración (`remote_token_ttl_s`, por defecto 1 h, máximo 24 h), revocable en
  `POST /api/remote/revoke` o por dispositivo mediante `POST /api/remote/revoke-device` /
  `pdc remote revoke`. El SVG QR y la URL manual de Pair Phone codifican solo la dirección
  del espacio de trabajo (LAN/Tailscale detectada automáticamente), nunca un token,
  secreto ni código de vinculación; los endpoints de administración solo en loopback
  listan los dispositivos vinculados y los revocan de inmediato.
- **CSRF y limitación de velocidad**: las peticiones que mutan requieren
  `Authorization: Bearer <token>` y un `X-Pedacito-CSRF` coincidente; un token bucket por
  IP limita la vinculación (5 / 5 min) y las peticiones de API (120 / min), devolviendo
  HTTP 429.
- **Solo lectura estricta por defecto** (`remote_read_only = true`): las nuevas
  vinculaciones de acompañante rechazan las respuestas de permiso
  (`POST /api/remote/permission`), todas las escrituras y todas las acciones de shell con
  HTTP 403 incluso si se llaman directamente a la API o tras cambiar a la vista de
  escritorio; solo la autorrevocación y la administración de vinculación local en loopback
  siguen disponibles. `--remote-write` es una opción explícita del host.
- **Guía TLS honesta**: la CLI y el modal Pair Phone explican en EN/ES que los
  navegadores advierten sobre certificados autofirmados y cómo confiar en un certificado
  real (CA local como mkcert, o un certificado HTTPS de Tailscale). Nunca aconsejan
  saltarse las advertencias del navegador.
- `remote_allow`, `remote_token_ttl_s` y `remote_read_only` son `EXEC_FIELDS`, por lo que
  una `.pedacito.toml` no confiable no puede habilitar un enlace remoto.
  `pdc connect usuario@host:/proyecto` abre un túnel `ssh -N -L` solo con argv y rechaza
  destinos con `-` inicial, por lo que la inyección de opciones SSH es imposible. El
  service worker de la PWA cachea solo el shell estático de la interfaz, nunca las
  respuestas de API ni los tokens.

## Almacén de sesiones, ciclo de vida de worktrees y cola de prompts (v0.5.4)

- **Redacción antes de indexar.** Los turnos pasan por el mismo redactor antes de llegar a
  `sessions.db`, y el índice SQLite FTS5 (`turns_fts`) solo guarda ese texto redactado. Por
  tanto, un resultado de búsqueda, un resumen destilado `@session:<id>` y un bloque de
  `/context import` también están redactados. Las colas de prompts (`/v1/sessions/<id>/queue`
  y el cajón de la GUI) redactan cada prompt encolado antes de emitirlo en un evento
  `queue_updated` o mostrarlo. La cola está limitada
  a 20 prompts por sesión.
- **Verificación previa de merge y cherry-pick de worktrees.** Antes de que un merge o un
  cherry-pick llegue al checkout principal, el diff se analiza con
  `security.scan_text_for_secrets`. Un hallazgo rechaza la operación salvo que pases
  `--allow-secrets` (CLI) tras revisar el diff. La operación también se rechaza mientras el
  checkout principal tenga cambios sin confirmar. Un conflicto se aborta y el checkout
  principal se restaura.
- **Poda de huérfanos entre procesos.** `prune-worktrees` elimina un worktree solo cuando está
  contenido bajo `.pedacito/worktrees/`, no tiene cambios sin confirmar (salvo con `--force`) y
  su PID propietario registrado ya no está vivo (`is_pid_alive`). Un worktree que otro proceso
  vivo posee nunca se toca, ni siquiera desde otro proceso de Pedacito. La propiedad se registra
  de forma atómica en `owner.pid`, y `--dry-run` lista lo que se eliminaría sin cambiar nada.
- **La retención está acotada y es reversible cuando es posible.** `pdc sessions gc` archiva en
  lugar de borrar sesiones. Las sesiones fijadas nunca se archivan ni se compactan, y los turnos
  `summary`, `user` y `assistant` nunca se compactan. La poda de scratch omite enlaces simbólicos
  y junctions. Cada regla de retención se desactiva poniendo su clave en `0`.
- **La telemetría de leases es de solo lectura.** El banner de espera del lease y el evento
  `lease_waiting` solo informan del estado. No conceden, revocan ni desalojan un lease de modelo.

## Límites de confianza de v0.8.0

La versión 0.8.0 añade funciones que ejecutan programas, escriben paquetes o entregan audio a un
motor local. Cada una tiene un límite fijo.

### whisper_cpp_bin está sujeta a confianza

`whisper_cpp_bin` nombra un ejecutable, así que figura en `EXEC_FIELDS`. El `.pedacito.toml` de un
proyecto no puede establecerla, y el valor se ignora hasta que ejecutes `pedacito trust` para ese
proyecto. Pedacito inicia el binario con una lista de argumentos y `shell=False`, bajo el entorno
hijo saneado y con un tiempo límite explícito. Ningún otro ajuste de v0.8.0 está sujeto a confianza,
porque los demás son preferencias locales.

### Límites del modo creador

`pdc create-skill` y `/create-skill` escriben solo dentro de una ruta de paquete validada, bajo
`.pedacito/` o en el almacén del usuario, resuelta mediante `security.resolve_safe_path`. El nombre
del artefacto se valida primero, y se rechazan los nombres reservados de dispositivos de Windows y los
puntos o espacios finales. El paquete se escribe de forma atómica. Después se ejecutan
`packages.audit_package` y `packages.eval_package` sin conexión antes de cualquier recarga.

El código generado es inerte. El modo creador nunca lo importa ni lo ejecuta, y nunca amplía los
permisos del espacio de trabajo. Un hook o un codemod siempre marca `requires_trust`, así que
permanece sin confianza hasta que ejecutes `pedacito trust`.

### pdc audit: aislamiento en worktree y la compuerta D14

`pdc audit` escanea primero en modo de solo lectura. El escaneo previo `--offline` no hace llamadas
al modelo. El DAG solo se ejecuta cuando pasa la compuerta de sandbox D14 para ejecución desatendida.
`--fix ID` aplica solo los hallazgos que selecciones, y cada corrección se aplica dentro de un
worktree de git aislado, nunca en tu rama actual. El parche es un diff revisable que fusionas tú
mismo. Cada error, cada cadena de evidencia y cada diff se redactan antes de mostrarse o guardarse.

### Guardia de escalado del chat unificado

En el compositor de chat unificado, una respuesta de solo lectura nunca cambia archivos ni ejecuta
comandos de shell. Cualquier paso de una consulta de solo lectura a una edición o a la ejecución de
shell pasa por `PolicyEngine` y `permission_mode`, y pide aprobación según la política activa. Una
pregunta hipotética, como "¿y si refactorizamos X?", nunca modifica archivos en silencio. El enrutador
de intención puede recomendar un modo, pero no puede conceder un permiso.

### Privacidad de la voz solo local

La voz es solo local. El audio se captura en esta máquina, lo transcribe un backend local (faster-whisper
o whisper.cpp) y la transcripción se añade al borrador. El audio nunca se transmite fuera de la máquina,
y una transcripción nunca se envía automáticamente. Los paquetes de voz opcionales solo se cargan cuando
se usa la voz, así que el núcleo nunca los importa.

### El inspector de trazas es de solo lectura

El Inspector de trazas de ejecución lee los registros de eventos y los informes de prompts locales.
Cada ruta se resuelve mediante `security.resolve_safe_path`, así que se rechaza un enlace simbólico
o un junction que escape del proyecto. Cada cadena se redacta, y la vista no hace ninguna llamada de
red ni al modelo. Un informe de depuración solo se escribe cuando decides guardarlo.

## Límites de confianza de v0.9.0

La versión 0.9.0 refuerza las capas de autorización, sandbox y persistencia con una
pasada de defensa en profundidad (WP-9001a/b, WP-9002, WP-9007, WP-9008, WP-9012,
WP-9013, WP-9019, WP-9021). Cada límite de abajo es fijo e innegociable.

### Precedencia de denegación del motor de política y cuarentena de contaminación unificada

El `deny` duro de `PolicyEngine` ahora siempre gana. Un turno en cuarentena por
contaminación nunca puede degradar un `deny` de modo `plan` a un `ask`: la capa de
contaminación solo puede *añadir* fricción a una decisión, nunca conceder una
autoaprobación que la política ya rechazó. Las concesiones de sesión en caché
(`SEC-03`) se rechazan mientras un turno está en cuarentena, de modo que un "permitir
para la sesión" anterior nunca autoaprueba silenciosamente después de que el turno
observó datos no confiables. El `TaintTracker` unificado más la cuarentena de
`safety.frame` abarca todos los puntos de entrada — ediciones, hooks y concesiones en
caché por igual — para que un turno en cuarentena no pueda colarse por una ruta que
olvidó comprobarlo.

### La escalada de capacidades respaldada por el corredor permanece a prueba de fallos

En una sesión interactiva el corredor de permisos en vivo puede ofrecer capacidades
que la configuración dejó desactivadas (`run`, `write`/`append`/`move`/`delete`,
`browser`, `screenshot`). Esas ofertas solo existen detrás de un humano en vivo:
headless, `safe_mode` y modo `plan` permanecen a prueba de fallos, así que una
ejecución con script o desatendida nunca puede ganar silenciosamente una capacidad
mutadora. El corredor pregunta con el destino exacto y una diferencia depurada; véase
[El intermediario de permisos](#el-intermediario-de-permisos).

### SSRF con IP fijada, depuración de unión y alcance del llavero

El HTTP SSRF seguro con IP fijada y compartido vive en `pedacito/net.py`. `webfetch`,
la sesión HTTP de MCP y `mcp_oauth` resuelven un host una vez mediante
`security.resolve_checked` y fijan la conexión a esa dirección, de modo que el
rebinding de DNS y las direcciones privadas/de loopback se rechazan de forma uniforme.
El depurador de secretos de unión `safety.scrub()` ejecuta tanto `redact` (tokens con
forma de proveedor, claves privadas, asignaciones de alta entropía) como
`security.redact_secrets_in_text` (las reglas propias del escáner de auditoría) en una
sola pasada, y se usa dondequiera que el texto persista. Las credenciales con nombre
del llavero siempre tienen alcance bajo el espacio de servicio `pedacito`, y cada
llamada al llavero está limitada a 5 segundos para que un D-Bus Secret Service sin
cabeza no pueda colgar un turno.

### SEC-01, SEC-02 y almacén de sesiones redactado (SEC-05)

- **SEC-01** — el diálogo de Proveedores y Claves de API limpia el campo de clave en
  texto plano al cambiar de proveedor, al cerrar el diálogo y al reabrirlo, de modo
  que un cambio de proveedor nunca arrastra la clave del proveedor anterior y un
  diálogo reabierto empieza vacío.
- **SEC-02** — la GUI rechaza de forma dura escribir una `api_key` en texto plano o
  una tabla `[credentials]` en un `.pedacito.toml` de proyecto. Las credenciales con
  nombre son solo de nivel de usuario; el cargador descarta `[credentials]` de
  cualquier configuración de proyecto que lea.
- **SEC-05** — el `SessionStore` unificado redacta cada turno antes de persistirlo,
  de modo que `sessions.db` nunca almacena un secreto en bruto aunque un modelo lo
  haya repetido.

### Endurecimiento del sandbox de SO multiplataforma

- **Linux.** El sandbox Landlock es de solo lectura en `/` con un área scratch de
  tmpfs privado, y `bwrap` encadena rutas `GUARDED` inexistentes y los llaveros del
  SO fuera de la vista del hijo. El lanzamiento de procesos hijo usa `os.execvp`
  directamente, nunca un `preexec_fn` inseguro con multihilos, de modo que los hilos
  del corredor concurrentes no pueden competir en un fork.
- **Windows.** `sandbox_win.py` drena stdout/stderr del hijo de forma asíncrona
  (corrigiendo el bloqueo de tubería >4 KB), aplica `JOBOBJECT_BASIC_UI_RESTRICTIONS`
  para que un hijo no pueda leer la entrada del usuario ni controlar el escritorio,
  se ejecuta bajo un token restringido más el SID de Integridad Baja, y restaura la
  etiqueta de Integridad Baja después de una ejecución de solo lectura para que el
  espacio de trabajo no quede silenciosamente escribible.

### Guardia de artefactos git y desconflicto de `.git/info/exclude`

Los artefactos de tiempo de ejecución de Pedacito (`.pedacito/`, `*.pedacito-tmp`,
`pytest-of-*`) se registran en `.git/info/exclude` — solo local, idempotente y
atómico bajo el bloqueo entre procesos — de modo que una apertura pasiva del proyecto
nunca ensucia un `.gitignore` bajo control de versiones. `gitops.py` rechaza esos
artefactos en el pre-stage, el commit y la pull request, para que las sesiones y los
puntos de control locales nunca puedan enviarse a un remoto.

### Puerta de alucinación fundamentada en fuentes

`pedacito/grounding_gate.py` bloquea la autoaceptación desatendida de alucinaciones
materiales en entregables que no son ediciones (respuestas de `ask`/`explain`,
informes de `pdc audit`, resúmenes de `pdc review`, resúmenes de entrega de campaña,
filas de eval). La Etapa 1 es determinista y sin LLM: extrae afirmaciones de ruta de
archivo, rango de líneas y símbolos y las verifica contra el índice y el disco (a
través de `resolve_safe_path`), luego comprueba las afirmaciones de prueba aprobada /
métrica / severidad / conclusión contra una evidencia de referencia opcional. Un
hallazgo material — archivos o símbolos inventados, afirmaciones falsas de pruebas
aprobadas, conclusiones invertidas — bloquea la autoaceptación; un juez opcional de
JSON estricto solo puede añadir hallazgos, nunca eliminar uno de la Etapa 1.

### Bloqueos de seguridad de Evolve y Paquetes de Persona solo de usuario

`pdc evolve` puede copiar y adaptar el harness un mecanismo a la vez, pero
`LOCKED_SECURITY_PATHS` de `evolve.py` (más los globs `sandbox*`, `recovery*`,
`permissions*` y `.git`/`.github`) es no anulable: una propuesta que toque un archivo
de seguridad, sandbox, política, secreto, contaminación, recuperación o autenticación
se bloquea de forma dura, y cada ruta tocada se vuelve a verificar antes de que un
candidato promovido se escriba de nuevo. Los Paquetes de Persona estilísticos solo se
cargan desde `~/.config/pedacito/personas/` — nunca desde un directorio `.pedacito/`
no confiable de un repositorio — y cualquier campo que intente alterar permisos,
sandbox, `allow_shell`, `auto_route_allow_hosted` o reglas de verificación se descarta.

## Reportar una vulnerabilidad

Por favor abre un aviso de seguridad privado en el repositorio de GitHub, o escribe a
contact@pedacito.dev, en lugar de un issue público. Incluye la versión de Pedacito
(`pip show pedacito`), tu plataforma, los pasos para reproducirlo y si el
sandbox estaba activo (`pedacito config --doctor`).

## Límites de confianza de v0.9.9

- **`--protect-config` con entorno vacío:** Bajo Linux Landlock con `shared_tmp = false`, la activación exporta `TMPDIR`/`TEMP`/`TMP` escribibles apuntando al directorio temporal de la instancia y mantiene la configuración protegida inmutable ante escrituras directas e hijas. `pdc --protect-config gui` rechaza el shell nativo QtWebEngine con un diagnóstico explícito y recurre al navegador en lugar de fallar.
- **Credenciales sustitutas:** Las claves API alojadas y tokens de servicio reales se inyectan solo dentro de un proxy sustituto de loopback del host para destinos aprobados; los entornos hijos y cargas útiles de herramientas reciben manejadores opacos, los manejadores desconocidos y hosts/redirecciones no aprobados fallan de forma cerrada, y el arranque stdio de MCP limpia las variables de entorno secretas ambientales.
- **Mover/borrar externos intermediados:** `external_move` y `external_delete` son operaciones de broker solo en Python con una puerta de dos pasos bloqueada por defecto, aprobación única de borrados (nunca "Allow Always"), rechazo en modos desatendidos y de cuarentena por contaminación, una lista de denegación estricta (`~/.ssh`, `~/.gnupg`, `~/.bashrc`, `~/.config/pedacito`, `/etc`, `/usr`, `/`, escapes por enlaces simbólicos, denegaciones de política gestionada) sin anulación, y instantáneas registradas en `external_backups/` para revertir con `/undo` movimientos y borrados pequeños reversibles. Los borrados recursivos grandes advierten `Permanent delete - cannot be undone with /undo`. El confinamiento de shell `bwrap`/Landlock no cambia y sigue bloqueando `rm`/`mv` fuera del árbol.
- **Registros de eventos locales frente a informes compartibles:** `.pedacito/events/*.jsonl` conserva rutas literales locales del espacio de trabajo o referencia mientras sigue ocultando secretos; las salidas compartibles de `debug-report` y `--recheck-file` ocultan tanto rutas como secretos.
- **Crítico independiente de solo lectura:** El turno opcional del crítico se ejecuta en contexto fresco con `allow_write = false`, `allow_shell = false` y cero herramientas mutantes expuestas; los hallazgos y brechas se registran sin modificar archivos del proyecto.

## Límites de confianza de v0.9.10

- **Vinculación y revocación del acompañante móvil:** Las cargas QR y URLs manuales de Pair Phone codifican solo la dirección LAN/Tailscale autodetectada del espacio de trabajo — nunca tokens, secretos ni códigos de vinculación. La vinculación usa un código de 6 dígitos de corta duración verificado con `hmac.compare_digest` en tiempo constante, limitación de tasa, tokens portadores HMAC de corta duración y CSRF; el listado y la revocación de dispositivos vinculados permanecen solo en loopback. La guía TLS honesta explica cómo confiar en un certificado real (CA local como mkcert o HTTPS de Tailscale) y nunca aconseja saltarse las advertencias del navegador.
- **Solo lectura por defecto y preajustes acotados:** las nuevas vinculaciones de acompañante son estrictamente de solo lectura (`remote_read_only = true`): las respuestas de permiso, escrituras y acciones de shell devuelven HTTP 403 incluso mediante llamadas directas a la API o tras cambiar a la vista de escritorio. Las concesiones del host (`view_only`, `pause_approve`, `followup_approve`) permanecen acotadas por dispositivo, proyecto/sesión y tiempo con comprobaciones de capacidades en el servidor; las aprobaciones generales, gestión de credenciales, ediciones de política, subidas de presupuesto y shell sin restricciones están estrictamente prohibidas. Las confirmaciones muestran la petición exacta, objetivo, diff, consecuencias y gasto máximo nuevo; las revisiones obsoletas, peticiones repetidas, concesiones caducadas y dispositivos revocados fallan cerrado (`409`/`403`), el bloqueo/suspensión del host o la pérdida de red deshabilita los controles, y no existe cola offline de aprobaciones ni caché sensible persistente del navegador.
- **Depuración visual:** las capturas respetan `PolicyEngine` y `browser_eval_hosts` (loopback seguro por defecto; orígenes externos y redirecciones rechazados) y son estrictamente bajo demanda con cero desorden en la pantalla predeterminada. Los valores sensibles se redactan por unión en texto DOM, estilos calculados, registros de consola, URLs/cabeceras de red, capturas de pantalla y artefactos de repetición; el envío alojado exige una vista previa explícita del backend más consentimiento de un solo uso, y una manipulación o rechazo en replay no envía nada.
- **Modo de seguridad y filtrado de ingreso:** Modo de seguridad es solo defensivo — sin cargas de explotación, fuerza bruta, relleno de credenciales ni escaneo externo no autorizado. Solo se permiten loopback, RFC1918, ULA IPv6 y objetivos Tailscale confirmados; los objetivos públicos/no privados se rechazan cerrado, los escaneos son sin privilegios y sin conexión por defecto, las comprobaciones que requieren elevación informan `skipped — requires elevation`, y remediación/exportación/revisión alojada exigen vista previa más consentimiento explícito (las líneas base son `0o600`, los informes/exportaciones van redactados). El filtrado automático de ingreso elimina OTP/códigos 2FA, enlaces de restablecimiento de contraseña y enlaces de acceso mágico de las entradas de herramientas/MCP/web/registros antes del contexto del modelo, conservando de forma conservadora el contenido numérico/código ordinario.
- **Extensiones y adaptadores LoRA:** los manifiestos de extensión declaran runtime, versión, versión de API, origen, permisos y dependencias de servicio; las instalaciones son offline y explícitas, las versiones incompatibles se rechazan, y las extensiones que fallan o están malformadas no pueden bloquear el arranque del núcleo ni ampliar permisos. Las herramientas/hooks/oyentes/temporizadores gestionados se deshacen de forma determinista en orden inverso de dependencias con cero registros residuales al descargar/desactivar/revertir/fallar, fuera de los límites inmutables de `PolicyEngine` y del proxy sustituto. `lora_adapter` se envía solo a endpoints locales compatibles y nunca a APIs alojadas ni a transportes nativos Responses/Anthropic/Gemini; `pdc trajectories export` escribe JSONL `pedacito.trajectory/1` determinista y redactado por unión.
- **Paridad IDE y MCP:** la detección de `pdc ide` es de solo lectura e inerte, nunca descarga, instala, inicia procesos en segundo plano ni amplía permisos, y registra una activación explícita persistente (`0o600`). El estado opcional de Node/TypeScript es presente/ausente/incompatible; desactivar o quitar todas las integraciones deja intacto el núcleo offline de Python. La reconexión MCP SSE heredada y el descubrimiento/refresco OAuth mantienen un resultado por petición, cero aprobaciones obsoletas y credenciales redactadas (los tokens OAuth permanecen en el llavero del SO).
- **Transportes empresariales (verificados offline):** Los adaptadores de Azure OpenAI, Amazon Bedrock y Google Vertex AI son perezosos y opcionales en **Advanced / Enterprise Providers**, con proxies y raíces CA personalizadas aplicadas fail-closed (la verificación TLS nunca se puede desactivar). Las credenciales permanecen del lado del host como manejadores sustitutos opacos; el almacenamiento headless cifrado AES-256-GCM es `0o600` y falla cerrado ante corrupción, rutas ilegibles/no escribibles o falta de clave, sin reserva en texto plano. El precio empresarial es solo explícito/verificado — los descuentos del proveedor directo y los precios del catálogo nunca se copian, y el precio desconocido se rechaza bajo techos gestionados estrictos antes de salir a la red. Solo se verifican contratos offline/simulados (caducidad de identidad, cambios de proxy/política, raíces CA, almacenes no disponibles, aislamiento sustituto, streaming, cancelación y recibos); las rutas en la nube reales siguen sin verificar/diferidas a 1.x.
