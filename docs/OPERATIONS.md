# Operator runbook

This guide describes the current behavior of the software; it does not replace
the equipment manufacturers' safety instructions or the laboratory's operating
procedure.

## Before startup

1. Confirm the fluid path, reservoir levels, tubing size, valve plumbing, and a
   safe discharge route.
2. Confirm the positioning stage has clearance to home and move throughout X
   0–14 mm, Y 0–37 mm, and Z 0–18 mm.
3. Verify the emergency stop and power isolation are accessible.
4. Confirm the pump adapter is present at the configured serial path.
5. Confirm `192.168.10.2` is the intended Duet controller and is reachable.
6. If collecting spectra, connect the intended devices and confirm the output
   directory and ingestion destination.
7. Close any other program that controls the same serial, GPIO, Duet, or USB
   spectrometer resources.

## Launch

```bash
cd /home/gelp-raspi/Desktop/GELP_v0
python3 main.py
```

The UI opens on Settings. Review each pump channel's tube ID, back angle, and
direction. Tube ID is the diameter multiplied by 100 and is constrained to
13–317. Press **Save** only when the values are correct.

## Manual operation

Use Manual for deliberate, one-component-at-a-time checks:

- individual valves map directly to valves 1–5;
- the multi-position valve exposes exact positions 1–6 and 15-degree manual
  jogs;
- position moves use the four-channel encoder: a coarse move approaches the
  target, a fine seek detects the target window edge, and a calculated centre
  move is confirmed with repeated full-pattern reads;
- a failed alignment invalidates the remembered position, while a manual jog
  also invalidates it until the next exact position is confirmed;
- pump channels use their mechanical settings from `config.json`; and
- positioning calls automatically home the system if the backend is not marked
  homed.

The UI's state is the last commanded state. Visually verify physical response;
do not assume a highlighted control proves the mechanism moved.

## Live sample test

Sample Test starts a persistent spectrometer worker and updates the plot at no
more than two frames per second. Select the band and acquisition parameters,
then start the stream. If the real worker cannot start, the panel can enter demo
mode; check the status and logs so synthetic data is not mistaken for a sample.

Live data is flattened and written directly to BigQuery. The device identity
comes from `GELP_DEVICE_ID`, the Raspberry Pi serial, the machine ID, or a
generated fallback, in that order. The displayed name can be saved through the
panel or overridden with `GELP_DEVICE_NAME`.

As soon as the real worker process launches, the application creates or reuses
a matching document in Firestore collection `device_configuration`.
Matching ignores the creation timestamp and rounds X/Y/Z to three decimals. A
changed pump-line state, flow, position, or spectrometer setting produces a
different configuration. Firestore must confirm it before the first corresponding
batch is written to `gelp_lab.measurements`. A failed first attempt queues
one retry; if both attempts fail, cloud ingestion remains blocked. If the worker
process cannot be launched, `device_configuration` is not written.

For a dark-corrected Sample Test, Firestore resolution runs in parallel with the
one-frame background capture. Normal measurement starts only after both the dark
reference is saved and the configuration ID is available. That ID is then reused
for the whole run; Firestore is not queried for each spectrum. Every worker frame
is plotted and retained in capture order. At 2 Hz the target UI refresh is 0.5 s,
although a longer physical acquisition time can reduce the real rate.

The in-memory measurements are submitted to BigQuery every 30 seconds through a
single separate process. This keeps batches ordered and isolates row conversion,
authentication, and network I/O from Tkinter. A failed batch is placed back at
the front of the in-memory queue for a later retry.

## Schedule files

The required schedule block columns are:

| Column | Meaning |
| --- | --- |
| `name` | Human-readable step name |
| `type` | `pump`, `valve`, `positioning`, or `measurement` |
| `pump_channel` | Channel 1–4; comma/semicolon lists are supported |
| `flow_rate_ml_min` | Matching flow list, each 0.032–48 mL/min; actual delivered flow still requires physical verification |
| `multiple_valve_position` | Exact multi-position valve position 1–6 |
| `individual_valves` | Optional pairs such as `1:1,3:0` |
| `relative_x_mm`, `relative_y_mm`, `relative_z_mm` | Relative stage movements |
| `spectrometer` | `200-300`, `300-400`, `400-500`, or `500-600` |
| `integration_time_ms` | Integration time; live worker accepts 1–10000 |
| `scans_avg` | Scans averaged; live worker accepts 1–100 |
| `smooth` | Smoothing; live worker accepts 0–10 |
| `xtiming` | xTiming; live worker accepts 1–4 |
| `repetitions` | Number of repeated acquisitions/actions where applicable |
| `duration_s` | Minimum run/acquisition duration |
| `dark_correction` | Boolean-like 0/1, false/true, no/yes, or off/on |
| `notes` | Operator-facing notes |

