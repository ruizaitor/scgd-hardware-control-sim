# Arquitectura de Datos en Google Cloud (`gelp-dev` / `GELP_v0`)

Este documento registra los cambios aplicados en la arquitectura de **BigQuery**, **Firestore**, **Cloud Run** y **Artifact Registry** en el proyecto `gelp-dev` (región `europe-west1`), así como su integración con el código local del equipo portátil (`gelp/`, `bridge/`) y el portal web (`portal/`).

---

## 1. BigQuery (`gelp_lab.measurements`) — Esquema Anidado v2 (1 fila por espectro) + Clustering

### Qué se cambió exactamente (Opción B)
- **Esquema anidado (1 fila = 1 espectro completo)**: la tabla activa `gelp-dev.gelp_lab.measurements` fue migrada sin pérdida de 37,096,512 filas planas a **18,115 filas anidadas** (paridad exacta: `37,096,512` puntos totales, `0` desajustes):
  - `configuration_id` (`STRING`, `NULLABLE`/`REQUIRED`)
  - `timestamp` (`INTEGER`, `NULLABLE`/`REQUIRED`, epoch ms)
  - `captured_at` (`TIMESTAMP`, `NULLABLE`/`REQUIRED`, preparado para particionado mensual futuro cuando supere 50 GB)
  - `wavelengths` (`FLOAT64`, `REPEATED`, ordenadas ascendentemente)
  - `intensities` (`FLOAT64`, `REPEATED`, paralelas a `wavelengths`)
  - **`CLUSTER BY configuration_id, timestamp`**
- **Resultados medidos en vivo (`gelp-dev`)**:
  - Filas: **37,096,512 → 18,115** (**2,048× menos filas**).
  - Tamaño lógico: **3,022.55 MB → 567.39 MB** (**−81.2%**).
  - Bytes facturados en consulta real (`--nouse_cache`, 1 `configuration_id`): **3,023 MB** (original sin clustering) → **345 MB** (plano con clustering) → **275 MB** (anidado v2, **eliminando por completo `GROUP BY`, `ARRAY_AGG` y funciones ventana `OVER(...)`** en el portal).
- **Por qué aún no particionado**: con 567 MB totales, particionar por día/mes crearía particiones diminutas (<10 GB/partición = *Small-Partition Anti-Pattern*). Cuando crezca >50 GB bastará con añadir `PARTITION BY TIMESTAMP_TRUNC(captured_at, MONTH)`.
- **Respaldo temporal eliminado:** la tabla temporal `gelp_lab.measurements_flat_backup_20261214` fue eliminada tras validar las subidas en el esquema anidado v2.
- **Tabla clusterizada de manifiestos (`gelp_lab.sequence_manifest`)**:
  - Creada en `gelp-dev.gelp_lab.sequence_manifest` con esquema `(sequence_run_id STRING, device_id STRING, configuration_id STRING, timestamp INT64, frame_index INT64, segment_attempt INT64, stage_index INT64)` y **`CLUSTER BY sequence_run_id, configuration_id, timestamp`**.
  - Sustituye al antiguo array `verified_acquisitions` incrustado en Firestore (que podía acercarse al límite de 1 MiB/documento) y al envío de miles de `STRUCT` por red (`@accepted`).
  - Todas las rutas del portal (`calibrations`, `experimental`, `position_scan`, `devices`, `spectral_blocks`, `tuning`) consultan los espectros mediante `INNER JOIN` / `EXISTS` directo en BigQuery sobre `sequence_manifest`.
  - El equipo portátil (`gelp/cloud/bigquery/sequence_reconciliation.py`) escribe automáticamente el manifiesto en BigQuery tras la verificación SHA-256 y guarda en Firestore únicamente `manifest_location = "bigquery"` y `acquisition_count`.
