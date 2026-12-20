🌐 [English](../PRE_PUSH_CHECKS.md) | **Español**

# Verificaciones previas al push y ensayo de lanzamiento

`scripts/pre_push_check.py` es el motor compartido, solo con la biblioteca
estándar, que detecta fallos de CI en local antes de un push y ensaya la
fusión de lanzamiento antes de publicarla. Sirve a dos límites con una sola
implementación: el hook `pre-push` de Git (opt-in, por repositorio) y el
procedimiento de lanzamiento. Nunca modifica tu checkout, nunca instala
hooks por sí mismo, no hace llamadas a modelos, no sondea GitHub ni hace
pushes automáticos.

Relacionado: [CONTRIBUTING.md](CONTRIBUTING.md), [USAGE.md](USAGE.md) y
la lista de lanzamiento en [RELEASE.md](../../RELEASE.md).

## Requisitos previos

* Git 2.25+ y Python 3.11+ (el motor solo usa la biblioteca estándar).
* `pytest` y `ruff` importables por el intérprete que ejecuta el motor, para
  que las comprobaciones del candidato puedan ejecutarse. El motor nunca
  instala nada.
* Un mecanismo de aislamiento aplicable para la ejecución del candidato,
  probado con un autotest empírico (un mecanismo que omite el aislamiento en
  silencio es rechazado):
  * Linux: `bubblewrap` (`bwrap --unshare-all`, que elimina capacidades y
    levanta el loopback de forma nativa en un network namespace aislado);
    oculta `/tmp`, `/run`, `/var/tmp`, `/home`, `/mnt`, `/media`, `/srv` y
    `/root` (además del home real y el checkout si están en otra ruta) con
    `tmpfs`, remonta en solo lectura las máscaras del propietario/host, monta
    `/` de solo lectura, expone solo la cadena de prefijo/venv/symlinks del
    intérprete Python resuelto en solo lectura, enlaza únicamente el
    directorio de trabajo desechable en lectura-escritura y limita CPU y
    escritura. `unshare --map-root-user` se rechaza porque conserva
    `CAP_SYS_ADMIN` dentro del user namespace.
  * macOS: `sandbox-exec` (sin probar en el hardware de desarrollo v0.9.6;
    bloquea salvo que su autotest pase).
* Los directorios de trabajo de instantáneas/sandboxes deben estar fuera de
  los prefijos ocultos del sandbox (`/tmp`, `/run`, `/dev/shm`, `/media`,
  `/srv`, `/root`); un `--work-dir` bajo alguno de ellos se redirige a
  `/var/tmp` con una nota. Dentro de `bwrap`, el propio `/var/tmp` queda
  oculto en solo lectura salvo el único directorio de trabajo enlazado.
* Cuando no hay ningún mecanismo disponible, el motor **bloquea la ejecución
  del candidato** (seguro por diseño). La inspección estática sigue
  ejecutándose, porque solo trata el contenido del candidato como datos.

Verifica el límite cuando quieras:

```bash
python scripts/pre_push_check.py selftest
```

Demuestra que los canarios fuera del sandbox bajo `$HOME` real y `/var/tmp`
son ilegibles, no escribibles y quedan intactos, que `umount2('/tmp', 0)` y
`mount(MS_REMOUNT)` fallan con `EPERM` (capacidades efectivas en cero), que
la egresión a TEST-NET-1 está denegada (`ENETUNREACH`), que el loopback
funciona dentro del sandbox (pruebas fake-server/GUI en 127.0.0.1), que
existe un network namespace nuevo, que un control dentro del sandbox se
ejecuta, que las credenciales del propietario se depuran y que se usa el home
del sandbox. El código de salida 0 significa que el límite está aplicado.

## Comprobar un push

Desde un hook `pre-push` de Git, Git alimenta stdin con una línea por cada
ref saliente:

```bash
python scripts/pre_push_check.py check --stdin --remote-name origin
```

Sin hook (uso manual o automatizado):

```bash
python scripts/pre_push_check.py check \
  --ref "refs/heads/main $(git rev-parse main) refs/heads/main $(git rev-parse origin/main)"
```

Códigos de salida: `0` permite el push, `1` lo bloquea, `2` error de uso o
del motor. Con `--json` obtienes el informe completo, estructurado y
sanitizado, en lugar del resumen corto. Banderas útiles: `--cache-dir`,
`--work-dir`, `--timeout`, `--budget`, `--skip-candidate` (solo comprobaciones
estáticas), `--integration-base` (una base verificada para ramas nuevas).

