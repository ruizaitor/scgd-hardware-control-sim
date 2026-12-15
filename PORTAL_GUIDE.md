# Portal user guide

[Home](README.md) · [Open the portal](https://lab-portal-474692018619.europe-west1.run.app/) ·
[System architecture](docs/ARCHITECTURE.md)

The portal lets operators inspect data uploaded by the instrument and perform
spectral and sequence analysis. Sign in as a guest to browse permitted data or
as an administrator for shared calibration changes and the Schedule Testing
workspace. Access and capabilities depend on the deployed configuration.

*Screenshot requested: sign-in screen and portal navigation.*

```mermaid
flowchart LR
    User --> Browser[Browser and local refresh cache]
    Browser --> Flask[Portal Flask routes]
    Flask --> Auth[Sessions and access checks]
    Flask --> FS[Firestore: configuration and run metadata]
    Flask --> BQ[BigQuery: spectra and analysis data]
    FS --> Results[Analysis workspaces]
    BQ --> Results
    Results --> Browser
```

## Overview

Choose a device to see its latest spectrum and the small chronograms. Select an
integration time and position matching as needed; open a chronogram for a
larger, independently selectable historical window. Auto-refresh reuses a
browser cache and queries new data when appropriate. The small plots cover two
hours; data arriving more than five minutes late may wait until the next full
reconciliation. The cache is per browser and is cleared on reload. The
[BigQuery guide](docs/BIGQUERY_GUIDE.md) explains query costs and limitations.

The area cache stores acquisition identities and calculated areas, not a second
authoritative copy of the database. When Overview or a calibration needs
several spectral lines, complete spectra are read once in bounded blocks and
reused locally for the active execution. The browser may evict blocks when its
memory budget is reached; evicted data is reloadable and never deletes
BigQuery or local acquisition evidence.

![Overview workspace showing latest spectrum and chronograms](PNG/Overview.png)

## Spectrum Analysis

The page loads up to 25 complete spectra at a time; it does not load every page
at once. Counting and loading the page still require BigQuery queries. Use the
device, time and XYZ filters to find acquisitions; select a measurement
row to inspect its spectrum and use the graph controls to navigate. The table
and its general time series refresh when the workspace is revisited after
background updates.

![Spectrum Analysis workspace showing filters, measurement table, and spectrum plot](PNG/Spectrum%20analysis.png)

## Position Scan

Choose the device and a completed XY scan, inspect acquisitions and calculate
spatial signal-to-noise results for the selected element. Follow the scan's
blank/sample classifications and review the displayed coverage before drawing
conclusions. Historical registry and completeness details are in
[analysis sequence review](docs/ANALYSIS_SEQUENCE_REVIEW.md).

![Position Scan workspace with spatial SNR map](PNG/Position%20scan.png)

## Calibrations

Choose a verified or explicitly reviewed calibration run (filtering by `Year`
and `Month` dropdowns) and inspect its metadata, pulse windows and calibration
curves. An administrator can adjust pulse boundaries with **Edit feet**
(snapping to detected orange candidate feet via `◀`/`▶` arrows and previewing
the proposed window before recalculation) and exclude repetitions, then save
shared changes. Review the result and the affected run before saving; the
adjustment is shared with other users and affects downstream quantification.
Verified spectra are cached in memory (`VERIFIED_SPECTRA_CACHE`) and shared
directly with the **Experimental** workspace.

![Calibration chronogram showing pulse windows and detected feet](PNG/Chronogram%20analysis.png)

![Calibration curve with weighted linear fit and figures of merit](PNG/Calibration.png)

## Experimental and Tunning

**Experimental** evaluates sample chronograms against the selected calibration
reference and shows quantification and quality-control information. Runs found
directly without registry verification are identified as provisional. **Tunning**
shows stability and repeatability/reproducibility results across tuning series.
Inspect warnings and data coverage alongside the numeric results. Detailed
analysis behavior is documented in [portal technical notes](PORTAL.md).

![Tunning interday signal stability control chart and ANOVA summary](PNG/INTERDAY.png)

![Tunning intraday repeatability and replicate spectrum inspector](PNG/Intraday.png)

## Schedule Testing

Administrators can access the portal's remote schedule workspace and the
always-visible **Connected / Disconnected from Remote** toggle in the left
sidebar (synchronized with the portable unit via `devices/{device_id}.remote_control`).

- **Schedule Builder**: displays all saved sequences synchronized
  bidirectionally between Firestore (`devices/{device_id}/saved_sequences`) and
  the portable unit (`schedule_sequences.json` / `schedule_sequences.xlsx`) so
  standard protocols can be launched in one click. The **Sequence Blocks**
  editor starts collapsed and expands via **Create a personalized sequence** (or
  **Edit blocks**), allowing admins to build, save to cloud/portable, and launch
  custom sequences.
- **Command Stream**: shows a dual-track progress bar (hardware sequence
  execution + parallel cloud upload and BigQuery SHA-256 verification with
  color-coded status messages), live logs, plasma safety confirmation modals,
  and emergency abort. Physical validation and local operator supervision are
  still required; see the [bridge integration notes](bridge/README_INTEGRACION_INTERFAZ.md).

*Screenshot requested: Schedule Testing showing device and execution status.*

## Further information

See [portal technical notes](PORTAL.md) for analysis contracts, authentication,
and implementation, and [deployment](docs/DEPLOYMENT.md) for the Cloud Build
and Cloud Run path.