- **Código sincronizado máquina + portal**:
  - Máquina: `gelp/cloud/bigquery/measurements.py` (`INSERT_CHUNK_SIZE = 200` espectros/petición, 1 fila por espectro, validación de esquema tolerante a `NULLABLE`/`REQUIRED` en columnas escalares), `gelp/cloud/bigquery/row_attempts.py` (`split_row_id` compatible con `measurement_id` sin `:0`), `gelp/workflows/background_upload.py` (subida en paralelo con respaldo local y contadores en vivo para la doble barra de progreso) y `gelp/cloud/bigquery/sequence_reconciliation.py` (verificación SHA-256 directa sobre `measurements` en lotes `VERIFY_BATCH_MAX_SPECTRA = 128` para **todas** las secuencias, incluidas las personalizadas).
  - Portal: `portal/measurements/spectra.py` (`extract_spectrum_band` con búsqueda binaria NumPy `np.searchsorted`) y lecturas directas sin `GROUP BY`/`ARRAY_AGG` en `devices`, `calibrations`, `experimental`, `position_scan`, `spectral_blocks` y `tuning`.

---

## 2. Firestore — Nueva Arquitectura Jerárquica v2 (`devices/{device_id}/...`)

### Problema que se resolvió
Anteriormente existían 7 colecciones raíz planas desconectadas:
- `devices` contenía solo `gelp_v0` y `gelp_v1` con `{'owner': 'Uniovi'}` sin relación con los datos reales.
- El resto de colecciones (`device_configuration`, `analysis_sequences`, `calibration_adjustments`, `calibration_references`, `calibration_recovery_requests`, `tuning_wasted`) colgaban de la raíz usando el serial hardware `raspi-100000007c34d5e0`.
- `device_configuration` mezclaba 338 snapshots de configuración con 1 documento `optimal_positions`.

### Estructura actual migrada en `gelp-dev`
Todo cuelga del documento del sistema portátil en `devices/{device_id}`:

```text
devices/
├── gelp_v0                                # Sistema portátil activo
│   ├── owner: "Uniovi"
│   ├── display_name: "GELP_V0"
│   ├── hardware_id: "raspi-100000007c34d5e0"
│   ├── status: "active"
│   ├── schema_version: 2
│   ├── active_calibration_reference: { sequence_run_id, sequence_doc_id, updated_at, updated_at_ms }
│   ├── optimal_positions: { Cu: [...], General: [...], ... }
│   ├── remote_control: { enabled, updated_at_ms, updated_by, source }
│   ├── live: { online, state, last_heartbeat_ms, active_command_id, hardware_id }
│   ├── configurations/{configuration_id}  # 338 docs — clave foránea hacia BigQuery measurements.configuration_id
│   ├── sequences/{sequence_hash}          # 14 docs — unifica analysis_sequences + adjustments + wasted
│   ├── recovery_requests/{request_id}     # 3 docs — enlaza vía sequence_doc_id (Eventarc calibration-recovery-v2)
│   ├── saved_sequences/{seq_id}           # 7 docs — sincronización bidireccional Portal ↔ Portátil (schedule_sequences.json/.xlsx)
│   └── commands/{command_id}              # Cola en tiempo real (on_snapshot gRPC)
└── gelp_v1                                # Plantilla reservada para futuro segundo sistema
    ├── owner: "Uniovi"
    ├── display_name: "GELP_V1"
    ├── hardware_id: null
    ├── status: "reserved"
    └── schema_version: 2
```

### Herramientas y módulos creados
- **Script de migración idempotente sin pérdida**: `tools/migrate_firestore_to_devices.py` (soporta `--dry-run`).
- **Helpers de esquema unificado**:
  - Equipo portátil: `gelp/cloud/firestore/schema.py`, `gelp/cloud/firestore/saved_sequences.py` y `gelp/cloud/firestore/optimal_positions.py`.
  - Portal web: `portal/cloud/firestore_schema.py` (incluye `resolve_device_id` y `resolve_device_context` para resolver tanto `gelp_v0` como `raspi-100000007c34d5e0`).
