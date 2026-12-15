# Schedule chronograms

`SAMPLE_CHRONOGRAM` alternates three sample and blank pulses. Sample stages last
120 seconds, blank stages last 180 seconds, and the final blank lasts 300 seconds.
Spectra use a 2000 ms integration time and acquisition continues throughout the
final blank. The timed stages total 17 minutes, excluding transitions.

## Sequence

1. Read the newest optimized `General` position from Firestore and move XYZ to that
   absolute position. A missing or unconfirmed position stops the sequence.
2. Capture one dark reference at 2000 ms with scan averaging 10.
3. Select MPV position 2, start L1 at 3.84 mL/min and confirm its start register.
   If L1 cannot be started or confirmed, stop the sequence before ignition.
4. Confirm that the plasma is on. L3 and L4 start as the first timed stage
   begins; acquire spectra at 2000 ms, scan averaging 1, smoothing 0 and
   `xtiming` 3.

For `SAMPLE_CHRONOGRAM`, the MPV is moved to position 2 before the plasma-on confirmation. Routine MPV
movements do not stop pumps or request plasma prompts. The driver still makes
its two bounded movement attempts; an unconfirmed result invokes the emergency
stop for every pump line. The pump controller's start register does not measure
the physical liquid flow.

## Hydraulic stages

L1 remains at 3.84 mL/min and L3 and L4 at 0.16 mL/min throughout the
acquisition. V3 stays open. MPV=2 selects L4 sample and MPV=1 selects L3 blank.
`XY_SCAN` has its own pattern and blank routing; see `SISTEMA_HIDRAULICO.md`.

| Stage | Duration | Route selected by MPV |
| --- | ---: | --- |
| Sample 1 | 120 s | MPV=2 |
| Blank 1 | 180 s | MPV=1 |
| Sample 2 | 120 s | MPV=2 |
| Blank 2 | 180 s | MPV=1 |
| Sample 3 | 120 s | MPV=2 |
| Blank 3 | 300 s | MPV=1 |

There is no initial priming interval. Each stage starts after its hydraulic
commands finish. Spectra crossing a stage boundary are excluded. The number of
spectra varies with acquisition cadence. The local recovery record associates
each saved spectrum with a zero-based stage index. Calculation of pulse means
and errors is not implemented.

## Cloud verification

After the acquisition finishes, the sequence is checked in the background against
BigQuery, including the saved spectrum digest and stage assignments for every
recorded sample and blank frame. Firestore configuration ownership is checked for
the same run. Missing points are retried when safe; uncertain insert outcomes
remain pending instead of being blindly resent. Local spectra are retained.

As for calibration, fewer than five consecutive unavailable frames may be
registered as gaps when their positions and insertion outcomes are known. Five
or more consecutive missing frames, incomplete stage evidence, or ambiguous
cloud data leave verification pending. A verified run is registered in
`analysis_sequences`, with its frame and stage indexes. Pending checks are
retried in the background, including after an application restart. The progress
display identifies verification completed with missing spectra separately from
complete verification.

## Firestore optimal-position contract

Schedule Testing reads the per-device optimal-position document written by the
Cloud portal. It is stored in the configured Firestore collection
(`device_configuration` by default), under document ID
`optimal_positions_<sha256(device_id)>`. The document has
`record_type: "optimal_positions"` and an `optimal_positions` field mapping
position keys (such as `Cu` and `General`) to history lists:

```json
{
  "device_id": "raspi-id",
  "record_type": "optimal_positions",
  "optimal_positions": {
    "Cu": [
      {
        "position": {"x": 1.0, "y": 2.0, "z": 3.0},
        "snr": 18.6,
        "date": "16/11/26 15:58:47.3",
        "sequence_run_id": "raspi-id|XY_SCAN|1794528000000|0123456789abcdef0123456789abcdef"
      }
    ]
  }
}
```

The portal retains the ten newest measurement dates for each element and sorts
each list by the epoch timestamp inside `sequence_run_id`. Schedule Testing
validates that ID belongs to this device and an `XY_SCAN`, then selects the
entry with the greatest embedded timestamp for the requested element. The
formatted `date` string and SNR are returned as metadata; they do not decide
which entry is newest. Schedule Testing reads only this portal document
contract; the retired `optimal_positions/{device_id}` format is not read or
written.

## CALIBRATION_CHRONOGRAM

The calibration chronogram uses the latest saved General position, the same dark settings,
plasma confirmations and uninterrupted Live acquisition. Before asking the
operator to turn on the discharge, Schedule starts L1 at the first stage's
flow. After confirmation, L3 and L4 start and V3 stays open. MPV=2 selects
pattern from L4 and MPV=1 selects blank from L3. Both lines continue pumping.
Each of five concentrations has three 120-second pattern stages, each followed
by a blank stage. The first 14 blanks last 180 seconds and the final blank lasts
300 seconds, for 77 minutes of timed stages. Before the next pattern, changed flow registers are updated in the
order L1, L4, L3 and then the MPV is moved. The concentration profile is:

| Pattern stage | L1 (mL/min) | L4 (mL/min) | Dilution factor L4 / total |
| --- | ---: | ---: | ---: |
| 1 | 3.96 | 0.04 | 0.010 |
| 2 | 3.94 | 0.06 | 0.015 |
| 3 | 3.92 | 0.08 | 0.020 |
| 4 | 3.90 | 0.10 | 0.025 |
| 5 | 3.88 | 0.12 | 0.030 |

L3 runs at the same flow as L4 at each concentration.

## TUNNING

The Schedule Testing sequence starts the 180-second pattern prime at the XY_SCAN
flows, moves to the latest General position, and captures an XY_SCAN dark
reference while the pumps run. Measurement waits for the full prime. It then captures the XY_SCAN pattern measurement, runs the same
blank preparation and 30-second wash, and captures the XY_SCAN blank measurement.
Pattern and blank use 2500 ms integration and averaging 4, with 4 and 10
repetitions respectively.

Settings stores channel roles as Line 1 Blank, Line 2 Blank, Line 3 Sample and
Line 4 Pattern. The editable compositions start as:

- Pattern: Mn 1014 mg/L, Cd 1010 mg/L, Cu 1006 mg/L, Li 26 mg/L, Mg 20 mg/L
  and HNO_3 1 % v/v.
- Blank: HNO_3 1 % v/v.

Only the `Pattern` composition is copied into the calibration Firestore
configuration metadata. The experimental line assignment and the Blank
composition are deliberately not sent. The metadata retains the stage flows;
portal analysis of timed stages has not been validated here.

## Validation boundary

Automated tests can verify the sequence data, frame boundaries, transition
order, metadata and failure paths. They do not prove physical flow, valve
timing, Firestore access, plasma state or spectrometer cadence on the rig.
