# To Do

Esta lista recoge trabajo pendiente. Una tarea solo se retirará de la lista
cuando el usuario haya revisado el resultado y dado su visto bueno, aunque ya
esté implementada o marcada como terminada.

Salvo la primera tarea, para cada tarea se utilizará un agente de implementación
y otro agente independiente de revisión. La revisión debe indicar qué se ha
comprobado, los problemas encontrados y las limitaciones; después se presentará
el resultado al usuario para su aprobación. El visto bueno no se presupone.

## 1. Incorporación de la nueva válvula (V2) y uso de L2 como línea de blanco

*Todas las subtareas de este bloque dependen de la llegada e instalación física
de la nueva válvula V2.*

- [ ] **Reparar V2 y comprobar la línea L2.** Resolver el problema de V2 y
  comprobar el funcionamiento de L2 como futura línea de blanco antes de
  modificar las rutas de operación. Confirmar con el usuario el estado físico
  y la ruta que se utilizará.
  - *Archivos conectados:*
    [individual_valve_controller.py](../gelp/hardware/valves/individual_valve_controller.py) (control GPIO de `VALVE_PINS`),
    [labmate4_controller.py](../gelp/hardware/pumps/labmate4_controller.py) (canales L1–L4),
    [main.py](../main.py) (pestaña Manual, `VALVE_PINS` y `_apply_individual_valves`),
    [config.json](../config.json),
    [SISTEMA_HIDRAULICO.md](instrument/HYDRAULICS.md) y
    [MPV_1_2_ANALYSIS.md](instrument/HYDRAULICS.md).
- [ ] **Actualizar las secuencias para usar L2 como blanco.** Una vez reparada
  V2 y confirmada la ruta, revisar y actualizar las secuencias afectadas, sus
  perfiles y recuperación, manteniendo coherentes las representaciones
  correspondientes. Comprobar el orden real de las transiciones y no asumir
  que una prueba de software confirma el funcionamiento hidráulico.
  - *Archivos conectados:*
    [schedule_sequences.json](../schedule_sequences.json),
    [schedule_sequences.xlsx](../schedule_sequences.xlsx),
    [schedule_blocks.xlsx](../schedule_blocks.xlsx),
    [saved_sequences.py](../gelp/cloud/firestore/saved_sequences.py),
    [main.py](../main.py) (`_transition_pump_channels`, `_apply_chronogram_stage`, `_prepare_initial_measurement_route`, `_prepare_partial_segment`, `_restore_completed_route`),
    [calibration_continuation.py](../gelp/workflows/calibration_continuation.py),
    [cloud_resume.py](../gelp/workflows/cloud_resume.py),
    [schedule_recovery.py](../gelp/workflows/schedule_recovery.py),
    [portal/position_scan/analysis.py](../portal/position_scan/analysis.py) (`build_fine_xy_scan_blocks`),
    [SCHEDULE_RECOVERY.md](instrument/RECOVERY.md),
    [CALIBRATION_RECOVERY.md](instrument/RECOVERY.md) y
    [SAMPLE_CHRONOGRAM.md](analysis/CHRONOGRAMS.md).
- [ ] **Revisar y actualizar la clasificación en el portal.** Al adoptar L2
  como blanco, comprobar qué lógica clasifica cada adquisición como patrón,
  muestra o blanco y actualizarla donde corresponda en **CALIBRATION**,
  **Position Scan** y **sample measurement**. Revisar también las
  representaciones e identidades de los datos que utilice cada análisis.
  - *Archivos conectados:*
    - **Calibrations:** [portal/calibrations/analysis.py](../portal/calibrations/analysis.py), [portal/calibrations/routes.py](../portal/calibrations/routes.py) y [portal/calibrations/recovery.py](../portal/calibrations/recovery.py).
    - **Position Scan:** [portal/position_scan/analysis.py](../portal/position_scan/analysis.py) (`classify_configuration`), [portal/position_scan/routes.py](../portal/position_scan/routes.py) y [portal/position_scan/acquisitions.py](../portal/position_scan/acquisitions.py).
    - **Experimental (sample measurement) y Tunning:** [portal/experimental/quantification.py](../portal/experimental/quantification.py), [portal/experimental/routes.py](../portal/experimental/routes.py) y [portal/tuning/routes.py](../portal/tuning/routes.py) (`_config_role`).
    - **Identidades y verificación:** [device_configuration.py](../gelp/cloud/firestore/device_configuration.py), [sequence_reconciliation.py](../gelp/cloud/bigquery/sequence_reconciliation.py) y [ANALYSIS_SEQUENCE_REVIEW.md](analysis/CHRONOGRAMS.md).