- **Migración completa a v2**:
  - Todas las lecturas y escrituras del portal (`devices`, `calibrations`, `experimental`, `tuning`, `position_scan`, `spectral_blocks`, `remote_schedule`, `recovery`) operan ya sobre `devices/{device_id}/...`.
  - La máquina portátil escribe en v2 (`configurations`, `sequences`, `recovery_requests`, `saved_sequences`, `remote_control`, `live`) y lee `optimal_positions` directamente desde `devices/{device_id}`.
  - Eventarc: creado el trigger `calibration-recovery-v2` en `gelp-dev` (`europe-west1`) apuntando a `devices/{device_id}/recovery_requests/{request_id}`.
- **Limpieza legacy y políticas de escalabilidad aplicadas**:
  - Eliminadas las 6 colecciones raíz legacy v1 (`device_configuration`, `analysis_sequences`, `calibration_adjustments`, `calibration_references`, `calibration_recovery_requests`, `tuning_wasted`), el trigger Eventarc legacy `calibration-recovery` (v1) y los 2 triggers obsoletos de Cloud Build (`Data-Retrieval-BQ`, `Data-Ingestion-BigQuery`).
  - Colección de cola renombrada de `remote_schedule_commands` a `schedule_sequences`.
  - Habilitadas **políticas TTL nativas de Firestore** sobre `schedule_sequences.expire_at` (+90 días) y `recovery_requests.expire_at` (+60 días).
  - Consultas sobre `devices/{device_id}/configurations` acotadas por rango de `timestamp` o `.order_by("timestamp", DESC).limit(1)` para evitar escaneos completos al crecer el histórico.
  - Subcolección `devices/{device_id}/sequences/{hash}/pulse_summaries/{line_id}` para servir los puntos de **Overview** en 0-BigQuery (se actualiza automáticamente al guardar calibrados y cuantificaciones).

---

## 3. Portal Web (`lab-portal`), Caché en Servidor y Contenedor

- **Caché en servidor (`portal/cloud/cache.py`)**:
  - `FIRESTORE_CONFIG_CACHE` (`TTLCache`, TTL 45s, máx. 64 entradas, thread-safe): integrado en `portal/devices/routes.py` (`_configuration_snapshots`).
  - `VERIFIED_SPECTRA_CACHE` (`BoundedByteCache`, techo estricto 24 MiB, máx. 32 entradas, arrays NumPy `write=False`): compartido entre `portal/calibrations/routes.py` y `portal/experimental/routes.py` mediante `verified_spectra_cache_key(...)`.
- **Compresión y cabeceras HTTP (`app.py`)**: compresión `gzip` con stdlib para respuestas JSON/texto (excluyendo explícitamente respuestas en streaming / `text/event-stream` para no bloquear los eventos SSE de control remoto) y cabeceras `Cache-Control` en estáticos.
- **Control remoto, doble barra de progreso y secuencias sincronizadas (`portal/remote_schedule/`)**:
  - Botón siempre visible en la barra lateral izquierda (**Connected / Disconnected from Remote**) sincronizado con `devices/{device_id}.remote_control` (el equipo portátil arranca siempre desconectado al iniciar en local).
  - `Command Stream` muestra dos barras de progreso para la ejecución de hardware
    y para la subida y verificación en BigQuery, con estados codificados por color
    (`uploading`, `degraded`, `verifying`, `verified`). El agente publica el estado
    cada **15 s** y al aceptar la confirmación de encendido del plasma o empezar
    o completar una reconexión USB del espectrómetro. Publica el progreso en
    `schedule_sequences/{command_id}/sequence_state/live` y en el comando
    para el stream SSE. Los avisos de plasma se publican al emitirse. El agente
    borra el estado efímero al finalizar la secuencia.
  - `Schedule Builder`: selector principal de secuencias guardadas (`devices/{device_id}/saved_sequences`) + editor **Sequence Blocks** plegado por defecto bajo **Create a personalized sequence** con guardado directo a nube y sincronización en vivo con el portátil.