Se inspecciona cada ref saliente, desde la entrada anunciada por Git: ramas
no HEAD, ramas nuevas, etiquetas, borrados de refs y múltiples refs en un
solo push. El motor usa la base remota anunciada y el SHA fuente real (nunca
HEAD de forma implícita) y distingue el diff directo del push del diff
merge-base de una PR:

* **Fast-forward** — se comprueba el diff directo `base_remota..fuente`.
* **Base divergente** — se bloquea con guía de recuperación (fusiona o
  rebase primero); el diff merge-base se reporta igualmente para revisión.
* **Rama/etiqueta nueva** — el diff se toma contra una base de integración
  verificada (`HEAD`/`main`/`master` del seguimiento remoto, `main`/`master`
  locales o `--integration-base`). Sin una, el push se bloquea con guía de
  recuperación. Las etiquetas de lanzamiento (`v*` con contrato de versión)
  también se comprueban contra `pyproject.toml`, `pedacito/__init__.py` y
  `CHANGELOG.md`.
* **Historial faltante o superficial** — se bloquea con guía de `git fetch`;
  el motor nunca adivina.

El candidato se comprueba como una **instantánea desechable limpia** del
árbol confirmado, de modo que los archivos sucios del working tree y la
salida de build obsoleta no pueden enmascarar fallos. Las pruebas y scripts
de build del candidato se ejecutan solo dentro del límite de aislamiento
aplicado (sin credenciales del propietario, sin home real, sin egresión
externa, sin instalaciones implícitas; el tiempo y el tamaño de escritura
son limitados). Inmediatamente antes del veredicto, se revalidan el SHA
saliente y la base: si una ref se movió durante la comprobación, el push se
bloquea como obsoleto.

Los fallos reportan el primer diagnóstico accionable por causa distinta, el
job/prueba afectado, el tiempo transcurrido y un comando de reproducción
copiable. La salida se sanitiza (secretos redactados, salida truncada) antes
de imprimirse o cachearse.

## Caché de resultados

Los resultados exitosos y deterministas se cachean y solo se reutilizan cuando
coinciden la base, el SHA y el árbol del candidato, los comandos planificados,
las versiones del workflow y del selector, el intérprete, el SO, las
herramientas y los fixtures. Los fallos nunca se cachean y los resultados de
tiempo o de carreras nunca se reutilizan. Señala `--cache-dir` a una ruta
estable para conservar la caché entre ejecuciones.

## Detección de deriva del workflow

El motor compara los archivos de workflow contra un inventario esperado
revisado de forma independiente (valor integrado por defecto, reemplazable con
`--inventory <archivo>`):

```bash
python scripts/pre_push_check.py inventory
```

Reporta jobs eliminados, jobs inesperados, pasos faltantes o renombrados,
pasos recién ignorados (`continue-on-error`), pasos deshabilitados
(`if: false`) y huecos en la matriz de versiones de python para `ci.yml` y
`release.yml`. Para `release.yml` también impone las invariantes de integridad
del lanzamiento: un push de etiqueta nunca publica; publicar exige
`workflow_dispatch`, `approve_publication == 'approve'` y el entorno
`release-publication`; están presentes la verificación externa de
commit/digests y `evidence_validator.py manifest verify`; se prohíben
`--clobber`, `skip-existing: true` y las referencias de acción a ramas
mutables; y las acciones de subida/descarga de artefactos cumplen las
versiones mayores mínimas. Un veredicto de deriva bloquea el push hasta que el
propietario concilie el inventario.

## Configuración del hook opt-in (propietario, por repositorio)

El motor nunca instala hooks. Para activar el opt-in, preserva primero
cualquier hook existente y luego guarda la plantilla generada como el hook
`pre-push` del repositorio:

```bash
# 1. Preserva el hook existente, si lo hay (worktrees: usa el git dir común).
gitdir=$(git rev-parse --git-common-dir)
[ -f "$gitdir/hooks/pre-push" ] && mv "$gitdir/hooks/pre-push" "$gitdir/hooks/pre-push.local"
# 2. Guarda la plantilla encadenada y hazla ejecutable.
python scripts/pre_push_check.py hook-template > "$gitdir/hooks/pre-push"
chmod +x "$gitdir/hooks/pre-push"
```

El hook encadenado ejecuta el hook anterior (si existe) y la comprobación de
Pedacito con el **mismo stdin, íntegro byte a byte**, y bloquea el push si
alguno falla. Quita el hook borrándolo (o restaurando `pre-push.local`).
Omitir el hook (`git push --no-verify`) salta la comprobación local — el
procedimiento de lanzamiento abajo exige su evidencia de todos modos.