- [ ] **Actualizar el sistema hidráulico y su documentación.** Revisar los
  cambios necesarios en el sistema al incorporar L2 como blanco y reflejar la
  instalación y las rutas confirmadas en
  [SISTEMA_HIDRAULICO.md](instrument/HYDRAULICS.md). Mantener coherentes el texto,
  las tablas y los esquemas; distinguir los cambios propuestos de los ya
  comprobados físicamente.
  - *Archivos conectados:*
    [SISTEMA_HIDRAULICO.md](instrument/HYDRAULICS.md),
    [MPV_1_2_ANALYSIS.md](instrument/HYDRAULICS.md),
    [ARCHITECTURE.md](portal/CLOUD_DATA.md),
    [UI_GUIDE.md](instrument/UI_GUIDE.md),
    [PORTAL_GUIDE.md](portal/GUIDE.md) y
    [docs/README.md](README.md).
- [ ] **Actualizar el documento `Solution_provider_16_12_2026.pdf`.** Revisar y
  actualizar la fuente LaTeX y recompilar el PDF final reflejando la instalación
  hidráulica confirmada, las rutas definitivas con L2 como blanco y la lógica
  actualizada de las secuencias y transiciones entre estados.
  - *Archivos conectados:*
    [Solution_provider_16_12_2026.tex](references/hydraulics/Solution_provider_16_12_2026.tex),
    [Solution_provider_16_12_2026.pdf](references/hydraulics/Solution_provider_16_12_2026.pdf),
    [Solutionprovider_14-05-24.pdf](references/hydraulics/Solutionprovider_14-05-24.pdf) (referencia previa),
    [SISTEMA_HIDRAULICO.md](instrument/HYDRAULICS.md),
    [MPV_1_2_ANALYSIS.md](instrument/HYDRAULICS.md) y
    [schedule_sequences.json](../schedule_sequences.json).

---

## 2. Conexión y adquisición simultánea de los 4 espectrómetros (`200-300`, `300-400`, `400-500`, `500-600` nm)

- [ ] **Verificación física USB, alimentación y mapeo de IDs de los 4 espectrómetros.**
  Comprobar en la Raspberry Pi que los 4 dispositivos StellarNet se enumeran de
  forma estable a la vez (sin caídas por consumo USB en hub/puertos) y confirmar
  que sus IDs físicos coinciden con `ID_TO_BAND` (`18091809 → 200-300`,
  `20112409 → 300-400`, `20112419 → 400-500`, `20112429 → 500-600`).
  - *Archivos conectados:*
    [stellar_spectrometer.py](../gelp/hardware/spectrometers/stellar_spectrometer.py) (`spec_map_id`, `spectrometer_map`),
    [live_worker_py39.py](../gelp/hardware/spectrometers/live_worker_py39.py) (`ID_TO_BAND`, `find_spectrometer`),
    [worker_py39.py](../gelp/hardware/spectrometers/worker_py39.py),
    [stellarnet_driver3-Documentation_v2.5.pdf](../gelp/hardware/spectrometers/driver_libs/stellarnet_driver3-Documentation_v2.5.pdf) y
    [SETUP.md](instrument/SETUP.md).
- [ ] **Comprobar concurrencia del driver `stellarnet_driver3` / libusb y arquitectura de worker.**
  Evaluar si abrir 4 subprocesos Python 3.9 en paralelo provoca colisiones USB
  (`Resource busy` / `Errno 16`) al ejecutar `sn.array_get_spec(0..3)`. Si hay
  contención, diseñar un único worker multi-espectrómetro en Python 3.9 que
  mantenga los 4 handles abiertos y despache capturas sincronizadas por banda,
  conservando el fallback de reconexión automática sin parar periféricos.
  - *Archivos conectados:*
    [backend.py](../gelp/hardware/spectrometers/backend.py) (`LiveSpectrometerSession`, `WAVELENGTH_BANDS`, `build_live_worker_command`),
    [live_worker_py39.py](../gelp/hardware/spectrometers/live_worker_py39.py) y
    [main.py](../main.py) (`_execute_measurement_block`, `_try_reconnect`, `_close_schedule_spectrometer`).