- **Alineación Cloud Run ↔ Gunicorn**:
  - `Dockerfile`: `gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 8 --timeout 180 app:app`.
  - `cloudbuild.yaml`: fijados `--cpu 1`, `--memory 512Mi`, `--concurrency 16`, `--min-instances 0`, `--max-instances 10`.
- **Artifact Registry**: política `keep-latest-5` (`--no-dry-run`) en `cloud-run` y `gcf-artifacts`.
- **Limpieza Cloud Functions Gen 2**: eliminadas `spectrometer-ingestion` y `spectrometer-retrieval` (sin uso desde sep 2026).
- **Seguridad IAM aplicada**:
  - `lab-portal-sa@gelp-dev.iam.gserviceaccount.com`: cuenta de ejecución de Cloud Run (`roles/bigquery.jobUser`, `roles/bigquery.dataEditor` condicional en `gelp_lab`, `roles/datastore.user`, `roles/secretmanager.secretAccessor` en los 3 secretos del portal y `roles/iam.serviceAccountTokenCreator` para suplantar `lab-portal-viewer`).
  - `lab-portal-viewer@gelp-dev.iam.gserviceaccount.com`: cuenta de solo lectura usada en modo *fail-closed* para invitados y peticiones no-admin (`roles/bigquery.jobUser`, `roles/bigquery.dataViewer` condicional en `gelp_lab`, `roles/datastore.viewer`).
  - `firebase-adminsdk-fbsvc@gelp-dev.iam.gserviceaccount.com` (Cloud Build + equipo portátil): recortada eliminando `secretmanager.admin`, `cloudfunctions.developer` y `bigquery.admin` (sustituido por `bigquery.jobUser` + `bigquery.dataEditor` condicional en `gelp_lab`); conserva `iam.serviceAccountUser`, `run.admin`, `artifactregistry.writer`, `logging.logWriter` y `firebaserules.admin` para desplegar el portal y `firestore.rules` desde `cloudbuild.yaml`.

---

# Architecture

[Home](../README.md) · [UI](../instrument/UI_GUIDE.md) · [Portal](GUIDE.md) ·
[Cloud Data v2](CLOUD_DATA.md) · [Firestore](CLOUD_DATA.md) · [BigQuery](CLOUD_DATA.md)

## End-to-end data flow

```mermaid
flowchart LR
    Operator --> UI[Desktop interface]
    UI --> Hardware[Fluidics, XYZ and spectrometers]
    Hardware --> UI
    UI --> Local[Local spectra and recovery evidence]
    UI --> FS[Firestore: configurations and run metadata]
    UI --> BQ[BigQuery: spectral measurements]
    Browser[Portal user] --> Portal[Flask portal on Cloud Run]
    Portal --> FS
    Portal --> BQ
    Browser -. browser-local area and spectral-block cache .-> Cache[Bounded disposable cache]
    FS -. recovery request .-> Worker[Private calibration recovery worker]
    Worker --> BQ
    Worker --> FS
    FS -. result notification .-> UI
    BQ -. recovery result .-> UI
```

The desktop writes spectral data to BigQuery and configuration/run metadata to
Firestore. The portal reads both and connects them by configuration and run
identity; it does not receive spectra directly from the UI. Overview and
calibration views may retain bounded copies of retrieved spectra and derived
areas in the user's browser, but that cache is not authoritative and is not
shared between Cloud Run instances. The private
recovery worker is a separate Cloud Run service. For remote scheduling, the portal writes the device queue to Firestore.
When remote control is enabled, the portable agent claims the next command
and passes it to the desktop Schedule Testing executor. Diagrams for each component are in the
linked guides above.

The spectral-block routes use a signed, session-bound continuation cursor so a
large execution can be read incrementally. The server validates the registry
revision and acquisition identities on every page, while the browser cache
evicts disposable blocks under its byte budget. Cloud data, local acquisition
files and verification digests remain the authoritative sources.

## Repository layout

`main.py` remains the application entry point at the repository root. It owns
the Tkinter application, shared peripheral state, Excel schedule loading, and
schedule orchestration. Supporting code is grouped by responsibility:

