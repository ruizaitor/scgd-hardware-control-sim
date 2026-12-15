# Architecture

[Home](../README.md) · [UI](../UI_GUIDE.md) · [Portal](../PORTAL_GUIDE.md) ·
[Cloud Data v2](CLOUD_DATA_ARCHITECTURE.md) · [Firestore](FIRESTORE_GUIDE.md) · [BigQuery](BIGQUERY_GUIDE.md)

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
recovery worker is a separate Cloud Run service. The proposed remote schedule
bridge is not shown as an active hardware path because its integration with
the desktop has not been confirmed. Diagrams for each component are in the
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
[`SCHEDULE_RECOVERY.md`](SCHEDULE_RECOVERY.md).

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