- [ ] **Gestión de referencias oscuras (*dark*), parámetros y UI multi-banda.**
  Verificar la captura, guardado y emparejamiento independiente de `dark` por
  banda (`dark_{band}_{inttime}ms_smooth{smooth}_xtiming{xtiming}.xlsx`), la
  visualización en vivo de las 4 bandas en la interfaz portátil (`Manual`,
  `Sample Test`, `Schedule Testing`) y el soporte de múltiples bandas en un
  mismo bloque de secuencia o en bloques paralelos.
  - *Archivos conectados:*
    [main.py](../main.py) (`_schedule_dark_references`, `_execute_measurement_block`, `SampleTestPage`, `ScheduleTestingPage`),
    [backend.py](../gelp/hardware/spectrometers/backend.py) (`save_dark_reference_frame`, `save_live_spectrum_frame`),
    [schedule_sequences.json](../schedule_sequences.json),
    [portal/remote_schedule/schema.py](../portal/remote_schedule/schema.py) y
    [config.json](../config.json).
- [ ] **Subida paralela a BigQuery, configuraciones en Firestore y verificación SHA-256 para 4 bandas.**
  Comprobar que cada banda genera su propio `configuration_id` con su rango
  espectral, que la subida en segundo plano soporta 4× el caudal de espectros
  sin pérdidas ni colisiones de `measurement_id` y que la verificación SHA-256
  y la recuperación (`schedule_recovery`) validan las 4 bandas correctamente.
  - *Archivos conectados:*
    [device_configuration.py](../gelp/cloud/firestore/device_configuration.py),
    [measurements.py](../gelp/cloud/bigquery/measurements.py),
    [background_upload.py](../gelp/workflows/background_upload.py),
    [sequence_reconciliation.py](../gelp/cloud/bigquery/sequence_reconciliation.py) y
    [schedule_recovery.py](../gelp/workflows/schedule_recovery.py).
- [ ] **Visualización y análisis multi-banda en el portal web y documentación.**
  Verificar que **Overview**, **Spectrum Analysis**, **Position Scan**,
  **Calibrations**, **Experimental** y **Tunning** filtran y seleccionan la
  banda correcta según la línea analítica del elemento (p. ej. Cd `228.8 nm` en
  `200-300`, Cu `324.7 nm` en `300-400`, Mn `403.1 nm` en `400-500`, Li/Na en
  `500-600`) sin mezclar espectros de bandas distintas, y documentar el modo
  multi-espectrómetro.
  - *Archivos conectados:*
    [portal/measurements/elements.py](../portal/measurements/elements.py),
    [portal/measurements/spectra.py](../portal/measurements/spectra.py),
    [portal/devices/routes.py](../portal/devices/routes.py),
    [portal/position_scan/routes.py](../portal/position_scan/routes.py),
    [portal/calibrations/routes.py](../portal/calibrations/routes.py),
    [portal/experimental/routes.py](../portal/experimental/routes.py),
    [portal/tuning/routes.py](../portal/tuning/routes.py),
    [UI_GUIDE.md](instrument/UI_GUIDE.md) y
    [PORTAL_GUIDE.md](portal/GUIDE.md).

---

## 3. Prueba de mezclado en línea para generar el blanco

- [ ] **Calibración gravimétrica de caudales reales y relación de mezcla.**
  Medir físicamente el caudal real entregado por los canales implicados en la
  mezcla (L1 con `Tube ID 229` y la línea de aporte con `Tube ID 185`) bajo la
  contrapresión real de las secciones con *glass beads* (`L1-T3`, `S-T1`) y las
  restricciones de `0,76 mm`, confirmando que la proporción de mezcla alcanza la
  composición objetivo del blanco (p. ej. `1 % v/v HNO_3`) de forma repetible.
  - *Archivos conectados:*
    [labmate4_controller.py](../gelp/hardware/pumps/labmate4_controller.py),
    [individual_valve_controller.py](../gelp/hardware/valves/individual_valve_controller.py),
    [config.json](../config.json) (`Peristaltic_Pump.channels`, `line_assignation`, `compositions`),
    [main.py](../main.py) (pestaña Manual y `_transition_pump_channels`) y
    [SISTEMA_HIDRAULICO.md](instrument/HYDRAULICS.md).
- [ ] **Evaluación experimental de homogeneización, ruido de fondo y lavado en plasma.**
  Comparar mediante `Sample Test` y `TUNNING` la estabilidad del fondo, la
  desviación estándar del blanco (ruido para SNR) y el tiempo de estabilización
  entre el blanco mezclado en línea y un blanco premezclado de referencia,
  comprobando también si la unión Y + `S-T3`/`S-T4` requiere tramo adicional de
  mezcla sin ensanchar en exceso los pulsos de calibración.
  - *Archivos conectados:*
    [main.py](../main.py) (`SampleTestPage`, `ScheduleTestingPage`, `_execute_measurement_block`),
    [portal/tuning/analysis.py](../portal/tuning/analysis.py),
    [portal/tuning/routes.py](../portal/tuning/routes.py) y
    [portal/calibrations/analysis.py](../portal/calibrations/analysis.py).