```text
main.py                       desktop application entry point
gelp/
  ui/                         reusable Tkinter controls and styles
  workflows/                  Schedule recovery and workflow helpers
  hardware/
    pumps/                    LabMate controller
    valves/                   individual-valve and MPV controllers
    positioning/              Duet XYZ positioning backend
    spectrometers/            StellarNet backend and Python 3.9 workers
  cloud/
    firestore/                configuration, positions, and run identity
    bigquery/                  measurement ingestion
tests/                        application and backend tests
tools/                        offline maintenance utilities
legacy/                       standalone sequences and retired UI prototypes
data/
  spectra/                    captured spectrum CSV files
  dark_references/            raw dark-reference workbooks
docs/                         operator, development, and hardware documents
```

`config.json`, `schedule_sequences.json`, both Schedule workbooks (`schedule_blocks.xlsx`, `schedule_sequences.xlsx`), local credentials, and `.schedule_runs/`
remain at the repository root. `legacy/` scripts are retained for reference;
the normal operator workflow starts in `main.py`.

## Application lifecycle

`App` initializes GPIO valve outputs, creates the shared peripheral-state
dictionary, constructs one `PositioningBackend`, and opens on Settings. Pages
are created lazily and retained while the operator changes tabs. Retaining
pages keeps live workers and their state available across navigation.

The tabs are Manual, Sample Test, Schedule Testing, and Settings. TUNNING is a
sequence available in Schedule Testing.
They share `App.peripheral_state`; this is an in-process view of commanded
state, not an authoritative hardware telemetry store.

## Hardware boundaries

- `gelp/hardware/pumps/labmate4_controller.py` owns LabMate Modbus operations
  and USB rediscovery.
- `gelp/hardware/valves/individual_valve_controller.py` maps logical valves to
  GPIO, while `mpv_controller.py` drives the six-position valve through Duet
  and checks its encoder.
- `gelp/hardware/positioning/duet_backend.py` sends serialized G-code commands
  for XYZ movement and readback.
- `gelp/hardware/spectrometers/backend.py` launches the short-lived and live
  Python 3.9 workers. `stellar_spectrometer.py` handles the native driver and
  dark-reference files. The native driver binaries are kept beside the
  spectrometer package under `driver_libs/`.

Captured spectra are stored under `data/spectra/`; matching dark references
are stored under `data/dark_references/`. These paths can be overridden for
spectra through `Spectrometer.output_directory` in `config.json`.

## Cloud and workflow boundaries

`gelp/cloud/firestore/` owns device configuration, optimal-position lookup,
and sequence-run identifiers. `gelp/cloud/bigquery/` writes measurement
batches. `gelp/workflows/schedule_recovery.py` stores and validates local
recovery snapshots. Recovery details and operational limits are documented in
[`SCHEDULE_RECOVERY.md`](../instrument/RECOVERY.md).

## Schedule model

`schedule_blocks.xlsx` is the reusable block library.
`schedule_sequences.xlsx` adds sequence names and step order. The UI can also
save the active sequence in `config.json`. A chronogram has a frame-counted
hydraulic plan; its routes and MPV/V3 states are validated before acquisition.

Schedule execution runs in a background thread, keeping Tk responsive while
the sequence waits for hardware results. Route changes retain confirmation
barriers where order affects the fluid path: stop the outgoing pump, close V3
when required, confirm the MPV, then start the incoming pump. The calibration
L1 flow change follows the confirmed L4 start and updates the active flow
register without stopping and reconfiguring L1. Pump Modbus operations and MPV
movement also have bounded driver-level retries; an unconfirmed MPV position
stops the pump lines. Independent hardware commands may only be dispatched
together when their effects do not violate these route dependencies.

## Data and side effects

- `main.py` writes daily application logs under `docs/logs/` and keeps the
  seven newest matching logs.
- Spectrum CSV files and dark references are stored under `data/` as described
  above.
- Live spectra are written to BigQuery in timed batches. Scheduled acquisition
  creates one session and retains the same run identity through USB recovery.
