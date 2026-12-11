🌐 [English](../CAMPAIGNS.md) | **Español**

# Campañas

Una campaña convierte un objetivo de varias partes en paquetes de trabajo (WP) que Pedacito planifica
primero, ejecuta bajo tu aprobación, detiene en puertas de revisión y reanuda con seguridad tras un
fallo. Esta guía cubre la CLI, la cabina en vivo de la GUI, el comando `/campaign` de la TUI y las
alertas de `--channels`. Para los comandos del día a día, consulta [USAGE.md](USAGE.md). Para los ajustes
que controlan los canales de relé, consulta [CONFIG.md](CONFIG.md). Para el plan operativo para compilar
Pedacito de forma nativa dentro de Pedacito y retirar OpenCode, consulta la
[Lista de corte al autoalojamiento](SELF_HOSTING_CUTOVER.md).

## Modo campaña

Planifica una campaña con un objetivo o con un archivo de especificación que enumere los paquetes:

```bash
pedacito campaign plan "añadir reintentos al cliente HTTP" --max-cost 2.00 --max-minutes 45
pedacito campaign plan --spec campaign.md          # encabezados WP, files:, deps:, tier:, test:
pedacito campaign status                           # listar campañas
pedacito campaign status camp_0123abcd4567ef89     # una campaña: WP, ledger, leases
pedacito campaign report camp_0123abcd4567ef89     # informe de traspaso
```

Pedacito construye el grafo de dependencias de los WP a partir del índice de código, infiere bloqueos
mutex para que los paquetes que tocan los mismos archivos nunca se ejecuten juntos, y asigna a cada paquete
un nivel de worker y un comando de prueba. El DAG se valida antes de guardar el plan, así que los ciclos y las
dependencias desconocidas se rechazan desde el principio.

Dónde se ejecutan los paquetes depende del proyecto:

- **Repositorio git, árbol limpio, worktrees activados (por defecto).** Cada WP se ejecuta en su propio
  worktree de git, en su propia rama. Un paquete correcto hace commit, se fusiona de vuelta y limpia. Un paquete
  fallido conserva su worktree para que puedas inspeccionarlo.
- **Carpeta sin git, árbol con cambios sin confirmar o `--no-worktrees`.** Los paquetes se ejecutan uno a
  uno. Cada paquete va precedido de un punto de control nativo y se ejecuta a través de una superposición de espacio de
  trabajo virtual, así que un paquete fallido se deshace con `restore_checkpoint`.

Ambos modos toman un punto de control antes de cada paquete y lo siguen con el ratchet verde, así que un
paquete siempre puede deshacerse desde el panel Puntos de control / Deshacer.

`--max-cost` (USD) y `--max-minutes` limitan la campaña entera. Al alcanzar un límite, la campaña se
pausa limpiamente, y sale una alerta `budget_paused` cuando `--channels` selecciona un canal.

## Aprobación previa al plan

`plan` guarda un diario **sin aprobar** en `.pedacito/campaigns/<id>.json`. Nada edita un archivo
hasta que lo apruebes:

```bash
pedacito campaign approve camp_0123abcd4567ef89
pedacito campaign run camp_0123abcd4567ef89
```

`run` rechaza un plan que no está aprobado e indica el comando de aprobación. Revisa el plan primero: el
orden, los bloqueos mutex, el nivel de worker y el comando de prueba de cada paquete. El botón **Aprobar plan**
de la cabina y `/campaign approve` hacen lo mismo.

## Puertas de revisión

Antes de aplicar un paquete, una puerta escalonada revisa su diferencia y la salida de las pruebas. La puerta
construye un paquete de revisión depurado, así que los secretos se eliminan antes de que cualquier modelo lo vea.
El enrutamiento a modelos alojados se rechaza cuando se aplica el límite de solo local de la puerta. Un
paquete que la puerta no aprueba queda en estado `gated`, y la campaña espera a una persona.

Un paquete en `gated` se decide en tres lugares:

- la cabina: **Aprobar puerta** o **Rechazar puerta** sobre el paquete;
- la TUI: `/campaign gate ID_CAMPAÑA WP approve|reject [MOTIVO]`;
- la API: `POST /api/campaign/gate` con `wp_id` y `decision`.

