# Instrument UI guide

[Home](../../README.md) · [System architecture](../portal/CLOUD_DATA.md) ·
[Operator runbook](OPERATIONS.md)

The desktop application controls the instrument and records acquisitions. It
opens on **Settings**, with **Manual**, **Sample Test** and **Schedule Testing**
available from the left navigation column. The left sidebar also includes an
always-visible remote control toggle. It starts **Disconnected from Remote**
on local launch. Enabling it locally while the portal remains disabled displays
**Portable ON (Portal OFF)**. Remote control becomes **Connected to Remote**
when both the portable application and the portal enable it. The state is
synchronized through Firestore `devices/{device_id}.remote_control`.
The interface displays commanded state; check actual pump, valve and motor
response at the instrument. Follow the [operating checks](OPERATIONS.md)
before moving hardware or starting discharge.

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
controller has reached a physical state. The [setup guide](SETUP.md)
describes configuration, credentials and the spectrometer worker.

![Settings workspace showing peristaltic pump channels, line assignation, and compositions](../../PNG/UI_Settings.png)

## Manual

Use Manual to control individual valves, the multiposition valve, pump channels
and XYZ positioning for deliberate checks. Exact MPV positions and manual jogs
have different confirmation semantics; inspect the logs and the apparatus
before the next action. See the [operator runbook](OPERATIONS.md) and
[hydraulic system](HYDRAULICS.md) for the current routes.

![Manual workspace showing individual valves, MPV, pump channels, XYZ positioning, and spectrometers](../../PNG/UI_Manual.png)

## Sample Test

Select the spectrometer range and acquisition settings and start Live to inspect
the spectrum. Check the status: demo mode is simulated data, not a physical
measurement. A real acquisition can use a dark reference and sends spectrum
batches to BigQuery after its configuration is resolved in Firestore. The
[operator runbook](OPERATIONS.md#live-sample-test) explains the upload and
retry behavior.

![Sample Test workspace with spectrometer settings, positioning controls, and live spectrum panel](../../PNG/UI_Sample_Test.png)

## Schedule Testing

The [Solution Provider stage diagrams](../references/hydraulics/Solution_provider_16_12_2026.pdf)
explain the hydraulic logic of the sequence blocks for scans, the blank wash,
and sample and calibration chronograms. They show programmed pump flows, valve
positions and routes for each stage. The [2024 diagrams](../references/hydraulics/Solutionprovider_14-05-24.pdf)
record an earlier hydraulic configuration.

Use **Load Blocks Excel** to load the building blocks. Double-click or drag a
block into the sequence, or use **Add Selected**. Arrange blocks using **Move
Up**, **Move Down** and **Remove**, then inspect the selected block's details.
Name and save the sequence with **Save Sequence** before starting it.

Load the block library and saved sequences (maintained in both
`schedule_sequences.json` and `schedule_sequences.xlsx` and synchronized
bidirectionally with Firestore `devices/{device_id}/saved_sequences`), select
or assemble a sequence, review its order and parameters, and start it while
monitoring the apparatus, progress and log. Spectra are uploaded in parallel
while preserving local backups and are verified via SHA-256 against BigQuery
(for all sequence types, including custom ones). After the operator confirms
plasma ignition, the progress display shows **Plasma confirmed · preparing
acquisition** before the first spectrum arrives. **Resume Sequence** offers
recoverable runs; recovery depends on local evidence and, for relevant
chronograms, cloud verification. Stop and shutdown include operator discharge
confirmation when requested. See [schedule recovery](RECOVERY.md)
and the [chronogram guide](../analysis/CHRONOGRAMS.md) for detailed behavior.

![Schedule Testing workspace with building blocks, sequence editor, and execution controls](../../PNG/UI_Schedule_Testing.png)

## Data and recovery

Local spectra, dark references and schedule snapshots support acquisition and
recovery. Firestore holds configurations and run metadata; BigQuery holds
spectral points. The portal uses both through their configuration identity.
A local snapshot alone does not prove that every spectrum is present in the
cloud. See the [Firestore](../portal/CLOUD_DATA.md) and
[BigQuery](../portal/CLOUD_DATA.md) guides.
