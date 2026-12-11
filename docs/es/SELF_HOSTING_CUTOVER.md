🌐 [English](../SELF_HOSTING_CUTOVER.md) | **Español**

# Lista de corte al autoalojamiento

Esta lista operativa es el plan de corte para compilar Pedacito **v0.9.0 y posteriores de forma nativa dentro de Pedacito**, retirando OpenCode como herramienta de compilación. Cada casilla es una condición de publicación; no actives fusiones desatendidas ni automáticas.

## 1. Aislar el constructor

- [ ] Parte de una copia limpia y revisada del repositorio fuente de Pedacito. Mantén separado el checkout fuente que recibirá cambios del entorno que ejecuta el constructor.
- [ ] Elige un constructor aislado:
  - un entorno virtual dedicado instalado desde el checkout fuente, con el paquete editable y sus dependencias instalados allí; o
  - un worktree de constructor separado en una revisión base estable, distinto del worktree que modifica la campaña.
- [ ] Confirma que `pdc --version` y `pdc campaign self-check --root /ruta/a/pedacito-source` usan el constructor y el destino previstos. La **Guardia de arranque autoalojado debe pasar** antes de planificar o ejecutar trabajo. Si detecta una edición propia en el mismo sitio desde una instalación editable, detente y corrige el aislamiento; no la eludas con `--allow-unsafe-self-edit`.
- [ ] Mantén fuera de los cambios del destino el estado del constructor, los diarios de campaña, los registros y las credenciales. Confirma la rama de destino y el estado del árbol antes de cada campaña.

## 2. Configurar perfiles, política y presupuestos

- [ ] Configura y prueba perfiles de worker locales respaldados por **Lemonade** y/o **Ollama**. Asigna por defecto a perfiles locales el trabajo habitual de implementación, reparación y revisión.
- [ ] Si hace falta, configura un **perfil de frontera para la Puerta de Nivel 1** destinado a la puerta concreta que lo necesite. Documenta qué puerta puede usarlo, qué paquete de revisión depurado recibe y cuál es su límite de coste. El enrutamiento alojado no debe ser una alternativa implícita.
- [ ] Inspecciona `auto_route_allow_hosted` en la configuración efectiva de confianza. Mantén deshabilitada la selección alojada salvo que el responsable de publicación apruebe explícitamente el uso de esa puerta de frontera; verifica que una ruta alojada denegada recurre a una alternativa o pausa, sin cruzar silenciosamente el límite de política.
- [ ] Establece límites aprobados para toda la campaña con `--max-cost USD` y `--max-minutes N`. Elígelos antes de aprobar y verifica que alcanzar cualquiera de ellos pausa la campaña.
- [ ] Configura solo destinos de relé aprobados en `permission_relay_channels`. Al ejecutar o reanudar, pasa sus nombres con `--channels NOMBRE[,NOMBRE...]` y verifica que las alertas de puertas, fallos, escalaciones, pausa por presupuesto y finalización llegan a los operadores previstos sin secretos.
- [ ] Anota los ID de perfiles elegidos, la decisión de política alojada, los presupuestos y los destinatarios de alertas en las notas de revisión de la campaña.

## 3. Planificar, revisar y ejecutar campañas

- [ ] Crea la campaña con `pdc campaign plan` (o con un archivo de especificación revisado) y establece al planificar los límites de presupuesto de toda la campaña. La planificación debe producir un diario sin aprobar y no debe modificar archivos fuente:

  ```bash
  pdc campaign plan "objetivo revisado" --max-cost USD --max-minutes N
  ```
- [ ] Revisa el DAG completo de WP antes de aprobar: alcance, dependencias, bloqueos mutex inferidos, nivel de worker/perfil, comando de prueba y resultados esperados. Corrige dependencias ausentes, propiedad conflictiva de archivos y paquetes demasiado grandes en el plan.
- [ ] Confirma de nuevo el aislamiento, los perfiles, la política de enrutamiento alojado, los presupuestos y los canales de alertas. Luego autoriza explícitamente el plan:

  ```bash
  pdc campaign approve ID_CAMPAÑA
  ```

- [ ] Inicia la campaña aprobada con los presupuestos y canales seleccionados:

  ```bash
  pdc campaign run ID_CAMPAÑA --channels NOMBRE[,NOMBRE...]
  ```

- [ ] Supervisa la **Cabina de campaña en vivo** durante toda la ejecución. Controla los estados de WP, dependencias y bloqueos mutex, perfiles activos, leases, gasto, tiempo transcurrido y resultados de puertas. Investiga los paquetes bloqueados, fallidos o escalados antes de continuar.
- [ ] En cada puerta de revisión, inspecciona la diferencia y la salida de las pruebas; apruébala o recházala deliberadamente. Que un worker termine no autoriza una fusión.
- [ ] Usa **Toma manual con un clic** cuando un operador necesite inspeccionar o terminar un paquete. Confirma que la campaña está pausada, inspecciona su worktree y diferencia, realiza con cuidado cualquier cambio manual y luego ejecuta `pdc campaign resume ID_CAMPAÑA` solo después de revisarlo.
- [ ] Tras un fallo, una pausa o un límite de presupuesto, inspecciona el diario y los puntos de control antes de `pdc campaign resume ID_CAMPAÑA`. Confirma que los WP ya aplicados no se repetirán y que un presupuesto aún excedido volverá a pausar la ejecución.
- [ ] Guarda el informe final de campaña y verifica que todos los WP están contabilizados, cada decisión de puerta tiene operador y motivo, y la rama resultante contiene solo trabajo revisado.