`schedule_sequences.xlsx` also requires `sequence_name` and `step_order`.
Headers are case-normalized, blank rows are skipped, and malformed rows are
reported with their workbook row number.

For multiple pump channels, use matching lists, for example:

```text
pump_channel:     1,2
flow_rate_ml_min: 5,3.5
```

Every pump order describes the complete desired set of running schedule pump
channels. A channel omitted from the next pump order is stopped after new
channels are started and routing succeeds.

## Recommended scheduled run

1. Load the default block library or a reviewed workbook.
2. Load/select a saved sequence or assemble one from blocks.
3. Inspect every step in order, especially pump lists, valve routing, relative
   moves, dark-reference parameters, repetitions, and duration.
4. Verify that the chosen sequence name is meaningful for uploaded data.
5. Start the sequence and monitor both the apparatus and the UI log.
6. Stop immediately if hardware behavior differs from the command log.

A dark-reference block is detected from an explicit measurement role when
available, or from `dark`/`oscura`/`oscuro` in its name. It is captured without
dark correction. Later corrected measurements must match its band, integration
time, smoothing, and xTiming; otherwise the software logs a warning and uses raw
intensity.

## Stop and shutdown behavior

Stopping a schedule requests spectrometer termination and disables positioning
motors. Before pumps and individual valves are turned off, the UI asks the
operator to turn off the plasma discharge and press **Okay**. The remaining
shutdown does not proceed until that confirmation is received. The dialog
cannot be dismissed with the window close button or Escape.

After confirmation, tracked pump channels are stopped and all five individual
valves are commanded off. Still verify the physical state and isolate power as
required by the laboratory procedure.

When a scheduled spectrometer reports a USB disconnect, Schedule Testing
retries for up to 45 seconds while leaving peripherals active. Stop Sequence
remains available during this wait. If the spectrometer reconnects, the current
measurement block continues with the remaining spectra and retains the same
execution ID. A timeout or failed restart enters the discharge-off confirmation
gate before peripheral shutdown. For interrupted runs, use **Resume Sequence**
and consult [the recovery guide](SCHEDULE_RECOVERY.md); it reuses the saved run
ID, but XYZ restoration must be confirmed before measurements continue.

## Logs and troubleshooting

The Logs panel shows Schedule progress and an estimated remaining time. Block
durations are estimates; spectra update measurement progress, and timed
chronograms advance with their stage timing. An initial timed prime or wash
runs concurrently with positioning and dark acquisition in the estimate; the
next block is counted only after both finish. These are estimates, not physical
flow confirmation. Operator confirmations and cloud
delays are not predictable. After shutdown the same bar shows cloud uploads
and verification; a pending or failed operation does not report 100%.
The verification stage applies to XY_SCAN, TUNNING and CALIBRATION_CHRONOGRAM.

The on-screen log is also appended to
`docs/logs/gelp_YYYY-MM-DD.log`. The application keeps the seven newest
matching daily logs.

Common checks:

| Symptom | Check |
| --- | --- |
| Pump connects to the wrong port | Set `GELP_PUMP_PORT` or update the stable by-id path |
| Duet command fails | Network route, controller power, address `192.168.10.2`, and `/rr_reply` errors |
| Positioning unexpectedly homes | The shared backend was not marked homed, or motors were disabled |
| Spectrometer worker unavailable | `python3.9` on `PATH`, Python 3.9 packages, native driver ABI, USB permissions |
| Live view shows generated curves | Worker startup failed and Sample Test entered demo mode |
| Log says `Matplotlib is unavailable` | NumPy/Matplotlib ABI mismatch; reinstall the pinned UI requirements |
| Schedule will not load | Required header missing, invalid row value, or `openpyxl` unavailable |
| BigQuery write fails | `service_account.json`, dataset/table permissions, schema, and network access |
| Firestore configuration fails | Installed client dependency, `service_account.json`, project permissions, and network access |