**Aprobar** marca el paquete como `applied` en el diario, así que una reanudación posterior no lo vuelve
a ejecutar. **Rechazar** lo marca como `failed` y registra el motivo. Ninguna decisión deshace archivos por sí
misma: para eso usa **Restaurar punto de control**. Cada decisión queda registrada en el paquete con su motivo
y hora, y sale una alerta `gate_decided` si hay canales configurados.

### Puerta antes de la fusión, autofix y reversión con alcance de worktree

En modo worktree la puerta se ejecuta **dentro del propio worktree del paquete, antes de que la rama se
fusione de vuelta** a la raíz de la campaña. Nada se confirma en la raíz de la campaña, y ningún
ratchet/estado de raíz avanza, hasta que la puerta se supera y el corredor fusiona la rama. Un paquete
que no supera la puerta conserva su worktree para inspección; sus cambios nunca tocan tu checkout principal.

El mismo alcance se aplica a las dos vías de reparación. **Autofix** aplica una corrección acotada dentro
del worktree del paquete y vuelve a ejecutar la puerta sobre la diferencia del worktree, nunca sobre la raíz
en vivo. **Reversión** descarta los cambios del worktree (o restaura el punto de control en modo serie) y
devuelve el paquete a `pending`, para que la siguiente reanudación lo reinicie desde un estado limpio.

### Los informes de entrega están verificados contra las fuentes

