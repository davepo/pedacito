🌐 [English](../CONFIG.md) | **Español**

# Configuración

Pedacito se configura con archivos TOML, un pequeño conjunto de archivos de proyecto y variables
de entorno. Esta guía cubre dónde vive cada ajuste, el archivo de reglas del proyecto, los tokens de esquemas de
color, los perfiles de modelo, la selección de idioma y la referencia completa de ajustes.

## Dónde viven los ajustes

| Ubicación | Alcance | Qué contiene |
|---|---|---|
| `~/.config/pedacito/config.toml` (Linux y macOS), o `%APPDATA%\pedacito\config.toml` (Windows) | Tú, para cada proyecto | Servidores, perfiles, claves de API, valores por defecto. `XDG_CONFIG_HOME` reemplaza a `~/.config`. |
| `<project>/.pedacito.toml` | Un proyecto | Ajustes por proyecto. Los ajustes de ejecución se ignoran hasta que ejecutes `pedacito trust`. |
| `<project>/.pedacito/rules.md` | Un proyecto | Requisitos estrictos que aparecen en cada prompt. Consulta [Reglas del proyecto](#reglas-del-proyecto-pedacitorulesmd). |
| `<project>/.pedacito/config.json` | Un proyecto | Anclaje opcional de tema, como `{"theme": "nord"}`. |
| `themes.json`, junto a la configuración de usuario | Tú | Esquemas de color personalizados y el tema seleccionado. Consulta [Esquemas de color](#esquemas-de-color). |
| `PEDACITO.md`, `AGENTS.md`, `CLAUDE.md`, `.pedacito/instructions.md` | Un proyecto | Convenciones que se leen en cada prompt. Consulta [Instrucciones del proyecto](#instrucciones-del-proyecto). |

Los ajustes se resuelven en capas. Cada capa anula a la anterior: valores por defecto integrados, luego la
configuración de usuario, luego el `.pedacito.toml` del proyecto, luego `--config FILE`, luego `--profile` y por último
las opciones de línea de comandos. Las variables de entorno `PEDACITO_<KEY>` (por ejemplo `PEDACITO_MODEL`) y
`PEDACITO_PROFILE` también se respetan. Los archivos `.pedacito.toml` de proyecto rechazan todas las claves
desconocidas con una sugerencia, mientras que el `config.toml` de usuario rechaza los errores tipográficos cercanos
con una sugerencia y preserva de forma segura las claves personalizadas o de complementos sin aplicarlas a `Config`.

Para ver el valor de cada ajuste y de dónde provino, ejecuta `pedacito config`. Para imprimir la
plantilla anotada, ejecuta `pedacito config --reference`.

## Configurar

```bash
pedacito config --setup     # finds local servers, writes a profile per model
pedacito models scan        # re-run later to add models or servers
pedacito profiles           # see scores and role recommendations
pedacito config --init      # or write a commented starter file
pedacito config             # show every resolved setting and where it came from
pedacito config --reference # print the full annotated template
pedacito config --upgrade   # add newly documented options, commented out
pedacito config --upgrade --dry-run  # preview what would be added
```

`config --upgrade` agrega las opciones que un Pedacito más nuevo documenta pero que tu
archivo no tiene, comentadas, conservando cada ajuste y comentario existente;
`--dry-run` las lista sin escribir.

`config --setup` (y `models scan`) encuentra servidores de modelos locales, LM Studio,
Ollama, Lemonade, llama.cpp, **en cualquier puerto**, identifica cada uno por sus respuestas
en lugar de por su puerto (de modo que dos servidores puedan compartir una máquina), lista sus modelos
y escribe un perfil solo de identidad por modelo, y luego define uno predeterminado. Pasa
`--url` para apuntar a un servidor en otra máquina o a una API alojada; `models scan
--match PATTERN --calibrate quick|full|none` lo vuelve a ejecutar. ¿Prefieres editar a
mano? El archivo es `~/.config/pedacito/config.toml` (Linux/macOS) o
`%APPDATA%\pedacito\config.toml` (Windows); un `XDG_CONFIG_HOME` definido reemplaza a
`~/.config`. Lo mínimo:

```toml
[universal]
vram_gb = 8                             # GPU VRAM on the model server, in GB

[profiles.default]
base_url = "http://localhost:1234/v1"
model    = "your-model-id"              # exact id/name the server reports
```

`vram_gb` es obligatorio para servidores locales (junto con el tamaño del archivo del modelo dimensiona
la ventana de contexto) y no se necesita para APIs alojadas.

Los ajustes se resuelven en capas, cada una anulando a la anterior: valores por defecto integrados →
configuración de usuario → el `.pedacito.toml` del proyecto → `--config FILE` → `--profile` →
opciones de línea de comandos. Las variables de entorno `PEDACITO_<KEY>` (por ejemplo
`PEDACITO_MODEL`) y `PEDACITO_PROFILE` también se respetan. Los archivos `.pedacito.toml` de proyecto
rechazan todas las claves desconocidas con una sugerencia; el `config.toml` de usuario rechaza los
errores tipográficos cercanos con una sugerencia y preserva de forma segura las claves personalizadas
o de complementos sin aplicarlas a `Config`. La sección heredada `[lmstudio]` todavía se acepta como
alias de `[server]`.

## Reglas del proyecto: `.pedacito/rules.md`

`.pedacito/rules.md` es una lista corta y persistente de requisitos para un proyecto. Pedacito
la inserta en cada tarea como **requisitos estrictos**, de modo que el modelo los ve lea o no
los archivos afectados. Úsala para cosas que siempre deben cumplirse, como "all HTTP calls go
through `client.py`" o "never add a dependency without asking".

```markdown
- Use `pytest -q` for tests. Do not change `tests/conftest.py` fixtures.
- Public functions in `src/api/` keep their signatures.
- Do not write to `legacy/`.
```

### Cómo se usa

- El texto se agrega al prompt como `PROJECT RULES (from .pedacito/rules.md; these are hard
  requirements for every task)`.
- El texto está limitado a **6,000 caracteres**. Un archivo más largo se corta con una nota que apunta a
  el archivo.
- Se guarda en caché por fecha de modificación del archivo, de modo que editarlo surte efecto en la siguiente tarea.

### Edítala

- **GUI:** abre el editor de reglas del proyecto, que guarda el archivo.
- **TUI:** `/rules` muestra las reglas actuales. `/rules set TEXT` las reemplaza y `/rules clear`
  vacía el archivo.
- **Cualquier editor:** el archivo es Markdown simple.

### Compártela con tu equipo

Pedacito agrega `.pedacito/` al `.gitignore` del proyecto en la primera ejecución, de modo que `rules.md` se ignora
por defecto. Para confirmarlo en el repositorio, reemplaza la línea `.pedacito/` con estas dos líneas:

```gitignore
.pedacito/*
!.pedacito/rules.md
```

### Las reglas comparadas con otros archivos de instrucciones

| Archivo | Se muestra cuando | Úsalo para |
|---|---|---|
| `.pedacito/rules.md` | Cada tarea, como requisitos estrictos | Invariantes que siempre deben cumplirse |
| `PEDACITO.md`, `AGENTS.md`, `CLAUDE.md` | Cada tarea, limitado a 2,000 caracteres | Comandos de compilación y prueba, estilo, directorios que evitar |
| `.pedacito/rules/*.md` | Solo cuando el modelo lee un archivo coincidente | Reglas para un área, con frontmatter `paths:` |
| `.pedacito/memory.md` | Cada tarea, como pistas y no como verdad | Hechos aprendidos de ejecuciones anteriores |

## Esquemas de color

La GUI y la TUI comparten un motor de temas (`pedacito/themes.py`). Un tema son exactamente **diez
tokens de color hexadecimales**. Cada token es `#rgb` o `#rrggbb`. Todos los tokens son obligatorios, y un
token desconocido se rechaza, de modo que un error tipográfico no pueda perder un color en silencio.

| Token | Pinta |
|---|---|
| `bg` | El fondo principal |
| `surface` | Paneles y tarjetas |
| `surface_alt` | Entradas, estados de hover y superficies elevadas |
| `text` | Texto principal |
| `muted` | Texto secundario |
| `accent` | Color de marca y de la acción principal |
| `border` | Divisores y bordes |
| `success` | Estado de éxito |
| `warning` | Estado de precaución |
| `danger` | Errores y fallos |

El motor incluye nueve esquemas integrados, el mismo conjunto que ofrece la GUI: `slate` (el predeterminado,
GitHub Dark), `light` (GitHub Light), `daylight` (papel cálido), `nord` (oscuro moderno), `midnight`
(alto contraste), y cuatro paletas de los años 90: `jazz_solo`, `trapper_keeper`, `memphis_arcade` y
`windbreaker`. En la TUI, `/theme` los lista y `/theme NAME` cambia y guarda la elección.
En la GUI, el botón de paleta de la barra superior abre el Theme Manager, que lista los mismos
esquemas y tus temas personalizados.

La clave `gui_theme` en `config.toml` contiene uno de los mismos once nombres (los nueve anteriores más el par de alto contraste WCAG AAA `high_contrast_dark` y `high_contrast_light`, con 7:1 o más en todo el texto); el selector de Settings de la GUI
y las etiquetas de esquema del Theme Manager la escriben ambos. Un navegador sin preferencia `gui_theme`
sigue el tema seleccionado en el Theme Manager o en la TUI (`themes.json`); las paletas personalizadas se
guardan allí también. Una preferencia guardada que nombra un preajuste heredado eliminado recurre a `slate`.

La etiqueta Active del Theme Manager sigue a `gui_theme` siempre que se pinta un esquema nativo de CSS; un `/theme` elegido en la TUI no puede cambiarla.

**Alto contraste (cualquier tema).** `gui_high_contrast = true` (o el interruptor Alto contraste en Settings o en el Theme Manager, o `/theme high-contrast on` en la TUI) aplica una transformación WCAG AAA a la paleta activa: las superficies se acercan al negro o al blanco, cada color de texto (`text`, `muted`, `accent`, `success`, `warning`, `danger`) alcanza 7:1 frente a las tres superficies, el borde alcanza 3:1 y los anillos de foco pasan a un contorno nítido de 2px. La TUI lee el mismo interruptor desde `themes.json`, así que ambas interfaces coinciden.

### Crea un esquema personalizado

Los esquemas personalizados viven en `themes.json`, junto a tu configuración de usuario. Puedes crear uno desde el
Theme Manager de la GUI, o escribir el archivo a mano:

```json
{
  "active_theme": "midnight-ink",
  "custom_themes": {
    "midnight-ink": {
      "bg": "#0f1020",
      "surface": "#171a2e",
      "surface_alt": "#22263f",
      "text": "#e6e8f5",
      "muted": "#9aa0c3",
      "accent": "#8ab4ff",
      "border": "#2c3152",
      "success": "#8fd3a0",
      "warning": "#f0c674",
      "danger": "#ff7b8a"
    }
  }
}
```

Un tema personalizado no puede reutilizar un nombre integrado. Una entrada editada a mano que falla la validación se omite,
de modo que una entrada incorrecta no impida que la aplicación inicie.

### Ancla un tema a un proyecto

Para usar un esquema distinto en un repositorio, crea `<project>/.pedacito/config.json`:

```json
{"theme": "nord"}
```

Un anclaje de proyecto válido anula el tema seleccionado globalmente solo en ese proyecto. La
selección global no cambia para ningún otro proyecto.

## Caché de prompts alojada

Pedacito mantiene estable el prefijo del prompt (el prompt del sistema y el primer turno del usuario
son idénticos byte a byte dentro de una recolección), de modo que un proveedor alojado que guarda en caché por su cuenta
lo reutiliza entre pasos automáticamente. Una tabla de proveedores coincide con el host de
`base_url` y decide el modo de caché, además de algunas peculiaridades de compatibilidad:

| Host | Caché | Qué define Pedacito |
|---|---|---|
| `api.deepseek.com` | Automática (implícita) | nada extra; lee tokens de acierto/fallo |
| `api.openai.com` | Automática para prompts ≥ 1024 tokens | `prompt_cache_key` enruta a una caché caliente |
| Qwen / DashScope | Implícita automática; explícita opcional | marcadores `cache_control` en modo `explicit` |
| `api.anthropic.com` | Explícita optativa (nativa) | `/v1/messages` nativo con marcadores `cache_control` (hasta 4 puntos de corte, TTLs `5m`/`1h`), `json_mode = "schema"`; la temperatura por debajo de 1 se omite (Claude 4.7+). Consulta `anthropic_native` para volver a la capa compatible con OpenAI |
| Moonshot, Gemini, xAI, Groq | Automática / implícita | nada extra; los aciertos se cuentan cuando se devuelven |

Con `anthropic_native = true` (el valor por defecto) la propia API de Anthropic usa el
transporte nativo `/v1/messages` en lugar de la capa compatible con OpenAI. Pedacito coloca
marcadores `cache_control` explícitos en el prefijo estable (hasta 4), respeta el TTL
`5m` / `1h` de `prompt_cache_ttl` e informa `cache_read_input_tokens` y
`cache_creation_input_tokens` de la respuesta como lecturas y escrituras de caché.
El razonamiento extendido, las llamadas a herramientas y las imágenes también usan el
formato nativo. Define `anthropic_native = false` para volver a la capa compatible con OpenAI.

Define `prompt_cache` para anular la tabla por perfil:

```toml
[profiles.qwen]
prompt_cache = "explicit"   # auto (the table decides) | implicit | explicit | off
prompt_cache_ttl = "5m"     # explicit-mode breakpoint TTL: "5m" or "1h"
prompt_cache_key = "auto"   # a stable hash of project + profile + model, sent
                            # only where the provider accepts it; "" = nothing
```

Las escrituras de caché se facturan por separado de las lecturas: define
`price_cache_write_per_mtok` para contarlas en el costo. `pedacito config --doctor`
sondea el proveedor activo e informa la caché como *observed*, *not observed*
o *explicit-only* (las cachés estilo DeepSeek persisten de forma asíncrona, así que "not
observed" no es "unsupported").

## Registro de proveedores y evidencia de capacidades

Un solo registro en `pedacito/providers.py` respalda los perfiles alojados, los
runtimes locales y el catálogo de alta rápida de la GUI. El lado alojado cubre
OpenAI, Anthropic, Google Gemini, DeepSeek, Qwen/DashScope, OpenRouter, Groq,
Mistral, Moonshot/Kimi, xAI, Together, Cerebras, Fireworks, MiniMax, Z.ai/GLM,
NVIDIA NIM, Hugging Face, DeepInfra, Nebius, SambaNova, Hyperbolic, Lambda,
Perplexity y LiteLLM. Los runtimes locales incluyen LM Studio, Ollama, llama.cpp,
vLLM, Lemonade/lemond, Strata/Avalon, MLX-LM, SGLang, TabbyAPI, KoboldCpp y
LocalAI. El diálogo Add Hosted Provider de la GUI conserva su subconjunto estable
de siete entradas de alta rápida (OpenAI, DeepSeek, Qwen/DashScope, Google
Gemini, Mistral, OpenRouter y Strata).

La coincidencia de host es exacta: una entrada coincide con su nombre de host o
con un sufijo delimitado por puntos (`.example.com`, `*.example.com`), nunca con
una subcadena. `notapi.openai.com`, `api.openai.com.attacker.test` y
`api.openai.com@evil.test` siguen siendo endpoints personalizados.

Las capacidades son de tres estados: `None` significa desconocido, nunca
soportado. `providers.get_capabilities(base_url, model)` combina la evidencia del
catálogo, los metadatos de contexto/salida de models.dev en caché y los rechazos
observados en vivo por las escaleras de JSON Schema y aceleración. No realiza
E/S de red. Un sondeo solo se ejecuta con consentimiento explícito
(`allow_probe=True`), envía una petición mínima y acotada, no sigue redirecciones
(las credenciales nunca cruzan un límite de redirección) y guarda el resultado
24 horas en `provider_capabilities.json` junto a `config.toml`. La clave de caché
es la URL normalizada más el modelo exacto más un hash de identidad de
autenticación; no contiene claves de API, prompts, salidas de herramientas ni
credenciales. El uso sin conexión nunca sondea automáticamente.

Azure OpenAI, AWS Bedrock y Google Vertex son entradas del catálogo marcadas
**solo pasarela**: sus protocolos nativos de autenticación y endpoint no están
implementados aquí, así que solo funcionan detrás de una pasarela compatible con
OpenAI configurada y se informan como `unverified`, no como verdes. No cuentan
como integraciones nativas soportadas.

El estado de razonamiento se conserva entre turnos de herramientas del asistente
en todos los transportes: `reasoning_content` compatible con OpenAI, bloques de
pensamiento de Anthropic con sus firmas, y partes de pensamiento de Gemini /
`thoughtSignature`. Se reproduce como metadatos del protocolo, nunca se mezcla
con el contenido visible ni se escribe en registros o en la caché de
capacidades.

## Las APIs alojadas conservan su propio muestreo

Un proveedor alojado ajusta el muestreo por modelo por sí mismo, así que Pedacito deja de dictarlo:
cualquier perfil cuyo `base_url` no sea un servidor local (loopback o LAN) no recibe
**ni `temperature`, ni `top_p`, ni `top_k`, ni `min_p`, ni `repeat_penalty`** por defecto,
incluidas las claves de la tabla `sampler`. Se aplican los valores por defecto ajustados del proveedor,
que son los que usa su propia interfaz de chat. Las claves que no son de muestreo, como `seed`, siguen
pasando, y `presence_penalty` nunca se elimina.

Dos opciones voluntarias, ambas envían **solo** `temperature` (las otras cuatro claves siguen
omitidas en cualquier caso):

```toml
send_temperature_to_hosted = true   # send the configured temperature anyway
hosted_temperature = 1.0            # or pin one value for hosted endpoints,
                                    # globally or in a profile; it wins over
                                    # phase overrides (e.g. 1.0 for Claude)
```

Los servidores locales conservan cada valor configurado. La fase de respuesta usa por defecto
`temperature_answer = 0.3`: lo bastante fría para copiar el texto SEARCH exactamente, lo bastante
cálida para escapar de los bucles degenerados textuales en los que un `0.0` voraz congelaba a los modelos
locales débiles; y las tareas creativas/de diseño se ejecutan a ≥ 0.6 (consulta
[Modo creativo / de diseño](USAGE.md#modo-creativo--de-diseño)). Cuando una respuesta local aún
se repite, el reintento recibe un suave empujón de `presence_penalty = 0.15`
en lugar de una temperatura fría o una penalización de repetición pesada.

## Endpoints locales, LAN y Tailscale

Toda decisión que depende de "¿es este un servidor local?" pasa por un único predicado, así que la
heurística de nivel, las reglas de muestreo, las claves de aceleración y la comprobación de tarjetas
obsoletas coinciden. Un endpoint cuenta como local cuando su host es loopback, un nombre `.local`, una
dirección RFC 1918 (`10/8`, `172.16/12`, `192.168/16`), una dirección de Tailscale u otra CGNAT RFC 6598
(`100.64.0.0/10`), una dirección link-local, una dirección IPv6 unique-local (`fc00::/7`), o una etiqueta
de proveedor que nombra un runtime local:

```toml
[profiles.homebox]
base_url = "http://100.101.102.103:1234/v1"   # una dirección de Tailscale cuenta como local
model = "qwen3.5-27b"
```

Los endpoints locales conservan el muestreador local, `cache_prompt` y las reglas de MoE local.
Una tarjeta de modelo local que no tenga temperatura calibrada se marca como **obsoleta**, así que ejecuta
`pedacito calibrate --recalibrate` una vez después de actualizar a v0.3.3.

## Aceleración de inferencia local

La caché alojada reutiliza un prefijo del lado del proveedor; un servidor autoalojado puede hacer
lo mismo localmente, y Pedacito se lo pide con dos claves del servidor de llama.cpp
(entendidas por LM Studio, el servidor de llama.cpp, Lemonade, vLLM y la superficie OpenAI de Ollama):

```toml
[profiles.local]
enable_prompt_cache = true      # send cache_prompt (default: true)
enable_prompt_lookup = false    # send prompt_lookup_num_tokens (default)
prompt_lookup_num_tokens = 10   # draft span length when speculation is on
```

`cache_prompt` mantiene caliente el prefijo KV entre pasos de recolección, de modo que el
prefijo de conversación repetido no se vuelva a hacer prefill en cada llamada de búsqueda.
`prompt_lookup_num_tokens` activa la decodificación por búsqueda de n-gramas en el prompt: el borrador
proviene del propio prompt, lo que rinde en salidas con mucha copia (los bloques SEARCH
citan líneas de código fuente que están ahí mismo en el contexto).

Se cumplen tres propiedades de seguridad: las claves se adjuntan solo a endpoints que
autoalojas (loopback, una dirección LAN en el rango RFC1918 / CGNAT / unique-local de IPv6,
un nombre `.local` o una entrada de proveedor que nombra un runtime local), de modo que una
API alojada nunca las ve; un 400 o 422 que llega mientras alguna de las claves está
adjunta se trata como un rechazo, la petición se reenvía una vez sin ellas
y la denegación se recuerda por par servidor+modelo, de modo que las llamadas posteriores empiecen
sin ellas (una petición desperdiciada, una sola vez, en servidores anteriores a las claves); y una
clave que escribas tú mismo en la tabla `[sampler]` del perfil es del usuario, no
nuestra, y se deja en paz.

## Caché KV de prefijo persistente y decodificación especulativa

La aceleración optativa que se apoya en las claves de inferencia local anteriores
queda desactivada hasta que la actives (`kv_cache_persist = false` por defecto), de modo que
una instalación predeterminada se comporta exactamente igual que antes:

- `kv_cache_persist = true` pide a un servidor llama.cpp que guarde su caché KV del slot
  (`POST /slots/{id}?action=save`) bajo un nombre de archivo derivado del SHA-256 del prefijo
  estable `messages[0:2]` (`<sha256[:16]>.bin`), y que lo restaure
  (`POST /slots/{id}?action=restore`) antes de la siguiente ejecución. Así, un proyecto
  arranca en caliente reproduciendo el prefijo de mapa/tarea en caché en lugar de
  re-prefillarlo. Cada llamada está limitada en el tiempo y es de mejor esfuerzo: un servidor
  sin la API de slots se omite en silencio.

> **Retiradas en v0.8.1 (WP-8106):** las claves de configuración `draft_model`,
> `draft_profile` y `prefix_affinity_routing` se eliminaron porque ninguna ruta de
> ejecución las leía. Los ayudantes de decodificación especulativa y afinidad de
> prefijo en `pedacito/inference_opt.py` siguen disponibles como funciones de
> biblioteca que reciben argumentos explícitos. Los archivos de configuración
> antiguos siguen cargando: las claves retiradas se aceptan y se ignoran.

`pedacito profile --advise` imprime las banderas de servidor conscientes del hardware con las
que debería ejecutarse el modelo activo — la descarga de capas `-ngl`, la cuantización KV
`-ctk`/`-ctv`, la atención flash `-fa` y `--n-cpu-moe` para un MoE por niveles —, totalmente
sin conexión, y lo dice en lugar de adivinar cuando la VRAM es desconocida.

## Servidores MCP con nombre

Más allá de la lista heredada `mcp_servers = ["command", ...]` detrás de la acción
`mcp`, Pedacito puede llegar a servidores **con nombre** declarados como tablas, y se los
entrega al modelo mediante una sola acción `mcp_call`:

```toml
enable_mcp = true                       # the whole bridge; default true

[mcp_servers.docs]
command = "python"                      # stdio transport: argv, no shell
args = ["-m", "docs_server"]
env = "DOCS_DB=~/docs.db"               # or a JSON object { "K": "V" }
trusted = false                         # true: calls run without asking
enabled = true                          # false: park this server

[mcp_servers.jira]
url = "http://127.0.0.1:8000/mcp"       # Streamable HTTP instead of stdio

# Extras de MCP 2.0 (opcionales, sujetos a confianza con la tabla del servidor):
# scopes = ["docs:read"]                 # scopes OAuth para este servidor
# oauth = { client_id = "...", authorization_url = "...",
#           token_url = "...", keyring_account = "mcp-jira" }
# allow_sampling = false                 # muestreo iniciado por el servidor, opcional
# allow_elicitation = false              # elicitación iniciada por el servidor, opcional
```

Los servidores MCP 2.0 también pueden anunciar **anotaciones de riesgo de herramienta** —
`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint` — que el puente pliega en un
`risk_level` de `low`/`medium`/`high`. Una herramienta anotada con
`destructiveHint` u `openWorldHint` (o que corre en un servidor no marcado como `trusted`)
siempre consulta al intermediario de permisos antes de ejecutarse; `auto-safe` jamás puede
aprobarla automáticamente.

Para servidores HTTP Streamable, **OAuth 2.1 + PKCE** (`client_id`, `authorization_url`,
`token_url`) guarda el token en tu llavero del sistema (servicio `pedacito-mcp-oauth`, vía el extra
opcional `keyring`) y lo refresca automáticamente antes de cada petición. `pdc mcp login
<nombre>` / `pdc mcp logout <nombre>` dirigen el flujo. El `sampling/createMessage` y el
`elicitation/create` iniciados por el servidor se deniegan salvo que ese servidor ponga
`allow_sampling = true` / `allow_elicitation = true` *y* el intermediario de permisos lo apruebe.

Cuando un servidor expone más de cuatro herramientas, el puente cambia el catálogo por una única
acción ligera `tool_search` que devuelve las mejores coincidencias a demanda, preservando el
presupuesto de ≤4 herramientas activas para modelos 4B–9B sin mutar jamás los dos primeros
mensajes de la conversación. El texto devuelto por cada llamada se limita a unos
`max_read_tokens` tokens con una nota de truncamiento.

```bash
pedacito mcp list        # lo que el puente ve para este proyecto, vista podada
pedacito mcp status      # transporte, confianza, scopes, oauth, muestreo por servidor
pedacito mcp login docs  # OAuth login para un servidor con tabla oauth
pedacito mcp restart docs  # descarta la sesión y el listado en caché de un conector
pedacito mcp test docs   # sondea las herramientas de un servidor con nombre (alias: pedacito mcp probe docs)
pedacito mcp remove docs # elimina una tabla de servidor con nombre de la configuración seleccionada
pedacito mcp serve --root .   # expone las herramientas de solo lectura de Pedacito por stdio
```

Todo se **poda por tarea**. Una vez por sesión el puente lista las herramientas de cada
servidor habilitado (con un presupuesto de 5 segundos por servidor; un servidor caído
simplemente no aporta nada), puntúa los nombres y descripciones de las herramientas frente
al texto de la tarea e inyecta como máximo cuatro coincidencias como firmas de una línea en
el prompt de recolección. `mcp_call` se ofrece en el esquema de acciones solo cuando al
menos una herramienta coincide, y el modelo solo puede llamar a lo que se le mostró: las
herramientas irrelevantes de un servidor cargado son invisibles, y el esquema predeterminado
para quienes no configuran nada permanece idéntico byte a byte.

Todo pasa por **permiso por llamada**. Un servidor marcado `trusted = true` se ejecuta en
silencio; en cualquier otro servidor cada llamada consulta al intermediario de permisos con
el servidor, la herramienta y los argumentos exactos en el diálogo (categoría **MCP Tool**),
y un rechazo devuelve un texto fijo que indica al modelo que continúe solo con las
herramientas locales del repositorio. El texto devuelto se limita a unos `max_read_tokens`
tokens con una nota de truncamiento. Los archivos `.pedacito.toml` de proyecto no pueden
definir servidores sin confianza previa (la misma compuerta de confianza que `hooks` y los
ajustes de shell): los servidores con nombre provienen de tu configuración de usuario o de
un proyecto en el que hayas confiado explícitamente.

```bash
pedacito mcp list        # lo que el puente ve para este proyecto, vista podada
```

En la GUI, **⚙ Settings → MCP Servers** agrega, edita, prueba, habilita, confía
y elimina servidores con nombre sin editar TOML a mano; se escriben en tu
configuración de usuario (un archivo de proyecto necesita confianza primero). El mismo listado de herramientas
se sirve en `GET /api/mcp/tools`. Consulta
[Técnicas §30](../../TECHNIQUES.es.md)
para saber por qué la poda tiene esta forma.

## Búsqueda web conectable (`web_search`)

`web_search` corre sobre una pila de proveedores conectables en vez de un único motor fijo:

| Ajuste | Predeterminado | Significado |
|---|---|---|
| `web_search_provider` | `searxng` | `searxng`, `brave`, `tavily`, `exa`, `google`, `deepseek` o `ddg`. |
| `searxng_url` | `""` | Endpoint JSON de SearXNG autohospedado (`http://host:8888`). Debe pasar la protección SSRF salvo que esté en `fetch_allowed_hosts`. |
| `web_search_api_key_env` | `""` | Variable de entorno con la clave de brave/tavily/exa/google/deepseek. |
| `web_search_allow_domains` | `[]` | Restringe los resultados a estos dominios (coincidencia por sufijo). |
| `web_search_deny_domains` | `[]` | Nunca devuelve resultados de estos dominios. |

```toml
web_search_provider = "searxng"
searxng_url = "http://127.0.0.1:8888"   # o un proveedor hospedado + env de api key
web_search_allow_domains = ["docs.python.org"]
web_search_deny_domains = ["example.com"]
```

`searxng` es el predeterminado cuando `searxng_url` está configurado; sin él (y sin una clave
de API para otro proveedor) la búsqueda cae a DuckDuckGo. Cada petición se ancla contra SSRF
(`webfetch._PinnedAdapter`, `trust_env=False`, `allow_redirects=False`), los resultados llevan
citas numeradas `[1]`…`[N]`, y el turno que los lee queda marcado como contaminado para la
política de cuarentena. Todas estas claves son sumideros de ejecución/red, así que el
`.pedacito.toml` de un proyecto no confiable no puede establecerlas hasta `pedacito trust`.

## Modo de contaminación / cuarentena (`taint_mode`)

`taint_mode` (`"off"` | `"warn"` | `"strict"`, predeterminado `"warn"`) controla qué ocurre
después de que un turno observa contenido externo no confiable — un `web_search`, un `fetch`
o la respuesta de un servidor MCP no confiable:

* `"off"` — nunca poner en cuarentena.
* `"warn"` — poner el turno en cuarentena solo cuando la observación dispara la detección de
  inyección (frases con forma de instrucción dirigidas al asistente).
* `"strict"` — cuarentena después de *cualquier* observación externa.

Un turno en cuarentena no puede aprobar automáticamente una capacidad que muta (`shell`,
`write`, exfiltración de red, herramientas MCP destructivas): se omiten `auto-safe` /
`auto-classified` y la acción debe pasar por la aprobación explícita del intermediario de
permisos, o fallar cerrado en modo desatendido con un evento `taint_quarantined`. `taint_mode`
es un interruptor de ejecución, así que un archivo de proyecto necesita `pedacito trust` para cambiarlo.


## Oráculo de API sin conexión (`api_oracle_exec`)

Cuando una tarea nombra una biblioteca que los manifiestos del proyecto
declaran exactamente, el ciclo de recolección ofrece una acción `api` de solo
lectura. Responde con la versión del paquete y las firmas públicas exactas de
las declaraciones estáticas: archivos `.pyi` y `.py` de Python más metadatos de
distribución, y archivos `node_modules/**/*.d.ts` contenidos en el proyecto.
Nunca importa el código del paquete, ejecuta un script del paquete ni hace una
petición de red, y una búsqueda sin resultados se informa como **desconocida**,
no como prueba de que la API no exista.

`api_oracle_exec = true` (desactivado por defecto) enriquece opcionalmente un
fallo estático ejecutando la cadena de herramientas resuelta: `go doc`,
`cargo metadata --offline --no-deps` o el `inspect` del intérprete del
proyecto. Esa ruta también necesita `allow_shell` y una política que lo
permita; los comandos son solo argv, están limitados por el plazo de la tarea,
su salida está acotada y se etiquetan como derivados de ejecución en la
respuesta. La configuración de un proyecto no puede activarlo hasta que
ejecutes `pedacito trust`.

```toml
api_oracle_exec = true   # solo con allow_shell; la indexación estática no necesita ninguno
```

El índice se cachea en `.pedacito/cache/api/` por paquete, identidad del
entorno, versión y hashes de contenido de declaraciones/archivos de bloqueo.
Los registros de caché solo guardan metadatos de símbolos, se redactan sus
secretos, tienen límites de tamaño y elementos y se reemplazan de forma
atómica; un cambio de versión o de declaración invalida la clave anterior. La
caché no sustituye la lectura del código fuente del proyecto, y un resultado
derivado de ejecución nunca se reutiliza después de retirar el consentimiento.

## Notificaciones (`notify_desktop`, `notify_bell`, `notify_gui`, `notify_webhook_url`, `notify_webhook_events`)

Pedacito puede avisarte cuando una ejecución termina, falla, necesita una decisión de
permiso o alcanza un presupuesto. Hay cuatro canales, cada uno con su propio ajuste:

| Ajuste | Por defecto | Qué hace |
|---|---|---|
| `notify_desktop` | `false` | Aviso de escritorio: `notify-send` en Linux, `osascript` en macOS, PowerShell en Windows. Se omite en silencio en una máquina sin pantalla o si falta la herramienta. |
| `notify_bell` | `false` | Campana del terminal (BEL), solo si el terminal es un TTY. |
| `notify_gui` | `true` | Aviso emergente en la GUI del navegador. |
| `notify_webhook_url` | `""` | `POST` en JSON a esta URL. Vacío desactiva el webhook. |
| `notify_webhook_events` | `["done", "failed", "permission", "budget"]` | Eventos que recibe el webhook. |

Eventos: `done` (una ejecución terminó), `failed` (una ejecución lanzó un error),
`permission` (hay una solicitud de permiso esperando tu decisión) y `budget` (un
presupuesto de coste, tokens o pasos detuvo la ejecución). Los canales de escritorio,
campana y GUI avisan de los cuatro eventos; solo el webhook filtra por
`notify_webhook_events`. La GUI avisa de sus propias ejecuciones, y el daemon en
segundo plano avisa cuando termina una sesión en segundo plano.

El webhook tiene reglas propias:

- `notify_webhook_url` es un ajuste de ejecución. El `.pedacito.toml` de un proyecto
  no puede fijarlo, y solo se respeta tras `pedacito trust` (o desde tu configuración
  de usuario).
- La dirección pasa por el mismo guardián SSRF que `fetch`: las direcciones de bucle
  local, privadas, de enlace local y de metadatos se rechazan salvo que el host figure
  en `fetch_allowed_hosts`. La conexión queda fijada a la dirección que se comprobó.
- La petición expira a los 5 segundos y nunca bloquea la ejecución.
- El cuerpo incluye `source`, `event`, `title`, `body`, `session_id`, `project`,
  `cost_usd` y `timestamp`. El título y el cuerpo se redactan de secretos antes de salir
  de Pedacito, y el cuerpo se vuelve a escanear antes de enviarlo.

```toml
notify_gui = true
notify_desktop = true
notify_webhook_url = "https://hooks.example.com/pedacito"
notify_webhook_events = ["failed", "permission"]
```

## Programador local y vigilante de archivos (`schedules`, `watch_rules`)

`pedacito schedule` ejecuta tareas cron locales y `pedacito watch` ejecuta una
tarea cuando cambian archivos. Gestiónalas con la CLI (`pdc schedule add`,
`pdc watch`): el programador persiste su propio almacén (`schedules.json`) y el
vigilante construye su regla desde la línea de comandos.

> **Retiradas en v0.8.1 (WP-8106):** los campos de configuración `schedules` y
> `watch_rules` se eliminaron porque ninguna ruta de ejecución los leía (la CLI
> es dueña de los almacenes). Los archivos de configuración antiguos siguen
> cargando: las claves retiradas se aceptan y se ignoran.

Cada ejecución activada — una tarea vencida o un cambio en un archivo vigilado —
ejecuta `pedacito ask` bajo la protección compartida: un bloqueo de proyecto entre
procesos, la compuerta D14 de sandbox de SO (rechazada cuando no hay backend
activo), aislamiento en worktree para repositorios git, un tope de coste/tiempo
`RunBudget`, `redact` en registros y notificaciones, y un `notify.dispatch` en
done/failed/budget.

## Hooks

Los hooks ejecutan tu propio programa en momentos bien definidos:

```toml
hooks = { post_edit = ["ruff format {file}"], pre_edit = ["./scripts/guard.sh"] }
```

Eventos: `session_start`, `pre_task`/`post_task`, `pre_tool`/`post_tool`,
`pre_edit`/`post_edit`, `pre_run`/`post_run`, `pre_compact`/`post_compact`,
`notification`.

El protocolo es JSON simple, sin ABI de plugins: el hook recibe un objeto JSON por
stdin (`{"event", "cwd", ...campos del evento}`) y puede responder por stdout con
`{"decision": "allow" | "deny", "message": "...", "context": "..."}`. Un
hook `pre_*` deniega con una decisión `deny`, o con el código de salida 2 y la
razón en stderr. El texto que imprime un hook (el campo `context`, o stdout simple
tras un evento `post_*`) se devuelve al modelo.

Los hooks se ejecutan como un argv, nunca mediante un shell, en la raíz del proyecto, con el
entorno depurado más `PEDACITO_EVENT`, y un tiempo límite (`hook_timeout`,
10 segundos por defecto). Los marcadores `{file}` / `{files}` se expanden a partir del
evento. Un hook que falla o excede el tiempo es una advertencia, no un error. Los hooks del propio
`.pedacito.toml` de un proyecto solo se ejecutan después de `pedacito trust`.

### Comandos del ciclo de vida del servidor

Los `load_cmd` / `unload_cmd` de un perfil local son la alternativa cuando la API de
ciclo de vida propia del runtime no puede cargar o descargar el modelo. Se ejecutan como un argv, nunca
mediante un shell, con el mismo entorno depurado que los hooks
(`scrub_env` / `env_passthrough`), un tiempo límite de 120 segundos y las
sustituciones textuales `{model}` / `{server}`. También reciben:

| Variable | Valor |
|---|---|
| `PEDACITO_SERVER_NAME` | el nombre del servidor configurado, o su URL base cuando no tiene nombre |
| `PEDACITO_MODEL_PATH` | el id o ruta del modelo pasado a la acción de carga/descarga |

Ninguno de los nombres es un ajuste de Pedacito, de modo que no puede eclipsar una anulación de configuración
`PEDACITO_<KEY>`. Con `scrub_env = false` estos comandos heredan el entorno
ambiental; agregar un nombre o un patrón `PREFIX*` a `env_passthrough` expone
solo esa variable mientras la depuración con lista permitida sigue activa. Un archivo de proyecto necesita
`pedacito trust` antes de que se ejecuten sus `load_cmd` / `unload_cmd`.

En **Lemonade Server**, un modelo cargado puede fijarse para que su expulsión LRU lo
omita. En la GUI abre **Servers**, elige el modelo residente en una fila de Lemonade y
haz clic en **Pin** o **Unpin**; en la TUI usa `/servers pin SERVER [MODEL]` o
`/servers unpin SERVER [MODEL]`. Pedacito llama a `POST /internal/pin` de Lemonade con
`{"model_name": "...", "pinned": true|false}` y
prueba `/api/v1/internal/pin` cuando una compilación solo responde a esa grafía. Cuando
`LEMONADE_ADMIN_API_KEY` está definido, se usa para este endpoint interno;
de lo contrario se aplica la clave normal de Lemonade o el `api_key` del perfil. El
modelo debe estar ya cargado. Los demás runtimes locales no tienen concepto de fijación, así que la
acción es una operación nula allí.

Cuando `auto_evict_servers` está activado (el valor por defecto), Pedacito descarga los residentes de los
*otros* servidores locales antes de que comience una ejecución. Primero lee el `/v1/health` de cada servidor
Lemonade; un residente fijado nunca se descarga con ese protocolo.
Solo se descargan los residentes sin fijar del mismo servidor, y los ids fijados
se informan en la lista `skipped` del protocolo. Los demás runtimes no exponen estado de fijación,
así que conservan el comportamiento existente de descargar todo.

## Memoria, skills e instrucciones

### Memoria, reglas y skills

Pedacito puede recordar lo que aprendieron las ejecuciones anteriores, como markdown simple que puedes
editar o eliminar:

- **Memoria** (`.pedacito/memory.md`, más un `memory.md` a nivel de usuario junto a tu
  configuración) contiene hechos breves bajo Commands / Conventions / Landmines / Notes.
  El modelo agrega uno con `remember`; tú también puedes:
  `pedacito memory PROJ --add "command: run tests with pytest -x"`.
  `pedacito memory PROJ` lista lo que se recuerda, `--forget TEXT` elimina
  las líneas coincidentes, y `--global` cambia cualquiera de los dos al archivo a nivel de usuario.
  Las líneas se deduplican, se limitan por categoría,
  los secretos se enmascaran, y cualquier cosa que suene a una instrucción para un
  asistente se rechaza. Se le muestra al modelo como *pistas, no verdad*.
- **Reglas** (`.pedacito/rules/*.md` con una línea de frontmatter `paths: src/api/*.py`,
  y archivos `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` anidados) se muestran solo cuando el modelo
  lee un archivo coincidente, y los archivos anidados de las rutas objetivo que nombra una tarea
  también se resuelven de antemano, de la raíz a la hoja. Pedacito también administra automáticamente archivos de reglas `auto_*.md` aquí
  (lecciones de reparación promovidas desde `micro_facts.json`; consulta
  [Lecciones de reparación](ARCHITECTURE.md#lecciones-de-reparación-y-trampas-del-repositorio)): cualquier cosa sin la
  marca de frontmatter `auto_generated: true` nunca es escrita ni eliminada por él.
- **Skills** son procedimientos con nombre (`.pedacito/skills/NAME/SKILL.md` o
  `.pedacito/skills/NAME.md`, y las mismas dos estructuras bajo `skills/` junto a
  tu configuración). El modelo ve un catálogo de una línea y carga el texto de una skill solo
  cuando lo necesita; además, las 2 mejores coincidencias de disparadores para una tarea se
  inyectan de antemano, limitadas a 1,200 caracteres de texto de lista de verificación. Vienen
  diecinueve iniciales incluidas: `add-a-test`, `fix-a-failing-test`, `refactor-safely`,
  `review-my-diff`, `find-dead-code`, `surgical-symbol-edit`,
  `frontend-dom-audio-debug`, `safe-multi-file-rename`, `fastapi-rest-endpoint`,
  `canvas-svg-2d-3d`, `sqlite-sql-migrations`, `async-concurrency-safety`,
  `security-ssrf-xss-hardening`, `i18n-localization-catalog`,
  `parser-lexer-state-machine`, `performance-memory-profiling`,
  `modern-web-design-ui`, `desktop-gui-and-games` y `safe-git-commit`.
  `pedacito skills list` las muestra todas con una insignia de alcance (bundled / user /
  project). Las skills son texto de prompt; nada en una carpeta de skill se ejecuta jamás.
- **Skills personalizadas** son tuyas para escribir: `pedacito skills add NAME
  --description "..." --triggers "k1,k2" --body "1. ..."` guarda una en el
  proyecto (o `--global` para la biblioteca del usuario), `pedacito skills draft "Skill
  for Alpine.js dark-mode components"` deja que el modelo activo escriba toda la
  skill a partir de una frase, `pedacito skills show NAME` imprime sus disparadores y
  lista de verificación, y `pedacito skills rm NAME` elimina una skill personalizada (las integradas
  son inmutables; una skill de proyecto puede eclipsar una integrada del mismo nombre).
  El equivalente en la GUI es **Project ▾ → Skills library & creator…** (también enlazado desde
  ⚙ Settings): explora cada alcance, previsualiza qué skills inyectaría una tarea
  y crea skills con el botón **✦ Auto-Draft from Description**, guardando
   en el proyecto o en la biblioteca global.
- **Paquetes** se descubren cuando `packages_enabled` es true (valor
  predeterminado). Instala carpetas locales validadas o URL de Git con
  `pdc pkg install ORIGEN`. Los paquetes del usuario se guardan en el directorio
  de estado del usuario; `--scope project` usa `.pedacito/packages/`. El archivo
  de bloqueo v1 registra versiones, orígenes y sumas SHA-256 del árbol.
  `pdc pkg audit` revisa las capacidades declaradas; tras revisar el contenido,
  `pdc trust --package NOMBRE_O_RUTA` fija el manifiesto y sus recursos.
  Instalar y recargar nunca importa código del paquete.
- Los recursos de comandos son plantillas de prompt que se invocan como `/NOMBRE`
  en la TUI; admiten `$ARGUMENTS`, `$1`–`$9` y argumentos `@archivo` seguros y
  relativos al proyecto. `/reload` actualiza los metadatos de paquetes y temas.
  Los hooks y codemods de paquetes permanecen desactivados hasta confiar en el
  manifiesto y activar `allow_package_hooks` o `allow_package_codemods`.

### Instrucciones del proyecto

Pedacito lee un archivo de convenciones en cada prompt: el primero que encuentre de
`PEDACITO.md`, `AGENTS.md`, `CLAUDE.md`, `.pedacito/instructions.md` o
`.pedacito/PEDACITO.md` (la grafía anterior `PEDACEITO.md` también se acepta).
Coloca ahí los comandos de compilación/prueba, las reglas de estilo y los directorios prohibidos. Está
limitado por `max_instruction_chars` (2000) y se desactiva con
`use_project_instructions = false`.

## Registros de paquetes (`package_registries`)

`package_registries` lista los índices estáticos de registro que `pdc pkg search` y `pdc pkg install NOMBRE` consultan, en orden. Cada entrada es una ruta local a `registry.json` (o a un directorio que lo contiene), un repositorio Git (`git+https://...`, `git@host:...`, `ssh://`, `git://`) o una URL `https://`. Se rechazan `http://` y las credenciales dentro de la URL. El valor predeterminado es `()`, es decir, ninguno.

```toml
package_registries = ["~/registros/pedacito/registry.json", "git+https://example.com/pedacito-registry.git"]
```

El campo puede ejecutar código, así que el `.pedacito.toml` de un proyecto no puede añadir un registro hasta que ejecutes `pedacito trust`. `pdc pkg registry add` guarda una lista aparte en el directorio de estado del usuario (`registries.json`) y no modifica este archivo. Los índices remotos se guardan en caché en `registry_cache/` dentro del directorio de estado del usuario y solo se actualizan con `pdc pkg registry sync`. Consulta [SECURITY.md - Registros de paquetes y artefactos de revisión](SECURITY.md#registros-de-paquetes-y-artefactos-de-revisión-v052) para las reglas de verificación.

## Perfiles, niveles y presupuestos de tokens

`pedacito profiles` lista cada perfil con su ajuste al arnés medido (media ±
dispersión), la tasa de aprobación de la evaluación cuando existe un informe, la velocidad de generación, el contexto
que cabe en su VRAM y el estado de la tarjeta; `--recommend` agrega sugerencias por rol
y `--json` emite lo mismo como JSON. `pedacito models scan` escribe un
perfil solo de identidad por cada modelo que lista un servidor.

Define un perfil por modelo en lugar de editar `model =` cada vez:

```toml
[profiles.small]
model = "qwen2.5-coder:7b"

[profiles.big]
model = "some-27b-model"
tier  = "large"
```

```bash
pedacito ask PROJ -t "..." --profile big
```

Elige un perfil con `default_profile =`, `PEDACITO_PROFILE`, `--profile` o
`/profile` en `chat` (precedencia creciente). Un perfil puede anular cualquier
ajuste, no solo el modelo.

Un perfil también puede adjuntar un adaptador LoRA local opcional: la clave
`lora_adapter` (predeterminado `""`, es decir, ninguno) acepta un id de
adaptador anunciado por el servidor o un archivo adaptador `.gguf` local. Pedacito
descubre automáticamente las opciones compatibles en endpoints locales de
llama.cpp / llama-server, Lemonade y vLLM (sondeos solo GET de los endpoints
configurados; nunca se descarga nada), además de los archivos `.gguf` locales
en `lora_adapter_dirs` (una lista TOML, anulable con
`PEDACITO_LORA_ADAPTER_DIRS`; `~` se expande, los directorios que no existen
se omiten y el escaneo está acotado). El adaptador se envía solo a endpoints
locales compatibles — las APIs alojadas y los transportes nativos
Responses/Anthropic/Gemini nunca lo reciben — y forma parte de la huella
digital de la tarjeta del modelo, por lo que adjuntar, quitar o cambiar un
adaptador invalida la calibración de ese perfil hasta que recalibres. El
editor de perfiles de la GUI (ajustes avanzados), `pdc profile` con
`--lora-adapter NAME` / `--clear-lora-adapter` y el TUI `/profile
lora_adapter ...` editan la misma clave, y el valor TOML crudo siempre se
conserva.

`tier = "tiny" | "small" | "medium" | "large" | "local-moe" | "hosted"` completa todos los presupuestos de tokens
(`max_tokens_*`, `flat_map_token_budget`, `max_gathered_chars`, ...)
a partir de un preajuste; `tiny` sirve para modelos de ≤4B con una ventana de ~4k. Cuando no se define, el nivel
se deduce del nombre del modelo (≤4B → tiny, ≤10B → small, ≤20B → medium, si no
large; una palabra clave de alojado gana). Rara vez necesitas ajustarlos: Pedacito detecta
la ventana de contexto real del servidor y el tamaño de archivo del modelo y ajusta cada
presupuesto a tu VRAM (`auto_fit`, activado por defecto). Los valores explícitos siempre ganan,
y `pedacito config` marca cada valor no predeterminado.

Si tu runtime usa una caché KV cuantizada, define `k_cache_quant` y
`v_cache_quant` (p. ej. `"q8_0"`, `"q5_1"`) para que la estimación de VRAM no sea demasiado
pesimista. Si el servidor informa una ventana por defecto desactualizada en lugar de la que
configuraste, define `context_tokens` explícitamente.

Cambiar de modelo hace que el servidor cargue el nuevo; Pedacito espera hasta
`load_wait_seconds` (240).

Los modelos de razonamiento se admiten entre familias: `<think>`/`<thinking>`/
`<reasoning>`, el `[THINK]` de Magistral, el `<seed:think>` de Seed-OSS, los canales `analysis`
de harmony de GPT-OSS y el bloque `<|channel>thought` de Gemma 4 se
eliminan antes del análisis, mientras que los campos separados `reasoning_content`/`reasoning`/
`thinking` se leen directamente. El
interruptor `disable_thinking` es consciente de la familia: las plantillas locales reciben los kwargs comunes
`enable_thinking=false` y `thinking=false` (las variables de plantilla desconocidas
se ignoran), más `reasoning_effort=none` para Magistral y
`thinking_budget=0` para Seed-OSS. Los proveedores alojados reconocidos reciben su propia
grafía (el `thinking={"type":"disabled"}` de Kimi, el `enable_thinking` de DashScope, el kwarg
de plantilla de DeepSeek, `reasoning_effort` en OpenAI/Cerebras/GPT-OSS); un modelo alojado desconocido no recibe ningún campo extra, de modo que una
API estricta no pueda rechazarlo. `thinking_suffix` agrega un interruptor suave en el prompt, y
selecciona automáticamente `/no_think` para Qwen3/SmolLM3. Las familias Qwen, Gemma, Nanbeige y
LiquidAI usan todas `enable_thinking` y se cubren automáticamente.
Algunas familias no tienen interruptor de apagado (GPT-OSS, Kimi K2.7/K3, LFM2.5-24B-A2B); sus
bloques de razonamiento aún se eliminan, pero los tokens son inevitables. Para una
familia no reconocida, agrega el interruptor que tu modelo espera bajo la tabla `sampler` del perfil
(las claves del usuario sobreviven y se combinan con las automáticas).
La alternancia de roles estilo Mistral y la falta de rol de sistema de Gemma se manejan
automáticamente.

`reasoning_effort` acepta `default`, `off`, `minimal`, `low`, `medium`, `high`
y `max`. `default` es la grafía incluida para «no enviar nada»: no envía ningún
parámetro `reasoning_effort`. Los demás niveles se reenvían en los modelos local-MoE
y alojados con capacidad de razonamiento, nunca en modelos que no exponen el
control, y nunca cambian el muestreo. `max_effort_level` (por defecto `high`) es un
techo estricto del nivel efectivo: el `--effort` de la CLI, un sufijo `model:effort`
en línea y los selectores de esfuerzo de la GUI y la TUI se limitan a él.
`disable_thinking = true` gana sobre cualquier nivel de esfuerzo.

### Sistema unificado de capacidad de pensamiento (`thinking_level`, `max_thinking_level`, `allow_orchestrator_thinking_override`)

Pedacito v0.8.6 unifica `disable_thinking` y `reasoning_effort` bajo un sistema
canónico de niveles de pensamiento (`default`, `off`, `on`, `low`, `medium`, `high`,
`xhigh`; los alias heredados `minimal` → `low`, `max` → `xhigh`, `none` → `off`):

- **Resolución de capacidades en 3 capas (`ThinkingSpec`).** Para cada modelo,
  Pedacito resuelve sus capacidades en orden: (1) una tarjeta de modelo verificada
  (`pedacito calibrate`), (2) metadatos vivos del servidor (p. ej. `/api/show` de
  Ollama), (3) el registro local de familias y proveedores alojados, y (4) un
  respaldo conservador `none`. Cada modelo pertenece a una de cuatro clases:
  - `none` — modelo sin razonamiento (controles desactivados / `N/D`).
  - `toggle` — interruptor binario (`default`, `off`, `on`).
  - `always_on_levels` — siempre razona, nunca permite `off` (`gpt-oss`, `Inkling`:
    `default`, `low`, `medium`, `high`).
  - `levels` — control multinivel completo (`default`, `off`, `low`, `medium`,
    `high`, `xhigh`).
- **Adaptadores de red entre servidores y proveedores.** Antes de enviar una petición,
  Pedacito traduce el nivel efectivo al formato exacto que espera cada runtime y
  elimina los campos de proveedor no compatibles:
  - **Runtimes locales:** Lemonade (`enable_thinking` + `chat_template_kwargs` +
    `reasoning_effort`), Ollama nativo `/api/chat` (`think: false|true|low|medium|high`)
    y `/v1` (`reasoning_effort`), llama.cpp (`chat_template_kwargs.enable_thinking` y
    `reasoning_effort`, con avisos de inicio `--reasoning on/off`), LM Studio
    (`reasoning_effort` / `enable_thinking`, o aviso honesto de cambio en servidor),
    y vLLM / MLX-LM (`chat_template_kwargs.enable_thinking`, `reasoning_effort` o
    sufijo suave `/think` / `/no_think`).
  - **Proveedores alojados:** Gemini (`generationConfig.thinkingConfig.thinkingLevel`
    o `thinkingBudget`), DeepSeek (`deepseek-chat` / `deepseek-reasoner` o
    `thinking`), Qwen / DashScope (`enable_thinking` + `thinking_budget`), Z.ai y
    Kimi / Moonshot (`thinking: {"type": "enabled"|"disabled"}`), OpenAI Chat
    (`reasoning_effort`) y Responses (`reasoning.effort`), y Anthropic
    (`thinking: {"type": "enabled"|"disabled", "budget_tokens": ...}`).
- **Política de pensamiento dirigida por el usuario y limitación estricta.**
  `max_thinking_level` (por defecto `high`) limita `thinking_level` en la
  configuración, la CLI (`--think`, `profile:level`, `model:level`), la TUI
  (`/think`), el selector de la barra superior de la GUI y las decisiones de
  orquestación por paquete de trabajo. Cuando
  `allow_orchestrator_thinking_override = true` (por defecto), las directivas en
  lenguaje natural del usuario (p. ej. *"usa pensamiento bajo para tareas
  rutinarias y alto para revisión de seguridad"*) y la política de complejidad
  pueden ajustar el razonamiento por tarea o paquete, siempre limitadas por
  `max_thinking_level` y `ThinkingSpec`; ponerlo en `false` fija todas las
  ejecuciones al `thinking_level` estático.

## Perfilado avanzado del sistema y auto-ajuste

`pedacito profile` muestra la instantánea de hardware, la última medición de velocidad en caché y el
ajuste del perfil activo. `pedacito models` (sin acción) imprime los mismos números junto al
modelo activo; `pedacito models scan` no cambia.

```bash
pedacito profile             # instantánea + última sonda + ajuste activo (igual que --show)
pedacito profile --show
pedacito profile --run       # fuerza una sonda de prefill/generación ahora
pedacito profile --reset     # descarta las mediciones en caché y desactiva auto_tune = true
pedacito profile --show --json
```

La TUI expone las mismas tres acciones como `/profile show`, `/profile run` y
`/profile reset`. `/profile NAME` simple sigue cambiando de perfil. Tanto `--reset` como
`/profile reset` descartan la caché y desactivan un `auto_tune = true` explícito en el mismo
archivo de configuración seleccionado (el archivo de `--config` cuando se pasó uno, de lo contrario la configuración de usuario).

### Qué lee la telemetría

Cada número lleva su fuente. Un lector ausente en esta plataforma no aporta
nada; nunca se trata como cero de memoria libre. Cada lector está limitado a dos segundos
y cada fallo es silencioso (solo a nivel de registro). La instantánea se memoiza por dos segundos, de modo que
una ráfaga de llamadores (carga de configuración, derivación de roles, carga útil de la GUI) comparte una pasada del lector.

| Plataforma | RAM del sistema | VRAM de la GPU | Etiqueta de fuente |
|---|---|---|---|
| Linux con AMD o Intel (amdgpu, Intel xe, cualquier controlador que exponga `mem_info_vram_*`) | `/proc/meminfo` | `/sys/class/drm/card*/device/mem_info_vram_total` y `_used` | `drm-sysfs` |
| Linux con NVIDIA | `/proc/meminfo` | `nvidia-smi --query-gpu=index,memory.total,memory.used --format=csv,noheader,nounits` (argv, nunca una cadena de shell) | `nvidia-smi` |
| macOS | `sysctl -n hw.memsize` total, páginas libres/inactivas/especulativas de `vm_stat` | ninguna: la memoria unificada de Apple Silicon cuenta como RAM, nunca como una reclamación de VRAM separada | `vm_stat` |
| Windows | `kernel32.GlobalMemoryStatusEx` mediante `ctypes` de la biblioteca estándar (la misma API en x86-64 y ARM64) | NVIDIA mediante `nvidia-smi`; AMD/Intel no tienen lector independiente del fabricante, así que auto-tune se abstiene allí | `winapi` |

La insignia de hardware de la GUI muestra **solo totales**. No hay atribución de GPU por proceso,
y sus etiquetas lo indican. `servers.get_hardware_memory()` conserva su forma y valores originales;
la instantánea del perfilador es un superconjunto, de modo que los consumidores antiguos de la GUI/TUI siguen funcionando.

### Huella y confianza

`estimate_model_footprint` estima dos cosas:

- **Pesos residentes** = parámetros × bytes por parámetro. Las cuantizaciones aceptadas son
  f16 = 2, q8 = 1, q6 = 0.75, q5 = 0.625, q4 = 0.5 y q2 = 0.25 bytes por parámetro. Una
  cuantización desconocida usa el valor conservador de 0.6.
- **Caché KV** usa el mismo modelo de tamaño que `auto_fit`: un
  `kv_cache_bytes_per_token` explícito se usa tal cual; de lo contrario, un tamaño de archivo de modelo conocido
  da una caché de 32k tokens aproximadamente del tamaño de los pesos, escalada por
  `k_cache_quant`/`v_cache_quant` (sin definir = f16). Sin un tamaño de archivo, la
  fórmula de arquitectura es 2 (K y V) × capas × cabezas KV × dimensión de cabeza, usando
  la cuantización de los pesos cuando no hay cuantización de caché definida. El perfilador informa
  GB por cada 1,000 tokens.

Un modelo denso mantiene todos los pesos residentes en VRAM. Un modelo de mezcla de expertos informa ambos
números: todos los expertos en RAM (`resident_gb`) y solo los expertos activos residentes en VRAM
(`active_gb`/`vram_resident_gb`), de modo que se pueda razonar sobre un perfil Strata/Avalon por niveles.

Los metadatos de arquitectura se leen en este orden: anulaciones explícitas de configuración
(`model_params_b`, `model_active_params_b`, `model_layers`, `model_kv_heads`,
`model_head_dim`, `model_quant`, `model_arch`), `/props` y `/models` de llama.cpp, `/api/show` de
Ollama, y luego heurísticas del nombre del modelo. `confidence` es más alta cuando cada campo proviene
de configuración explícita o de metadatos del servidor (0.95 / 0.85), y baja por cada campo inferido
(una cuantización desconocida, un número de capas adivinado, un número de cabezas KV adivinado o una dimensión
de cabeza adivinada). Una confianza de `0.00` significa que la estimación es inutilizable. El informe nunca presenta una
suposición como medida; `estimated_fields` lista exactamente lo que se infirió.

### Reglas de `auto_tune`

`auto_tune` es **false por defecto**. Los usuarios existentes no ven cambio alguno: no se ejecuta ningún lector de hardware
ni ajuste de presupuestos hasta que lo activen. La sonda de velocidad automática posterior a la carga es un
comportamiento aparte, controlado por `profile_probe_on_load` (true por defecto); defínelo en false para
evitar que incluso esa se inicie tras una carga.

Cuando está activado para un perfil local:

- **context_tokens** está limitado por `(memoria libre − pesos − reserva de seguridad) / GB de KV por
  1,000 tokens`. Siempre queda un piso de seguridad de 4,096 tokens (o el valor menor del usuario).
  Cuando el conjunto está ajustado, la ventana se reduce a ese piso. Cuando el conjunto es holgado, el crecimiento
  se *propone* hasta la ventana informada por el servidor y nunca se fuerza. Cuando se conoce el tamaño del archivo del modelo,
  la propuesta también está limitada por la misma ventana de VRAM que deriva `auto_fit`,
  de modo que `k_cache_quant` / `v_cache_quant` nunca puedan hacer que el ajustador sugiera una ventana que el
  servidor no pueda sostener.
- **La confianza escala la acción.** Por debajo de una confianza de huella de 0.50 (por ejemplo,
  toda la geometría KV adivinada a partir del nombre del modelo), el ajustador aún calcula los
  números de contexto y de presupuesto de recuperación que resultarían, pero los informa solo como notas: no se
  escribe ningún valor. Con 0.50 o más se aplican los mismos cálculos de antes. Cuando un campo de
  geometría KV fue estimado, las notas lo dicen y apuntan a `model_layers` / `model_kv_heads` /
  `model_head_dim` / `model_quant` o a `pdc profile --run`.
- **Presupuestos de recuperación** (`max_gathered_chars`, `flat_map_token_budget`) escalan con el
  contexto ajustado; los perfiles local-MoE con mucha memoria reciben una ventana menor que los perfiles densos
  con el mismo contexto.
- **timeout** se mantiene en 600 s para tiered/local-MoE. Para local-dense pasa a ser
  `max(60, context / measured prefill tok/s × 1.5)` cuando existe una sonda. Un perfil alojado
  recibe el valor por defecto de 30 s para la nube; su contexto, recuperación y presupuestos derivados del hardware
  nunca se tocan.
- **max_concurrency** se mantiene en 1 para tiered/local-MoE y nunca se aumenta. Los perfiles local-dense y
  alojados conservan su valor.
- **Los valores fijados por el usuario ganan.** Cualquier campo cuya procedencia sea un archivo de configuración explícito,
  perfil, variable de entorno u opción de CLI se deja en paz. Un modelo con cada campo ajustable
  fijado no se toca.
- **Varias tarjetas no se suman para el margen.** Los totales de VRAM siguen siendo un inventario del sistema
  sumado para la insignia de la GUI y el encabezado del informe, pero cuando las tarjetas difieren en tamaño
  (por ejemplo una iGPU de 0.5 GB junto a una tarjeta discreta de 24 GB) el ajuste usa los números totales y libres de
  la tarjeta más grande y nombra las tarjetas ignoradas en una nota
  (`tuned against card1 (24.0 GB); card0 ignored`). `pdc profile` marca la base de ajuste
  por tarjeta. Las tarjetas del mismo tamaño y los sistemas de una sola tarjeta conservan la ruta sumada; una
  tarjeta con memoria libre desconocida nunca se trata como cero.
- **Sin telemetría, se abstiene.** Sin lector de VRAM, auto-tune usa solo el margen de RAM en
  una plataforma de memoria unificada (macOS). En todos los demás casos deja la configuración intacta; un
  lector ausente nunca se interpreta como cero de memoria libre.

**Quién es dueño de un valor.** Un valor que defines (archivo de configuración, perfil, entorno o CLI) es
explícito tanto para `auto_fit` como para el ajustador, y ninguno lo sobrescribe. Un valor escrito por
auto-tune se etiqueta `auto-tune (...)`; `auto_fit` trata esa etiqueta como explícita, de modo que su ventana de VRAM
no reemplazará el número ajustado en una carga posterior, mientras que el ajustador trata su propia
etiqueta como blanda y puede refinar una pasada de ajuste anterior cuando la instantánea de hardware o los metadatos
cambian. Ese anclaje unidireccional es deliberado: `auto_fit` respeta la ventana ajustada, y el
ajustador sigue pudiendo corregir su salida anterior. Para fijar un número frente a ambos, defínelo
explícitamente en la configuración o el perfil.

Los orígenes por campo aplicados usan la misma convención de procedencia `sources` que los valores por defecto de
`local-moe`, por ejemplo
`auto-tune (VRAM 19.8 GB free via nvidia-smi; weights 7.0 GB; KV 0.0458 GB/1k tok; confidence 0.85; floor 4096)`.

### Sonda de velocidad

`pedacito profile --run` (y, una vez por servidor+modelo, una carga explícita exitosa del modelo)
envía un completado diminuto (`max_tokens = 16`, "Reply with just: OK") más una medición
de prefill: unos 2,000 tokens de relleno cuando la ventana del modelo lo permite, de lo contrario 512.
Define `profile_probe_on_load = false` para evitar que la sonda automática posterior a la carga se inicie
en absoluto; las sondas explícitas siguen funcionando. Los tok/s de prefill y de generación provienen de los tiempos
SSE del servidor. La sonda maneja una llamada pública de un solo disparo (`LLMClient.complete_once()`)
y lee el resultado mediante el registro de tiempos público
(`LLMClient.timing_record()`): anclas de petición/primer token, el bloque de tiempos del servidor
y los conteos de tokens, nunca la contabilidad privada del stream. La sonda es de mejor esfuerzo
y silenciosa ante fallos; un resultado en caché vive en `profiler.json` junto a la configuración de usuario por
una semana y está indexado por servidor+modelo, de modo que cambiar cualquiera de los dos lo invalida. Las sondas nunca
corren para endpoints alojados: ambas rutas explícitas (`pdc profile --run` y `/profile run`)
se rehúsan con un mensaje "hosted model — refusing to probe" antes de enviar una petición, y
la sonda automática posterior a la carga se omite para una URL alojada.

## Niveles de verificación y la familia `auto_verify`

Cada edición aplicada pasa hasta por tres niveles de verificación, del más barato al más caro. Los
dos primeros son deterministas y no necesitan llamada al modelo; el tercero es el comando que
eliges.

| Nivel | Qué se ejecuta | Límites y valores por defecto |
|---|---|---|
| 1. Compuerta de sintaxis / estática | Los archivos de Python modificados se verifican en busca de sintaxis (`E999`) y nombres no definidos / entradas `__all__` incorrectas / importaciones fuera de lugar (`F821`, `F822`, `F823`, `F402`, `F404`) con `ruff`; un resolvedor de AST integrado toma el relevo cuando ruff falta, falla o excede su techo. Los hallazgos preexistentes se excluyen de la línea base, de modo que solo los errores que introdujo esta edición alimentan la reparación. | `static_gate = true`; `static_gate_timeout = 3.0` segundos por cada ejecución de ruff. |
| 2. Pruebas afectadas acotadas | `testsel.run_impacted` selecciona pruebas a partir del grafo de importaciones (pruebas con el nombre del archivo modificado, pruebas de sus importadores/llamadores, importadores directos) y ejecuta un `pytest FILE...` / `npm test -- FILE...` / `go test ./dir/...` acotado. | Se ejecuta tras las ediciones cuando `verify_tests = true` y el subproceso de pruebas está permitido (`allow_shell` o un comando de pruebas concedido por el usuario); una ejecución está limitada por `test_timeout = 300` segundos. |
| 3. Suite completa | Tu comando de verificación se ejecuta después de cada tarea de Auto (o una vez al final con `auto_verify_final`), y su salida de fallo alimenta las rondas de reparación. La suite completa deliberadamente nunca se selecciona automáticamente. | `auto_verify = ""` (desactivado) es una **cadena de comando**, nunca un bool; `auto_repair_rounds = 2`; `auto_verify_rounds = 2` para la verificación en tiempo de ejecución posterior a la ejecución. |

`auto_verify` es el comando que activan la casilla **Post-edit verify** de la GUI y el
`/verify on` de la TUI (ambos primero prueban
`testsel.detect_test_command`, y dejan la clave vacía cuando no hay un ejecutor
evidente). `auto_verify_final = true` difiere ese comando a la última tarea sin marcar
del plan, de modo que una verificación de toda la meta no pueda revertir correcciones parciales válidas.
`auto_repair_rounds` limita las rondas de corrección por cada verificación fallida por tarea;
`auto_verify_rounds` limita la verificación en tiempo de ejecución realizada tras una
ejecución `auto --apply`.

Para una ejecución de **una sola tarea**, `pedacito ask --verify-cmd "COMMAND"` anula
`auto_verify` en memoria (la entrada `sources` de la configuración en vivo pasa a ser
`--verify-cmd`; no se escribe ningún archivo de configuración) y ejecuta el comando una vez tras una
tarea aplicada. `pedacito ask --json` informa ese resultado como `verify_passed`
(`null` cuando no corrió ninguna verificación) en su resumen de un solo objeto; consulta
[USAGE.md — Modo headless y automatización](USAGE.md#modo-headless-y-automatización) para la
forma JSON exacta.

La exportación de trayectorias es un ajuste de conjuntos de datos separado y opcional:
`record_trajectories = false` por defecto. Cuando es true, cada llamada a `loop.run_task`
escribe una transcripción ChatML redactada bajo
`.pedacito/trajectories/` (consulta
[SECURITY.md — Exportación de trayectorias](SECURITY.md#exportación-de-trayectorias)).
`pedacito ask --save-trajectory` la fuerza solo para esa ejecución, con una entrada `sources` en vivo de
`--save-trajectory`; al igual que `--verify-cmd`, nunca escribe
el archivo de configuración.

`auto_verify` y `test_command` son ajustes de ejecución: en el
`.pedacito.toml` de un proyecto se respetan solo después de `pedacito trust` (consulta
[SECURITY.md](SECURITY.md#la-configuración-del-proyecto-no-es-confiable-por-defecto)).

Los niveles se conectan con dos protecciones existentes:

- **Trinquete verde** (`auto_green_ratchet = true`): antes de cada paso de Auto se guarda una
  instantánea del código fuente; un paso que aún falla tras sus rondas de reparación se
  revierte exactamente, de modo que los pasos posteriores se construyan solo sobre el último
  espacio de trabajo verificado en verde. Se conservan `auto_keep_checkpoints = 25` instantáneas verificadas en verde.
- **Bloqueo de interfaz** (`interface_lock = true`): las firmas públicas del proyecto
  se inyectan en cada tarea de Auto, y una verificación determinista de contratos entre archivos
  (existencia de importaciones locales y aridad de llamadas) se ejecuta tras cada edición antes de
  el subproceso de pruebas.

## Idioma y localización (`language`, `llm_reply_language`)

Pedacito incluye siete idiomas de interfaz: inglés, español, francés, alemán, portugués de Brasil,
japonés y chino simplificado. La documentación Markdown completa se ofrece en inglés y en español;
los otros cinco idiomas traducen solo la interfaz.

| Ajuste | Valores | Por defecto | Significado |
|---|---|---|---|
| `language` | `"en"` \| `"es"` \| `"fr"` \| `"de"` \| `"pt-br"` \| `"ja"` \| `"zh"` | `"en"` | Idioma de la interfaz para menús, mensajes y el chrome de la GUI/TUI (catálogos en `pedacito/locales/<code>.json`). Las etiquetas de región como `pt-BR` o `zh-CN` también se aceptan. |
| `llm_reply_language` | `"match_ui"` \| `"auto"` \| `"en"` \| `"es"` | `"match_ui"` | Idioma de las explicaciones en prosa del modelo. `match_ui` sigue a `language`, `auto` sigue el idioma de tu prompt, `en`/`es` fuerzan uno. El código, los identificadores y los bloques de edición nunca se traducen. |

Formas de elegir el idioma, de mayor a menor precedencia:

- **CLI:** `pedacito --lang es ...` (también aceptado por `gui`, `config`, `how`, `models`, `profiles`, `update`).
- **Entorno:** `PEDACITO_LANG=es` (alias `PEDACITO_LANGUAGE`).
- **Configuración:** `language = "es"` en tu configuración de usuario o de proyecto.
- **GUI:** el selector `EN | ES` en la barra superior; la elección se guarda en `language`.
- **TUI:** `F3` alterna EN/ES, o escribe `/lang` seguido de cualquier código de arriba (por ejemplo `/lang pt-br`).

## Generación local de imágenes (`image_profile`, `allow_image_gen`)

La generación de imágenes es una modalidad opcional, no un modelo de chat. Un perfil con
`modality = "image"` (se define solo cuando `models scan` o la GUI ven una receta `sd-cpp` de
Lemonade Server, un servidor Stable Diffusion / Flux o un id de modelo de imagen) se enruta a
`/images/generations` en lugar del ciclo de herramientas de texto.

```toml
[profiles.flux]
base_url = "http://127.0.0.1:8000/api/v1"
model = "SD-Turbo"
modality = "image"
image_default_steps = 4

[universal]
image_profile = "flux"       # vacío = primer perfil de imagen encontrado
allow_image_gen = true       # expone la acción generate_image del agente
```

- `pedacito image PROMPT`, el comando `/image` de la TUI y el diálogo **Project ▾ →
  🎨 Generate image…** de la GUI usan `image_profile`. Los archivos se guardan en
  `.pedacito/images/` salvo que pases `--out`; la ruta debe quedar dentro del
  espacio de trabajo.
- `allow_image_gen` solo controla la acción `generate_image` del agente. Con él
  desactivado, el intermediario de permisos de la GUI aún puede aprobar una llamada a la vez. Es
  un interruptor de ejecución, así que el `.pedacito.toml` de un proyecto no puede activarlo
  hasta que ejecutes `pedacito trust`.
- `image_default_size` e `image_default_steps` son los valores de respaldo para cualquier
  petición que no indique ninguno.
- `pedacito calibrate` sobre un perfil de imagen ejecuta una sola sonda de disponibilidad de 512×512
  en lugar de las sondas de texto; el botón **Probe image** de la GUI hace lo mismo. Consulta la
  [guía de modelos](../../MODEL_GUIDE.es.md#modelos-de-imagen-modality--image).

## Política unificada y sandbox de capacidades (`permission_mode`, `approval_policy`, `policy_file`)

Toda decisión de capacidad — `run`, `write`, `delete`, hooks, MCP, red y la
herencia de subagentes — pasa por un único motor de políticas
(`pedacito/policy.py`). Dos claves fijan la postura por defecto, y un archivo
de política por proyecto puede endurecerla:

| Ajuste | Valores | Por defecto | Significado |
|---|---|---|---|
| `permission_mode` | `"plan"` \| `"ask"` \| `"accept-edits"` \| `"workspace-write"` \| `"danger"` | `"ask"` | La matriz de capacidades de cinco modos. `plan` es de solo lectura (lecturas + subagentes de solo lectura); `ask` pide confirmación para cada mutación/ejecución; `accept-edits` aprueba automáticamente escrituras/ediciones del espacio de trabajo pero aún pregunta para ejecutar; `workspace-write` añade `run` en sandbox y hooks/subagentes configurados; `danger` permite todo lo que las reglas de denegación, las rutas seguras y los presupuestos sigan permitiendo. |
| `approval_policy` | `"ask"` \| `"never"` \| `"auto-safe"` \| `"auto-classified"` | `"ask"` | Cómo se resuelve un veredicto `ask`: preguntar al humano, rechazar (seguro sin supervisión), aprobar automáticamente comandos seguros de solo lectura/test conocidos (`pytest`, `ruff`, `git status`, `git diff`, o un `[commands].allow` de confianza), o modo automático de doble capa (`auto-classified`): una sonda de inyección en la entrada más un clasificador de seguridad determinista + opcional de modelo rápido en la salida. Cualquier ambigüedad, tiempo de espera o error del clasificador falla cerrado (bloqueo). |
| `sandbox_mode` | `"read-only"` \| `"workspace-write"` \| `"danger-full-access"` \| `"off"` | `"workspace-write"` | La fuerza del sandbox del sistema operativo, fijada de forma independiente de `approval_policy`, que solo decide cómo se aprueba una petición de capacidad. Un `sandbox_mode` más estricto nunca se amplía por un ajuste de aprobación. Controlado por confianza. Consulta [SECURITY.md](SECURITY.md#el-modo-de-sandbox-y-approval_policy-se-combinan-de-forma-independiente). |
| `goal_max_iterations` | entero | `10` | Iteraciones máximas por defecto del ciclo continuo `pdc goal` / `/goal`. |
| `goal_max_minutes` | flotante | `30.0` | Límite de minutos de reloj por defecto del ciclo continuo `pdc goal` / `/goal`. |
| `auto_classifier_model` | cadena | `""` | Modelo/perfil rápido opcional para la clasificación de acciones ambiguas de Capa 2 en modo `auto-classified` (un nombre de perfil o un id de modelo). Vacío = sin clasificador de modelo, por lo que las acciones ambiguas fallan cerrado. Con puerta de confianza (ajuste `EXEC_FIELDS`). |
| `policy_file` | una ruta | `.pedacito/policy.toml` | El archivo de política de capacidades con puerta de confianza. Sus reglas `[policy]`, `[paths]`, `[commands]`, `[network]`, `[mcp]` y `[budget]` solo se aplican después de `pedacito trust`; un archivo no confiable nunca puede ampliar los permisos. |
| `daemon_port` | entero | `0` | Puerto de bucle invertido para el daemon en segundo plano opcional; `0` deja que el sistema elija uno efímero. |
| `daemon_auto_start` | bool | false | Iniciar automáticamente el daemon en segundo plano para una ejecución. Es un interruptor de ejecución: la configuración de un proyecto no puede activarlo hasta `pedacito trust`. |
| `subagent_max_parallel` | entero | `3` | Límite de subagentes que pueden ejecutarse en paralelo. |
| `max_parallel_sessions` | entero | `3` | Límite (validado 1–16) de sesiones en segundo plano (`--background`) que el daemon loopback ejecuta a la vez; un envío por encima del límite se rechaza hasta que una termine o se cancele. Sujeto a confianza como `daemon_auto_start`. |
| `permission_relay_channels` | lista de tablas | `[]` | Canales de webhook (`ntfy`, `pushover`, `slack`, `telegram`, `pwa`) que reciben avisos de permiso aparcados de sesiones en segundo plano/sin cabeza del daemon para aprobar/denegar a distancia. Cada entrada es una tabla con `name`, `kind`, `url` y los opcionales `token_env` / `secret_env` / `timeout_s`. Es un interruptor de red/retransmisión: la configuración de un proyecto no puede apuntar avisos de permiso a un host hasta `pedacito trust` (ver las reglas de retransmisión más abajo). |
| `permission_relay_timeout_s` | float | `120.0` | Segundos máximos que una sesión en segundo plano espera una aprobación/denegación remota antes de fallar en cerrado (denegar). Acota tanto la expiración del aviso de retransmisión como el tiempo de espera del intermediario de permisos. |
| `remote_allow` | bool | false | Si `pdc serve --host <dir>` puede enlazar una dirección no loopback para el espacio de trabajo remoto seguro + PWA móvil. Desactivado por defecto; habilitarlo (o pasar `--allow-remote`) solo surte efecto con TLS configurado (`--tls-cert`/`--tls-key` o `--tls-self-signed`), o un `--insecure-lan-http` explícito. Es un campo de ejecución/red: la configuración de un proyecto no puede habilitarlo hasta `pedacito trust`. |
| `remote_token_ttl_s` | entero | `3600` | Vida, en segundos, del token portador firmado con HMAC que recibe un dispositivo remoto vinculado en `POST /api/remote/pair`. Limitado a `86400` (24 h) independientemente de la configuración. |
| `remote_read_only` | bool | true | Las sesiones remotas/PWA son de solo lectura por defecto: pueden inspeccionar diffs, estado y registros, y aprobar/denegar avisos de permiso, pero no pueden escribir archivos ni ejecutar comandos de shell salvo que se pase `--remote-write`. Sujeto a confianza como `remote_allow`. |

Los cinco modos forman una retícula estricta: `plan` ⊂ `ask` ⊂ `accept-edits` ⊂
`workspace-write` ⊂ `danger`, y un subagente solo puede *intersectar* (nunca
ampliar) las capacidades de su padre. `approval_policy = "never"` convierte cada
`ask` en un `deny`, de modo que una ejecución en segundo plano o sin cabeza
nunca puede ser ampliada sin un humano. En Windows, la ejecución de comandos en
`workspace-write`/`danger` es una **puerta dura**: corre bajo el sandbox
integrado de Job Object + token restringido (integridad baja), y `sandbox_strict`
(o `approval_policy = "never"` con `sandbox` activo) la rechaza de plano cuando
no hay un sandbox del sistema activo.

Un `.pedacito/policy.toml` tiene este aspecto:

```toml
[policy]
permission_mode = "ask"               # plan | ask | accept-edits | workspace-write | danger
approval_policy = "ask"               # ask | never | auto-safe | auto-classified
subagent_inheritance = "narrow_only"  # narrow_only | inherit_readonly

[paths]
allow = ["src/**", "tests/**"]
deny = [".env*", "**/*.pem", "secrets/**"]

[commands]
allow = ["pytest *", "ruff *"]
deny = ["git push*", "rm -rf *", "curl *"]

[network]
allow_domains = ["127.0.0.1", "localhost"]
deny_domains = ["*"]

[mcp]
allow_servers = []
deny_servers = ["*"]

[budget]
max_cost_usd = 0.0
max_tokens = 0
max_steps = 0
```

## Modo seguro (`safe_mode`, `--safe-mode`)

`safe_mode` es un interruptor de ejecución, no un ajuste del archivo de
configuración. Pasa `--safe-mode` antes de cualquier comando
(`pdc --safe-mode ask ...`, `pdc --safe-mode doctor --bundle ...`,
`pdc --safe-mode recipe run ...`) para ejecutar una sesión de solo lectura:
`permission_mode` queda fijado en `"plan"`, y `allow_shell`, `allow_write`,
`allow_mcp`, `enable_mcp`, `enable_web` y `allow_fetch` quedan en false,
`hooks` se vacía y `use_skills` y `use_project_instructions` se desactivan. La
CLI imprime un aviso de una línea y cualquier JSON que emita incluye
`"safe_mode": true`.

El valor nunca se lee de `<proyecto>/.pedacito.toml` ni de una variable de
entorno `PEDACITO_SAFE_MODE`. Un archivo puede mencionar `safe_mode` por
compatibilidad futura, pero se ignora; solo la bandera o una llamada explícita
a `config.apply_safe_mode(cfg)` pueden activarlo. Nada de lo que haga la
configuración del proyecto o el entorno puede desactivar el modo seguro, y el
bucle vuelve a aplicar las mismas restricciones en cada límite de tarea.

## Resolución del entorno

Pedacito resuelve el entorno del proyecto sin ejecutar nada.
`resolve_environment` lee marcadores locales (`.venv`, `uv.lock`,
`poetry.lock`, `Pipfile`, `conda-meta`, `tox.ini`/`.tox`,
`noxfile.py`/`.nox`, archivos de bloqueo de pnpm/yarn/bun, `Cargo.toml`,
`go.mod`) e intérpretes existentes, y aplica una precedencia fija: primero un
intérprete existente del proyecto, después un `VIRTUAL_ENV`/`CONDA_PREFIX`
activo explícito, luego los metadatos del gestor de paquetes y por último el
`PATH` ambiental. La ambigüedad se informa en la línea de evidencia de
`pedacito doctor`; la elección sigue siendo determinista. En Windows se usa
`Scripts` en lugar de `bin` y se comprueban las extensiones ejecutables de
`PATHEXT`.

`test_command` sigue siendo autoritativo: un comando explícito nunca se
reescribe. Los comandos detectados, `run_test`, `diagnose`, los servidores LSP
y los lanzamientos de `run` reciben los directorios bin resueltos al principio
del `PATH` y el entorno hijo depurado habitual (`scrub_env` /
`env_passthrough` siguen aplicándose), así que las herramientas del proyecto
ganan sin filtrar secretos ambientales. Un `test_command` explícito puede
seguir diciendo `python`; el `PATH` hijo conserva los directorios del venv del
proyecto, pero el texto no cambia. `pedacito doctor` (el alias documentado de
`pedacito config --doctor`) imprime el tipo resuelto, el intérprete, los
directorios del `PATH`, el gestor de paquetes y la evidencia.

## Pruebas inestables y cuarentena (`.pedacito/flakes.json`)

Tras una edición, una ejecución de pruebas en rojo solo vuelve al modelo cuando un test fallido es atribuible al cambio. Un nodo fallido, como `tests/test_x.py::test_y`, que no fallaba en la línea base previa a la edición se vuelve a ejecutar una vez, con el mismo runner y comando. Si vuelve a fallar la misma aserción, es un fallo real y se envía a la reparación. Una nueva ejecución que pasa se registra como inestable. Un timeout, un error de recolección, una dependencia ausente o cualquier otra parada de infraestructura nunca se vuelve a ejecutar ni se repara.

Todo resultado distinto de un fallo real deja la ejecución en rojo y no verificada, y nunca se informa como verde. Cada decisión se registra como un evento `test_category`.

Solo se vuelve a ejecutar el identificador `ruta::nodo` de pytest. Otros runners (npm, `node --test`, cargo, go) no tienen reejecución de nodos en esta versión, así que sus fallos nuevos se detienen como no verificados en lugar de repararse. Pedacito no inventa su sintaxis.

Para tolerar una prueba inestable conocida durante un tiempo, añade tú mismo una entrada explícita con fecha:

```json
{
  "quarantine": [
    {"test_id": "tests/test_x.py::test_y", "reason": "seguido en la incidencia 12", "expires": "2027-01-31"}
  ]
}
```

- `reason` y `expires` (`AAAA-MM-DD`) son obligatorios. Una entrada sin fecha válida y no caducada se ignora, con una advertencia en el registro de la ejecución.
- Un fallo en cuarentena se muestra como hallazgo y como evento `test_category`. No se vuelve a ejecutar ni se envía a la reparación. La ejecución sigue en rojo.
- El archivo solo se lee desde dentro del proyecto. Un enlace simbólico o una unión que salga fuera se rechaza.
- El archivo solo cambia el enrutamiento de la reparación. No puede activar una herramienta, un comando ni un permiso.

## Ajustes de v0.6.0

La versión 0.6.0 añade los ajustes siguientes. Sus valores por defecto mantienen el comportamiento
existente: la exportación de telemetría está desactivada, el modo lector de pantalla está
desactivado y no se añade ninguna raíz externa de espacio de trabajo.

### Exportación a OpenTelemetry (`otel_*`)

`otel_enabled`, `otel_endpoint`, `otel_headers_env` y `otel_include_prompts` controlan una
exportación de trazas opcional por OTLP/HTTP JSON. La exportación es asíncrona y de mejor
esfuerzo, y nunca bloquea el bucle del agente.

- **Desactivada por defecto.** `otel_enabled = false` hasta que la actives. Las cuatro claves
  `otel_*` son ajustes de ejecución: el `.pedacito.toml` de un proyecto no puede definirlas hasta
  que ejecutes `pedacito trust`.
- **Sin credenciales en la URL.** `otel_endpoint` debe ser una URL `http://` o `https://`. Se
  rechaza una URL que lleve nombre de usuario o contraseña.
- **Cabeceras solo por nombre de variable.** `otel_headers_env` indica el nombre de una variable de
  entorno que contiene cabeceras `clave=valor` separadas por comas. Guarda en la configuración el
  nombre de la variable, nunca la credencial.
- **Texto de prompts desactivado por defecto.** `otel_include_prompts = false` mantiene el texto de
  prompts y respuestas fuera de los spans. Si lo pones en `true`, ese texto se incluye, pero todos
  los atributos siguen depurados de secretos.

```toml
[universal]
otel_enabled = true
otel_endpoint = "http://127.0.0.1:4318/v1/traces"
otel_headers_env = "MY_OTLP_HEADERS"   # define MY_OTLP_HEADERS en tu shell antes de iniciar Pedacito
```

### Modo lector de pantalla (`screen_reader_mode`)

Con `screen_reader_mode = true` (por defecto `false`), la TUI imprime texto plano lineal con las
etiquetas `[STATUS]`, `[TOOL]`, `[DIFF]` y `[PERMISSION]`, y no dibuja movimientos de cursor, marcos
de caja ni animaciones. La TUI también entra en este modo cuando cualquiera de las variables
siguientes vale `1`, `true`, `yes` u `on`:

- `ACCESSIBLE` o `PEDACITO_SCREEN_READER`. La TUI las lee directamente, así que no tocan la
  configuración.
- `PEDACITO_SCREEN_READER_MODE` define la clave de configuración en sí, mediante la sobrescritura
  habitual `PEDACITO_<CLAVE>`.

También puedes iniciarlo con `pdc tui --screen-reader` o alternarlo con `/a11y`.

### Raíces del espacio de trabajo (`workspace_roots`, `workspace_manifest`)

Los miembros de un monorepo dentro del proyecto se descubren automáticamente. Los repositorios
externos se añaden de forma explícita, y la regla de confianza depende de dónde se declaren:

- **`workspace_roots`** es una lista de rutas, relativas al proyecto o absolutas. Ponla en tu
  **configuración de usuario**. Es un ajuste de ejecución, así que el `.pedacito.toml` de un proyecto
  no puede añadir un directorio fuera del árbol.
- **Las raíces del manifiesto** vienen de `.pedacito/workspace.toml` o del archivo que indique
  `workspace_manifest`. Solo se leen cuando ese manifiesto es de confianza. Un manifiesto no
  confiable no añade raíces. `workspace_manifest` también es un ajuste de ejecución.

```toml
# configuración de usuario
[universal]
workspace_roots = ["/home/me/src/shared-lib"]
```

### Política de equipo gestionada

Un administrador puede instalar un archivo de política para toda la máquina. Es un límite superior
controlado por el administrador: Pedacito lo lee, pero nunca lo escribe.

- **Ubicación.** `managed_policy_path()` en `pedacito/team_policy.py` devuelve
  `%PROGRAMDATA%\pedacito\managed_policy.toml` en Windows y `/etc/pedacito/managed_policy.toml` en
  los demás sistemas.
- **Sustitución.** La variable de entorno `PEDACITO_MANAGED_POLICY` reemplaza esa ruta. No es una
  clave de configuración.
- **Límites.** Se rechaza un archivo de más de 1 000 000 de bytes, un enlace simbólico, un punto de
  reanálisis (reparse point) o un archivo mal formado, y las capacidades que modifican datos fallan
  en cerrado. Un archivo ausente equivale a una política vacía.

### Idiomas de la interfaz (`language`)

`language` acepta `en`, `es`, `fr`, `de`, `pt-br`, `ja` y `zh`. Solo cambia la interfaz (menús,
mensajes y elementos visuales), cargada desde `pedacito/locales/<código>.json`. La documentación
completa en Markdown existe solo en inglés y en español, así que los otros cinco idiomas son solo de
interfaz. Consulta [Idioma y localización](#idioma-y-localización-language-llm_reply_language) para
ver cómo se elige el valor.

## Ajustes de v0.8.0

La versión 0.8.0 añade catorce ajustes. Los valores por defecto que aparecen aquí son los
integrados, y los valores permitidos son los únicos que acepta el cargador. Todas las claves
aparecen en la salida de `pedacito config --reference` y en la GUI de ajustes. Solo
`whisper_cpp_bin` está sujeta a confianza: nombra un ejecutable, así que un `.pedacito.toml`
no confiable no puede establecerla hasta que ejecutes `pedacito trust`. Los otros trece son
preferencias locales.

### Compactación y bandas de contexto

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `short_context_compaction` | `true` | `true`, `false` | Compactación de fin de conversación (EoCC) activada por defecto. `false` vuelve a la compactación heredada `fold_middle`, que solo actúa al desbordar la ventana. |
| `compaction_regime` | `"eocc"` | `"eocc"`, `"sac"`, `"legacy"`, `"off"` | `eocc` escribe un resumen de traspaso determinista. `sac` es el estado semántico experimental de Single-Action Compaction, activado por opción. `legacy` compacta solo al desbordar, y `off` desactiva la compactación. |
| `eocc_ceiling_tokens` | `0` | `0` o un entero positivo | Límite del contexto activo para EoCC. `0` lo deriva de la banda de tamaño en `pedacito/tiers.py`; un valor explícito lo reemplaza. |
| `eocc_trigger_tokens` | `0` | `0` o un entero positivo | Cuándo se activa EoCC. `0` lo deriva de la banda de tamaño; un valor explícito lo reemplaza. |

El prefijo `messages[0:2]` (prompt del sistema y mapa de la tarea) nunca se reescribe, así que
la caché de prefijo KV sobrevive a cada reinicio de EoCC. El estado de seguridad (taint, política
de aprobación, modo de permisos y restricciones activas) nunca se coloca en el resumen de traspaso.

```toml
[universal]
short_context_compaction = true
compaction_regime = "eocc"
eocc_ceiling_tokens = 0      # 0 = automático según la banda de tamaño
eocc_trigger_tokens = 0      # 0 = automático según la banda de tamaño
```

### Voz y límites de tasa

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `voice_backend` | `"auto"` | `"auto"`, `"faster-whisper"`, `"whisper-cpp"`, `"off"` | Backend local de voz a texto. `auto` elige uno instalado. El audio nunca sale de la máquina. Instala el extra `pedacito[voice]` para faster-whisper. |
| `voice_model` | `"base"` | `"tiny"`, `"base"`, `"small"`, `"medium"` y otros nombres de Whisper | Modelo local de Whisper que usa el backend seleccionado. |
| `whisper_cpp_bin` | `""` | ruta a un ejecutable de whisper.cpp, o vacío | Ejecutable explícito de whisper.cpp. **Sujeta a confianza (`EXEC_FIELDS`):** el `.pedacito.toml` de un proyecto se ignora para esta clave hasta `pedacito trust`. Vacío significa "no configurado". |
| `auto_resume_rate_limits` | `false` | `true`, `false` | Activa la continuación automática de una tarea pausada por un límite de tasa alojado cuando termina la espera. Si está desactivada, la tarea sigue en pausa hasta que la vuelvas a ejecutar. |

`whisper_cpp_bin` es la única clave de v0.8.0 que ejecuta un programa. Pedacito lo inicia con una
lista de argumentos y sin shell, con el entorno hijo saneado y un tiempo límite explícito.

### Costo y planes alojados

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `cost_optimization` | `"auto"` | `"auto"`, `"aggressive"`, `"off"` | `auto` aplica la escalera de enrutamiento con caché primero solo cuando es seguro. `aggressive` además reduce el esfuerzo de razonamiento bajo presión de presupuesto. `off` desactiva todos los ahorros alojados. |
| `service_tier` | `"auto"` | `"auto"`, `"standard"`, `"flex"`, `"batch"` | Preferencia de nivel de servicio del proveedor. `auto` deja que el enrutador de costos elija `flex` o `batch` para trabajo tolerante a la latencia; un valor explícito lo fija. |
| `provider_plan` | `""` | `""`, `"glm-coding-plan"`, `"flat-rate"` | Marca de plan de tarifa plana. En un plan así, el modelo activo nunca se limita ni se degrada. Vacío significa pago por token. |
| `hosted_scratch_threshold_chars` | `6000` | entero positivo | Los perfiles alojados vuelcan la salida prolija de herramientas, pruebas y grep a `.pedacito/scratch/` por encima de este número de caracteres, en lugar de cobrarla como tokens de entrada. Los perfiles locales mantienen su valor mayor por defecto. |
| `role_max_tokens` | `{}` (vacío) | una tabla de nombre de rol a entero, p. ej. `{ scout = 1024, summarizer = 512, subagent = 2048 }` | Límites opcionales de `max_tokens` por rol para puntos de llamada como `scout`, `summarizer` y `subagent`. Un límite solo reduce el presupuesto de respuesta de una llamada y nunca lo aumenta. Vacío significa sin límite adicional. |

Los servidores locales nunca se limitan con estos ajustes.

### Chat unificado

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `unified_chat_default_mode` | `"auto-route"` | `"auto-route"`, `"ask"`, `"task"`, `"auto"`, `"plan"` | Modo inicial del compositor de chat unificado. `auto-route` deja que el enrutador de intención elija por mensaje; cualquier otro valor fija el modo hasta que lo cambies. |

## Ajustes de v0.9.0

La versión 0.9.0 añade siete ajustes. Todos son preferencias locales; ninguno está
sujeto a `pedacito trust`. Los valores por defecto de abajo son los integrados, y
cada clave aparece en `pedacito config --reference` y en la GUI de Ajustes.

### Paquetes de Persona (`persona_pack`, `picard_mode`)

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `persona_pack` | `"default"` | `"default"`, `"the_captain"`, `"the_maverick"`, `"the_fixer"`, `"the_atelier"`, `"the_alchemist"`, o un id de paquete de usuario bajo `~/.config/pedacito/personas/` | Paquete de Persona estilístico basado en datos. Personaliza etiquetas de acción en GUI/TUI/CLI, encabezados de planificación/análisis, señales de permiso y un breve toque de tono de `<40` tokens. Estrictamente estilístico: un paquete nunca puede cambiar permisos, sandbox, `allow_shell`, `auto_route_allow_hosted` ni reglas de verificación. |
| `picard_mode` | `false` | `true`, `false` | Alias retrocompatible: `true` equivale a `persona_pack = "the_captain"`. |

Los ids de paquete se validan contra `^[a-z0-9_-]{1,48}$`. Los paquetes del usuario
solo se cargan desde `<config de usuario>/personas/` — nunca desde un directorio
`.pedacito/` no confiable de un repositorio — y cualquier campo que intente alterar
permisos o sandbox se descarta. Véase [Personas](USAGE.md#personas).

### Credenciales con nombre (`credentials`, `api_key_ref`, `billing_mode`)

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `credentials` | `{}` | una tabla solo de usuario `[credentials.<id>]` | Ranuras de credencial con nombre por proveedor. Cada entrada lleva `provider`, `label`, `api_key_env` o `api_key_keyring`, y `billing_mode`. Se descarta de los archivos `.pedacito.toml` de proyecto, y el valor del llavero se lee en el momento de la llamada (nunca se copia a la configuración). |
| `api_key_ref` | `""` | `""`, o `<proveedor>:<id>` como `deepseek:coding_plan` / `deepseek:payg` | Selecciona qué ranura de credencial usa el proveedor activo. Se resuelve a `api_key_env` / `api_key_keyring` y `billing_mode`, de modo que rotar entre claves PAYG/plan de codificación no requiere reescribir la configuración. |
| `billing_mode` | `"payg"` | `"payg"`, `"token_plan"`, `"coding_plan"`, `"free"` | Modo de facturación de la credencial activa. `payg` es gasto medido en USD; `coding_plan` es gasto marginal $0 (plan de codificación de tarifa plana). Alimenta el alcance de límite de tasa y la telemetría de costo. |

### Microcalibración automática y presupuesto de prefill (`auto_micro_calibrate`, `max_prefill_seconds`)

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `auto_micro_calibrate` | `true` | `true`, `false` | Ejecuta la sonda de microcalibración rápida de nivel 0 (~5–10 s) la primera vez que se usa un modelo local sin calibrar, midiendo velocidad de prefill/decode, geometría de caché KV y compatibilidad de herramientas/edición, para que el pie de velocidad/prefill y el cálculo de presupuesto empiecen honestos. |
| `max_prefill_seconds` | `0.0` | `0.0` o un número positivo | Latencia máxima objetivo de prefill de prompt (segundos) para modelos locales. Limita `flat_map_token_budget` y `max_gathered_chars` usando los tok/s de prefill medidos en la tarjeta. `0.0` desactiva el límite. |

### Modo de ejecución (`execution_mode`, `edit_ratchet`)

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `execution_mode` | `auto` | `auto`, `two_phase`, `interleaved`, `direct`, `micro_step`, `deep_refactor` | Selecciona el bucle de tareas. `auto` usa señales deterministas sin conexión (nivel/familia del modelo, contexto efectivo, tarjeta de capacidad calibrada, margen de VRAM/RAM, complejidad de la tarea): los modelos locales restringidos de 4B-9B / <=16K / baja fidelidad de edición eligen `micro_step`; los modelos capaces de >=32K en tareas acotadas eligen `direct`; los modelos capaces de >=64K en refactorizaciones complejas de varios archivos eligen `deep_refactor`; si no, `interleaved` cuando las herramientas nativas están verificadas y `two_phase` como valor seguro. Los modos explícitos siempre anulan `auto`. `direct` es un bucle mínimo de leer/editar/verificar, `micro_step` un trinquete de un símbolo/archivo con plan/edición/comprobación estática/verificación y `deep_refactor` un bucle de descubrimiento/mapa de impacto/parche por etapas/verificación; todos comparten las mismas barreras de PolicyEngine, sandbox, revisión y verificación. |
| `edit_ratchet` | `true` | `true`, `false` | En modo `auto`, los casos locales restringidos eligen `micro_step` cuando es true; false mantiene el escalón clásico `two_phase` para esos casos. Un `execution_mode` explícito siempre gana. |

Anulaciones por ejecución: `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` en `ask`, `auto` y `goal` selecciona un bucle explícito e imprime el bucle seleccionado y su justificación; un `--execution-mode` explícito sigue ganando si se pasan ambos. En la TUI, `/loop [MODE]` (alias `/bucle`) muestra el bucle activo y por qué se eligió, o fija un modo para la sesión.

## Enrutador semántico opcional en CPU (`semantic_router_*`)

El chat unificado elige una ruta (`ask`, `task`, `auto` o `plan`) y la delegación elige
una etiqueta de especialista con reglas deterministas por palabras clave, sin llamar a
ningún modelo. El enrutador semántico opcional puede afinar ambas decisiones con un
pequeño modelo de embeddings estático ([model2vec](https://github.com/MinishLab/model2vec))
que corre en la CPU. Está **desactivado por defecto**, nunca llama a un servidor de
modelos y necesita el extra opcional:

```bash
pip install 'pedacito[router]'      # model2vec + numpy, solo CPU
```

| Clave | Valor por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `semantic_router_enabled` | `false` | `true`, `false` | Activa el enrutador semántico. Desactivado, el enrutamiento heurístico sigue exactamente igual. |
| `semantic_router_model` | `"minishlab/potion-multilingual-128M"` | `"minishlab/potion-multilingual-128M"` (bilingüe EN/ES), `"minishlab/potion-base-8M"`, `"minishlab/blink-8M"` (solo inglés). También se aceptan los nombres cortos `potion-base-8M` y `blink-8M`. | Los pesos model2vec que se cargan. Los modelos de 8M son más pequeños, para CPU con poca RAM. |
| `semantic_router_threshold` | `0.65` | un número de `0.0` a `1.0`; los valores fuera de rango se ajustan a ese intervalo | Confianza mínima para que un veredicto semántico gane al heurístico. Valores más bajos enrutan más avisos semánticamente y cometen más errores. |

```toml
[universal]
semantic_router_enabled = true
semantic_router_model = "minishlab/potion-multilingual-128M"
semantic_router_threshold = 0.65
```

Cómo se enruta un aviso:

- **Nivel 1, determinista (0 ms).** Los modos fijados explícitamente, los avisos vacíos,
  las preguntas e hipótesis, las peticiones explícitas de planificación y la redacción
  explícitamente de solo lectura siempre ganan. Para ellos no se consulta el enrutador
  semántico.
- **Nivel 2, semántico (unos 2 ms en CPU).** El modelo puntúa el aviso. Un veredicto por
  debajo de `semantic_router_threshold` se ignora.
- **Nivel 3, respaldo heurístico.** Decide el heurístico existente cuando la función está
  desactivada, falta el paquete, los pesos no están en la caché local o la respuesta es
  dudosa.

El enrutador solo restringe hacia solo lectura: un `auto` semántico sin intención de
varios pasos ni de arquitectura se degrada, y los demás mínimos de seguridad siguen
vigentes. Las etiquetas de especialista son orientativas. Un veredicto semántico puede
ajustar la puntuación de la etiqueta, pero nunca fuerza un perfil, y
`auto_route_allow_hosted` sigue decidiendo si se puede elegir un perfil alojado.

Los pesos se leen solo desde la caché local de Hugging Face (`local_files_only`), así que
el enrutamiento nunca usa la red. Si los pesos todavía no están en caché, el enrutador
vuelve al heurístico. El asistente de configuración ofrece precargarlos, con tu
confirmación.

**Telemetría.** El `/status` de la TUI muestra el estado del enrutador, el backend, el
modelo, el umbral, el estado del paquete y la última decisión: ruta, especialidad,
confianza, latencia de CPU en milisegundos y motivo del respaldo. Cada informe de prompt
registra los mismos campos, y el Inspector de trazas de la GUI los muestra para la
ejecución. En la GUI, **Configuración → Todos los ajustes** tiene el interruptor, el selector de
modelo y el umbral, e indica si `pedacito[router]` está instalado.

## Ajustes de v0.9.3

La versión 0.9.3 añade cinco interruptores reversibles (todos en `false` por defecto
para conservar el comportamiento de v0.9.2 salvo que se activen explícitamente). Ninguno
está sujeto a `pedacito trust`; todas las claves aparecen en `pedacito config --reference`
y en la GUI de Ajustes.

| Clave | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|
| `adaptive_execution` | `false` | `true`, `false` | Activa la selección determinista de estrategia de ejecución adaptativa según el perfil de tarea (`WP-9310`). `false` mantiene la estrategia fija de v0.9.2. |
| `retrieval_dep_links` | `false` | `true`, `false` | Activa el enriquecimiento con enlaces de dependencia durante la recuperación del repositorio (`WP-9311`). `false` mantiene el ranking de recuperación de v0.9.2. |
| `context_budget_v2` | `false` | `true`, `false` | Activa la asignación dinámica v2 del presupuesto de contexto (`WP-9311`). `false` mantiene el presupuesto de contexto de v0.9.2. |
| `failure_recovery_v2` | `false` | `true`, `false` | Activa el enrutamiento estructurado v2 de recuperación ante fallos (`WP-9312`). `false` mantiene las rutas de reparación y escalado de v0.9.2. |
| `inference_headroom_v2` | `false` | `true`, `false` | Activa el ajuste v2 de margen de inferencia local (`WP-9313`). `false` mantiene los ajustes de inferencia de v0.9.2. |

## Referencia de configuración

`pedacito config` lista cada ajuste con su valor y origen; `pedacito
config --reference` imprime la plantilla anotada. Ajustes principales:

| Ajuste | Por defecto | Significado |
|---|---|---|
| `base_url` | `http://localhost:1234/v1` | Dirección del servidor. |
| `model` | `google/gemma-3-27b` | Id/nombre exacto que informa el servidor. |
| `api_key` / `api_key_env` | `"lm-studio"` / `""` | Para APIs alojadas y servidores protegidos. `api_key_env` guarda el *nombre* de una variable de entorno que contiene la clave, de modo que el secreto nunca llegue al archivo de configuración. |
| `vram_gb` | `0` *(obligatorio para local)* | VRAM de la GPU; se define en `[universal]`, anulable por perfil. |
| `context_tokens` | `8192` | Ventana de contexto del lado del servidor. Con `auto_detect_context` activado (el valor por defecto) la ventana informada por el servidor la reemplaza; defínela explícitamente cuando la detección sea incorrecta. |
| `auto_tune` | false | Activa el ajuste de contexto, presupuestos de recuperación y tiempo límite guiado por hardware/sondas. Desactivado por defecto: nada cambia hasta que sea true. Consulta [Perfilado avanzado del sistema y auto-ajuste](#perfilado-avanzado-del-sistema-y-auto-ajuste). |
| `profile_probe_on_load` | true | Programa la sonda de velocidad en segundo plano una vez por servidor+modelo tras una carga explícita exitosa. `false` = no se inicia ningún hilo de sonda tras una carga; `pdc profile --run` sigue funcionando. |
| `load_cmd` / `unload_cmd` | `""` / `""` | argv alternativo para un runtime sin endpoint de ciclo de vida utilizable. Entorno depurado más `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH`. Consulta [Comandos del ciclo de vida del servidor](#comandos-del-ciclo-de-vida-del-servidor). |
| `model_params_b` / `model_active_params_b` | 0 / 0 | Conteos de parámetros explícitos (en miles de millones) para la estimación de huella; active son los expertos MoE usados por token. 0 = descubrir, y luego recurrir a heurísticas del nombre con menor confianza. |
| `model_layers` / `model_kv_heads` / `model_head_dim` | 0 / 0 / 0 | Geometría explícita de la caché KV. Los campos faltantes reducen la `confidence` de la estimación en lugar de informarse como medidos. |
| `model_quant` / `model_arch` | `""` / `""` | Cuantización de pesos explícita (`q4`, `Q4_K_M`, `q8`, `f16`, ...) y `dense`/`moe`. Vacío = inferir de los metadatos del servidor y luego del id del modelo. |
| `small_context_tokens` / `max_whole_file_lines` | 16384 / 120 | Una ventana igual o menor que `small_context_tokens` cuenta como "pequeña": el resumen de respuesta entonces exige ediciones fragmentadas/ancladas, y una reescritura de archivo completo de un archivo mayor que `max_whole_file_lines` se rechaza antes de aplicarse (a menos que la tarea pida explícitamente reescribir ese archivo, sea una tarea creativa/de diseño o apunte a `.html`/`.htm`/`.css`/`.md`; consulta [Modo creativo / de diseño](USAGE.md#modo-creativo--de-diseño)). `small_context_tokens = 0` desactiva la disciplina. |
| `k_cache_quant` / `v_cache_quant` | `""` | Cuantización de la caché KV que usa el runtime. |
| `json_mode` | `"schema"` | `"schema"` para servidores locales, `"object"` para alojados (cambio automático). |
| `enforce_json_schema` | true | Pide al motor que restrinja los pasos de recolección con `response_format` json_schema (estricto); los servidores que lo rechazan se degradan a json_object y luego a prompts simples, por modelo. |
| `enable_run_test_in_gather` | true | Deja que el ciclo de recolección ejecute una verificación de prueba acotada (pytest, Node/Vitest, Go o Cargo, elegidos según el objetivo) para ver tracebacks en vivo. `false` hace que cada ejecución consulte al intermediario de permisos. |
| `frontend_contracts` | true | Antes de que corran las pruebas, verifica los enlaces locales de scripts/hojas de estilo, las búsquedas literales de ids del DOM y la sintaxis del JavaScript modificado. |
| `auto_heal_imports` | true | Antes de que un hallazgo de la compuerta estática llegue al modelo, inserta la única importación que demostrablemente lo resuelve (un nombre de la biblioteca estándar, o un símbolo que exporta exactamente un módulo local), verificada por el verificador de AST; los nombres ambiguos nunca se adivinan. |
| `collapse_repair_turns` | true | Cuando una reparación tiene éxito, descarta los borradores fallidos de la cola de la conversación y conserva un recibo compacto, de modo que se reutilice la caché de prefijo de prompt del servidor en lugar de volver a hacer prefill de la trayectoria rota. |
| `micro_facts` / `max_micro_fact_tokens` | true / 150 | Registra comandos confirmados y lecciones de reparación en `.pedacito/micro_facts.json` y los inyecta como pistas; el tope de tokens aplica al bloque inyectado. Una lección confirmada dos veces para un directorio se promueve a una regla con alcance de ruta administrada automáticamente en `.pedacito/rules/auto_*.md` en lugar de quedarse en cada prompt. |
| `tier` | `""` | Preajuste de presupuestos: `tiny`/`small`/`medium`/`large`/`local-moe`/`hosted`; se deduce del nombre del modelo cuando no se define. |
| `max_steps` | 0 | Límite de búsquedas por tarea; 0 = ninguno. |
| `prefetch_targets` | 0 | Lee hasta esta cantidad de archivos/símbolos nombrados por la tarea mediante la ruta normal de herramientas antes del primer paso de búsqueda (y una vez más tras la recolección cuando un objetivo nombrado aún no se ha leído). Las lecturas de prefetch no cuentan para `max_steps`. |
| `temperature` | 0.2 | Valores más altos empeoran la selección de herramientas. Una tarjeta de modelo calibrada puede reemplazar este valor por defecto; un valor definido en un perfil, una variable `PEDACITO_*` o un flag de CLI siempre tiene prioridad. Solo servidores locales: las APIs alojadas no reciben claves de muestreo por defecto (consulta [Las APIs alojadas conservan su propio muestreo](#las-apis-alojadas-conservan-su-propio-muestreo)). |
| `temperature_answer` / `temperature_repair` | 0.3 / unset | Temperatura de muestreo para la respuesta y para los reintentos de reparación, que copian el texto SEARCH carácter por carácter. La respuesta usa `0.3` por defecto: lo bastante fría para copiar exactamente, lo bastante cálida para escapar de los bucles de repetición textual (un `0` voraz congelaba a los modelos locales débiles); las tareas creativas/de diseño se ejecutan a ≥ 0.6. Los reintentos de reparación están sin definir (usan `temperature`). La recolección conserva `temperature`; los candidatos de `best_of` se ejecutan a la temperatura de respuesta + 0.4. |
| `send_temperature_to_hosted` | false | Envía de todos modos la `temperature` configurada a las APIs alojadas. Las otras claves de muestreo (`top_p`, `top_k`, `min_p`, `repeat_penalty`) siguen omitidas en cualquier caso. |
| `hosted_temperature` | unset | Fija una temperatura para los endpoints alojados, globalmente o por perfil (p. ej. `1.0` para Claude); gana sobre las anulaciones por fase y es la única clave de muestreo que se envía. Sin definir: se aplica el valor por defecto del propio proveedor. Los servidores locales la ignoran. |
| `anthropic_native` | true | Enruta la propia API de Anthropic por el transporte nativo `/v1/messages` (caché de prompts, uso en streaming, razonamiento extendido, herramientas e imágenes); `false` usa la capa compatible con OpenAI. |
| `gemini_native` | true | Enruta Google Gemini (`generativelanguage.googleapis.com` sin `/openai`, o `provider = "gemini"`) por el transporte nativo `/v1beta` `generateContent` (partes de pensamiento, imágenes en línea, declaraciones de funciones, `thinkingConfig` y `cachedContent`); `false` usa la capa compatible con OpenAI. |
| `openai_responses` | false | Transporte opcional OpenAI Responses API (`/v1/responses`) para modelos de razonamiento (`o3`/`o4`/`GPT-5`), conservando elementos de razonamiento cifrados y `previous_response_id` entre turnos; también se activa con `provider = "openai-responses"`. |
| `auto_refresh_model_catalog` | true | Controla los refrescos silenciosos del catálogo y la postura sin conexión: cuando es true, lee la instantánea del catálogo firmado de esquema v2 (con recurso a last-known-good y a la instantánea firmada incluida si los datos son inválidos/caducados) y puede refrescar silenciosamente la caché heredada de `models.dev` (`model_catalog.json`, TTL 24 h) al sondear o actualizar proveedores alojados, salvo que una instantánea v2 firmada o un pin de revisión proteja el catálogo; `false` mantiene todo estrictamente sin conexión. Las búsquedas prefieren los overrides explícitos `price_*`, luego los metadatos `/models` del propio proveedor (nivel 1), luego el catálogo firmado / caché `models.dev` (nivel 2) y luego la tabla de precios integrada (nivel 3). `pedacito models refresh` fuerza el refresco heredado de models.dev; `pedacito models update-catalog --status\|--check\|--preview\|--import FILE\|--pin REV\|--rollback` gestiona la instantánea v2 firmada (`--offline` = cero red). |
| `api_key_keyring` | `""` | Referencia opcional al llavero del sistema `<servicio>/<cuenta>` (o `<cuenta>`, con servicio `pedacito` por defecto) resuelta bajo demanda con `pedacito[keyring]`; alternativa a `api_key = "keyring:<servicio>/<cuenta>"`. |
| `backup` | true | Guarda una instantánea de los originales antes de escribir. |
| `log_sessions` | true | Escribe un registro de sesión por tarea. |
| `record_trajectories` | false | Exportación opcional de trayectorias de prompt completo para el filtrado de conjuntos de datos SFT/GRPO: un archivo JSON por tarea bajo `.pedacito/trajectories/`, que contiene los mensajes reales con forma ChatML/OpenAI (sistema, usuario, asistente, llamadas a herramientas y resultados de herramientas) más metadatos (`verify_passed`, `harness_version`, `edit_format`, `model_id`, `provider`, `task_hash`, `started_at`, `elapsed_s`, totales de tokens). A diferencia de `replay`, contiene prompts completos; cada cadena pasa por `safety.redact` y el archivo serializado se vuelve a escanear con `security.scan_text_for_secrets`, con un hallazgo residual enmascarado o la escritura rechazada. Solo local, sin red ni telemetría. `pdc ask --save-trajectory` fuerza la captura para una ejecución en memoria (entrada `sources` en vivo `--save-trajectory`) sin escribir la clave. Consulta [SECURITY.md — Exportación de trayectorias](SECURITY.md#exportación-de-trayectorias). |
| `distill_max_cost_usd` | 5.0 | Gasto máximo con docentes alojados para `pdc distill`; `--max-cost` lo sustituye en una ejecución. |
| `train_backend` | `""` | Backend opcional preferido para `pdc train` (`unsloth`, `mlx`, `llama_factory` o `axolotl`); vacío requiere `--backend`. Los extras se instalan por separado y no forman parte de las dependencias principales. |
| `review` | false | Usa siempre la página de revisión. |
| `fuzzy_match` | false | Ancla aproximadamente los bloques de búsqueda casi coincidentes. |
| `edit_style` | unset | `quote` (resumen por defecto) o `anchor` (prefiere `SYMBOL` + definición completa, SEARCH solo para ediciones pequeñas); sin definir deja que decida la tarjeta del modelo. Solo se usa cuando `edit_mode = "legacy"`. |
| `edit_mode` | `"legacy"` | `legacy` (bloques de búsqueda/reemplazo, el valor por defecto) o `structured` (un único objeto JSON estricto con `version`/`intents`/`edits`, validado localmente y aplicado de forma atómica). Sin definir (o con la clave ausente) deja que decida la tarjeta del modelo a partir de la comparación de tres brazos de `pedacito calibrate`; un valor explícito siempre gana. |
| `creative_mode` | false | Modo creativo/de diseño (Builder) para CADA tarea: persona de diseñador, temperatura de respuesta ≥ 0.6 en servidores locales, un presupuesto de respuesta de ≥ 8192 tokens, reescrituras de HTML/CSS de archivo completo. `--creative`, `/creative on` de la TUI o el interruptor ✨ Creative de la GUI lo definen por ejecución. Consulta [Modo creativo / de diseño](USAGE.md#modo-creativo--de-diseño). |
| `creative_auto` | true | Detecta automáticamente las tareas de diseño (prompts de sitio web/portafolio/rediseño, objetivos `.html`/`.css`/`.svg`/`.jsx`/`.tsx`/`.vue`/`.svelte`) cuando `creative_mode` está desactivado. Ambos en false = ediciones quirúrgicas en todas partes (`/creative off`). |
| `critic_pass` | false | Pase opcional y acotado del Crítico Independiente de solo lectura (desactivado por defecto): tras una tarea no trivial, un turno de revisión con contexto fresco audita el diff propuesto frente a los requisitos indicados y la evidencia de pruebas/lint, adjunta `critic_result` y marca brechas sin reintentar. `--critic` lo activa por ejecución. |
| `critic_profile` | `""` | Perfil opcional `[profiles.*]` usado para el pase del crítico; vacío reutiliza el modelo trabajador (o el perfil configurado en `roles.critic` / `roles.reviewer`). |
| `creative_temperature_delta` | unset | Temperatura extra añadida a la línea base de respuesta en el modo creativo/de diseño (oscilación relativa, no un piso estático). Sin definir = automática por nivel (`+0.20` tiny/small, `+0.30` en el resto); un float explícito en `0.0`–`0.8` la anula. Limitada a `0.95` (`1.0` con un delta explícito) y nunca por debajo de la línea base, de modo que una Gemma calibrada en `0.6` sube a `0.9` mientras que un modelo tiny de `0.2` solo se empuja a `0.4`. |
| `post_edit_check` | true | Tras las ediciones aplicadas, devuelve solo los hallazgos NUEVOS del linter/sintaxis en los archivos modificados. |
| `auto_allowlist` | false | Restringe las escrituras de las tareas de `auto` a los archivos que nombra el título o que leyó la búsqueda (los archivos nuevos siempre se permiten). |
| `allow_write` | false | Escritura/anexado/movimiento/eliminación de archivo completo durante la recolección. Desde la configuración propia de un proyecto: se ignora hasta `pedacito trust`. |
| `allow_shell` | false | `run` y `diagnose`. Desde la configuración propia de un proyecto: se ignora hasta `pedacito trust`. |
| `allow_serve` / `serve_wait` | false / 3.0 | Servidores de desarrollo en segundo plano (acción `serve`, `pedacito serve`); segundos de espera por una URL impresa. Un servidor que imprime una más tarde igual la tiene registrada, en la siguiente consulta de `procs`/`logs`. |
| `allow_lsp` / `lsp_servers` / `lsp_timeout` | false / `{}` / 10 | Definición/referencias/hover/diagnósticos exactos mediante un servidor de lenguaje; los comandos por extensión anulan la detección en PATH. |
| `lsp_diagnostics_gate` | false | Puerta de diagnósticos opcional para ediciones de símbolos; también requiere `allow_lsp`. Compara los diagnósticos del servidor antes y después de la edición dentro de un único presupuesto de 2,9 s y envía a la reparación solo los hallazgos NUEVOS en líneas cambiadas. Un servidor que no puede demostrar que el resultado es actual, un tiempo agotado o un servidor ausente se informan como no verificados, nunca como correctos. Está en `EXEC_FIELDS`: un archivo de proyecto no puede activarlo sin `pedacito trust`. |
| `api_oracle_exec` | false | Enriquecimiento opcional con ejecución para la acción de recolección de solo lectura `api`: `go doc`, `cargo metadata --offline --no-deps` o el `inspect` del intérprete resuelto. También necesita `allow_shell` y una política que lo permita. La indexación estática de `.pyi`/`.py`/`.d.ts` nunca importa el código del paquete, ejecuta un script ni usa la red. Desde la configuración propia de un proyecto: se ignora hasta `pedacito trust`. |
| `allow_screenshots` / `allow_browser` | false | Captura de pantalla y de navegador headless. Desde la configuración propia de un proyecto: se ignora hasta `pedacito trust`. |
| `vision_model` | `""` | Modelo multimodal usado para describir las capturas. |
| `modality` | `""` | Qué tipo de modelo sirve un perfil: `""` (autodetección por el id del modelo y los metadatos del servidor), `"text"`, `"image"`, `"audio"` o `"embedding"`. Solo `"image"` abre la ruta de [generación local de imágenes](#generación-local-de-imágenes-image_profile-allow_image_gen). |
| `image_profile` | `""` | La entrada `[profiles.*]` que sirve `/images/generations`. Vacío = usar el primer perfil de modelo de imagen encontrado. |
| `allow_image_gen` | false | Expone la acción opcional `generate_image` del agente. Desde la configuración propia de un proyecto: se ignora hasta `pedacito trust`. |
| `image_default_size` | `"1024x1024"` | `size` enviado a `/images/generations` cuando quien llama no indica ninguno. |
| `image_default_steps` | 0 | Pasos de difusión enviados cuando quien llama no indica ninguno (0 = el valor por defecto del propio servidor). |
| `semantic_search` | false | Alternativa con embeddings para `grep`. |
| `circuit_breaker` / `circuit_failures` / `circuit_cooldown` | true / 4 / 60 | Falla rápido tras fallos repetidos de transporte/servidor; los límites de tasa, los desbordamientos de contexto y los errores 4xx no lo activan. |
| `allow_diff` | true | Acción `diff` de solo lectura. |
| `disable_thinking` | false | Pide el modo sin razonamiento usando el interruptor de la familia del modelo; los bloques de salida se eliminan en cualquier caso. |
| `thinking_level` | `"default"` | Control unificado de razonamiento: `default`, `off`, `on`, `low`, `medium`, `high` o `xhigh` (`minimal` → `low`, `max` → `xhigh`, `none` → `off`). Filtrado por el `ThinkingSpec` del modelo y limitado a `max_thinking_level`. |
| `max_thinking_level` | `"high"` | Techo estricto (`off`, `on`, `low`, `medium`, `high`, `xhigh`) aplicado a `thinking_level` en config, CLI (`--think`, `profile:level`), TUI (`/think`), selector de la barra superior de la GUI y anulaciones del orquestador. |
| `allow_orchestrator_thinking_override` | true | Permite que el orquestador/enrutador y las directivas en lenguaje natural del usuario ajusten `thinking_level` por tarea o paquete de trabajo (siempre limitado a `max_thinking_level`). |
| `default_profile` | `""` | Perfil usado cuando no se da `--profile`. |
| `default_persona` | `""` | Persona aplicada a `ask`/`chat` (y a los nodos de un workflow sin persona) cuando no se da `--persona`: un nombre de `.pedacito/agents/NAME.md`, del directorio de agentes del usuario o una persona incluida (`planner`, `builder`, `reviewer`, `tester`, `documenter`, `creator`). Una persona solo puede reducir permisos, herramientas y presupuestos. |
| `scout_profile` | `""` | Perfil cuyo cliente ejecuta los pasos de búsqueda de la recolección mientras el perfil activo (arquitecto) planifica y edita; vacío = sin scout. |
| `specialties` | `()` | En qué es bueno el modelo de este perfil, p. ej. `["coding", "testing_qa"]`; vacío = la tarjeta del modelo las detecta (heurísticas de nombre + biblioteca de arquitecturas + seis microsondas). Una lista explícita siempre gana sobre la tarjeta. Consulta [Enrutamiento automático por especialista](ARCHITECTURE.md#enrutamiento-automático-por-especialista). |
| `auto_route_specialties` | false | Enruta cada tarea al perfil especialista que mejor coincida en los límites de las tareas (transferencia limpia de VRAM en un servidor local); `--auto-delegate` / `--no-auto-delegate` lo alternan por ejecución (`--auto-route` / `--no-auto-route` son alias de compatibilidad). El enrutamiento por modo de chat (`unified_chat_default_mode`) es un ajuste aparte. |
| `prompt_profile` | `"standard"` | `standard` (el paquete / esquema / catálogo de habilidades completo) o `lean` (un prompt de sistema imperativo de ~1.4k tokens y un núcleo de 4 herramientas — read/write/run/done en dos fases, read/edit/write/run/finish intercalado — con cero catálogo de habilidades, cero habilidades auto-inyectadas y cero boilerplate de web/navegador/MCP/LSP). `standard` es byte a byte idéntico al comportamiento anterior a que existiera este ajuste. |
| `prompt_pack` | `""` | Densidad de instrucciones `tiny` / `small` / `full`; vacío = tarjeta del modelo y luego nivel. |
| `answer_mode` | `""` | `rebuild` / `continue` / `auto`; vacío = tarjeta del modelo y luego `auto` (alojado) o `rebuild` (local). |
| `compaction` | `"deterministic"` | Cómo se resumen las búsquedas plegadas: `deterministic`, `model` u `off` (recorte heredado por turno). |
| `idle_compact_seconds` | `0` | Segundos de inactividad antes de que una sesión interactiva compacte su conversación almacenada en un resumen STATE (preservando el prefijo KV `messages[0:2]` byte a byte idéntico). `0` = desactivado. |
| `context_compaction_ratio` | `0.78` | Fracción de la ventana de contexto a partir de la que se activa la compactación unificada; el rango válido es mayor que 0 y hasta 1. |
| `max_read_batch_workers` | `4` | Número limitado de trabajadores para lotes contiguos de herramientas intercaladas de solo lectura; se limita a `1..8`. Las herramientas mutadoras siguen siendo secuenciales. |
| `rank_map` | true | Ordena el mapa para la tarea cuando no cabe completo. |
| `repo_brief` / `max_brief_tokens` | true / 500 | Bloque de orientación determinista sobre el mapa. |
| `verify_answer` | `"deterministic"` | `off` / `deterministic` / `full`: verifica las ediciones antes de escribirlas. |
| `best_of` | 1 | Muestrea N respuestas candidatas de edición y conserva la de mejor puntuación. |
| `verify_tests` / `test_command` | false / `""` | Ejecuta las pruebas afectadas tras las ediciones aplicadas (necesita `allow_shell`); `test_command` es la anulación de la detección del ejecutor. |
| `shadow_tests` | false | Pruebas sombra aisladas optativas (§3.7): ejecuta el comando de pruebas dentro de una copia independiente de `VirtualWorkspace` con un HOME/TMP privado, material de dependencias copiado (nunca enlazado), puertos de loopback asignados por separado, un entorno depurado y el sandbox del sistema operativo. La selección de puertos no es un espacio de nombres de red y Windows no puede prometer aislamiento de red; donde el aislamiento solicitado no puede aplicarse, la ejecución informa `unavailable` y rechaza la ejecución desatendida. Ejecuta comandos, así que es un ajuste de `EXEC_FIELDS` (protegido por confianza). |
| `auto_verify` | `""` | Cadena de comando que se ejecuta tras cada tarea de Auto; un fallo devuelve su salida para reparación. Vacío = desactivado; nunca un bool. El `/verify on` de la TUI y **Post-edit verify** de la GUI lo detectan y lo completan. `pdc ask --verify-cmd "..."` lo anula para una ejecución, en memoria (consulta [USAGE.md](USAGE.md#modo-headless-y-automatización)). |
| `auto_verify_final` | false | Ejecuta `auto_verify` una vez tras la última tarea sin marcar del plan en lugar de tras cada tarea (útil cuando toda la suite no puede pasar a mitad del plan). |
| `auto_repair_rounds` / `auto_verify_rounds` | 2 / 2 | Rondas de reparación por verificación fallida por tarea; rondas de verificación en tiempo de ejecución tras una ejecución `auto --apply`. |
| `static_gate` / `static_gate_timeout` | true / 3.0 | Los archivos de Python modificados reciben una verificación estática con ruff o AST (solo errores nuevos) antes de cualquier subproceso de pruebas; segundos permitidos para una ejecución de ruff. |
| `lang_gates` | true | Compuertas deterministas para lenguajes no Python (WP-5105): cuando cambian archivos TS/JS/Rust/Go, ejecuta los verificadores ya instalados del proyecto — `tsc --noEmit --incremental` más `biome`/`eslint` (TS/JS), `cargo check --message-format=json` (Rust), `go vet` por paquete (Go) — y alimenta la reparación solo con los diagnósticos NUEVOS (contrastados con una línea base previa a la edición). Verificadores de solo lectura que reutilizan la detección de toolchain existente; una herramienta ausente se reporta como no disponible, nunca como un fallo o una ejecución de Python verde fallida. |
| `auto_green_ratchet` / `auto_keep_checkpoints` | true / 25 | Guarda una instantánea de cada paso de Auto y revierte un paso que aún falla tras la reparación al último espacio de trabajo verificado en verde; instantáneas verificadas en verde conservadas por proyecto. |
| `interface_lock` | true | Inyecta las firmas públicas en las tareas de Auto y condiciona cada edición a la existencia de las importaciones locales y la aridad de las llamadas. |
| `verify_dom` / `dom_entry` / `dom_timeout` | false / `""` / 45 | Verificación de humo del DOM headless tras las ediciones web aplicadas (necesita `allow_shell` y la instalación opcional de Playwright): carga la página de entrada en Chromium headless, comprueba que el grafo de módulos se monta y compara la superficie montada con una instantánea previa a la edición. `dom_entry` anula el HTML de entrada detectado; `dom_timeout` limita una carga de página en segundos. `ask --verify-dom` lo alterna por ejecución; `pedacito domcheck` lo ejecuta a pedido. |
| `auto_smoke` / `auto_smoke_timeout` | true / 20 | Tras una ejecución `auto --apply`, ejercita el proyecto una vez (el comando `--verify` y/o un arranque de sus puntos de entrada de Python) y devuelve un fallo para reparación. `verify: passed` demuestra que el proyecto ARRANCA; no es la suite de pruebas; termina los planes con una tarea de ejecutar las pruebas o pasa `--verify`. |
| `use_memory` / `use_skills` | true | Empuja la memoria, las reglas y el catálogo de skills. |
| `allow_git` / `git_context` | true | Acción `git` de solo lectura; preámbulo de rama/sucio/commits recientes. |
| `allow_subagents` | false | La acción `task` (auxiliar de solo lectura con una ventana nueva). |
| `fork_subagents` | true | Subagentes de bifurcación de solo lectura (`task` / `explore`) activados por defecto; `safe_mode` lo fuerza a `false`. |
| `session_worktree_per_branch` | false | Crea automáticamente un worktree de git cuando `/fork` crea una rama de sesión. |
| `allow_fetch` / `fetch_allowed_hosts` | false / `[]` | La acción `fetch` y los hosts que puede leer. |
| `roles` | `{}` | Perfiles por trabajo: `planner`, `verifier`, `summarizer`, `repair`, `escalate`, `fallback`. |
| `proactive_escalation` | false | Opción (v0.3.3) de enrutado de dos vías que se ejecuta una vez por tarea. Una compuerta estructural sin tokens (fan-out de importaciones, archivos tocados, límites de módulo, palabras de arquitectura abiertas) envía una tarea difícil directamente al rol `escalate`; un clasificador Scout de pocos ejemplos en la frontera mantiene las tareas bien definidas de un solo archivo en local. Necesita `roles.escalate`; `false` deja la escalada reactiva sin cambios. |
| `auto_escalate` / `escalation_zero_edit_runs` | true / 3 | Amplía el reintento de `escalate` más allá de "no aterrizó ninguna edición": un fallo semántico de reparación, dos arrendamientos sin progreso, o esta cantidad de ejecuciones consecutivas sin ediciones en un perfil ganan un reintento incluso cuando se aplicaron ediciones. Cada razón emite un evento `escalation_suggested` incluso sin un rol configurado; 0 desactiva la estadística de ejecuciones sin ediciones. |
| `hooks` / `hook_timeout` | `{}` / 10 | Tus comandos en eventos, cada uno limitado a esta cantidad de segundos (consulta [Hooks](#hooks); los hooks a nivel de proyecto necesitan `pedacito trust`). |
| `scrub_env` / `env_passthrough` | true / `[]` | Entorno mínimo para los comandos elegidos por el modelo. |
| `protected_paths` / `shell_deny` | `[]` | Rutas en las que el modelo no puede escribir; patrones de comandos que `run` rechaza. |
| `wrap_observations` / `redact_secrets` | true | Delimita la salida no confiable; enmascara secretos en registros y sesiones. |
| `max_total_tokens` / `max_cost` | 0 | Se detiene antes de la siguiente llamada una vez gastado (0 = sin límite). |
| `daily_max_cost` | 0 | Tope diario de gasto en USD entre las ejecuciones de hoy: el ledger de facturación rechaza llamadas facturables cuando el gasto comprometido de hoy (día natural UTC) alcanza este monto, de forma independiente del tope `max_cost` acotado a la tarea. Un `daily_max_cost` positivo también cambia el modo de presupuesto a estricto. 0 = sin límite diario. |
| `price_input_per_mtok` / `price_output_per_mtok` / `price_cached_per_mtok` / `price_cache_write_per_mtok` / `price_reasoning_per_mtok` / `price_cache_storage_per_mtok_hour` | 0 | USD por millón de tokens, para el informe de costos; el precio de escritura cubre los tokens de creación de caché explícita, `price_reasoning_per_mtok` es la tarifa opcional de tokens de razonamiento y `price_cache_storage_per_mtok_hour` es la tarifa horaria opcional de almacenamiento en caché (0.0 explícito es una cotización vinculante de almacenamiento a $0). |
| `strict_cost_budget` | false | Aplica `max_cost` de forma estricta: reserva un máximo conservador a partir de precios/límite de salida conocidos antes de cada llamada facturable y rechaza precios desconocidos, uso desconocido tras una llamada, o salida no acotada. Por defecto false mantiene el `max_cost` estimativo heredado. Las correcciones de facturación del proveedor más allá del uso reportado quedan fuera de la garantía local. `max_cost` tiene **alcance de tarea**: una raíz/ledger de tarea durable posee el límite, así que un reintento desde estado obsoleto en la misma sesión/raíz reutiliza ese ledger autoritativo y refresca el gasto real en vez de recibir un presupuesto nuevo; una sesión/tarea nueva recibe un presupuesto de tarea nuevo (los totales de sesión agregan esas raíces de tarea). Un techo duro de seguridad de **$2.00 de responsabilidad por llamada** (`MAX_LIABILITY_RESERVATION_USD`) acota la reserva del peor caso de una llamada y **no lo sube `--max-cost`**; el rechazo nombra el techo de $2 explícitamente para que nunca sea silencioso. Las instantáneas, recibos y metadatos de sesión exponen `effective_limits` (`scope: "task"`, `max_cost_usd`, `per_call_liability_bound_usd`, `hard_liability_ceiling_usd`). |
| `prompt_cache` / `prompt_cache_ttl` / `prompt_cache_key` | `auto` / `5m` / `""` | Caché de prompts alojada (consulta [Caché de prompts alojada](#caché-de-prompts-alojada)): `auto` deja que decida la tabla de proveedores, `implicit`/`explicit`/`off` la anulan, `prompt_cache_key = "auto"` deriva una clave de afinidad de caché estable. |
| `enable_prompt_cache` / `enable_prompt_lookup` / `prompt_lookup_num_tokens` | true / false / 10 | Aceleración del servidor local (consulta [Aceleración de inferencia local](#aceleración-de-inferencia-local)): envía `cache_prompt` y/o `prompt_lookup_num_tokens` solo a endpoints autoalojados; un rechazo 400/422 elimina la clave y se recuerda por servidor+modelo. |
| `kv_cache_persist` | false | Caché KV de prefijo persistente optativa (consulta [Caché KV de prefijo persistente y decodificación especulativa](#caché-kv-de-prefijo-persistente-y-decodificación-especulativa)): guarda/restaura una caché de slot de llama.cpp entre reinicios. (`draft_model` / `draft_profile` / `prefix_affinity_routing` se retiraron en v0.8.1.) |
| `enable_mcp` / `mcp_servers` | true / `{}` | El puente MCP de servidores con nombre (consulta [Servidores MCP con nombre](#servidores-mcp-con-nombre)): tablas `[mcp_servers.<name>]` con `command`/`args`/`url`/`env`/`enabled`/`trusted`; la lista heredada `mcp_servers = ["cmd", ...]` sigue alimentando la acción `mcp`. Los servidores definidos por el `.pedacito.toml` de un proyecto no confiable se ignoran. |
| `stuck_recovery` | true | Un prompt de recuperación dirigido antes de que la recolección se rinda. |
| `use_model_card` | true | Deja que la tarjeta de `pedacito calibrate` complete los ajustes sin definir. |
| `show_telemetry` | true | Cinta de telemetría de una línea en stderr tras cada tarea (barra de contexto, tokens del turno, velocidad, aciertos de caché); nunca se muestra en los modos `--jsonl` / rpc. Consulta [Telemetría en vivo](USAGE.md#telemetría-en-vivo). |
| `check_for_updates` | true | Verificación discreta de versiones en PyPI al iniciar: una petición GET anónima (tiempo límite de 2 s, en caché 24 h junto a la configuración de usuario), un banner descartable en la GUI con actualización en streaming + Restart, `pedacito update [--run]`, `/update` de la TUI. `false` = cero llamadas de red y cero subprocesos de actualización en todas partes. Consulta [Actualización](INSTALLATION.md#actualización). |
| `update_channel` | `"stable"` | Qué versiones de PyPI cuentan como "la más reciente": `"stable"` ignora las etiquetas pre/dev/rc/alpha/beta; `"any"` las incluye. `PEDACITO_UPDATE_CHANNEL` la anula como cualquier otro ajuste. Consulta [Actualización](INSTALLATION.md#actualización). |
| `show_update_reminder` | true | Muestra un recordatorio de desarrollo activo de una línea al salir de sesiones interactivas de TUI/chat (nunca en `--headless`, `--json`, `rpc`, `acp` o tuberías sin TTY) y un aviso sutil y descartable en la GUI que recuerda ejecutar `pedacito update` con regularidad. `false` lo desactiva. |
| `persona_pack` | `"default"` | Paquete de Persona estilístico (`"default"`, `"the_captain"`, `"the_maverick"`, `"the_fixer"`, `"the_atelier"`, `"the_alchemist"`, o un id de paquete de usuario bajo `~/.config/pedacito/personas/`). Personaliza las etiquetas de botones en GUI/TUI, encabezados de planificación/análisis y un tono breve (`<40` tokens) sin alterar permisos, sandbox ni verificación; `/persona [id\|list\|default]` en la TUI y `--persona-pack` lo configuran en vivo. |
| `picard_mode` | false | Alias retrocompatible para `persona_pack = "the_captain"` (`/picard [on\|off]` en la TUI equivale a `/persona the_captain` / `/persona default`). |
| `screen_reader_mode` | false | TUI para lectores de pantalla: salida lineal de texto plano con líneas `[STATUS]`, `[TOOL]`, `[DIFF]` y `[PERMISSION]`, sin marco de pantalla completa, sin movimiento del cursor, dibujo de cajas ni animaciones; se respeta `NO_COLOR`. También se activa con `ACCESSIBLE=1` o `PEDACITO_SCREEN_READER=1`, con `pdc tui --screen-reader`, y se alterna en la TUI con `/a11y [on\|off\|status]`. |
| `log_events` / `keep_events` | true / 20 | Telemetría JSONL local bajo `.pedacito/events/`. |
| `otel_enabled` | false | Activa la exportación asíncrona de trazas OTLP/HTTP depuradas. Está desactivada por defecto; un archivo de proyecto solo puede activar esta conexión de red después de `pedacito trust`. |
| `otel_endpoint` | `""` | URL del colector de trazas OTLP/HTTP, por ejemplo `http://127.0.0.1:4318/v1/traces`. Solo se aceptan URLs HTTP(S) sin credenciales incrustadas. |
| `otel_headers_env` | `""` | Nombre de una variable de entorno con cabeceras OTLP separadas por comas (`clave=valor`). Guarda aquí el nombre de la variable, nunca el valor de la credencial. |
| `otel_include_prompts` | false | Incluye contenido de prompts/respuestas en las trazas exportadas solo cuando se activa explícitamente. Todos los atributos se depuran de secretos; de forma predeterminada no se exportan prompts. |
| `summary_workers` / `refresh_summaries` | 0 / 12 | Resúmenes concurrentes (0 = automático: alojado 4, local 1); unidades vueltas a resumir tras una tarea. |
| `summary_batch` | 1 | Unidades cortas resumidas N por petición durante la indexación (menos viajes de ida y vuelta; las líneas sin analizar recurren a peticiones individuales). |
| `max_observation_tokens` | 0 | Techo de una observación que no es de lectura, en tokens (0 = automático: un cuarto de la ventana, 300-2200). Una observación por encima del techo (run, run_test, grep, diff, fetch, diagnose, serve) se vuelca a `.pedacito/scratch/*.log` (v0.3.3) y el modelo recibe el inicio, el final y el nombre del archivo para usar `read` o `grep` bajo demanda. |
| `plan_threshold` / `max_replans` | 0 / 1 | Planifica automáticamente las tareas que nombran esta cantidad de archivos o requisitos; las tareas que nombran 5+ archivos se planifican automáticamente incluso con 0 a menos que esto se defina explícitamente (`--plan` fuerza una tarea, `--no-plan` la excluye); revisiones del planificador tras un paso fallido. |
| `allow_steering` | true | Entrega al modelo en `chat` las líneas escritas a mitad de una tarea. |
| `tool_mode` | `grammar` | `native` envía los pasos de búsqueda por el canal de llamadas a herramientas del modelo; `plain` (v0.3.3) los envía como palabras simples y breves (`read app.py 1 40`), lo que conviene a modelos pequeños que tropiezan con JSON; `calibrate` compara A/B los formatos y conserva el que puntúa mejor. Valores válidos: `grammar`, `native`, `plain`. |
| `execution_mode` | `auto` | El bucle de tareas: `auto` (por defecto) elige de forma determinista `micro_step` (trinquete de un archivo), `direct` (leer/editar/verificar mínimo), `deep_refactor` (descubrimiento/mapa de impacto/parche por etapas), `interleaved` (una conversación agéntica de leer/editar/probar) o `two_phase` (recopilar y luego responder) según modelo, contexto y complejidad medidos. Fija cualquier bucle para anular la elección. `--execution-mode` o `--loop` lo sobrescribe por ejecución (ask/auto/goal; si se pasan ambos gana `--execution-mode` explícito); `/loop` de la TUI (alias `/bucle`) muestra el bucle seleccionado y su justificación, y `/mode` y `/api/run` de la GUI lo cambian en vivo. |
| `step_reasoning_first` | true | `true` coloca `reasoning` antes de la acción en cada paso de búsqueda (el modelo dice qué necesita y luego elige); sin definir deja que decida la tarjeta del modelo. `calibrate` mide ambos órdenes con la misma regla de adoptar-solo-si-es-0.1-mejor que `tool_mode`. |
| `fewshot_steps` | `None` (sin definir) | `true` muestra tres pasos resueltos de tu proyecto (grep de un símbolo, leerlo, done) una vez en el primer turno del usuario, incluso con gramática o llamadas nativas a herramientas; sin definir deja que decida la tarjeta del modelo. Unos 70 tokens de prompt extra en cada llamada de búsqueda (el servidor los guarda en caché tras la primera, pero un conteo de tokens de prompt como el de `eval` aún los incluye en cada llamada). `calibrate` lo adopta solo si elige la acción correcta 0.1 más a menudo sin pérdida de pasos bien formados. |
| `edit_plan_brief` | true | El resumen de edición pide 1-3 líneas de plan antes de los bloques (archivo, líneas o símbolo, por qué) y ningún otro texto entre los bloques ni dentro de ellos. Una sobrescritura de prompt (`edit_format.md`, `answer.md`) lo omite. |
| `sandbox_mode` | `"workspace-write"` | Valores permitidos: `"read-only"`, `"workspace-write"`, `"danger-full-access"`, `"off"`. Hasta dónde confina el sandbox del sistema operativo los `run` y los comandos de prueba: read-only (proyecto de solo lectura, temporal privado escribible), workspace-write (proyecto y temporal escribibles), danger-full-access (sin confinamiento del sistema de archivos) u off (igual que `sandbox = false`). Es independiente de `approval_policy`. Controlado por confianza (ajuste `EXEC_FIELDS`). El modo seguro fuerza `read-only`. |
| `sandbox` / `sandbox_network` | true / false | Sandbox del sistema operativo para `run` y los comandos de prueba; permite la red dentro de él. |
| `sandbox_writable` / `sandbox_strict` | `[]` / false | Directorios escribibles extra; se niega a ejecutar cuando no se puede aplicar ningún sandbox. |
| `atomic_edits` | false (automático en tiers locales pequeños) | Aplicación por etapas de varios archivos todo o nada: cada archivo se valida y su imagen previa se guarda en un WAL duradero antes de la primera escritura; un fallo de escritura revierte todo el lote y un corte a mitad de la confirmación se recupera en la siguiente ejecución. Un `true`/`false` explícito siempre gana; sin configurar se activa solo para un endpoint local cuyo tier es tiny/small/medium. |

Todos los demás ajustes públicos se listan a continuación, agrupados por subsistema, con su valor por defecto real.
`pedacito config --reference` imprime las mismas claves como una plantilla anotada.

<details>
<summary>Referencia completa de ajustes avanzados (Conexión, presupuestos y selectores de perfil)</summary>

| Ajuste | Por defecto | Significado |
|---|---|---|
| `timeout` | `600.0` | Segundos de espera de una petición antes de fallar. |
| `progress_timeout` | `120.0` | Segundos sin respuesta ni progreso de tokens en streaming antes de que el cliente aborte una petición atascada sin reintentarla. `0` desactiva el vigilante; `timeout` sigue limitando cada petición. |
| `max_concurrency` | `0` | Peticiones concurrentes que este endpoint puede atender. |
| `max_consecutive_failures` | `3` | Detiene un lote tras esta cantidad de fallos seguidos. |
| `max_tokens_summary` | `220` | Presupuesto de tokens de salida para una llamada de resumen de indexación. |
| `max_tokens_step` | `700` | Una llamada a herramienta más una nota breve; el esquema pone la acción primero, de modo que una respuesta truncada pierde solo la explicación. |
| `max_tokens_answer` | `3000` | Presupuesto de tokens de salida para la fase de respuesta. |
| `max_total_model_calls` | `600` | Límites de seguridad globales independientes de la acción que siguen aplicando cuando `max_steps = 0` elimina el tope de búsquedas: un techo duro de invocaciones totales al LLM por tarea, combinado con `max_no_progress_steps` para los pasos consecutivos de recolección que no muestran progreso (no agregan ningún rango de líneas sin leer al registro de lectura ni resuelven ningún símbolo nuevo). Cualquiera de los dos techos termina la recolección limpiamente con una nota del arnés; `0` = desactivado. |
| `max_no_progress_steps` | `4` | Pasos consecutivos de recolección que no agregan código ni símbolos nuevos antes de que la recolección termine limpiamente. |
| `max_task_completion_tokens` | `250000` | Protección de presupuesto a nivel de tarea (BUG-218): techos de tokens de completado totales y segundos de reloj de UNA tarea, recolección + respuesta + reparación juntas. |
| `max_task_seconds` | `5400` | Techo de reloj de una tarea; 0 lo desactiva. |
| `max_output_tokens` | `0` | Techo de SALIDA por mensaje que respeta el proveedor (las APIs alojadas limitan una respuesta muy por debajo de su ventana de contexto, p. ej. ~8k tokens). |
| `reserve_tokens` | `2048` | Tokens que se reservan de context_tokens para la respuesta misma; auto_fit lo reduce cuando la ventana es demasiado pequeña. |
| `request_max_tokens_cap` | `32768` | max_tokens enviado en las llamadas de generación; auto_fit lo ajusta a la ventana. |
| `max_tokens_plan` | `2000` | Presupuestos de las dos llamadas de andamiaje sin presupuesto de respuesta existente. |
| `max_tokens_build` | `8000` | Presupuesto de tokens de salida para la llamada de construcción del andamiaje. |
| `stream_usage` | `true` | Pide al servidor que informe el uso también en las respuestas en streaming (`stream_options.include_usage` de OpenAI); sin él, los números de tokens, costo y aciertos de caché de la fase de respuesta son desconocidos. |
| `language` | `"en"` | Idioma de la interfaz: "en", "es", "fr", "de", "pt-br", "ja" o "zh". |
| `llm_reply_language` | `"match_ui"` | En qué idioma escribe el modelo sus explicaciones en prosa. |
| `benchmarks_dir` | `""` | Carpeta padre de los proyectos de benchmark de modelos integrados. |
| `profiles` | `{}` | Perfiles de modelo con nombre (tablas `[profiles.NAME]`); administrados por la pestaña Profiles y `pedacito models`. |
| `active_profile` | `''` | Nombre del perfil seleccionado para esta ejecución (definido por `--profile` / `default_profile`). |
| `active_tier` | `''` | Nivel de presupuestos resuelto para esta ejecución (a partir de `tier` o del nombre del modelo). |
| `model_size_bytes` | `0` | Tamaño de los pesos del modelo informado por el servidor, usado por la estimación de huella; 0 cuando se desconoce. |
| `provider` | `""` | Etiqueta del runtime o del proveedor de este servidor (`lemonade`, `llama-server`, `strata`, `avalon`, `local-moe`, `lmstudio`, `ollama`, ...). Elige los endpoints de control del servidor y el perfil de ejecución. Vacío = se deduce del nombre del perfil y del endpoint. |
| `auto_evict_servers` | `true` | Antes de una ejecución en un servidor local, descarga los modelos residentes en los demás servidores locales. Cada servidor se sondea con un tiempo límite de 1.5 s. |
| `load_wait_seconds` | `240` | Segundos de espera mientras el servidor carga un modelo (descarga y lectura desde disco). |
| `kv_cache_bytes_per_token` | `0` | Bytes de caché KV por token medidos. `0` = estimar a partir del tamaño del modelo. Un valor distinto de cero omite tanto el proxy de tamaño como el ajuste por cuantización. |
| `auto_fit` | `true` | Ajusta cada presupuesto de tokens a la ventana de contexto real antes de cada ejecución: reduce los presupuestos excesivos y los amplía cuando hay espacio. |
| `auto_detect_context` | `true` | Sondea al servidor para conocer su longitud de contexto configurada y la usa en lugar de `context_tokens`, salvo que definas esa clave explícitamente. `false` usa tu archivo tal cual. |
| `auto_clamp_context` | `false` | Opcional: cuando un pin explícito de `context_tokens` supera en más de 2x lo que la estimación de VRAM local puede sostener, reduce la ventana efectiva solo para esta ejecución. `config.toml` nunca se reescribe, así que el pin no se pierde. |
| `sampler` | `{}` | Parámetros extra del muestreador (`top_k`, `min_p`, `repeat_penalty`, `seed`, `stop`, ...) que se fusionan tal cual en cada cuerpo de `/chat/completions`. `model`, `messages` y `stream` no se pueden sobrescribir. |
| `thinking_suffix` | `""` | Interruptor suave que se añade al último mensaje, como `/no_think`. Vacío = automático (`/no_think` solo para Qwen3 y SmolLM3). |
| `reasoning_effort` | `"default"` | `default` no envía ningún campo. `off`, `minimal`, `low`, `medium`, `high` y `max` se reenvían como `reasoning_effort` en los modelos que lo exponen; el nivel efectivo nunca supera `max_effort_level`. |
| `max_effort_level` | `"high"` | Techo estricto (`off`, `minimal`, `low`, `medium`, `high`, `max`) aplicado al `--effort` de la CLI, al `model:effort` en línea y a las peticiones de esfuerzo de la interfaz. Una petición superior se reduce a él. |
| `gui_theme` | `"slate"` | Esquema de color de `pedacito gui`. Los nombres desconocidos vuelven al valor integrado por defecto. Consulta [Esquemas de color](#esquemas-de-color). |
| `gui_high_contrast` | `false` | Alto contraste WCAG AAA (texto 7:1, bordes 3:1) para el tema activo en la GUI y la TUI. Consulta [Esquemas de color](#esquemas-de-color). |

</details>

<details>
<summary>Referencia completa de ajustes avanzados (Proveedores empresariales, proxies y credenciales headless)</summary>

Los transportes nativos de Azure OpenAI, Amazon Bedrock y Google Vertex AI son estrictamente opcionales en **Advanced / Enterprise Providers** (`provider = "azure-openai" | "aws-bedrock" | "google-vertex"`). El precio empresarial se resuelve solo desde configuración empresarial/regional explícita o una entrada de catálogo verificada explícitamente; si no está definido, el precio es desconocido y los techos gestionados estrictos (`strict_cost_budget`, `max_cost`, `daily_max_cost`) rechazan la llamada antes de salir a la red. Los descuentos del proveedor directo y los precios del catálogo de modelos nunca se copian a una cotización empresarial. La verificación TLS siempre falla cerrada: `ca_bundle_path` debe apuntar a un paquete PEM existente y legible, y la verificación de certificados nunca se puede desactivar. Las credenciales se guardan del lado del host y se envían a herramientas en sandbox solo como identificadores sustitutos opacos; el almacenamiento cifrado headless usa AES-256-GCM en un archivo `0600` y falla cerrado ante corrupción, rutas ilegibles/no escribibles o falta de clave, sin reserva en texto plano.

| Ajuste | Por defecto | Significado |
|---|---|---|
| `azure_openai_resource` | `""` | Nombre del recurso Azure OpenAI (o URL completa del endpoint); se asigna a `https://<resource>.openai.azure.com/openai/deployments/<deployment>/...`. |
| `azure_openai_deployment` | `""` | Nombre del despliegue de Azure OpenAI usado en la ruta del despliegue; si está vacío usa el id del modelo. |
| `azure_openai_api_version` | `"2024-10-21"` | Parámetro de consulta `api-version` enviado con las peticiones de Azure OpenAI. |
| `azure_openai_auth_mode` | `"api-key"` | `api-key` / `key` envía la cabecera `api-key`; `aad` / `bearer` / `entra` envía `Authorization: Bearer <token>`. |
| `azure_openai_endpoint` | `""` | Anulación explícita del endpoint de Azure OpenAI (pasarela personalizada o mock local sin red) en vez del mapeo por recurso. |
| `aws_bedrock_region` | `""` | Región de AWS para el endpoint regional `bedrock-runtime.<region>.amazonaws.com` (por defecto `us-east-1` si está vacío). |
| `aws_bedrock_endpoint` | `""` | Anulación explícita del endpoint de Amazon Bedrock (pasarela personalizada o mock local sin red). |
| `aws_bedrock_signing_hook` | `""` | Hook de firma compatible con SigV4: `sigv4` (firmador integrado con stdlib), `boto3` (importación opcional perezosa de botocore), un callable o `module:function`. |
| `vertex_project` | `""` | Id del proyecto de Google Cloud usado en las rutas de recursos de Vertex AI. |
| `vertex_location` | `""` | Ubicación/región de Vertex AI (por defecto `us-central1` si está vacía). |
| `vertex_endpoint` | `""` | Anulación explícita del endpoint de Vertex AI (pasarela personalizada o mock local sin red). |
| `vertex_auth_mode` | `"oauth"` | `oauth` envía credenciales OAuth Bearer en `Authorization`; `api-key` envía una cabecera de clave de API. |
| `vertex_token_expires_at` | `0.0` | Metadatos de caducidad del token OAuth de Vertex (segundos de época Unix; `0` = sin definir). Los tokens caducados fallan cerrado antes de salir a la red. |
| `http_proxy` | `""` | URL del proxy HTTP corporativo (se resuelve por petición; el proxy configurado gana sobre `HTTP_PROXY`/`ALL_PROXY` ambientales y respeta `NO_PROXY`). |
| `https_proxy` | `""` | URL del proxy HTTPS corporativo (se resuelve por petición; el proxy configurado gana sobre `HTTPS_PROXY`/`ALL_PROXY` ambientales y respeta `NO_PROXY`). |
| `proxy` | `""` | URL de proxy compartida para HTTP y HTTPS cuando el proxy específico del esquema no está definido. Las URLs de proxy inválidas fallan cerrado. |
| `ca_bundle_path` | `""` | Ruta del paquete de raíces CA PEM personalizado. Debe existir y ser legible; rutas ausentes o inválidas producen un error claro y la verificación TLS nunca se desactiva. |
| `credential_store_path` | `""` | Archivo del almacén cifrado de credenciales headless (`0600`, cifrado autenticado AES-256-GCM, falla cerrado sin reserva en texto plano). Vacío usa el valor por defecto junto a la configuración de usuario. |
| `credential_store_key_env` | `"PEDACITO_CREDENTIAL_STORE_KEY"` | Variable de entorno con la clave de cifrado del almacén de credenciales; si no está definida, se usa/crea un archivo lateral `<path>.key` solo para el propietario (`0600`). |
| `enterprise_credential_id` | `""` | Id de credencial empresarial con nombre resuelto desde el almacén cifrado de credenciales headless. |
| `enterprise_credential_ref` | `""` | Referencia explícita de credencial cifrada (`store:<provider>:<id>` / `credential-store:...`); almacenes ausentes, corruptos o ilegibles fallan cerrado. |
| `enterprise_price_input_per_mtok` | 0 | Precio explícito empresarial/regional de entrada en USD por millón de tokens. Sin definir mantiene el precio empresarial desconocido. |
| `enterprise_price_output_per_mtok` | 0 | Precio explícito empresarial/regional de salida en USD por millón de tokens. Sin definir mantiene el precio empresarial desconocido. |
| `enterprise_price_cached_per_mtok` | 0 | Precio explícito empresarial/regional de entrada en caché en USD por millón de tokens; no se hereda ningún descuento de caché del proveedor directo. |
| `enterprise_price_cache_write_per_mtok` | 0 | Precio explícito empresarial/regional de escritura de caché en USD por millón de tokens donde el proveedor reporta escrituras de caché. |
| `enterprise_price_reasoning_per_mtok` | 0 | Precio opcional explícito empresarial/regional de tokens de razonamiento en USD por millón de tokens. |
| `enterprise_pricing_catalog` | `{}` | Tabla de catálogo de precios regional/empresarial explícita. Solo entradas configuradas/verificadas producen precio conocido; los precios y descuentos del proveedor directo nunca se copian automáticamente. |
| `retention` | `""` | Nota informativa de retención de datos del proveedor adjunta a los recibos/metadatos empresariales; no se asume retención cero salvo que el despliegue lo configure. |

</details>

<details>
<summary>Referencia completa de ajustes avanzados (Indexación y fragmentación)</summary>

| Ajuste | Por defecto | Significado |
|---|---|---|
| `file_card_line_ranges` | `true` | Adjunta L<inicio>-<fin> a los nombres en las tarjetas de archivo (ahorra una llamada a `outline`). |
| `class_split_lines` | `60` | Las clases más cortas que esto se indexan como un solo fragmento en lugar de por método. |
| `max_unit_lines` | `220` | Una función/método (o preámbulo/bloque final de módulo) mayor que cualquiera de los límites se divide en los límites de sentencias de nivel superior en name#2, name#3, ... |
| `max_unit_chars` | `12000` | Divide una función, método o preámbulo mayor que esta cantidad de caracteres en name#2, name#3, ... |
| `max_unit_tokens` | `3000` | Protección de tokens (~3.6 caracteres/token) para contextos pequeños; 0 la desactiva. |
| `unit_overlap_lines` | `0` | Líneas repetidas entre ventanas de líneas cuando una sentencia gigante debe dividirse en ventanas. |
| `max_chunk_chars` | `6000` | A los fragmentos mayores que esto se les trunca el código fuente antes de resumirlos. |
| `min_lines_to_summarise` | `4` | Omite resumir fragmentos trivialmente cortos; la firma dice lo suficiente. |
| `summarise_methods` | `false` | Racionamiento de resúmenes: un docstring ya es un resumen, y un método está cubierto por el resumen de su clase más su firma. |
| `summarise_documented` | `false` | También resume las unidades que ya tienen un docstring. |
| `include_references` | `true` | Indexa de forma estructural los archivos que no son de Python (.md .csv .json .toml .yaml ...): el mapa muestra las columnas de un CSV o las secciones de una configuración; el contenido nunca se incorpora al mapa. |
| `extra_extensions` | `[]` | Extensiones extra que tratar como archivos de referencia, p. ej. [".jinja", ".proto"]. |
| `max_reference_bytes` | `2000000` | Por encima de este tamaño un archivo de referencia se registra solo por nombre y encabezado. |
| `summarise_references` | `false` | Resume los archivos de referencia (markdown, JSON, ...) en lugar de listar solo su estructura. |
| `index_watch` / `index_watch_debounce_ms` | `false` / `500` | Mantiene el almacén de índice SQLite (`.pedacito/index.db`) al día con las ediciones de archivos entre reconstrucciones manuales; el periodo de silencio (ms) que agrupa ráfagas de guardado en una sola reindexación AST incremental. |
| `use_project_instructions` | `true` | Incluye el PEDACITO.md / AGENTS.md / CLAUDE.md del repositorio en cada prompt. |
| `max_instruction_chars` | `2000` | Tope del archivo de instrucciones del proyecto que se inyecta en cada prompt. |
| `manage_gitignore` | `true` | En la primera ejecución, agrega .pedacito/ al .gitignore del proyecto. |
| `create_ignore_file` | `true` | En la primera ejecución, crea un .pedacitoignore comentado. |
| `default_projects_dir` | `""` | Carpeta padre donde se abren los proyectos nuevos por defecto (`pedacito new NAME`, el `/new` de la TUI y el navegador de carpetas de la GUI). Vacío significa el directorio actual o el padre del proyecto abierto; se expande `~`. |
| `workspace_roots` | `[]` | Raíces de repositorios externos (relativas al proyecto o absolutas) para coordinar con este proyecto como un espacio de trabajo multi-repo. Los miembros del monorepo dentro del árbol se descubren automáticamente desde `pyproject.toml`, `package.json`, `Cargo.toml` y `go.work`; estas son raíces hermanas/fuera del árbol, por lo que es un ajuste de `EXEC_FIELDS`: un `.pedacito.toml` no confiable no puede montar un directorio externo sin `pedacito trust`. |
| `workspace_manifest` | `""` | Ruta alternativa a un manifiesto de espacio de trabajo: un TOML estilo `.pedacito/workspace.toml` que enumera raíces externas (`[[roots]]` con `alias`, `path` y, opcionalmente, `package_name`, `language`, `policy_file`, `read_only`). Relativa al proyecto o absoluta; solo si es confiable (también `EXEC_FIELDS`). |
| `allowed_read_roots` | `[]` | Carpetas externas de solo lectura (relativas al proyecto o absolutas) que el modelo puede leer —lecturas de archivos, listados de directorios, `find` y `grep`— sin pedir permiso por archivo. **Solo de usuario** (`USER_ONLY_FIELDS`): nunca se respeta desde el `.pedacito.toml` de un repositorio, ni siquiera después de `pedacito trust` — configúralo en tu `config.toml` de usuario (o `--config`); la respuesta "Permitir siempre" de GUI/TUI/RPC guarda la raíz en tu almacén de estado de usuario (`external_read_roots.json`), nunca en la configuración del proyecto. Cada lectura sigue pasando por la puerta de archivos sensibles y la contención de enlaces simbólicos con `realpath()`. |
| `allowed_write_roots` | `[]` | Carpetas externas (relativas al proyecto o absolutas) fuera de la raíz del proyecto donde se pueden aplicar escrituras/ediciones aprobadas sin pedir permiso por cada edición. **Solo de usuario** (`USER_ONLY_FIELDS`): nunca se respeta desde el `.pedacito.toml` de un repositorio, ni siquiera después de `pedacito trust` — configúralo en tu `config.toml` de usuario (o `--config`). Las rutas de la lista de denegación estricta del host (como `~/.ssh`, perfiles de inicio de shell, llaveros o `/etc`) y las raíces demasiado amplias (`/`, `~`, raíces de unidad) siempre se rechazan para preaprobación y persistencia de Permitir siempre, y cada escritura externa captura primero una copia de respaldo previa para `/undo` y falla de forma cerrada bajo cuarentena de contaminación. |
| `use_ripgrep` | `true` | Usa ripgrep para `grep` cuando está instalado (mismo formato de salida). |

</details>

<details>
<summary>Referencia completa de ajustes avanzados (Recolección y arrendamientos del ciclo)</summary>

| Ajuste | Por defecto | Significado |
|---|---|---|
| `max_todo_chars` | `1500` | Tope de la lista de verificación propia del modelo cuando se inyecta en un prompt. |
| `dynamic_tool_pruning` | `true` | Poda dinámica de esquemas de herramientas: mantiene siempre disponibles las acciones centrales de navegación, pero omite del esquema del prompt una acción opcional/especializada habilitada una vez que las estadísticas de uso de herramientas del repositorio muestran que no se ha usado durante `tool_prune_after_tasks` tareas y el texto de la tarea actual no tiene palabra clave disparadora para ella. Las acciones deshabilitadas ya se omiten. |
| `tool_prune_after_tasks` | `10` | Tareas consecutivas que una herramienta puede pasar sin usarse antes de que la poda la considere. |
| `max_completion_rounds` | `0` | Límite de turnos de respuesta de seguimiento cuando el modelo aplaza el trabajo restante; 0 = sin límite (se detiene con NOTHING MORE o cuando no se producen bloques). |
| `max_continuation_rounds` | `0` | Límite de turnos de continuación cuando una respuesta se corta a mitad de un bloque; 0 = sin límite (el presupuesto de caracteres de continuación es el límite real). |
| `max_rehydration_rounds` | `2` | Rondas de rehidratación de tramo exacto `NEED path/to/file.py:120-168` permitidas por generación de respuesta, reparación o verificador: el arnés obtiene SOLO esos tramos (verificados por hash, recortados por tokens como un `read`), los ANEXA al final de la conversación para que sobreviva la caché del prefijo del prompt y vuelve a preguntar. `0` desactiva la directiva. |
| `max_read_lines` | `200` | Máximo de líneas devueltas por una llamada `read`. |
| `read_context_hint` | `true` | Adjunta la firma contenedora y las importaciones del módulo cuando un `read` comienza a mitad de archivo. |
| `read_skeleton` | `true` | Cuando un `read` apunta a una clase/módulo mayor que el presupuesto de lectura, devuelve un esqueleto AST determinista (firmas + docstrings + punteros `[lines X-Y]`, cuerpos plegados) en lugar de la primera página de la unidad gigante; las partes de continuación de una definición dividida se fusionan automáticamente en un solo tramo en ambos casos. Define `false` para el comportamiento anterior de lectura truncada. |
| `compact_step_schema` | `false` | EXPERIMENTAL: exige solo `action` y `reasoning` en el esquema del paso de recolección para que la decodificación restringida por gramática pueda omitir campos sin usar (~20-40 tokens de salida por paso). |
| `fold_tail_steps` | `0` | Pasos de recolección recientes que se conservan textuales cuando los más antiguos se pliegan en un resumen STATE por presión de la ventana; 0 = elegido según el nivel. |
| `max_memory_chars` | `1500` | Tope del texto de memoria del proyecto y del usuario incluido en los prompts. |
| `max_skill_catalog_chars` | `900` | Tope del bloque del catálogo de skills en los prompts. |
| `subagent_max_steps` | `8` | Límite de pasos de búsqueda para un subagente `task`. |
| `max_fetch_chars` | `6000` | Tope del texto de página obtenida que se devuelve al modelo. |
| `flat_map_token_budget` | `4000` | Usa el mapa plano completo cuando cabe en esta cantidad de tokens; si no, recurre a tarjetas por archivo y deja que el modelo baje con `outline`. |
| `max_gathered_chars` | `24000` | Límite duro del código fuente que puede acumular la fase de recolección. |
| `max_read_tokens` | `1200` | Presupuesto de tokens por observación para `read` y `context` durante la recolección, aplicado antes de mostrar el código fuente. |

</details>

<details>
<summary>Referencia completa de ajustes avanzados (Edición y reparación)</summary>

| Ajuste | Por defecto | Significado |
|---|---|---|
| `auto_diagnostics` | `false` | Tras cada tarea de `auto` (cuando no se define ningún comando --verify), ejecuta el linter/verificador de tipos detectado del proyecto y devuelve los fallos a las rondas de reparación. |
| `diagnostics_timeout` | `90` | Segundos permitidos para una ejecución del linter/verificador de tipos de auto-diagnostics. |
| `max_diagnostics_chars` | `8000` | Tope del texto de diagnósticos devuelto a la reparación. |
| `autofix_enabled` | `false` | Escalera de corrección automática optativa (§3.4): antes de las rondas de reparación del modelo, ejecuta los formateadores/linters deterministas propios del proyecto (`ruff check --fix`, Biome o ESLint `--fix` instalados, `gofmt`, `cargo fmt` y luego `cargo clippy --fix`) sobre una copia sombra independiente sin enlaces, y confirma un candidato solo cuando el conjunto de identidad de hallazgos de la línea base se reduce estrictamente, no aparecen hallazgos nuevos y las pruebas impactadas realmente se ejecutan y siguen verdes respecto de una línea base verde. Herramientas faltantes, ausencia de pruebas, línea base roja, tiempos de espera, modificaciones fuera de alcance o un desajuste del hash de la preimagen descartan el candidato (`verified=false`), nunca "verde". Ejecuta comandos, así que está protegido por confianza como el resto de ajustes de ejecución. |
| `max_write_chars` | `200000` | Techo del contenido de una llamada `write`, en caracteres. |
| `max_write_lines` | `120` | Máximo de líneas que una respuesta puede emitir para un archivo (`write` de recolección o bloque de edición de la fase de respuesta). |
| `allow_rename` | `true` | Trata la creación de una nueva ruta emparejada con un bloque que vacía un archivo existente de la misma extensión como un movimiento real (el archivo antiguo se elimina). |
| `fuzzy_min_ratio` | `0.85` | Similitud mínima para un ancla de edición aproximada; por debajo de esto la edición falla en lugar de adivinar. |
| `repair_rounds` | `2` | Viajes de ida y vuelta de reparación por aplicación cuando un bloque de búsqueda/reemplazo no coincide. |
| `incremental_edit_loop` | `true` | Microciclos incrementales de edición-verificación anclados a símbolos. |
| `max_new_files` | `24` | Tope de archivos que un plan puede proponer; el exceso se informa. |
| `max_spec_chars` | `60000` | Los documentos de especificación más largos que esto se truncan, con una advertencia. |
| `test_timeout` | `300` | Segundos permitidos para una ejecución de comando de pruebas. |

</details>

<details>
<summary>Referencia completa de ajustes avanzados (Ciclo Auto y checkpoints)</summary>

| Ajuste | Por defecto | Significado |
|---|---|---|
| `auto_plan_file` | `"PLAN.md"` | Una meta se convierte en una lista de verificación; cada tarea se implementa en un contexto nuevo con el archivo del plan como único estado que sobrevive. |
| `auto_max_tasks` | `0` | Tope de tareas por ejecución de `auto`; 0 = sin tope. |
| `auto_max_minutes` | `0` | Tope de reloj por ejecución de `auto` en minutos; 0 = sin tope. |
| `auto_checkpoint_max_file_bytes` | `1000000` | Límites de instantánea por paso: un archivo mayor que esto se registra pero no se copia (la reversión lo deja en paz); el recorrido se detiene tras esta cantidad de archivos, de modo que una instantánea no pueda llenar el disco en un monorepo con código de terceros. |
| `auto_checkpoint_max_files` | `1500` | Máximo de archivos registrados en una instantánea de paso de auto; el recorrido se detiene allí. |
| `auto_split_lines` | `120` | `new --complex` / `auto`: un archivo fuente cuyo stub de andamiaje es más largo que esto se divide en varias tareas (una por grupo de definiciones de nivel superior). |
| `auto_install_deps` | `false` | Instala con pip un módulo de terceros faltante en el intérprete en ejecución cuando --verify falla por él, y luego reintenta. |
| `review_port` | `0` | Puerto de la página de revisión; 0 deja que el sistema operativo elija uno libre. |
| `open_browser` | `true` | Abre automáticamente la página de revisión en un navegador. |
| `review_timeout` | `1800` | Segundos antes de que una página de revisión sin respuesta expire. |
| `hybrid_routing` | `false` | Ejecuta cada tarea en dos etapas: un modelo arquitecto potente planifica primero (causa raíz, archivos objetivo, firmas exactas, casos límite), luego el modelo editor activo implementa el plano. |
| `architect_provider` | `""` | El perfil cuyo servidor/modelo planifica en la Etapa 1 híbrida. |
| `architect_model` | `""` | El id del modelo en el que corre el arquitecto. |
| `auto_route_allow_hosted` | `false` | Permite que el enrutamiento por especialista elija un perfil ALOJADO (API remota). Solo configuración de usuario: un `.pedacito.toml` de proyecto no puede ponerlo en `true` (ni siquiera tras `pedacito trust`). |

</details>

<details>
<summary>Referencia completa de ajustes avanzados (Web, navegador, visión y semántica)</summary>

| Ajuste | Por defecto | Significado |
|---|---|---|
| `allow_mcp` | `false` | Cliente MCP opcional: expone una acción `mcp` más un catálogo breve de herramientas. |
| `mcp_timeout` | `30` | Segundos permitidos para una petición a un servidor MCP. |
| `mcp_codemode` | `false` | Codemode de Python en sandbox opcional: la fase de recopilación ofrece la acción `mcp_code`, en la que un fragmento corto con lista blanca de AST encadena y filtra llamadas a herramientas MCP. Desactivado significa que el módulo nunca se carga. Controlado por confianza (ajuste `EXEC_FIELDS`). |
| `mcp_codemode_max_calls` | `8` | Máximo de llamadas a herramientas MCP que puede hacer un fragmento `mcp_code` (1–32). Controlado por confianza. |
| `mcp_codemode_timeout` | `20` | Segundos de reloj que puede tardar un fragmento `mcp_code` (1–60). Controlado por confianza. |
| `screenshot_wait_seconds` | `5` | Segundos de espera tras el lanzamiento antes de capturar; el valor `start` de la acción lo anula. |
| `browser_wait_seconds` | `3` | Segundos de espera tras la navegación/interacción antes de capturar. |
| `browser_server_wait_seconds` | `15` | Segundos de espera a que un servidor lanzado imprima su URL de localhost. |
| `browser_headless` | `true` | Ejecuta la acción de navegador en modo headless (sin ventana visible). |
| `browser_timeout_seconds` | `20` | Tiempo límite por navegación/acción en segundos. |
| `enable_web` | `false` | Permite al agente obtener URL o buscar documentación en línea. |
| `vision_max_tokens` | `400` | Tope de tokens de salida para la descripción de capturas del modelo de visión. |
| `embedding_model` | `""` | Id del modelo de embeddings; vacío = el modelo de chat. |
| `semantic_top_k` | `5` | Cantidad de unidades indexadas más cercanas que informa la búsqueda semántica. |
| `semantic_min_score` | `0.2` | La similitud coseno por debajo de esto no se muestra; las escalas difieren según el modelo. |
| `browser_eval_hosts` | `[localhost, 127.0.0.1, ::1, 0.0.0.0]` | Hosts donde la acción `eval` del navegador puede ejecutar JavaScript escrito por el modelo. |

</details>

<details>
<summary>Referencia completa de ajustes avanzados (Seguridad, sandbox y retención)</summary>

| Ajuste | Por defecto | Significado |
|---|---|---|
| `shell_timeout` | `600` | Segundos antes de que se mate un comando `run`. |
| `shell_idle_seconds` | `10` | Mata un comando `run` tras esta cantidad de segundos SIN salida (evita que las aplicaciones GUI y los servidores bloqueen al agente); 0 desactiva la regla de inactividad. |
| `shell_allowlist` | `[]` | Lista permitida opcional de ejecutables para `run`, p. ej. ["pytest", "python"]; vacío = cualquier ejecutable una vez que allow_shell está activado. |
| `shell_allowlist_by_project` | `{}` | Reglas de permiso de shell por proyecto para `run`: una tabla que asigna raíces absolutas de proyecto a listas de patrones, p. ej. { "/home/me/proj" = ["pytest *", "cargo test *"] }. Un comando que coincide omite la solicitud de permiso solo en ese proyecto. Las reglas nunca cubren instalaciones de paquetes, shells ni comandos con metacaracteres de encadenamiento (punto y coma, ampersands, tuberías, comillas invertidas, sustitución de comandos). La respuesta «permitir en este proyecto» de la GUI/TUI las escribe aquí. Sujeta a confianza como `shell_allowlist`: las reglas de una configuración de proyecto solo se aplican tras `pedacito trust`. |
| `max_shell_output_chars` | `8000` | Tope de la salida de comandos devuelta al modelo, en caracteres. |
| `security_outbound_mode` | `"warn"` | Protección saliente hacia proveedores en la nube: antes de que una petición salga hacia un endpoint alojado, escanea sus mensajes en busca de secretos no reconocidos. |
| `keep_sessions` | `0` | Valores por defecto de `pedacito prune` (0 = conservar todo). |
| `keep_backups` | `0` | Respaldos que conserva `pedacito prune`; 0 conserva todo. |
| `checkpoint_quota_mb` | `0` | Tope de bytes de checkpoints/instantáneas/ratchet/respaldos conservados bajo `.pedacito/` (§3.7). 0 = ilimitado (legado). Cuando se define, una pasada de mantenimiento borra primero lo elegible más antiguo y nunca toca la cabeza activa, sus ancestros, un WAL/recuperación en curso, la frontera verde, las instantáneas de seguridad ni los archivos creados por el usuario; si la cuota no puede cumplirse de forma segura, las nuevas escrituras dependientes de instantáneas se detienen y la ejecución explica por qué. |
| `log_max_bytes` | `2000000` | Rota el registro de eventos tras esta cantidad de bytes. |
| `session_auto_archive_days` | `30` | `pdc sessions gc` archiva automáticamente las sesiones no fijadas cuya última actividad es anterior a este número de días. Una sesión fijada nunca se toca. `0` desactiva el archivado automático. |
| `session_tool_output_gc_days` | `14` | `pdc sessions gc` sustituye la salida voluminosa de los turnos `tool` anteriores a este número de días por un recibo breve. Los turnos `summary`, `user` y `assistant` nunca se tocan. `0` desactiva la compactación de la salida de herramientas. |
| `scratch_max_age_days` | `7` | `pdc sessions gc` elimina los archivos `.pedacito/scratch/*.log` más antiguos que este número de días. Se omiten los enlaces simbólicos y los junctions. `0` desactiva la limpieza de scratch. |
| `taint_mode` | `"warn"` | Política de cuarentena para observaciones externas no confiables: `off`, `warn` o `strict`. Consulta [Modo de contaminación / cuarentena](#modo-de-contaminación--cuarentena-taint_mode). |
| `packages_enabled` | `true` | Descubre los paquetes instalados. Los hooks y codemods de paquetes también requieren un manifiesto de confianza. |
| `allow_package_hooks` | `false` | Permite los hooks de paquetes. Solo se ejecutan desde un manifiesto de confianza, y una configuración de proyecto no puede definir esta clave. |
| `allow_package_codemods` | `false` | Permite los codemods de paquetes, con las mismas reglas que `allow_package_hooks`. |
| `package_registries` | `[]` | Índices de registro estáticos que leen `pdc pkg search` y `pdc pkg install`, en orden. Consulta [Registros de paquetes](#registros-de-paquetes-package_registries). |
| `safe_mode` | `false` | Interruptor de solo lectura solo en tiempo de ejecución, activado con `--safe-mode`. Un archivo de configuración o una variable `PEDACITO_*` no pueden fijarlo. Consulta [Modo seguro](#modo-seguro-safe_mode---safe-mode). |
| `api_key_ref` | `""` | Ranura de credencial con nombre en `[credentials.<id>]` a nivel de usuario (p. ej. `deepseek:coding_plan` o `deepseek:payg`). Se resuelve a `api_key_env` / `api_key_keyring` y `billing_mode`. |
| `billing_mode` | `"payg"` | Modo de facturación de la credencial activa: `payg` (gasto medido en USD), `token_plan`, `coding_plan` (telemetría de gasto marginal $0) o `free`. |
| `credentials` | `{}` | Tabla solo de usuario de credenciales con nombre por proveedor (`[credentials.<id>]` con `provider`, `label`, `api_key_env` o `api_key_keyring` y `billing_mode`). Se descarta de los archivos `.pedacito.toml` de proyecto. |
| `auto_micro_calibrate` | `true` | Ejecuta automáticamente la microcalibración rápida de nivel 0 (~5-10 s) en el primer uso de un modelo local sin calibrar para medir velocidad de prefill/decode, caché KV y compatibilidad de herramientas/edición. |
| `max_prefill_seconds` | `0.0` | Latencia máxima objetivo de prefill de prompt (en segundos) para modelos locales; limita `flat_map_token_budget` y `max_gathered_chars` usando los tok/s de prefill medidos en la tarjeta (`0.0` desactiva). |

</details>

## Política de modelos y rescate híbrido (WP-9618 / WP-9613)

Un resolvedor de rutas explícito único (`pedacito/model_policy.py`) respalda las
claves de política de modelos: un `model_policy_mode` vacío conserva el
enrutado legado sin cambios, y cualquier otro modo sigue obedeciendo las
invariantes duras — restricciones solo-local, concesiones, privacidad, plazos
y techos de gasto. La API de ajustes lee y persiste las claves de política y
consentimiento en `GET`/`POST /api/settings/policy` (solo validación; nunca
ejecuta inferencia, calibración ni sondas de red). El rescate híbrido alojado
es un flujo de trabajo separado y sujeto a consentimiento: la ausencia o
`false` NO es consentimiento, y el rescate alojado nunca es silencioso.

### Claves de política de modelos (`model_policy_*`)

| Clave | Tipo | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|---|
| `model_policy_mode` | cadena | `""` | `""`, `"economy"`, `"balanced"`, `"performance"`, `"fixed_model"`, `"hybrid"`, `"custom"` | Selecciona la política de rutas WP-9618. `""` conserva la clasificación de precios WP-9618 legada; cualquier otro modo se enruta a través del resolvedor. `economy` es la puerta de entrada opt-in del [enrutado económico](#enrutado-económico-y-el-benchmark-económico-sin-conexión-wp-9306): un anclaje explícito siempre gana sobre la comparación económica y un conflicto falla cerrado. Cada modo sigue obedeciendo `local_only`, concesiones, privacidad, plazos y techos de gasto. |
| `model_policy_pin` | cadena | `""` | un anclaje de modelo o referencia de perfil | Anclaje de modelo fijo o referencia de perfil; `fixed_model` lo requiere. Ancla modelo Y endpoint a través de reintentos, delegación y compactación, y gana sobre la clasificación de modos. |
| `model_policy_override` | cadena | `""` | una referencia de perfil/modelo | Referencia de anulación manual: gana sobre la clasificación de modos, nunca sobre las invariantes duras. |
| `model_policy_rules` | lista de tablas | `[]` | reglas ordenadas | Reglas ordenadas de modo personalizado (el gancho WP-9621): `[{"when": {...}, "profile": "name", "name": "label"}]`; la última regla satisfecha gana. Cada regla necesita un mapeo `when`. |

### Consentimiento de asistencia híbrida (`hybrid_consent*`)

| Clave | Tipo | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|---|
| `hybrid_consent` | bool | `false` | `true`, `false` | Bandera de consentimiento explícito consumida por el resolvedor de políticas. La salida de rescate alojado la requiere: sin ella cada despacho queda local. La API de ajustes acepta solo booleanos reales, `0`/`1` y sus grafías de texto — `"false"` nunca se convierte en `true`. |
| `hybrid_consent_revoked` | bool | `false` | `true`, `false` | Interruptor de revocación: una vez `true`, el rescate alojado se rechaza y las ejecuciones quedan solo-local incluso si `hybrid_consent` sigue en `true`. |
| `hybrid_consent_provider` | cadena | `""` | una etiqueta de proveedor | Proveedor ligado al consentimiento: cuando se define, el proveedor de rescate despachado debe coincidir con él, o la salida falla cerrado. |

### Flujo de rescate acotado (`hybrid_rescue_*`)

Un rescate consulta a un proveedor alojado sobre un bloqueo local demostrado:
se previsualiza con los bytes canónicos exactos + hash, ligado a un nonce de
un solo uso más destino, costo máximo y revisión de origen, y siempre vuelve
a la aplicación local y la verificación local independiente.

| Clave | Tipo | Por defecto | Valores permitidos | Qué hace |
|---|---|---|---|---|
| `hybrid_rescue_policy` | cadena | `"local_preferred"` | `"local_only"`, `"local_preferred"`, `"balanced"`, `"quality_first"`, `"custom"` | Política de enrutado de rescate. `local_only` nunca permite consulta alojada; `custom` requiere una lista explícita no vacía de `hybrid_rescue_allowed_providers`. |
| `hybrid_rescue_max_cost_usd` | número | `2.0` | un número estrictamente mayor que 0 | Costo máximo en USD que un rescate acotado puede reservar. `RescuePolicy` rechaza un techo de 0 o menor con `max_cost_bound_must_be_positive`; un 0 configurado se convierte a 0.0 y luego se rechaza. |
| `hybrid_rescue_allowed_providers` | lista de cadenas | `[]` | nombres explícitos de proveedor | Lista permitida de proveedores para la salida de rescate. Los globs y comodines se rechazan; cuando no hay nada configurado, la política saliente falla cerrado en vez de retroceder a `*`. |
| `hybrid_rescue_allowed_categories` | lista de cadenas | `["file_content", "history", "logs", "tool_output", "summary", "public"]` | categorías de datos | Categorías de datos que una previsualización de rescate puede llevar hacia fuera. |
| `hybrid_rescue_max_sensitivity` | cadena | `"internal"` | `"public"` < `"internal"` < `"private"` < `"confidential"` < `"secret"`, o `"unknown"` | Techo de sensibilidad de los datos que un rescate puede llevar: una etiqueta se lleva solo cuando su rango no supera el techo (`public`=0 … `secret`=4). `unknown` se acepta y se clasifica en 100, por encima de todo nivel nombrado: como techo nunca retiene por sensibilidad, y una etiqueta cuya sensibilidad no se puede determinar se normaliza a `unknown` y se retiene bajo cualquier techo menor. |
| `hybrid_rescue_allowed_endpoints` | lista de cadenas | `[]` | URLs explícitas de endpoint | Lista permitida de endpoints para la salida de rescate; los endpoints de perfiles configurados se unen a ella. Los comodines y globs se rechazan y la política falla cerrado — un comodín abierto nunca es retroceso. |
| `hybrid_rescue_state_path` | cadena | `""` | una ruta | Ruta relativa opcional del archivo de estado dentro del directorio fijo `<workspace>/.pedacito/rescue/`; `rescue_session_from_cfg()` la lee cuando no se suministra un argumento `state_path` explícito. Las rutas absolutas, el recorrido con `..`, los bytes NUL y los enlaces simbólicos se ignoran en silencio y se vuelve a `state.json`. Los argumentos programáticos explícitos `state_path` siguen pasando por los rechazos de contención y de enlace simbólico. |

## Enrutado económico y el benchmark económico sin conexión (WP-9306)

Pedacito puede acotar lo que una ejecución optimizada por economía puede gastar
en trabajo, e incluye un comparador de preparación para benchmark sin conexión
para evaluarlo. Ambos son estrictamente **opt-in**: con la configuración
predeterminada no cambia nada.

### Activarlo

El enrutado alojado económico se activa solo cuando el modo de política de
modelos se define explícitamente como `economy` (`model_policy_mode = "economy"`
en el perfil, o el ajuste programático equivalente). Cualquier otro modo conserva
la clasificación de precios WP-9618 legada sin cambios. Un anclaje explícito de
modelo siempre gana sobre la comparación económica, y un conflicto falla cerrado.

Los ajustes de economía validados (una tabla opcional `[profiles.NAME.economy]`,
o `cfg.economy_settings` programático) controlan los límites:

| Ajuste | Significado |
|---|---|
| `enabled` | Debe ser true para que se ejecute la clasificación económica. |
| `max_attempts` | Horizonte de intentos por proveedor para el árbol de decisión acotado. |
| `max_escalations` | Escaladas permitidas por tarea raíz. |
| `min_completion_rate` | Piso de calidad; nunca lo baja el enrutado económico. |
| `max_liability_usd` | Responsabilidad máxima que la comparación puede reservar. |
| `restriction_ids` | Identificadores de restricción que aplican a la ruta. |

`cost_optimization = "off"` desactiva explícitamente el comportamiento de
optimización WP-9306 incluso en modo economy. El enrutado económico nunca mueve,
omite, rebobina ni desactiva una etapa de traspaso WP-9621, nunca introduce un
salto alojado desde una ruta solo-local o con restricciones de privacidad, y
nunca reclama ahorros financieros a partir de sus contadores: los contadores
expuestos (solicitudes por proveedor, bytes de lectura duplicados, bytes de
salida de herramientas, llamadas del planificador, reintentos, uso de
razonamiento, fan-out) son solo observaciones objetivas.

### Reducciones de ejecución (lo que aplican los límites)

Con la economía activada, se impone un estado de ejecución con alcance de raíz
antes de generar trabajo o enviar solicitudes:

- intentos por proveedor (incluidos reintentos, planificación y verificación),
  llamadas de herramientas, llamadas idénticas repetidas, límites de
  razonamiento/salida, escaladas permitidas, cantidad de hijos y fan-out
  concurrente;
- los descendientes, los reintentos programados y las fases de campaña heredan
  las mismas asignaciones de la raíz -- nunca pueden adquirir un presupuesto
  nuevo por accidente, y la identidad de la raíz sobrevive a
  reconexión/reinicio;
- determinista primero: las tareas simples resolubles usan las herramientas
  existentes `find`/`outline`/`diagnose`/búsqueda de símbolos/prueba
  dirigida/guarda de edición, sin planificador pago ni fan-out extra;
- deduplicación de lectura acotada y compartida entre las dos rutas de lectura
  (las repeticiones sin cambios devuelven una referencia compacta mientras la
  fuente está en contexto; el texto real se restaura tras la compactación o la
  invalidación; la autorización se vuelve a comprobar antes de reutilizar);
- límites de salida que mantienen las aserciones fallidas, los identificadores
  de prueba, los estados y los rangos de fuente en el stub compacto (los
  registros sobredimensionados quedan en el almacén autorizado
  `.pedacito/scratch/`); un fallo truncado nunca se convierte en éxito;
- escalada solo ante una comprobación fallida concreta, evidencia insuficiente
  o falta de progreso repetida acotada, llevando un registro redactado de los
  cambios intentados, las comprobaciones fallidas, los rangos de fuente, los
  hechos sin resolver y los límites restantes.

Las aprobaciones, el sandboxing, la verificación, el veredicto de finalización
y las salvaguardas de efecto se conservan sin cambios.

### Preparación para benchmark sin conexión: `pdc bench economy`

`pedacito bench economy` ejecuta el comparador de benchmark económico WP-9306
sin conexión. Sale por una ruta sin modelo antes de cualquier ejecución normal
de bench: sin servidor de modelos, sin ejecución alojada en vivo, sin sonda
paga. Congela el manifiesto reproducible de fixtures representativos (>=30
tareas representativas distintas entre los tipos de trabajo
investigación/parche/migración/pruebas/archivos-múltiples/greenfield/
ambiguo/repo-grande/interrupción/UI, longitudes cortas/largas y modos
interactivo/en segundo plano), una programación emparejada con semilla (>=3
repeticiones, regímenes frío y caliente medidos por separado), y ejercita cada
brazo de condición con recibos simulados deterministas:

1. valores predeterminados archivados v0.9.2 (explícitamente etiquetados como
   **ejecución histórica no disponible** cuando falta la identidad exacta de la
   base archivada),
2. base de modelo fijo (la base de adopción preregistrada),
3. modelo fijo + optimización universal,
4. modelo fijo + optimización específica por proveedor,
5. candidato con economía desactivada,
6. candidato con economía activada,
7. asistido por local/híbrido (etiquetado por separado, nunca en comparadores
   solo-alojados).

Los fixtures competitivos no vistos quedan reservados para v0.9.8 y nunca se
ejecutan.

El informe (`wp9306.report.v1`, legible más JSON de precisión completa) cubre la
métrica principal -- el gasto medido total a través de todos los intentos
facturables (planificación, coordinadores, hijos, reparaciones, intentos
fallidos, cancelaciones, almacenamiento de caché, reconstrucción y verificación)
dividido entre las pruebas de raíz exitosas verificadas independientemente --
además de las tasas de verificación al primer intento y finales, los rescates
manuales, las regresiones de seguridad, el tiempo transcurrido p50/p95, las
solicitudes, los tokens por componente, las lecturas/escrituras de caché, los
cambios de ruta, los reintentos, el gasto real frente al proyectado, la
cobertura de recibos y la incertidumbre. Cero resoluciones verificadas es
inviable; el gasto desconocido, las pruebas no emparejadas, los graduadores
faltantes, la calibración obsoleta o la evidencia insuficiente hacen que la
clasificación sea inconclusa.

### Adopción y limitaciones

La adopción solo se establece mediante resultados **medidos, emparejados y
solo-alojados**: al menos 20% menos costo medido por raíz verificada frente a
la base preregistrada, sin menor éxito final ni al primer intento, sin rescates
adicionales, sin regresión de seguridad y como máximo 10% de lentitud p95. Cada
comparador y estrato se informa por separado.

Limitaciones, dichas claramente:

- los resultados simulados **siempre** producen `adoption_eligible = false`,
  incluso cuando los valores sintéticos satisfacen todos los umbrales, y las
  etiquetas de brazo simuladas nunca pueden establecer resultados históricos;
- los contadores y los ahorros proyectados son observaciones, no liquidación
  financiera;
- no hay interruptor de ejecución en vivo en este paquete: las comparaciones
  alojadas en vivo siguen sin ejecutarse pendientes de una autorización
  explícita para proveedores, datos, duración y un tope duro.

## Ajustes y guardias de v0.9.9

- **Ajustes Esenciales frente a Avanzados:** Ajustes muestra por defecto cuatro secciones Esenciales - **Models & Rates**, **Capability Preset**, **Spend Limit** y **Language & Theme** - tras un único interruptor **Show Advanced Settings** y la pestaña TOML sin procesar. Las claves de usuario avanzado permanecen sin cambios y se conservan sin pérdida. Los tres preajustes de capacidad sincronizan cinco booleanos: `Read-only` (todos apagados), `Standard Coding` (`allow_write`/`allow_shell` con confirmación bajo `workspace-write`) y `Full Dev + Browser` (añade `allow_browser`, `allow_screenshots`, `allow_subagents`). Usa `pdc config preset [read-only|standard|full-dev] [--json]` o `/preset` en la TUI; las ediciones manuales informan `Custom`.
- **Límites de gasto:** Un `daily_max_cost` positivo añade un tope diario estricto en el libro de facturación por día natural UTC junto al tope `max_cost` de la tarea. Las ejecuciones de GUI/TUI propagan los topes estrictos configurados en lugar de degradarlos a modo asesor.
- **Salida alojada y delegación:** Los perfiles alojados usan por defecto el valor `output_tokens` del catálogo (al menos 8192 si se desconoce, acotado por límites del proveedor y `max_output_tokens` explícito), y el truncamiento de escritura con `finish_reason="length"` se recupera con continuación fragmentada acotada. Un padre alojado seleccionado explícitamente puede delegar subagentes `general` explícitos en perfiles alojados configurados distintos cuando `local_only` es falso y el gasto sigue dentro del tope estricto activo.
- **Comprobación de planes:** Las rutas fuera de repositorio, de ejecución y de configuración de usuario mencionadas junto al trabajo del repo (por ejemplo `~/.config/pedacito/model_catalog.pin.json`) son advertencias en lugar de bloqueos fatales `missing_file`; los errores de estructura de plan genuinamente corregibles reciben un pase de autorreparación acotado mientras los bloqueos de seguridad/escape de ruta siguen siendo fatales.
- **Crítico independiente y contabilidad de eventos/turnos:** `critic_pass` es falso por defecto y `critic_profile` es opcional. Los `.pedacito/events/*.jsonl` locales conservan rutas literales del usuario mientras ocultan secretos; `debug-report` compartible oculta ambos. Los recibos de subagentes llevan `child_id` y `role` de trabajador en `by_child`/`by_role`, y los turnos medidos de `sessions.db` persisten `tokens_in`, `tokens_out` y `cost_usd` reales.
- **Lanzamiento protegido, credenciales y segundo plano:** `--protect-config` define `TMPDIR`/`TEMP`/`TMP` al directorio temporal escribible de la instancia bajo Landlock y recurre al shell del navegador con diagnóstico cuando el shell QtWebEngine nativo no puede ejecutarse con seguridad. El proxy de credenciales sustitutas reemplaza claves alojadas reales en entornos hijos por manejadores opacos `pdc-surrogate-...` e inyecta el encabezado real solo en destinos aprobados. Los comandos en primer plano pasan a segundo plano tras 5 segundos por defecto; ajústalo con `PEDACITO_AUTO_BACKGROUND_SECONDS`.

## Ajustes y guardias de v0.9.10

- **Honestidad de ajuste en onboarding:** `pdc setup --dry-run` filtra/advierte contra la VRAM/RAM detectada para que la primera recomendación quepa, y `pdc models scan --yes` omite calibrar o cargar modelos etiquetados `too_large`. Las insignias de ajuste muestran honestamente `Fits RAM` / `Tight in RAM` frente a `Fits VRAM` en GUI, TUI y CLI en los 7 idiomas.
- **Ajustes y concesiones del acompañante móvil:** `remote_read_only` sigue siendo `true` por defecto y las nuevas vinculaciones son estrictamente de solo lectura. Las concesiones del host (`pdc remote grant DEVICE_ID PRESET [--project PATH] [--session ID] [--ttl-seconds N] [--capability CAP]`) se asignan a los preajustes `view_only`, `pause_approve` (Pause & Approve Diffs) y `followup_approve` (Follow-up + Approve) con límites de servidor por dispositivo, proyecto/sesión y tiempo; las capacidades granulares permanecen en Avanzado. Las aprobaciones generales, cambios de credenciales, ediciones de política, subidas de presupuesto y shell sin restricciones están prohibidos. `remote_allow`, `remote_token_ttl_s` y `remote_read_only` siguen siendo `EXEC_FIELDS`.
- **Depuración visual y Modo de seguridad:** ambas son superficies estrictamente bajo demanda (Paleta de comandos / menú Proyecto / `pdc visual` / `/visual`; `pdc security` / menú Herramientas / `/security`) con cero desorden en la pantalla predeterminada según el Invariante 7. Las capturas visuales respetan `PolicyEngine`/`browser_eval_hosts` y exigen vista previa + consentimiento de un solo uso antes del envío alojado; los informes de Modo de seguridad son locales, sin privilegios y sin conexión por defecto, con líneas base `0o600` y exportación/remediación con consentimiento.
- **Extensiones y adaptadores LoRA:** las extensiones declaran manifiestos de capacidades versionados (`runtime`, `version`, `api_version`, `source`, `permissions`, `service_dependencies`) y viven fuera de los límites inmutables de `PolicyEngine`/proxy sustituto; el estado instalado y `extensions.lock.json` se gestionan con `pdc extensions` (Ajustes → Avanzado → Extensiones, TUI `/extensions`) y permanecen ocultas hasta activarlas. Las claves opcionales de perfil `lora_adapter` y `lora_adapter_dirs` (anulación de entorno `PEDACITO_LORA_ADAPTER_DIRS`) autodescubren adaptadores anunciados por el servidor o locales `.gguf` con sondeos solo GET y sin descargas; el adaptador se envía solo a endpoints locales compatibles (llama.cpp, Lemonade, vLLM) y forma parte de la huella de la tarjeta de modelo, por lo que adjuntar/cambiar invalida la calibración.
- **Activación de IDE y MCP:** `pdc ide enable editor|mcp|runtime ID` registra una activación explícita persistente en `integrations_opt_in.json` (`0o600`); la detección es de solo lectura y nunca descarga, instala ni amplía permisos. Los runtimes opcionales Node/TypeScript se informan como presentes/ausentes/incompatibles y la codificación con Python del núcleo sigue independiente de ellos.
- **Proveedores empresariales y credenciales:** los adaptadores nativos de Azure OpenAI, Amazon Bedrock y Google Vertex AI siguen perezosos y opcionales en **Advanced / Enterprise Providers** (`provider = "azure-openai" | "aws-bedrock" | "google-vertex"`). Configúralos con la tabla de referencia empresarial anterior (`azure_openai_*`, `aws_bedrock_*`, `vertex_*`, `http_proxy`/`https_proxy`/`proxy`, `ca_bundle_path`, `credential_store_path`/`credential_store_key_env`, `enterprise_credential_*`, `enterprise_price_*_per_mtok`, `enterprise_pricing_catalog`, `retention`). El precio empresarial sin definir permanece desconocido para que los techos gestionados estrictos rechacen antes de salir a la red; las rutas CA personalizadas deben existir y ser legibles, y la verificación TLS nunca se desactiva. Las credenciales headless cifradas usan AES-256-GCM en un archivo `0o600` con comportamiento fail-closed y sin reserva en texto plano. Se verifican contratos offline/simulados; las rutas en la nube reales quedan sin verificar/diferidas a 1.x.
- **Dogfooding e higiene de publicación:** la superficie de ajustes de v0.9.10 conserva los valores predeterminados de v0.9.9 y solo claves aditivas; la preparación del arnés del Plan 11 añade comprobaciones de consistencia del hash del wheel en `manifest.json` y controles negativos §2H.
