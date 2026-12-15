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
- **Respaldo temporal**: `gelp_lab.measurements_flat_backup_20261214` (respaldo de la tabla plana hasta verificar las próximas subidas reales desde la máquina).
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
- **Estado de las colecciones raíz antiguas y trigger legacy**: se conservan intactos como respaldo temporal hasta redesplegar Cloud Run y verificar la primera prueba real desde la máquina.

---

## 3. Portal Web (`lab-portal`), Caché en Servidor y Contenedor

- **Caché en servidor (`portal/cloud/cache.py`)**:
  - `FIRESTORE_CONFIG_CACHE` (`TTLCache`, TTL 45s, máx. 64 entradas, thread-safe): integrado en `portal/devices/routes.py` (`_configuration_snapshots`).
  - `VERIFIED_SPECTRA_CACHE` (`BoundedByteCache`, techo estricto 24 MiB, máx. 32 entradas, arrays NumPy `write=False`): compartido entre `portal/calibrations/routes.py` y `portal/experimental/routes.py` mediante `verified_spectra_cache_key(...)`.
- **Compresión y cabeceras HTTP (`app.py`)**: compresión `gzip` con stdlib para respuestas JSON/texto y cabeceras `Cache-Control` en estáticos.
- **Control remoto, doble barra de progreso y secuencias sincronizadas (`portal/remote_schedule/`)**:
  - Botón siempre visible en la barra lateral izquierda (**Connected / Disconnected from Remote**) sincronizado con `devices/{device_id}.remote_control` (el equipo portátil arranca siempre desconectado al iniciar en local).
  - Doble barra de progreso en `Command Stream`: ejecución hardware + subida/verificación paralela en la nube con estados codificados por color y mensajes descriptivos (`uploading`, `degraded`, `verifying`, `verified`).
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