## 4. Verificar la puerta de publicación previa a la fusión

- [ ] Ejecuta toda la puerta de calidad (código muerto, rendimiento, hinchazón de prompt e importaciones diferidas de una vez) y resuelve todos los hallazgos:

  ```bash
  python scripts/quality_gate.py --all
  ```

  `--all` ejecuta las cuatro puertas (`--dead-code`, `--perf`, `--prompt-bloat`,
  `--lazy-imports`) y sale con código distinto de cero salvo que cada sección
  informe `ok`. La puerta de rendimiento compara contra `perf_budget.json`, bajo
  control de versiones; inspecciona cualquier medición modificada y exige que
  todos los presupuestos pasen.
- [ ] Ejecuta la prueba de puerta de publicación de v0.9.0, que cubre los
  contratos dogfood de autoalojamiento, el smoke de `pdc evolve` (`min_delta` de
  Pareto, bloqueo de archivos de seguridad, matrices de transferencia),
  empaquetado/WCAG y `quality_gate.py --all`:

  ```bash
  python -m pytest tests/test_wp9023_release_gate.py -x -q
  ```

- [ ] Ejecuta el corredor de smoke dogfood de caja negra (`DJ-01`–`DJ-10` con
  $0 de gasto en LLM): el nivel determinista de CLI/TUI/núcleo y, cuando
  Playwright esté disponible, el nivel de GUI en vivo + Chromium sin cabeza:

  ```bash
  python scripts/dogfood_smoke.py --all
  ```

  Los recorridos se especifican en `tests/dogfood/DOGFOOD_JOURNEYS.md`
  (Nivel A `DJ-01`–`DJ-08`, Nivel C `DJ-09`–`DJ-10`; el Nivel B `DJ-11`–`DJ-15`
  son los recorridos de fricción con modelos reales para humanos/agentes).
- [ ] Ejecuta `python -m pytest tests/test_doc_sync.py -x -q` y `python -m pytest tests/test_i18n_and_docs_integrity.py -x -q`. Verifica los enlaces, espejos y la integridad documental EN/ES.
- [ ] Ejecuta toda la suite con el ejecutor paralelo aprobado por el proyecto:

  ```bash
  python -m pytest -n auto --dist worksteal
  ```

- [ ] Completa una **ejecución dogfood nativa de Pedacito** desde el constructor aislado: planifica, aprueba, ejecuta, supervisa, prueba una puerta y reanuda una campaña representativa. Revisa el diario, el informe, las diferencias, la evidencia de pruebas, el comportamiento de los presupuestos y las alertas.
- [ ] Confirma que GitHub Actions CI está verde en el commit candidato exacto, sin comprobaciones obligatorias omitidas ni fallos sin explicar.
- [ ] Pide a un responsable humano de publicación que revise la diferencia completa y firme abajo. **Fusiona manualmente a `main` solo cuando todas las puertas pasen. Cero fusiones automáticas: campañas, bots y CI nunca deben fusionar ni enviar directamente a `main`.**

## 5. Aprobación Go / No-Go

| Puerta | Evidencia para Go | Responsable / aprobación |
| --- | --- | --- |
| Aislamiento del constructor y guardia de arranque | Constructor aislado identificado; `pdc campaign self-check` pasa contra el destino |  |
| Perfiles, política alojada, presupuestos y alertas | Perfiles locales verificados; excepción alojada documentada; límites y canales probados |  |
| Plan y ejecución de campaña | Revisión del DAG/bloqueos mutex, aprobación explícita, supervisión en cabina y evidencia de toma manual/reanudación |  |
| Calidad de código y rendimiento | Pasa `quality_gate.py --all` 4/4; pasa `test_wp9023_release_gate.py`; pasa `dogfood_smoke.py --all` (Nivel A + C) |  |
| Documentación y pruebas | Pasan las dos pruebas documentales y toda la suite pytest paralela |  |
| Dogfood nativo y CI | Ejecución representativa dentro del producto revisada; comprobaciones obligatorias de GitHub Actions en verde |  |
| Autorización humana de publicación | Todo lo anterior está en Go; fusión manual a `main` autorizada; fusiones automáticas desactivadas |  |

**Decisión:** ☐ GO — autorizar fusión manual a `main`  ☐ NO-GO — detenerse y registrar los bloqueos

**Responsable de publicación:** ____________________  **Fecha:** ____________________  **Commit candidato:** ____________________