El Informe de entrega de campaña (`pdc campaign report`, y el panel de informe en la cabina) incrusta una
**Comprobación de fundamento** por paquete de trabajo. `verify_handoff_grounding` pasa el resumen de entrega de
cada paquete por la puerta de alucinación material fundamentada en fuentes: rutas de archivo inventadas,
símbolos inventados y afirmaciones falsas de pruebas aprobadas se marcan como **material** y bloquean la
autoaceptación, mientras que los pequeños deslices de líneas se marcan como **menores**. Un informe con
marcas materiales le dice al responsable de publicación que revise de nuevo ese paquete antes de firmar; véase
[SECURITY.md](SECURITY.md#puerta-de-alucinación-fundamentada-en-fuentes).

### Encabezados de planificación y entrega del Paquete de Persona

Cuando un Paquete de Persona está activo, sus etiquetas también fluyen a la campaña. El **encabezado de
planificación** del paquete y el **encabezado de entrega** del informe se resuelven a través del paquete activo
(por ejemplo `the_captain`), de modo que el texto orientado al operador coincide con la persona elegida. Un
paquete solo puede cambiar estas etiquetas cosméticas — nunca permisos, sandbox, presupuestos ni reglas de
verificación. Véase [Personas](USAGE.md#personas).

## Reanudación a prueba de fallos

El diario se escribe de forma atómica (archivo temporal, `fsync`, luego `os.replace`) bajo un bloqueo
entre procesos, y los secretos se depuran antes de escribirlo. Si Pedacito se detiene a mitad de una campaña,
el archivo sigue siendo válido. Reanuda con:

```bash
pedacito campaign resume camp_0123abcd4567ef89
```

Reanudar llama primero a `prepare_resume`, que recupera los paquetes que quedaron en `running`:

- un paquete con punto de control verde y worktree limpio vuelve a `pending` y se ejecuta de nuevo
  desde ese punto de control;
- un paquete con un worktree en curso, o sin punto de control verde, se revierte a `pending`, y se borran
  sus referencias de punto de control y worktree;
- los paquetes `applied` no se tocan, así que el trabajo terminado nunca se ejecuta dos veces.

Una campaña pausada, o que alcanzó un límite de presupuesto, solo se reanuda cuando tú la reanudas. Si un límite
sigue superado, vuelve a pausarse de inmediato.

## Guardia de arranque autoalojado

Una campaña que edita el árbol de código fuente de Pedacito mientras Pedacito se ejecuta desde ese mismo árbol
podría romper el orquestador a mitad de camino. La guardia lo comprueba antes de cada ejecución:

```bash
pedacito campaign self-check --root /ruta/al/proyecto
```

Cuando el destino es el repositorio propio de Pedacito y el paquete en ejecución es editable en su sitio, la guardia
rechaza la ejecución. Ejecuta desde un entorno virtual aislado o desde un worktree de compilación separado. Solo
un `--allow-unsafe-self-edit` explícito en `run` o `resume` permite una autocampaña editable en su sitio, y la
salida de estado indica entonces esa elección.

## Cabina en vivo y toma manual

La pestaña **Campaña** del panel de espacio de trabajo (⚑) es la cabina en vivo. Consulta las rutas locales
`/api/campaign/*` cada pocos segundos y muestra:

- el DAG de paquetes de trabajo, con una insignia de estado, fichas de dependencias, fichas de bloqueos
  mutex, el perfil de worker activo y el lease de modelo de cada paquete que lo tenga;
- el consumo de tiempo y dinero frente a `max_minutes` y `max_cost`, con tokens acumulados;
- botones para los paneles nativos: **Puntos de control / Deshacer**, **Traza de ejecución**, **Diff / Revisión**,
  **Pizarra** y **Árbol de sesiones**;
- acciones del operador de un clic: **Aprobar plan**, **Pausar**, **Reanudar**, **Guiar**, **Reasignar perfil**,
  **Aprobar puerta**, **Rechazar puerta**, **Restaurar punto de control** y **Tomar el control manualmente**.

**Tomar el control manualmente** pausa la campaña, registra el paquete en el diario, cambia el compositor al
modo Task y muestra en la cabina la ruta del worktree y la rama de sesión del paquete. Abre el panel **Diff / Revisión**
para ver los cambios. Un banner permanece en la cabina hasta que pulses **Reanudar campaña**, que prepara el diario
y quita la toma de control.

**Restaurar punto de control** devuelve el espacio de trabajo al punto de control tomado antes de que se ejecutara ese
paquete, y marca el paquete como `pending`, así que la siguiente reanudación lo vuelve a ejecutar. Pide confirmación
antes, porque los archivos cambiados desde ese punto de control se sobrescriben.

Las mismas acciones existen en la TUI:

```text
/campaign                       estado de la campaña más reciente: DAG, leases, consumo
/campaign list
/campaign plan OBJETIVO         planificar sin aprobar
/campaign approve|pause|resume ID
/campaign steer ID WP NOTA
/campaign reassign ID WP PERFIL
/campaign gate ID WP approve|reject [MOTIVO]
/campaign restore ID WP
/campaign takeover ID WP
```

**Guiar** guarda una nota en el paquete. La nota viaja como micro-hechos, que el ejecutor pasa a los paquetes
dependientes y publica en la pizarra de la campaña cuando se despachan. No interrumpe la ejecución.

Dos límites importan. Una pausa, una toma de control o una guía es estado duradero del diario, y el ejecutor lo lee
cuando una ejecución arranca o se reanuda. Una ejecución que ya corre en otro proceso no se interrumpe, y sobrescribe el
estado la próxima vez que guarda; detén primero esa ejecución y luego pausa o toma el control. El panel de pizarra de la
cabina muestra el ámbito de la campaña y sus bloqueos mutex; no muestra mensajes de pizarra en vivo.

## Alertas de canal (`--channels`)

`pedacito campaign run` y `resume` aceptan `--channels NOMBRE[,NOMBRE...]`. Los nombres seleccionan canales de relé
que ya están configurados en `permission_relay_channels`, así que la opción nunca puede enviar una alerta a un
host que tu configuración de confianza no nombra. El endpoint de puertas acepta la misma selección `channels` en su
cuerpo de solicitud.

| Evento | Cuándo se dispara |
| --- | --- |
| `gate_pending` | un paquete queda detenido en una puerta de revisión |
| `wp_blocked` | un paquete no puede empezar (una dependencia falló o hay contención de bloqueos) |
| `wp_failed` | un paquete falló |
| `wp_escalated` | se agotan los intentos de reparación y el paquete se escala |
| `budget_paused` | un límite de coste o tiempo pausó la campaña |
| `campaign_completed` | la campaña terminó, con el informe de traspaso listo |
| `gate_decided` | una persona aprobó o rechazó una puerta |

Cada alerta se depura de secretos, y el cuerpo se vuelve a comprobar antes de enviarlo. Un envío fallido se
informa como `error` y nunca detiene la campaña.
