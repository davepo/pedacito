🌐 [English](../CONTRIBUTING.md) | **Español**

# Contribuir

Gracias por ayudar. Los issues y pull requests son bienvenidos; por favor abre un issue antes de un PR
grande. Reporta los problemas de seguridad de forma privada, como se describe en
[SECURITY.md](SECURITY.md#reportar-una-vulnerabilidad).

A partir de la versión 0.9.3, las contribuciones deben ser compatibles con
[AGPL-3.0-only](../../LICENSE). Conserva los avisos de derechos de autor y de
licencia de terceros al añadir o actualizar código incluido en el proyecto.

## Entorno de desarrollo

```bash
git clone https://github.com/davepo/pedacito && cd pedacito
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

```bash
python -m pytest -q                       # la suite completa
python -m pytest tests/test_doc_sync.py tests/test_release_hygiene.py -x -q   # protecciones de docs y publicación
ruff check pedacito tests scripts  # lint
python scripts/quality_gate.py --all  # protecciones de código muerto, rendimiento, tamaño de prompts e importaciones diferidas
```

Se requiere Python 3.11 o superior. Las pruebas no deben necesitar un servidor de modelos en ejecución.

## Controles continuos de calidad

[`scripts/quality_gate.py`](../../scripts/quality_gate.py) aplica cuatro líneas base automatizadas en CI:

- **Alcanzabilidad y código muerto (`--dead-code`):** ejecuta un barrido con `ast` de la biblioteca estándar sobre módulos, funciones y clases en `pedacito/` (más `vulture` opcional si está instalado en `PATH`), consultando [`scripts/dead_code_allowlist.json`](../../scripts/dead_code_allowlist.json) para puntos de entrada dinámicos, APIs públicas, utilidades de plataforma y elementos heredados pendientes de limpieza.
- **Presupuestos de rendimiento (`--perf`):** mide la latencia de importación en frío (`pedacito` y `pedacito.cli`), la indexación de un fixture Python de 50 archivos con `index.build`, la latencia del manejador `/api/state`, una consulta/árbol SessionStore de 100 turnos y cinco ramas, y cuatro lecturas pequeñas con el ejecutor concurrente de solo lectura (junto a una referencia secuencial), frente a [`perf_budget.json`](../../perf_budget.json). Los límites de importación son 250/300 ms, SessionStore 150 ms y lotes de lectura 100 ms. Usa `--multiplier FLOAT` (CI usa `--multiplier 2.0`) para escalar los límites de tiempo en ejecutores más lentos.
- **Inflación de tokens de prompt (`--prompt-bloat`):** verifica que los prompts del sistema y esquemas `lean` (en dos fases e intercalado) y `standard` gather por defecto se mantengan dentro de los límites de tokens fijados en [`perf_budget.json`](../../perf_budget.json).
- **Carga diferida en arranque en frío (`--lazy-imports`):** verifica que los módulos opcionales o pesados (`faster_whisper`, `pedacito.voice`, `pedacito.trace_store`) no se importen de forma anticipada al cargar `pedacito` o `pedacito.cli`.

Ejecuta `python scripts/quality_gate.py --all --json` para obtener un informe legible por máquina (código de salida `0` si pasa, `1` si hay regresión).

## Mapa del código

| Ruta | Función |
|---|---|
| `pedacito/cli/` | Analizador de argumentos y cada subcomando de `pedacito` (carga diferida de comandos) |
| `pedacito/config/` | El dataclass `Config`, valores por defecto, carga de TOML, preajustes, clasificación de endpoints y plantillas |
| `pedacito/index.py`, `chunker*.py` | Análisis del proyecto en unidades con rangos de línea exactos |
| `pedacito/loop/`, `agent.py`, `tools/` | Ciclo de recolección, acciones, orquestación de respuesta/reparación/verificación y shim `agent.py` |
| `pedacito/session_store.py`, `context_manager.py`, `goal_loop.py` | Sesiones duraderas con ramas, gestión unificada de contexto y ejecución continua de objetivos |
| `pedacito/auto_classifier.py`, `blackboard.py`, `channels.py`, `lang_gates.py` | Clasificación automática de dos capas, coordinación del daemon, retransmisión de permisos y compuertas no Python |
| `pedacito/edits/`, `verify/` | Bloques de edición, reparación y verificación |
| `pedacito/llm/`, `providers.py`, `servers.py` | Clientes de modelos, streaming/caché/enrutamiento, tabla de proveedores alojados, ciclo de vida de servidores |
| `pedacito/security.py`, `safety.py`, `sandbox.py` | Escaneo de secretos, redacción, sandbox del sistema operativo |
| `pedacito/skills.py`, `mcp.py`, `hooks.py`, `prompts.py` | Skills, puente MCP, hooks, sobrescritura de prompts |
| `pedacito/tui/`, `pedacito/gui/` | Paquete de la interfaz de terminal y panel de control en el navegador (vistas nativas de módulos ES) |
| `pedacito/i18n.py`, `pedacito/locales/` | Motor de localización y catálogos |
| `pedacito/how_index.py`, `how.py` | El índice con búsqueda de `pedacito how` |
| `tests/` | La suite de pruebas, incluidas las protecciones contra desvío de la documentación |

## Propiedad de la documentación

- `docs/` es la **referencia** canónica de ajustes, comandos y garantías.
- Las guías de la raíz ([QUICKSTART.es.md](../../QUICKSTART.es.md), [MODEL_GUIDE.es.md](../../MODEL_GUIDE.es.md),
  [TECHNIQUES.es.md](../../TECHNIQUES.es.md)) son los **tutoriales** canónicos.
- [README.es.md](../../README.es.md) es el índice y [CHANGELOG.md](../../CHANGELOG.md) es el historial.
- Enlaza entre los conjuntos en lugar de copiar texto. El párrafo `**Propiedad de la documentación.**` del README
  y de [ARCHITECTURE.md](ARCHITECTURE.md) debe permanecer idéntico.
- Un ajuste nuevo va en [CONFIG.md](CONFIG.md) con su valor por defecto real, un subcomando nuevo en
  la tabla de [USAGE.md](USAGE.md#la-cli-de-un-vistazo) y en `pedacito/how_index.py`.
  `tests/test_doc_sync.py` falla cuando se desvían.

## Agregar o mantener un idioma

1. Copia `pedacito/locales/en.json` a `pedacito/locales/<code>.json` y traduce los valores;
   conserva cada clave y cada `{placeholder}`.
2. Registra el código en `i18n.SUPPORTED_LANGUAGES`, en el enum `language` de `pedacito/config/`
   y, para un catálogo de `pedacito/locales/`, los nombres de idioma en `lang.<code>`.
3. Un idioma de interfaz comunitario (`fr`, `de`, `pt-br`, `ja`, `zh`) termina aquí. Su catálogo debe
   coincidir con `en.json` clave por clave y con los mismos nombres de `{placeholder}`; solo los idiomas
   de `i18n.DOC_LANGUAGES` (`en`, `es`) tienen documentación Markdown completa.
4. Para agregar documentación completa, traduce la documentación a `docs/<code>/` (las guías de la raíz pasan a ser
   `README.<code>.md`, `QUICKSTART.<code>.md`, y así sucesivamente), agrega la barra selectora de idioma
   correspondiente en la parte superior de cada página en inglés, agrega el código a `i18n.DOC_LANGUAGES`
   y lista los archivos nuevos en `[tool.setuptools.data-files]` de `pyproject.toml`.
5. Ejecuta `python -m pytest -q`; las protecciones de idioma y documentación deben seguir en verde.

El catálogo y la documentación en español (`pedacito/locales/es.json`, `docs/es/`) son el ejemplo
de referencia.

## Locales comunitarios frente a espejos de docs

Dos tuplas en `pedacito/i18n.py` fijan el alcance de cada idioma:

- `SUPPORTED_LANGUAGES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")` enumera todos los idiomas con catálogo de interfaz, `pedacito/locales/<code>.json`.
- `DOC_LANGUAGES = ("en", "es")` enumera los únicos idiomas con documentación Markdown completa: `docs/<code>/` y las guías de la raíz como `README.<code>.md`, `QUICKSTART.<code>.md`, `MODEL_GUIDE.<code>.md` y `TECHNIQUES.<code>.md`.

Un idioma comunitario de interfaz (`fr`, `de`, `pt-br`, `ja`, `zh`) agrega su catálogo y nada más. No necesita un espejo de documentación, y `tests/test_i18n_and_docs_integrity.py` falla si existe uno. Su catálogo debe:

- tener exactamente el mismo conjunto de claves que el inglés, sin claves faltantes ni sobrantes;
- usar los mismos nombres de `{placeholder}` que el inglés en cada clave;
- estar traducido, no copiado. Como máximo el 10 % de sus valores puede coincidir con el texto en inglés. Los nombres de marcas, los comandos y los tokens técnicos sueltos pueden quedar tal cual.

Solo `en` y `es` tienen espejos completos. Cada página en inglés tiene una línea selectora de idioma cerca del principio que enlaza con su espejo en español, y la página en español enlaza de vuelta. Los enlaces relativos y los `#anclas` deben resolverse en ambos idiomas. Las pruebas comprueban los selectores, los enlaces, las anclas y la cobertura de los campos de configuración en ambos idiomas. No comparan la redacción, así que actualiza la página en español a mano en el mismo cambio que su página en inglés.

Estas pruebas aplican las reglas:

- `tests/test_i18n_and_docs_integrity.py`: conjuntos de claves y nombres de placeholder idénticos entre catálogos, ningún espejo para idiomas fuera de `DOC_LANGUAGES`, selectores EN/ES simétricos, enlaces y anclas válidos, y cada campo público de configuración documentado en ambos idiomas.
- `tests/test_a11y_and_locales.py`: cada locale de interfaz figura en `SUPPORTED_LANGUAGES` y en el enum `language` de `pedacito/config/`, el conjunto exacto de claves y los nombres de placeholder por clave, un nombre `lang.<code>` para cada idioma incluido, y la comprobación de traducido y no copiado.

Ejecuta las comprobaciones dirigidas con `python -m pytest`, no con un `pytest` suelto:

```bash
python -m pytest tests/test_i18n_and_docs_integrity.py tests/test_a11y_and_locales.py -q
```
