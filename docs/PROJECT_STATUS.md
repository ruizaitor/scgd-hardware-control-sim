# Project status (October 2026 snapshot)

This is a dated summary of the implementation. Check the code and recent logs
before relying on it as the current state of the system.

- Sample Test resolves one immutable Firestore configuration per run (reusing a
  matching ID), then displays every measurement at a target 2 Hz and sends its
  ordered in-memory data to BigQuery every 30 seconds in a separate process.
  Dark/background capture and Firestore resolution run in parallel.
- Dark-reference captures remain local and are not uploaded as measurements.
  Corrected acquisitions only start when the worker confirms that a compatible
  dark reference was applied.
- Schedule execution shares the same pump, valve, positioning, and
  spectrometer backends used by the manual controls.
- Scheduled spectrometer acquisition retries USB reconnection for up to 45
  seconds while leaving peripherals active. A successful reconnect resumes the
  remaining spectra with the same `sequence_run_id`; a new worker process is
  created because the disconnected worker cannot be resumed.
- Interrupted Schedule runs can be resumed from local recovery records with
  their original run ID, saved blocks, and verified dark references. XYZ is
  restored and checked before continuing; see the [recovery guide](SCHEDULE_RECOVERY.md)
  for limits.
- Positioning auto-home validates a stable Duet `idle` state with all XYZ axes
  homed. Schedule stop requests cancel active positioning waits immediately and
  motor shutdown runs outside the UI thread.
- Positioning moves verify Duet's referenced XYZ readback after completion. If
  an axis differs from its target by more than the user-authorized `0.01 mm`
  threshold, the backend applies up to five bounded relative corrections and
  invalidates the reference if they do not converge. Positioning logs record
  the requested target, Duet readback, per-axis error, and correction count.
- Pump shutdown still requires the operator to confirm that discharge is off;
  this safety gate is intentionally preserved when a sequence is stopped.
- Application logs are stored by date under `docs/logs/`.
