# Firestore data and services

[Home](../README.md) · [Architecture](ARCHITECTURE.md) ·
[BigQuery](BIGQUERY_GUIDE.md) · [Portal guide](../PORTAL_GUIDE.md)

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
[Cloud Data Architecture](CLOUD_DATA_ARCHITECTURE.md) for full details.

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
  [calibration recovery](CALIBRATION_RECOVERY.md).
- `devices/{device_id}/saved_sequences/{seq_id}` keeps a live bidirectional copy
  of all saved Schedule Testing sequences synchronized between the portal
  Schedule Builder and local `schedule_sequences.json` / `schedule_sequences.xlsx`.
- `devices/{device_id}/commands/{command_id}` and `remote_device_agents` /
  `remote_schedule_commands` power live remote execution and plasma safety
  prompts; see [integration notes](../bridge/README_INTEGRACION_INTERFAZ.md).

Configuration lookup and Firestore reads can incur costs. The portal's
browser refresh changes reduce some repeated lookups, but do not make all
reads disappear. Credentials and operational access are described in
[setup](SETUP.md) and [authentication](../AUTENTIFICACION.md).