## Ensayo de lanzamiento

Antes de hacer push de una fusión de lanzamiento, ensáyala sobre la fusión
prevista:

```bash
git merge --no-ff <rama-de-lanzamiento>          # la fusión prevista, en local
python scripts/pre_push_check.py rehearse --merge-sha <sha-de-fusion> --plan-only
python scripts/pre_push_check.py rehearse --merge-sha <sha-de-fusion>
```

El plan cubre Ruff de árbol completo, validación de workflows y shards,
detección de deriva, quality gates completos con ajustes de CI, sondas de
compatibilidad en los intérpretes compatibles disponibles, un build limpio de
distribución, `twine check`, `wheel-assets` (`ci_preflight.py wheel --dist
dist`), `manifest-verify` (registro y verificación del manifiesto con
validación independiente del sdist), pruebas de `release-hygiene` y un smoke
aislado de la wheel fuera del checkout. Un prerrequisito local obligatorio
ausente **bloquea** el ensayo y lista lo que falta; la suite completa
`python -m pytest` queda reservada para la puerta final de lanzamiento (la
evidencia coincidente de la puerta final se reutiliza, no se vuelve a
ejecutar por paquete). Las comprobaciones genuinamente solo remotas — la
matriz de GitHub en el SHA pusheado y `pip-audit` (red, requiere
autorización) — se listan como pendientes, nunca se convierten en aprobados.
La frescura de la auditoría de dependencias y los huecos de runners nativos se
registran por separado.

Orden de lanzamiento: aterriza el trabajo en la rama de lanzamiento → ensaya
la fusión prevista → haz push de `main` solo con evidencia del ensayo →
espera la matriz completa de CI en ese SHA → etiqueta → build único y
verificación del manifiesto del paquete preconstruido → promoción manual con
aprobación de los bytes exactos (consulta [RELEASE.md](../../RELEASE.md)).

## Solución de problemas

| Causa | Significado | Recuperación |
|---|---|---|
| `missing-history` | la base anunciada o el SHA fuente no está en local | `git fetch origin` (o un clon completo) |
| `diverged-base` | la ref remota tiene commits que el push no lleva | fusiona o rebase, luego comprueba de nuevo |
| `unknown-integration-base` | rama nueva sin base verificable | `git fetch origin` o `--integration-base <sha>` |
| `isolation-unavailable` | no hay sandbox aplicable en este host | `python scripts/pre_push_check.py selftest`; instala `bubblewrap` (`bwrap`) |
| `workflow-drift` | el workflow difiere del inventario revisado | concilia el inventario con el propietario |
| `revalidation-mismatch` | una ref se movió durante la comprobación | volver a ejecutar la comprobación; no se hizo push |

## Limitaciones conocidas

* Los directorios del host `/tmp`, `/run`, `/var/tmp`, `/home`, `/mnt`,
  `/media`, `/srv` y `/root` (además del home real y el checkout si están en
  otra ruta) quedan ocultos con `tmpfs` dentro de `bwrap --unshare-all`, con
  las máscaras del propietario/host remontadas en solo lectura; `$HOME` real
  (`~/.ssh`, `~/.gitconfig`), el checkout vivo y los hermanos en `/var/tmp` no
  son ni legibles ni escribibles para el código del candidato. Solo quedan
  expuestos la cadena de prefijo/venv/symlinks del intérprete Python resuelto
  (solo lectura) y el directorio de trabajo desechable (lectura-escritura).
  Los archivos del sistema bajo `/` en solo lectura (`/usr`, `/lib`, `/etc`)
  siguen legibles según lo necesiten las herramientas.
* `unshare --map-root-user` se rechaza en Linux porque conserva
  `CAP_SYS_ADMIN` en el user namespace; los hosts Linux sin `bubblewrap`
  fallan en cerrado y bloquean la ejecución del candidato.
* `RLIMIT_NPROC` y los límites de espacio de direcciones vienen desactivados
  por defecto para no romper workers de pruebas paralelos legítimos; el tiempo
  de CPU y el tamaño de escritura siempre están limitados.
* La ruta `sandbox-exec` está implementada pero sin probar en el hardware de
  desarrollo actual; bloquea salvo que su autotest pase empíricamente.
* La confianza arranca del checkout en el que el propietario hace opt-in
  explícitamente: el motor integra su propia versión (y la del motor de
  preflight compartido) en cada resultado cacheado, de modo que un motor
  modificado invalida la caché.