- [ ] **Adaptar secuencias, recuperación y metadatos de composición/clasificación.**
  Actualizar los bloques de blanco y lavado con los caudales de mezclado
  validados, verificar que la composición resultante del blanco queda registrada
  en Firestore (`device_configuration`) y confirmar que la clasificación de
  blanco/patrón/muestra en el portal sigue siendo exacta con los nuevos caudales.
  - *Archivos conectados:*
    [schedule_sequences.json](../schedule_sequences.json),
    [schedule_sequences.xlsx](../schedule_sequences.xlsx),
    [saved_sequences.py](../gelp/cloud/firestore/saved_sequences.py),
    [device_configuration.py](../gelp/cloud/firestore/device_configuration.py),
    [calibration_continuation.py](../gelp/workflows/calibration_continuation.py),
    [portal/position_scan/analysis.py](../portal/position_scan/analysis.py) (`classify_configuration`, `build_fine_xy_scan_blocks`),
    [portal/calibrations/analysis.py](../portal/calibrations/analysis.py),
    [portal/experimental/quantification.py](../portal/experimental/quantification.py) y
    [portal/tuning/routes.py](../portal/tuning/routes.py) (`_config_role`).
- [ ] **Documentar resultados y parámetros finales del mezclado de blanco.**
  Reflejar los caudales confirmados, la relación de dilución, los tiempos de
  estabilización/lavado y cualquier cambio físico de tubería en la documentación
  hidráulica y en el PDF de referencia.
  - *Archivos conectados:*
    [SISTEMA_HIDRAULICO.md](instrument/HYDRAULICS.md),
    [Solution_provider_16_12_2026.tex](references/hydraulics/Solution_provider_16_12_2026.tex),
    [Solution_provider_16_12_2026.pdf](references/hydraulics/Solution_provider_16_12_2026.pdf),
    [UI_GUIDE.md](instrument/UI_GUIDE.md) y
    [PORTAL_GUIDE.md](portal/GUIDE.md).

---

## 4. Encendido y apagado del plasma controlado remotamente

*Al incorporar el control electrónico/remoto del plasma, las secuencias y el flujo de seguridad deberán adaptarse a ello **sin eliminar** los servicios actuales de confirmación manual (`plasma_prompt_bridge`, `confirm_operator_action`, flujo `waiting_prompt` del portal), manteniéndolos operativos mediante configuración por si se necesitan en otra versión del equipo o en modo manual.*

- [ ] **Integración hardware, controlador de plasma y selector de modo (`manual` / `remote`).**
  Implementar el controlador hardware dedicado para la fuente de plasma (encendido, apagado, lectura/confirmación real de estado e interbloqueo de seguridad, más modo simulación) y añadir una opción de configuración (p. ej. `plasma_control_mode: "manual" | "remote"`) que permita conmutar entre confirmación manual asistida y control automático sin borrar el flujo existente.
  - *Archivos conectados:*
    [config.json](../config.json),
    [main.py](../main.py) (inicialización de backends, `peripheral_state` y pestaña Manual),
    [components.py](../gelp/ui/components.py),
    [SETUP.md](instrument/SETUP.md) y
    [ARCHITECTURE.md](portal/CLOUD_DATA.md).
- [ ] **Adaptar los puntos de encendido/apagado en `Schedule Testing` y `Sample Test` preservando los servicios actuales.**
  Conectar `_confirm_schedule_discharge_on`, `_confirm_discharge_before_pump_stop`, `_abort_sequence` y el flujo de `dark` en `Sample Test` para que, en modo `remote`, accionen y confirmen el estado del plasma automáticamente (con timeout e interbloqueo: nunca parar bombas ni mover ejes en recuperación sin confirmar plasma apagado), manteniendo intactos `confirm_operator_action`, `plasma_prompt_bridge` y el mecanismo `waiting_prompt` del portal para modo `manual`.
  - *Archivos conectados:*
    [main.py](../main.py) (`confirm_operator_action`, `_confirm_schedule_discharge_on`, `_confirm_discharge_before_pump_stop`, `_abort_sequence`, `_restore_schedule_position`),
    [components.py](../gelp/ui/components.py),
    [plasma_prompt_bridge.py](../bridge/plasma_prompt_bridge.py),
    [remote_schedule_bridge.py](../bridge/remote_schedule_bridge.py) e
    [interfaz_adapter.py](../bridge/interfaz_adapter.py).
