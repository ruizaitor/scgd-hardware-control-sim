# Development guide

## Current structure

`main.py` stays at the repository root as the desktop application entry point.
Supporting code is organized as the `gelp` package; run commands from the
repository root so package imports and spectrometer workers resolve consistently.

The primary areas are:

- `main.py`: application shell, schedule schema/parser, pages, and orchestration;
- `gelp/ui/`: reusable UI controls, live plotting, and styling;
- `gelp/hardware/`: hardware controllers and Python 3.9 spectrometer workers;
- `gelp/cloud/`: Firestore and BigQuery integrations;
- `gelp/workflows/`: schedule recovery and workflow helpers;
- `tests/`: application, workflow, and hardware-backend tests;
- `legacy/`: archived standalone scripts and prototypes; and
- `tools/`: offline maintenance utilities.

## Test suite

Run all tests:

```bash
pytest -q
```

Run focused groups:

```bash
pytest -q tests/test_schedule_mpv.py
pytest -q tests/test_schedule_pump_transitions.py
pytest -q tests/test_schedule_spectrometer.py
pytest -q tests/test_ui_positioning.py
pytest -q tests/hardware/test_duet_backend.py
pytest -q tests/hardware/test_stellar_spectrometer.py
```

The tests mock hardware and UI timing where needed. Run the suite from the
repository root to see the current result; passing tests do not verify physical
hardware behavior.

## Design constraints to preserve

- Tkinter widget mutation must remain on the UI thread. Hardware and network
  work should report results back through `after`, queues, or established
  callbacks.
- The shared `PositioningBackend` and pump command lock prevent interleaved
  commands from different pages or schedule operations.
- Pages are persistent after first creation; cleanup must occur explicitly when
  a worker or session stops.
- Pump transitions intentionally start replacements before stopping omitted
  channels and attempt rollback if routing fails.
- Schedule stop has an operator discharge-confirmation gate before pump and
  valve shutdown. Changes to it are safety-relevant and require an explicit
  reviewed requirement.
- The spectrometer native driver belongs in the Python 3.9 worker boundary.
  Avoid importing it into the main UI process.
- `peripheral_state` records software-commanded state. New code should not treat
  it as verified device feedback unless a backend actually reads and validates
  hardware telemetry.

## Adding a schedule field

1. Add it to `SCHEDULE_BLOCK_COLUMNS` in `main.py` (or deliberately document it
   as optional).
2. Update load validation and value normalization.
3. Update `SCHEDULE_SEQUENCE_COLUMNS` behavior and Excel save column widths if
   necessary.
4. Add the control/detail display and execution behavior.
5. Update both workbook templates.
6. Add parser and execution tests.
7. Update the schedule table in `OPERATIONS.md`.

Workbook loading is header-based, but saving emits the canonical order from the
constants. Avoid silently reinterpreting an existing column.

## Adding or changing hardware behavior

Keep device I/O inside a component backend and expose a small blocking API to
the orchestration layer. Provide deterministic mocks or injected collaborators
for tests. Validate ranges at the UI/parser boundary and again near hardware
when an invalid command could be hazardous.

Test failure paths as well as success paths: unavailable device, timeout,
partial multi-step operation, stop during activity, and cleanup. A development
fallback must be visibly labeled in logs/UI so generated or mocked results
cannot be confused with physical measurements.

## Data formats

Live spectrum frames cross the subprocess boundary as prefixed JSON lines:

- `GELP_SPECTROMETER_FRAME=` for data frames;
- `GELP_SPECTROMETER_STATUS=` for worker status; and
- `GELP_SPECTROMETER_RESULT=` for one-shot worker results.

Saved spectrum CSV files use two columns with a header row of `0,1`, followed by
wavelength/intensity pairs. Preserve this shape unless all readers and data
pipelines are migrated together.

## Configuration and secrets

Do not commit credentials, API keys, or service-account files.
`service_account.json` is ignored by Git. Credential paths can be overridden
with `GELP_FIRESTORE_CREDENTIALS` and `GELP_BIGQUERY_CREDENTIALS`.

Generated measurement CSVs and daily `.log` files are ignored. Existing sample
data and historical logs may already be tracked, so check `git status` and the
index before assuming an ignore rule removes them from version control.

## Documentation maintenance

When behavior changes, update the closest operator-facing document in the same
change. Keep inferred setup instructions honest: until the project gains a
requirements file, this guide should not claim reproducible dependency
versions.

Keep `README.md` as the documentation index for the in-depth guides. Changes to
Schedule resume/recovery belong in `SCHEDULE_RECOVERY.md`; execution identity
and data grouping belong in `SEQUENCE_RUN_ID.md`; architecture and current
worker behavior belong in `ARCHITECTURE.md`. Operator instructions belong in
`OPERATIONS.md`. Verify README links when adding or renaming a guide.

All text visible in the active Tkinter UI—including dialogs, confirmations,
status labels, and errors—must be written in English. Hardware terminology
such as “plasma discharge” should be consistent across prompts. Logs may
contain device-provided diagnostic text, which should not be translated or
modified because it is needed for troubleshooting.
