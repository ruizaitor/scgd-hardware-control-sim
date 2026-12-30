# Remote Portal

For the equipment application and project index, see [README.md](../../README.md).
For operator workflows, see [PORTAL_GUIDE.md](GUIDE.md).
Install portal dependencies with `pip install -r requirements-portal.txt`; the
container uses the same file.


The deployed GELP LAB Portal is available at [https://lab-portal-474692018619.europe-west1.run.app/](https://lab-portal-474692018619.europe-west1.run.app/). This Flask application displays GELP measurements and spectra from Firestore and BigQuery.

## Workspaces

Remote Portal uses a dark navy interface with the original GELP logo symbol,
an EN/ES language switcher (`portal/static/i18n.js`), interactive metric help
tooltips (`ⓘ`, `portal/static/metric-help.js`), and seven sidebar workspaces:

- **Overview:** device state, measurement totals, latest spectrum and integrated-area
  time series.
- **Spectrum Analysis:** full-width measurement table, pagination, XYZ filters,
  spectrum navigation and integrated-area time series.
- **Position Scan:** `XY_SCAN` / `XYZ_SCAN` execution discovery, duplicate review,
  interactive `Max SNR vs Z` focus profile, spatial SNR analysis, and one-click
  5×5 fine `XY_SCAN` sequence generation (`POST /api/position-scans/generate-fine-sequence`).
- **Calibrations:** browse `CALIBRATION_CHRONOGRAM` executions, inspect configuration
  metadata and acquisition counts, review pulse windows, and save shared calibration
  adjustments. The selector includes only automatically verified or explicitly
  reviewed historical executions. A verified execution may be complete with gaps of
  at most four consecutive spectra; missing frame positions are displayed and are not
  yet reconstructed.
- **Experimental:** quantify `SAMPLE_CHRONOGRAM` executions against a calibration
  curve with WLS regression, dilution/flow checks and QC metrics.
- **Tunning:** monitor intraday and interday signal stability, drift, SNR and
  one-way ANOVA repeatability/reproducibility across tuning series.
- **Schedule Testing (Admin only):** monitor online portable device agents, launch
  or abort remote measurement sequences, stream live execution events (SSE), and
  handle exclusive plasma ON/OFF confirmation prompts.

### Overview refresh and query costs

Overview displays a rolling two-hour chronogram. During auto-refresh, the
browser keeps the series in memory and requests a delta with a five-minute
overlap when a new measurement arrives. Compatible wavelength bands are
queried together in a single BigQuery job, preserving each band's interpolation
and coverage checks. It reconciles the complete window
after six hours, and rebuilds it if a delta is truncated. A measurement
inserted more than five minutes late may therefore appear only at the next
reconciliation. The expanded dialog can still query its selected historical
range. Changing device, spectrometer, integration time or position invalidates
the relevant cache; reloading the page also clears it. Integration-time
choices are cached for 15 minutes. Device discovery runs every five minutes
during automatic refresh, while manual Refresh remains available.

These changes reduce repeated queries but do not by themselves determine
BigQuery bytes billed: table partitioning and clustering matter. The existing
`gelp_lab.measurements` table was observed without either on 2026-12-10;
time filters and LIMIT alone therefore do not guarantee less data scanned.
The cache is local to each browser and does not share state between Cloud Run
instances. Review query jobs and table metadata before planning a migration.

### Calibration adjustments, experimental quantification and tuning statistics

- **Repetition overrides:** individual sample repetitions can be excluded or restored
  in the Calibrations chronogram and repetitions table. The WLS regression,
  auto-window width and flows are recomputed on the active pulses.
- **Pulse windows:** automatic pulse-foot detection chains the previous pulse foot and
  bounds slope searches by the neighbouring valleys, so delayed pulses do not steal
  adjacent feet. Delayed peaks without a clear falling foot are flagged for manual
  review (`foot_right_unresolved`). Both pulse window centres (`pulse_centers_s`) and
  individual left/right pulse feet (`pulse_feet_s`) can be overridden manually
  (numeric edit, click-to-pick on the plot, reset); overrides are shared across all
  emission lines of a run.
- **Persistence & concurrency:** run-level adjustments and the active device
  quantification reference are stored in the Firestore side-collections
  `calibration_adjustments` and `calibration_references`
  (`portal/calibrations/overrides.py`, `POST /api/calibrations/adjustment`). Saving
  requires an authenticated **Administrator** session and a valid CSRF token, records
  `updated_by`, and enforces optimistic concurrency (`expected_updated_at_ms` /
  `expected_reference_run_id`, returning `409 Conflict` if another user updated the
  shared calibration). The UI asks for confirmation because changes apply to all
  emission lines.
- **Quantification (formerly Experimental) & causal calibration linking:**
  - **Causal calibration-sample linking rule (mandatory invariant):** every
    `SAMPLE_CHRONOGRAM` is automatically linked to the **latest compatible calibration
    acquired at or before that sample** (`cal.started_at_ms <= sample.started_at_ms`).
    Acquiring a new calibration applies only to subsequent sample runs and **never**
    retroactively changes how earlier samples were calibrated. Conversely, editing
    and saving adjustments on an existing calibration (pulse centres, manual pulse
    feet, excluded repetitions, or fixed window W) automatically updates **every
    sample run linked to that calibration** across all emission lines, without
    affecting any other calibration or the samples linked to other calibrations.
  - `SAMPLE_CHRONOGRAM` executions are loaded from `sequences` / `analysis_sequences`
    when registered and fall back to direct discovery in `device_configuration` when
    unverified. Single-pulse predictions report calibration-model standard uncertainty;
    multi-pulse summaries display the descriptive mean and between-repetition SD.
- **Tuning:** drift thresholds are separated into intraday (10 % warning / 15 % failure)
  and interday (15 % / 25 %). Repeatability and reproducibility use one-way ANOVA
  variance components (`RSD_within`, `RSD_between`, F-test).

Device and time controls are shared by Overview and Spectrum Analysis.
Active measurement position filters are shown above those controls; Position Scan,
Calibrations, Experimental and Tunning each have their own device and year selectors.
Selecting a table row opens its spectrum in Spectrum Analysis.

The initial entry screen supports two server-backed session roles (`portal/auth.py`):

- **Guest (`Enter as Guest`):** full read access to all real laboratory data across
  Overview, Spectrum Analysis, Position Scan, Calibrations, Experimental and Tunning.
  The **Schedule Testing** tab is hidden, all `/api/remote-schedule/*` endpoints
  return `403 Forbidden`, and shared calibration saves are disabled.
- **Administrator (username + password):** full portal access including saving shared
  calibration adjustments, **Schedule Testing** to launch remote sequences on the
  portable system, and exclusive plasma ON/OFF confirmation prompts bridged only to
  the originating admin session.

### Authentication & security credentials (`PORTAL_ADMIN_PASSWORD_HASH` and `PORTAL_SECRET_KEY`)

Credentials are never stored in the repository; they are injected at runtime via
environment variables:

- **`PORTAL_ADMIN_PASSWORD_HASH` (secure password hash):** an irreversible
  cryptographic fingerprint (`scrypt:` / `pbkdf2:`) of your admin password generated
  with `werkzeug.security.generate_password_hash`. You always log in on the web with
  your normal password; the server hashes what you enter and compares it against the
  stored hash in constant time. If anyone ever sees the server configuration or logs,
  they cannot recover your plaintext password.
- **`PORTAL_SECRET_KEY` (Flask session signing key):** a random secret (at least
  32 bytes) used internally by Flask to cryptographically sign session cookies. It
  prevents anyone from tampering with a browser cookie to escalate from Guest to
  Admin, and keeps sessions valid across Cloud Run container restarts/scaling. You
  never type this key manually.
- **`PORTAL_ADMIN_USER`:** the administrator username (or use
  `PORTAL_AUTH_USERS_JSON` for multiple administrators).
- **Security hardening:** mutating admin routes enforce CSRF tokens (`X-CSRF-Token`),
  login and remote-command endpoints enforce sliding-window rate limits, and
  `app.py` attaches standard security headers (`nosniff`, `DENY`, `same-origin`,
  `no-store` on auth and remote-schedule APIs).

Generate a key and password hash locally (PowerShell):

```powershell
.venv\Scripts\python.exe -c "import secrets; from werkzeug.security import generate_password_hash; print('PORTAL_SECRET_KEY=' + secrets.token_hex(32)); print('PORTAL_ADMIN_PASSWORD_HASH=' + generate_password_hash('YOUR_PASSWORD'))"
```

- **Production (Cloud Run):** store `PORTAL_SECRET_KEY`, `PORTAL_ADMIN_USER`, and
  `PORTAL_ADMIN_PASSWORD_HASH` in **Google Cloud Secret Manager** and mount them on
  the `lab-portal` service. `cloudbuild.yaml` uses `--update-env-vars` so future
  deployments preserve those secrets.
- **Local development (Windows):** save them as Windows User environment variables
  (outside Git and OneDrive); `local_portal.py` loads missing `PORTAL_*` variables
  automatically from the Windows User registry when running locally.

### Remote Schedule Testing & portable bridge

The portal provides a **Schedule Testing** workspace (`portal/remote_schedule/`).
The portable UI starts disconnected. Enabling remote control starts the agent in
`main.py`. Check pending orders before connecting because the agent can claim an
existing order for its device ID immediately.

- The local and Cloud Run portals use the same Firestore queue when configured for
  the same project and collections. The portal requires Firestore to acknowledge
  the write before reporting a queued command.
- The portable agent publishes heartbeats to `remote_device_agents` and consumes
  `schedule_sequences`. The open Schedule Testing panel refreshes the agent
  selector every ten seconds.
- Command Stream shows the head of the target device's queue. Expand it to drag
  pending sequences into execution order. Consecutive entries with the same name
  appear as a group. Click a group to move one occurrence, or drag the whole
  group. Alt + Up/Down moves a focused row. New submissions follow the existing
  queue. If another client or the agent changes the queue during a move, the
  panel reloads the current order.
- Remote Schedule runs through the portable Schedule Testing executor. Its plasma
  prompts are associated with the administrator session that submitted the command.

## Architecture

The portal reads data directly from Google Cloud:

```text
Browser -> Flask app -> Firestore (device configuration)
                     -> BigQuery (measurement data)
```

In simple terms:

- Firestore provides the device and configuration information.
- BigQuery provides the spectrum measurements.
- The app joins both sources by `configuration_id`.

The private interrupted-calibration worker and its Firestore notification are
described in [calibration recovery](../instrument/RECOVERY.md).

## Spatial SNR analysis

Open **Position Scan** in the sidebar and select a device and an available year. Its
registered `XY_SCAN` and `XYZ_SCAN` executions appear automatically, newest first, independently of
the dashboard date window. Years use the browser's local time zone. Select an execution
and Cu (324.6–325.0 nm) or Mn (403.0–403.2 nm), then
click **Calculate SNR map**. Changing the element reloads its wavelength window. For
multi-plane `XYZ_SCAN` runs, the workspace also renders an interactive **Focus profile · Max SNR
vs Z (mm)** chart above the XY heatmap and allows administrators to generate a 5×5 serpentine
fine `XY_SCAN` (`step 0.25 mm`, `±0.50 mm`, reverse blank path) centered on the optimal
`(X*, Y*, Z*)` via `POST /api/position-scans/generate-fine-sequence`.

- **Execution list:** the portal reads the `analysis_sequences` Firestore index,
  without querying BigQuery. It includes automatically verified and explicitly
  reviewed historical executions; the selector marks the latter as manually reviewed.
  Each entry identifies a device, execution, configurations, and accepted capture
  timestamps. Unregistered and pending executions do not appear. Manual historical
  review records an operator's decision and does not establish spectral completeness.
- **Data loading:** only the accepted captures are included. BigQuery returns only the
  selected integration window and the nearest wavelength on each side. Those
  neighbors allow interpolation at the exact range limits. The selected window is
  cached separately for each element.
- **Roles:** the current analysis classifies configurations by observed acquisition
  count, nearest to four for sample or ten for blank.
- **Review viewer:** when equally valid configurations occupy the same position,
  choose which one to exclude before the map is calculated. Decisions apply only
  to that calculation.
- **Repeated positions:** when several acquisitions share a role and position, the
  one with the exact expected repetition count takes precedence over a nonexact one.
- **Integrated areas:** click **Show integrated areas** beside the SNR map to open
  compact sample and blank plots for every position.
- **Saving an optimum:** after a map is calculated, click **Save optimal position**
  to store the first position with the maximum SNR. The per-device Firestore
  document has `record_type: "optimal_positions"` and an
  `optimal_positions` map keyed by element (`Cu`, `Mn`). Each list entry contains
  `position` (`x`, `y`, `z`), `snr`, `date` (`dd/mm/yy HH:mm:ss.s`, Madrid time),
  and `sequence_run_id`. Saving the same execution and element updates its entry;
  each element retains its ten newest measurement dates. The document is in the
  configured `device_configuration` collection and can be found by `device_id`
  and `record_type`.

Results describe the data retrieved for the selected execution.

## Deployment notes

The deployment pipeline is independent of the local `.venv`. Cloud Build executes
the following flow from this repository:

```text
cloudbuild.yaml
  -> Docker build (Dockerfile + app.py + portal/)
  -> Artifact Registry
  -> Cloud Run service: lab-portal
```

The Cloud Run container does not copy `.venv/`, `Components/` or local
credentials. Its Python dependencies are installed from `requirements-portal.txt` in
the Docker image. `app.py` registers the routes and serves the page template.
The implementation is organized by function:

- `portal/auth.py` handles server-backed Admin/Guest sessions, CSRF protection,
  and login rate limiting.
- `portal/cloud/clients.py` creates the Firestore and BigQuery clients.
- `portal/devices/routes.py` provides the device and measurement APIs.
- `portal/measurements/spectra.py` converts spectrum points and computes signed
  areas for the general time series.
- `portal/templates/index.html` and `portal/static/dashboard.*` contain the
  general page and its browser resources.
- `portal/static/session.js`, `portal/static/workspace.js`, `portal/static/i18n.js`
  and `portal/static/metric-help.js` handle server-backed session state, sidebar
  navigation, EN/ES translations and metric help tooltips. The charts retain their
  existing state when their canvas is moved between Overview and Spectrum Analysis.
- `portal/static/remote-mark.svg` displays the original GELP symbol through a
  cropped SVG viewport for the interface and favicon. It embeds the unchanged
  artwork from `logo.png`, which is also retained.
- `portal/position_scan/` contains the spatial SNR analysis.
- `portal/calibrations/` contains calibration chronogram analysis, pulse window/foot
  overrides and Firestore adjustment persistence.
- `portal/experimental/` contains experimental sample quantification and QC checks.
- `portal/tuning/` contains intraday/interday tuning stability and ANOVA analysis.
- `portal/remote_schedule/` contains the admin-only Remote Schedule Testing API,
  Firestore store, schema validation, SSE stream and UI panel.
- `bridge/` contains the Firestore remote-schedule and plasma-prompt bridge for the
  portable Raspberry Pi interface (`GELP-dev-interfaz`).

The enabled Cloud Build trigger watches `main` in the remote repository. A
local commit does not update the cloud: it must be pushed to the tracked remote
(`origin` or the configured upstream), after which the build and deployment
must succeed. See [deployment](DEPLOYMENT.md) for the verified flow.