- Schedule recovery stores progress, verified XYZ checkpoints, and copied dark
  references under `.schedule_runs/`.

---

# Firestore data and services

[Home](../README.md) · [Architecture](CLOUD_DATA.md) ·
[BigQuery](CLOUD_DATA.md) · [Portal guide](GUIDE.md)

Firestore stores device and execution metadata used by the desktop and portal.
Spectral points are stored in BigQuery; `configuration_id` links a measurement
to the corresponding configuration. A sequence execution also carries a
`sequence_run_id` so configurations and results are not mixed between runs.

```mermaid
flowchart LR
    UI[Desktop acquisition] --> Dev[devices/gelp_v0]
    Dev --> Config[configurations]
    Dev --> Runs[sequences]
    Dev --> Requests[recovery_requests]
    Dev --> Saved[saved_sequences]
    Dev --> Cmds[commands]
    Requests -->|Eventarc v2| Worker[Private recovery worker]
    Worker --> Requests
    Portal[Portal] --> Dev
    Config -. configuration_id .-> BQ[BigQuery measurements v2]
```

## Implemented responsibilities (Schema v2 — rooted at `devices/{device_id}`)

All device-scoped state lives under `devices/{device_id}` (e.g., `devices/gelp_v0`,
with `hardware_id` mapping legacy serial IDs transparently via
`portal/cloud/firestore_schema.py` and `gelp/cloud/firestore/schema.py`). See
[Cloud Data Architecture](CLOUD_DATA.md) for full details.

- `devices/{device_id}` root document stores `optimal_positions`,
  `active_calibration_reference`, `remote_control` (`enabled` toggle shared
  between portable UI and portal sidebar), and `live` heartbeat state.
- `devices/{device_id}/configurations/{configuration_id}` describes the device,
  spectrometer, pump/valve and position settings associated with measurements
  (cached in the portal via `FIRESTORE_CONFIG_CACHE`, 45s TTL).
- `devices/{device_id}/sequences/{sequence_hash}` records analysis runs,
  SHA-256 verification state (for all sequence types, including custom ones),
  calibration adjustments, and tuning wasted markers in a single document.
- `devices/{device_id}/recovery_requests/{request_id}` coordinates interrupted
  calibration recovery via Eventarc trigger `calibration-recovery-v2`; see
  [calibration recovery](../instrument/RECOVERY.md).
- `devices/{device_id}/saved_sequences/{seq_id}` keeps a live bidirectional copy
  of all saved Schedule Testing sequences synchronized between the portal
  Schedule Builder and local `schedule_sequences.json` / `schedule_sequences.xlsx`.
- `remote_device_agents/{device_id}` stores the portable agent heartbeat.
  `schedule_sequences/{command_id}` stores each queued execution, its
  status and plasma confirmation requests. While a command is running (including
  parallel BigQuery upload and SHA-256 verification), the portable agent creates
  an ephemeral subcollection `schedule_sequences/{command_id}/sequence_state`
  (document `live`), publishes hardware/upload/verification progress every 15
  seconds, and publishes additional progress updates when it accepts plasma-on
  confirmation or starts or completes a spectrometer USB reconnection. It
  mirrors plasma ON/OFF prompts when they are issued and deletes the ephemeral
  subcollection once the full sequence (including verification) finishes,
  aborts, or fails. When an administrator reorders the queue, the
  portal writes the preferred command IDs to
  `remote_device_agents/{device_id}/queue_order/schedule_sequences`.
  The agent reads that order when claiming the next pending command.
  See the [integration notes](../instrument/REMOTE_BRIDGE.md).

Configuration lookup and Firestore reads can incur costs. The portal's
browser refresh changes reduce some repeated lookups, but do not make all
reads disappear. Credentials and operational access are described in
[setup](../instrument/SETUP.md) and [authentication](DEPLOYMENT.md).

---

# BigQuery measurements and query costs

