# Portal user guide

[Home](../../README.md) · [Open the portal](https://lab-portal-474692018619.europe-west1.run.app/) ·
[Cloud data architecture](CLOUD_DATA.md) · [Technical reference](TECHNICAL.md) ·
[Deployment & auth](DEPLOYMENT.md)

The web portal (`lab-portal` on Google Cloud Run) lets operators inspect
spectral acquisitions uploaded by the portable instrument, run analytical
workflows, and control remote sequence execution.

### Access roles & navigation

- **Guest mode (read-only):** browse permitted devices and run all analytical
  workspaces (*Overview*, *Spectrum Analysis*, *Position Scan*, *Calibrations*,
  *Quantification*, and *Tunning*). Under the hood, non-admin requests use a
  dedicated read-only service account (`lab-portal-viewer`) in fail-closed mode
  — see [Deployment & authentication](DEPLOYMENT.md) and
  [Cloud data architecture](CLOUD_DATA.md).
- **Administrator mode:** unlocks shared calibration adjustments (**Save
  adjusted calibration**), saving optimal XYZ positions, generating fine
  `5×5` scan sequences, and the **Schedule Testing** remote control workspace.
- **Tab state persistence:** switching between workspaces in the left sidebar
  keeps loaded datasets and rendered plots intact in browser memory (client RAM,
  zero extra Cloud Run memory) until the page is reloaded.
- **Multi-month selection:** date-filtered workspaces (*Overview*, *Spectrum
  Analysis*, *Position Scan*, *Calibrations*, *Quantification*, and *Tunning*)
  support selecting one or multiple months simultaneously to compare runs across
  periods.

For the hydraulic routes executed by saved sequences, see the
[hydraulic stage diagrams](../references/hydraulics/Solution_provider_16_12_2026.pdf)
(and the earlier [2024 diagrams](../references/hydraulics/Solutionprovider_14-05-24.pdf)).

```mermaid
flowchart LR
    User --> Browser[Browser & client tab cache]
    Browser --> Flask[Portal Flask routes on Cloud Run]
    Flask --> Auth[Sessions, CSRF & IAM read-only/admin split]
    Flask --> FS[Firestore: devices, configs, sequences & pulse summaries]
    Flask --> BQ[BigQuery: measurements & sequence_manifest]
    FS --> Results[Analytical & remote-control workspaces]
    BQ --> Results
    Results --> Browser
```

---

## 1. Overview

**Overview** provides a fast monitoring view of **sample chronograms
(`SAMPLE_CHRONOGRAM`)** for the selected device (defaulting to a 1-week lookback
window, with multi-month selection available for historical inspection):

- **Latest measured sample spectrum (top panel):** displays the most recent
  verified sample spectrum for the active device with interactive zoom and reset
  controls.
- **Equispaced sample summary charts (bottom panels):** plots discrete sample
  repetitions per spectral line (e.g., `Cu 324.75 nm`, `Mn 403.08 nm`) evenly
  spaced along the X-axis so runs from different days remain easy to read:
  - **Concentration ± uncertainty** (default Y-axis) predicted with the causally
    linked calibration model for each sample.
  - **Calibration change divider:** whenever two consecutive sample measurements
    were calibrated against different calibrations, a vertical dashed divider
    marks the calibration date between them.
  - **Integrated AUC (cts)** toggle to inspect raw integrated peak intensity
    instead of predicted concentration.
- **0-BigQuery fast path:** Overview reads precomputed pulse summaries stored in
  Firestore (`devices/{device_id}/sequences/{hash}/pulse_summaries/{line_id}`),
  loading charts without scanning BigQuery spectra — see
  [Cloud data architecture](CLOUD_DATA.md).
- **Smart auto-refresh:** if the most recent sample measurement is less than
  **6 minutes** old, auto-refresh activates automatically and polls every **10
  seconds** using the browser cache (fetching only new points and the latest
  spectrum). When the latest measurement exceeds 6 minutes—or when the browser
  tab/session is closed—auto-refresh stops automatically; click **Refresh** to
  check manually.

![Overview workspace showing latest sample spectrum and equispaced concentration summary charts](../../PNG/Overview.png)

---

## 2. Spectrum Analysis

**Spectrum Analysis** lets operators browse, filter, and inspect individual
raw spectra stored in BigQuery:

- **Paginated browsing:** loads up to 25 complete spectra per page using device,
  multi-month, time-window, and XYZ position filters.
- **Interactive spectrum inspection:** click any row in the measurement table to
  plot its full spectrum with zoom/pan controls.
- **Server-side SQL range integration (`Plot range`):** selecting a wavelength
  integration range and clicking **Plot range** shows a loading indicator while
  BigQuery computes the trapezoidal Area Under the Curve (AUC) directly in SQL
  over the nested spectrum arrays without transferring full spectra to Cloud
  Run. See [BigQuery measurements & query costs](CLOUD_DATA.md) for how the
  clustered nested schema minimizes scanned bytes.

![Spectrum Analysis workspace showing filters, measurement table, and spectrum plot](<../../PNG/Spectrum analysis.png>)

---

## 3. Position Scan

**Position Scan** optimizes the optical/plasma sampling coordinates `(X, Y, Z)`
from completed `XY_SCAN`, `XYZ_SCAN`, and `FINE_XY_SCAN` executions:

- **Element & General SNR optimization:** choose a specific spectral line or
  **General** (*Maximise the weakest SNR across primary lines*, e.g., `Cu` and
  `Mn`), then click **Calculate SNR map** to compute the spatial signal-to-noise
  map using `INNER JOIN` against BigQuery `sequence_manifest`.
- **Multi-plane `XYZ_SCAN` focus profile:** displays an interactive **Focus
  profile · Max SNR vs Z (mm)** chart above the XY heatmap; clicking any Z point
  jumps directly to that plane's XY slice (defaulting to the optimal Z plane).
- **Optimal position persistence & fine grid generation (admin):**
  - **Save optimal position** stores the selected `(X*, Y*, Z*)` coordinates in
    Firestore `devices/{device_id}.optimal_positions` for use by scheduled
    sequences.
  - **Create 5×5 fine XY_SCAN** generates and saves a 25-point serpentine fine
    grid (`0.25 mm` step, `±0.50 mm` coverage, exact reverse blank trajectory)
    directly into **Schedule Testing** (`devices/{device_id}/saved_sequences`).
- Historical registry rules and completeness criteria are documented in
  [Chronogram & sequence analysis](../analysis/CHRONOGRAMS.md).

![Position Scan controls showing XYZ_SCAN selection, General SNR optimization, and 5x5 fine grid creation](<../../PNG/Position scan2.png>)

![Position Scan workspace with interactive Focus profile and spatial SNR heatmap](<../../PNG/Position scan.png>)

---

## 4. Calibrations

**Calibrations** analyzes verified or manually reviewed
`CALIBRATION_CHRONOGRAM` executions to build Weighted Least Squares (WLS)
calibration models:

- **Run discovery & chronogram analysis:** filter by `Device`, `Year`, and
  multi-month selection, click **Find executions**, choose the spectral line and
  smoothing/detection algorithm, and click **Calculate chronogram**.
- **Pulse window editing & repetition exclusion (admin):**
  - Use the **Sample Repetitions** table to adjust left/right pulse feet
    (`◀`/`▶` snapping to detected orange candidate feet, `Pick L`, `Pick R`, or
    `Auto`), include/exclude individual repetitions, reset to automatic
    detection, and click **Save adjusted calibration**.
  - **Adjustment version limit:** up to **2 modified versions** are stored per
    calibration run while the **original unmodified calibration remains
    untouchable**. Saving a third modification warns the administrator that the
    oldest modified version will be replaced.
  - **Automatic downstream sync:** saving an adjustment automatically updates
    `pulse_summaries/{line_id}` in Firestore and recalculates all sample runs
    causally linked to that calibration.
- **Calibration curve & figures of merit:** displays the WLS linear fit
  (slope, intercept, `R²`, `χ²_red`, LOD/LOQ, residuals, and synced window
  width `W`). Verified spectra are cached in `VERIFIED_SPECTRA_CACHE` and shared
  directly with **Quantification**. See [Technical reference](TECHNICAL.md) and
  [Chronogram analysis](../analysis/CHRONOGRAMS.md) for full mathematical
  details.

![Calibration chronogram showing detected pulse windows and candidate feet](<../../PNG/Chronogram analysis.png>)

![Sample repetitions table for editing left/right pulse feet and excluding repetitions](../../PNG/Edit_feet.png)

![Calibration curve with weighted linear fit and figures of merit](../../PNG/Calibration.png)

---

## 5. Quantification

**Quantification** evaluates `SAMPLE_CHRONOGRAM` runs against their causally
linked WLS calibration model and provides quality-control (QC) metrics:

- **Automatic loading:** selecting a device and period (supporting multi-month
  selection) loads sample executions automatically without needing to click
  *Refresh runs*.
- **Causal calibration linking rule:**
  - Every `SAMPLE_CHRONOGRAM` links to the latest compatible calibration
    acquired at or before that sample (`cal.started_at_ms <= sample.started_at_ms`).
  - Acquiring a new calibration applies only to subsequent samples without
    altering earlier quantifications.
  - Editing and saving an existing calibration automatically updates all samples
    linked to that specific calibration, while leaving other calibrations and
    their samples unchanged.
- **Folded chronogram & single-point chart:** the full chronogram starts
  collapsed behind a **Show chronogram** button, foregrounding the clean
  **Sample measurements** single-point chart (window center time on X;
  **Predicted concentration ± error (mg/L)** or **Integrated AUC** on Y)
  alongside the **Reference calibration (WLS)** and **Sample quantification &
  QC** summary cards (theoretical vs predicted mother concentration,
  between-repetition SD, relative error, and recovery %).
- Runs without registry verification are flagged as provisional. Full analytical
  contracts are detailed in [Technical reference](TECHNICAL.md).

![Quantification workspace showing WLS reference card, QC metrics, and single-point predicted concentration chart](../../PNG/quantification.png)

---

## 6. Tunning

**Tunning** evaluates instrument signal stability, repeatability, and
reproducibility across `TUNNING` series (with multi-month filtering):

- **Interday stability:** control charts and ANOVA summary tracking drift and
  between-day variance across tuning sessions.
- **Intraday repeatability:** within-day replicate comparison and spectrum
  inspector to spot outliers or plasma/nebulization instability.
- Inspect displayed warnings and coverage diagnostics alongside numeric metrics;
  implementation details are in [Technical reference](TECHNICAL.md).

![Tunning interday signal stability control chart and ANOVA summary](../../PNG/INTERDAY.png)

![Tunning intraday repeatability and replicate spectrum inspector](../../PNG/Intraday.png)

---

## 7. Schedule Testing (Administrator)

**Schedule Testing** provides live remote orchestration of the portable
instrument through Firestore and Server-Sent Events (SSE). See
[Remote bridge integration](../instrument/REMOTE_BRIDGE.md) and
[Schedule recovery](../instrument/RECOVERY.md) for protocol and recovery
internals, and [Instrument UI guide](../instrument/UI_GUIDE.md) for the
desktop counterpart.

- **Dual-switch remote safety gate:** the always-visible toggle in the left
  sidebar (**Connected / Waiting for Portable Unit / Disconnected from Remote**)
  implements an independent AND gate in `devices/{device_id}.remote_control`
  (`portable_enabled AND portal_enabled`). Each side controls only its own
  switch: disconnecting from the portable unit can only be re-enabled physically
  on the portable unit.
- **Target Device:** monitors the portable agent's online/offline status,
  heartbeat age, and agent version (`remote_device_agents/{device_id}`).
- **Schedule Builder (`Saved & Personalized Sequences`):**
  - Synchronizes saved sequences bidirectionally between Firestore
    (`devices/{device_id}/saved_sequences`) and the portable unit
    (`schedule_sequences.json` / `schedule_sequences.xlsx`).
  - Expand **Create a personalized sequence** or **Edit blocks** to build, save,
    and launch custom sequences.
  - **Interrupted sequence (Resume with priming):** detects failed/interrupted
    runs (e.g., `FINE_XY_SCAN`) and lets administrators resume from a chosen
    block with automatic priming and XYZ/MPV route restoration.
- **Pending queue & drag-and-drop ordering:** lists queued sequences in
  `schedule_sequences/{command_id}` (auto-expiring after 90 days via native
  Firestore TTL), grouping consecutive identical runs and allowing drag-and-drop
  reordering before the portable agent claims the next command.
- **Live Execution (`Command Stream`):** displays dual progress bars (hardware
  execution vs parallel BigQuery upload & SHA-256 verification), session-locked
  plasma ON/OFF confirmation prompts over SSE, live timestamped logs, and
  emergency **Abort**. Progress updates sync every 15 seconds plus immediate
  updates on plasma confirmation or spectrometer USB reconnection; ephemeral
  `sequence_state/live` state is cleaned up automatically upon completion.

![Schedule Testing admin workspace showing remote link status, saved sequences, resume with priming, and live Command Stream](../../PNG/Schedule_Testing.png)

---

## Related documentation

- [Cloud data architecture (`CLOUD_DATA.md`)](CLOUD_DATA.md) — BigQuery nested
  schema + `sequence_manifest` clustering, Firestore v2 hierarchy, TTL policies,
  and server caching.
- [Portal technical reference (`TECHNICAL.md`)](TECHNICAL.md) — analytical
  algorithms, WLS regression, compatibility rules, and API contracts.
- [Deployment & authentication (`DEPLOYMENT.md`)](DEPLOYMENT.md) — Cloud Build,
  Cloud Run configuration, secrets, and Guest/Admin IAM isolation.
- [Chronogram & sequence analysis (`CHRONOGRAMS.md`)](../analysis/CHRONOGRAMS.md)
  — sequence verification, gap rules, and historical review.
- [Remote bridge integration (`REMOTE_BRIDGE.md`)](../instrument/REMOTE_BRIDGE.md)
  & [Schedule recovery (`RECOVERY.md`)](../instrument/RECOVERY.md) — portable
  agent protocol, plasma confirmation, and interrupted-run recovery.
- [Instrument UI guide (`UI_GUIDE.md`)](../instrument/UI_GUIDE.md) — desktop
  Tkinter application running on the portable unit.
