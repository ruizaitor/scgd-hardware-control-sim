# Instrument UI guide

[Home](README.md) · [System architecture](docs/ARCHITECTURE.md) ·
[Operator runbook](docs/OPERATIONS.md)

The desktop application controls the instrument and records acquisitions. It
opens on **Settings**, with **Manual**, **Sample Test** and **Schedule Testing**
available from the left navigation column. The left sidebar also includes an
always-visible **Disconnected from Remote / Connected to Remote** toggle
(always starts **Disconnected** on local launch for multi-device safety and
syncs live with the portal via Firestore `devices/{device_id}.remote_control`).
The interface displays commanded state; check actual pump, valve and motor
response at the instrument. Follow the [operating checks](docs/OPERATIONS.md)
before moving hardware or starting discharge.

*Screenshot requested: the complete application window and navigation.*

```mermaid
flowchart LR
    Operator --> Pages[Settings / Manual / Sample Test / Schedule Testing]
    Pages --> State[Shared state and schedule runner]
    State --> Drivers[Pump, valves, XYZ and spectrometer drivers]
    Drivers --> Instrument[Physical instrument]
    State --> Local[Local spectra, darks and recovery snapshots]
    State --> Cloud[Firestore configuration and BigQuery uploads]
```

## Settings

Review the pump-channel tube IDs, directions and back angles, measurement
settings and output paths before operation. **Save** persists the selected
configuration; it does not measure the delivered flow or prove that a
controller has reached a physical state. The [setup guide](docs/SETUP.md)
describes configuration, credentials and the spectrometer worker.

*Screenshot requested: Settings with the channel and acquisition settings visible.*

## Manual

Use Manual to control individual valves, the multiposition valve, pump channels
and XYZ positioning for deliberate checks. Exact MPV positions and manual jogs
have different confirmation semantics; inspect the logs and the apparatus
before the next action. See the [operator runbook](docs/OPERATIONS.md) and
[hydraulic system](docs/SISTEMA_HIDRAULICO.md) for the current routes.

*Screenshot requested: Manual showing the pump, valve and position controls.*

## Sample Test

Select the spectrometer range and acquisition settings and start Live to inspect
the spectrum. Check the status: demo mode is simulated data, not a physical
measurement. A real acquisition can use a dark reference and sends spectrum
batches to BigQuery after its configuration is resolved in Firestore. The
[operator runbook](docs/OPERATIONS.md#live-sample-test) explains the upload and
retry behavior.

*Screenshot requested: Sample Test with a representative Live spectrum and status.*

## Schedule Testing

Load the block library and saved sequences (maintained in both
`schedule_sequences.json` and `schedule_sequences.xlsx` and synchronized
bidirectionally with Firestore `devices/{device_id}/saved_sequences`), select
or assemble a sequence, review its order and parameters, and start it while
monitoring the apparatus, progress and log. Spectra are uploaded in parallel
while preserving local backups and are verified via SHA-256 against BigQuery
(for all sequence types, including custom ones). **Resume Sequence** offers
recoverable runs; recovery depends on local evidence and, for relevant
chronograms, cloud verification. Stop and shutdown include operator discharge
confirmation when requested. See [schedule recovery](docs/SCHEDULE_RECOVERY.md)
and the [chronogram guide](docs/SAMPLE_CHRONOGRAM.md) for detailed behavior.

*Screenshot requested: Schedule Testing with its block list, sequence and progress/log.*

## Data and recovery

Local spectra, dark references and schedule snapshots support acquisition and
recovery. Firestore holds configurations and run metadata; BigQuery holds
spectral points. The portal uses both through their configuration identity.
A local snapshot alone does not prove that every spectrum is present in the
cloud. See the [Firestore](docs/FIRESTORE_GUIDE.md) and
[BigQuery](docs/BIGQUERY_GUIDE.md) guides.