[Home](../README.md) · [Architecture](CLOUD_DATA.md) ·
[Firestore](CLOUD_DATA.md) · [Portal guide](GUIDE.md)

BigQuery stores the spectra written by the instrument in `gelp_lab.measurements`
using the **nested v2 schema** (1 row per complete spectrum):

- `configuration_id` (`STRING`), `timestamp` (`INT64`, epoch ms), `captured_at` (`TIMESTAMP`)
- `wavelengths` (`ARRAY<FLOAT64>`, ascending) and `intensities` (`ARRAY<FLOAT64>`)
- **`CLUSTER BY configuration_id, timestamp`**

Firestore (`devices/{device_id}/...`) supplies the associated configuration and
run metadata. Local CSV/backup files and recovery snapshots provide separate
evidence and are always preserved during parallel background upload and
reconciliation. See [Cloud Data Architecture](CLOUD_DATA.md) for
the full v2 specification and measured savings (−81.2% logical storage,
2,048× fewer rows, direct band extraction without `GROUP BY`/`ARRAY_AGG`).

```mermaid
flowchart LR
    Spectrometer --> UI[Desktop acquisition and upload queue]
    UI --> Local[Local spectra and recovery evidence]
    UI --> Measurements[measurements table]
    UI --> Verify[Reconciliation and verification]
    Measurements --> Verify
    Verify --> Registry[Firestore run registry]
    Measurements --> Portal[Portal queries and analysis]
    Registry --> Portal
    Measurements --> Worker[Private calibration recovery worker]
    Worker --> Results[calibration_recovery_results]
    Results --> UI
```

## Portal queries and refresh

Overview loads the latest measurement and chronograms for the selected device.
The implementation on the integrated branch keeps the small graphs in each
browser's memory, uses a two-hour window, merges a five-minute overlapping
increment when a new acquisition is found and groups compatible spectral bands
into one query. Every six hours it reconciles the complete window, and a
truncated increment triggers a rebuild. A measurement inserted more than five
minutes late can be absent until that reconciliation. The expanded dialog can
query a broader window. The cached entries are calculated areas and measurement identities, not full spectra.
Page reloads and filter changes invalidate cached data.
The browser still checks for a latest measurement, and other workspaces and
users issue their own queries.

## Migration to Nested v2 Schema (14 December 2026)

On 14 December 2026, `gelp_lab.measurements` in `gelp-dev` was migrated from
37,096,512 flat rows (3.02 GB logical, unclustered) to **18,115 nested rows**
(567.39 MB logical, clustered by `configuration_id, timestamp`) with 0 point
discrepancies. Both the portable instrument (`gelp/cloud/bigquery/measurements.py`,
`sequence_reconciliation.py`) and the web portal (`portal/measurements/spectra.py`
using NumPy `np.searchsorted`, plus shared `VERIFIED_SPECTRA_CACHE` across
Calibrations and Experimental) now read and write the nested v2 schema directly.
A temporary backup table (`gelp_lab.measurements_flat_backup_20261214`) is
retained until live instrument uploads are verified.

### Historical note (pre-migration baseline, 10 December 2026)

On 10 December 2026, read-only table metadata showed the legacy flat `gelp_lab.measurements`
had 3,169,368,960 logical bytes and no physical partitioning or clustering. A
BigQuery dry-run of the grouped query estimated a full-table scan. Therefore,
on that table a shorter time filter or `LIMIT` did not by itself guarantee
fewer billed bytes: the reliable improvement was fewer query jobs, subject to
BigQuery cache hits and actual billing.

The December report supplied on that date recorded 11.86 TiB of BigQuery
Analysis and €74.19 for that SKU, which motivated the migration to the nested
clustered v2 schema and server-side caching (`portal/cloud/cache.py`).

See [sequence recovery](../instrument/RECOVERY.md), [analysis registry review](../analysis/CHRONOGRAMS.md)
and [development](../analysis/DEVELOPMENT.md) for verification and maintenance details.

See the [query and upload review](CLOUD_DATA.md) for pagination, refresh and verification costs.
