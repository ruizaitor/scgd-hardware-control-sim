# Reviewing historical analysis executions

The same review workflow supports historical calibration chronograms. To review
them individually, use:

```sh
python3 -m tools.review_xy_scans --device 'DEVICE_ID' --sequence CALIBRATION_CHRONOGRAM
```

If a local calibration recovery snapshot exists, it must record a completed
execution before approval is offered. Counts alone cannot establish the original
stage assignment or the exact content of historical spectra; each execution
still requires explicit operator approval and is stored as `reviewed`.

New `CALIBRATION_CHRONOGRAM` executions use the same automatic point-by-point
BigQuery reconciliation as XY scans. The sequence and all blocks must finish,
the chronogram stage frame counts must add up to its configured repetitions,
and each available capture in its completed attempt must match its locally
recorded point count and digest. When local data is also unavailable, each gap
of at most four consecutive spectra, including gaps at either endpoint, can be
accepted as complete with gaps. The frame positions and reasons are preserved;
the missing spectra are excluded and no smoothing or reconstruction is done yet.
Unknown frame positions, gaps of five or more, and uncertain cloud outcomes
remain pending. New chronogram captures record a one-based frame index; older
records without reliable indices cannot automatically identify gaps.
The verifier checks the block and total captures; it does not independently
verify the assignment of each capture to a chronogram stage or measure pump flow.

New executions and historical executions have different evidence. The equipment
records the identity and local file for each new spectrum. Old executions may
only have configuration metadata, BigQuery rows, and a Schedule recovery file;
these cannot by themselves establish that all expected measurements or all
wavelength points were saved.

Run this command on the equipment with its configured Firestore and BigQuery
credentials, from the repository root:

```sh
python3 -m tools.review_xy_scans --device 'DEVICE_ID'
```

The tool reads all historical XY_SCAN configurations for that device, newest
execution first. For each one it prints the matching recovery snapshot, when
available; configuration positions, valve/pump metadata and expected
repetitions; and every proposed acquisition's configuration ID, timestamp,
point count, unique wavelength count and range. Errors in either cloud query
stop the tool. The recovery directory defaults to `.schedule_runs` and can be
changed with `--recovery-dir PATH`. To inspect one execution add `--run
'SEQUENCE_RUN_ID'`.

The operator must independently check whether the execution and the listed
spectra are complete. Counts and a `completed` snapshot are **not** proof. If
that cannot be established, press Enter to skip. To include a reviewed run,
type the exact `APPROVE` command displayed for that run. A separate approval
is required for each execution; no approval is implicit and an existing
registry entry is never overwritten. The written entry is marked `reviewed`,
not automatically verified, and includes the exact acquisition identities
approved. The command prints evidence to the terminal and does not start pumps,
move axes, or alter spectra. This operation writes to the configured Firestore
project only after the explicit approval.