- [ ] **Adaptar secuencias, esquema de bloques, barra de progreso y generador `FINE_XY_SCAN`.**
  Revisar `XY_SCAN`, `XYZ_SCAN`, `FINE_XY_SCAN`, `TUNNING`, `SAMPLE_CHRONOGRAM` y `CALIBRATION_CHRONOGRAM` para integrar el encendido/apagado automático de forma retrocompatible (p. ej. mediante bloques explícitos o ganchos de transición tras cebado/`dark` y antes de parada de bombas), verificando el solapamiento con el cebado inicial (`_initial_prime_boundary`) y el cálculo de progreso (`ScheduleProgress`).
  - *Archivos conectados:*
    [schedule_sequences.json](../schedule_sequences.json),
    [schedule_sequences.xlsx](../schedule_sequences.xlsx),
    [schedule_blocks.xlsx](../schedule_blocks.xlsx),
    [saved_sequences.py](../gelp/cloud/firestore/saved_sequences.py),
    [portal/remote_schedule/schema.py](../portal/remote_schedule/schema.py),
    [portal/position_scan/analysis.py](../portal/position_scan/analysis.py) (`build_fine_xy_scan_blocks`) y
    [schedule_progress.py](../gelp/workflows/schedule_progress.py).
- [ ] **Recuperación ante fallos, telemetría y controles en el portal web.**
  Asegurar que `schedule_recovery`, `cloud_resume` y `calibration_continuation` apaguen y confirmen el plasma antes de cualquier movimiento de ejes o lavado de recuperación; registrar el modo y estado del plasma en Firestore (`device_configuration`) y exponer el estado/control en el portal (**Schedule Testing** y **Overview**) conservando la interfaz de confirmación manual para dispositivos en modo `manual`.
  - *Archivos conectados:*
    [schedule_recovery.py](../gelp/workflows/schedule_recovery.py),
    [cloud_resume.py](../gelp/workflows/cloud_resume.py),
    [calibration_continuation.py](../gelp/workflows/calibration_continuation.py),
    [device_configuration.py](../gelp/cloud/firestore/device_configuration.py),
    [portal/remote_schedule/routes.py](../portal/remote_schedule/routes.py),
    [portal/remote_schedule/store.py](../portal/remote_schedule/store.py),
    [portal/remote_schedule/static/panel.js](../portal/remote_schedule/static/panel.js) y
    [portal/devices/routes.py](../portal/devices/routes.py).
- [ ] **Mitigar interferencias sobre periféricos cuando la descarga se vuelve inestable.**
  Resolver el problema de que una descarga inestable (picos EMI/ruido eléctrico,
  microcortes o arcos) afecte a los periféricos conectados (espectrómetro USB,
  bomba peristáltica, válvulas/MPV y posicionador Duet): revisar aislamiento
  galvánico, puesta a tierra, ferritas/apantallamiento y protecciones en
  hardware, así como la detección de inestabilidad o pérdida de comunicación y
  el apagado seguro/recuperación sin bloqueos en software.
  - *Archivos conectados:*
    [backend.py](../gelp/hardware/spectrometers/backend.py),
    [labmate4_controller.py](../gelp/hardware/pumps/labmate4_controller.py),
    [duet_backend.py](../gelp/hardware/positioning/duet_backend.py),
    [mpv_controller.py](../gelp/hardware/valves/mpv_controller.py),
    [individual_valve_controller.py](../gelp/hardware/valves/individual_valve_controller.py) y
    [main.py](../main.py) (`_abort_sequence`, `_try_reconnect`, `_execute_measurement_block`).
- [ ] **Pruebas de seguridad (modo `remote` y modo `manual` heredado) y documentación.**
  Añadir pruebas unitarias que validen encendido/apagado remoto, fallos de confirmación con interbloqueo de bombas y cero regresiones en los servicios manuales (`plasma_prompt_bridge` / `waiting_prompt`), y actualizar las guías de operación y recuperación.
  - *Archivos conectados:*
    [test_remote_bridge.py](../tests/test_remote_bridge.py),
    [test_remote_schedule.py](../tests/test_remote_schedule.py),
    [test_ui_positioning.py](../tests/test_ui_positioning.py),
    [OPERATIONS.md](instrument/OPERATIONS.md),
    [SCHEDULE_RECOVERY.md](instrument/RECOVERY.md),
    [UI_GUIDE.md](instrument/UI_GUIDE.md),
    [PORTAL_GUIDE.md](portal/GUIDE.md) y
    [README_INTEGRACION_INTERFAZ.md](instrument/REMOTE_BRIDGE.md).
