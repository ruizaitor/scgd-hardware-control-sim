# SCGD-OES Hardware Control UI · Public Demo

> **Official Web Portal (Development Preview):** Ask for permission to access.

This public repository is a **demo edition** published because the official SCGD-OES instrumentation repository is private. It provides a **hardware-free desktop UI viewer and simulator** that faithfully mirrors the real Tkinter instrument-control interface (`Manual`, `Sample`, `Schedule Testing`, and `Settings`), while replacing all physical laboratory hardware and real Google Cloud (`BigQuery` / `Firestore`) connections with local simulators that emulate device connection, spectrum acquisition, cloud upload, and verification status. The official web portal is in development and its source code is private; ask for permission to access it.

---

## What This Demo Includes

- **Exact 4-Tab Desktop Control UI (`main.py`, `gelp/ui/`)**:
  - **Manual:** Interactive controls for the 4-channel peristaltic pump, 5 individual pinch valves, 6-position multi-port rotary valve (MPV), XYZ translation stage (`auto_home`, relative moves, confirmed position readback), and live/single-shot synthetic spectral capture.
  - **Sample:** Live continuous spectral streaming across four UV–Vis bands (`200-300`, `300-400`, `400-500`, `500-600` nm) with dark correction, real-time Matplotlib plotting, and background simulated cloud batching.
  - **Schedule Testing:** Sequence builder/loader backed by `schedule_blocks.xlsx` and `schedule_sequences.xlsx` (`CALIBRATION_CHRONOGRAM`, `XY_SCAN`, `TUNNING`), timed chronogram stage execution, crash/interruption recovery journals (`.schedule_runs/`), and post-run simulated cloud verification.
    At the end of a sequence, confirm discharge-off with **Finish**; once peripheral shutdown is confirmed, the spectrometer becomes available for a new measurement while cloud processing can continue.
  - **Settings:** Per-channel pump configuration, line assignment (`Blank`, `Sample`, `Pattern`), elemental solution compositions, and persistent device configuration in `config.json`.
- **100% Hardware-Free Simulators (`gelp/hardware/`)**:
  - `positioning/duet_backend.py`: In-memory XYZ stage state with coordinate limits, homing, confirmed-position readback, and stop interrupts (no network calls).
  - `pumps/labmate4_controller.py`: In-memory Modbus RTU register simulation for safe flow-rate and unit (`uL/min` / `mL/min` / `L/min`) transitions (no USB/serial probing).
    Register writes and pump setup run without physical-device delays; operator confirmations and scheduled measurement durations are still honored.
  - `valves/individual_valve_controller.py` & `valves/mpv_controller.py`: Simulated GPIO pinch valves and 6-port encoder rotary valve state machine.
  - `spectrometers/`: Pure-Python synthetic UV–Vis emission generator + persistent subprocess live worker (`sim_live_worker.py`) implementing the `START`/`PAUSE`/`RESUME`/`STOP` streaming protocol and Excel dark-reference matching.
    Simulated dark captures contain the same detector baseline and noise as sample spectra, without emission peaks. Recapture dark references created before this change to avoid subtracting old simulated peaks.
- **100% Simulated Cloud Backend (`gelp/cloud/`)**:
  - Local in-memory `Firestore` & `BigQuery` simulators (`_sim_store.py`) that preserve configuration normalization, optimal XYZ lookup (`General`, `Mn`, `Cu`, `Cd`, `Li`, `Mg`), idempotent measurement batch uploads, XY preverification, partial-calibration continuation, and final sequence reconciliation returning `verified` status—with zero external credentials or cloud calls.
  - Simulated connections and device operations omit real-world connection and hardware delays to speed up demo testing; their timing does not represent a physical installation.
- **Workflow & Recovery Modules (`gelp/workflows/`)**:
  - `ScheduleRecovery`, `ScheduleProgress`, `BackgroundUploads`, `TimedChronogram`, `cloud_resume`, and `calibration_continuation`.

---

## Quick Start

Requires Python 3.11 or newer, pip, and Tkinter. Tkinter is included with
most Python installations; on some Linux distributions it must be installed
separately (for example, `python3-tk` on Debian/Ubuntu). Verify it with
`python -m tkinter` before starting the application.

```bash
git clone https://github.com/ruizaitor/scgd-hardware-control-sim.git
cd scgd-hardware-control-sim

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
python main.py
```

Run the automated test suite (`unittest`):

```bash
python -m unittest discover -s tests -v
```

---

## Reading the Web Portal Results

The portal turns spectra and scheduled measurements into views for inspecting
signals and analytical performance. The figures below are **synthetic
illustrations drawn from scratch**, not screenshots of the portal or
experimental results. Their values, thresholds, times and positions are
invented; the actual interface and results may differ. The desktop demo's cloud
backend is local and simulated: it does not upload data to the live portal.

### Overview

![Synthetic overview with a spectrum and two signal histories](docs/portal_examples/overview.png)

The upper graph shows intensity in arbitrary units (a.u.) versus wavelength:
peaks highlight wavelengths with stronger emission. The lower graphs follow
the signed spectral area for two example copper lines over time. Changes in
these histories help locate measurement events or changes in response; the
area itself is not a concentration.

### Spectrum analysis

![Synthetic selected spectrum and list of captured spectra](docs/portal_examples/spectrum_analysis.png)

Use the spectrum and its associated acquisition information to inspect one
measurement at a time. The horizontal axis is wavelength in nanometres and the
vertical axis is intensity. The example list shows time, XYZ position and
spectral band; comparing measurements can reveal shifts, peaks or background
changes.

### Chronogram analysis

![Synthetic chronogram with signal and example analysis windows](docs/portal_examples/chronogram.png)

A chronogram tracks the spectral response over time rather than wavelength.
For each spectrum, the signal is the **signed area relative to a linear
baseline** over the selected wavelength region. The thin line illustrates
individual values and the thicker line a smoothed trend. Shaded regions
illustrate sample and integration windows; repeated peaks can be compared
within and between levels. Negative areas are possible and do not by themselves
represent negative concentrations.

### Position scan

![Synthetic position scan with the best measured point marked](docs/portal_examples/position_scan.png)

The map compares measured X and Y positions at a fixed Z. Colour represents
the sample's mean signal divided by the blank's standard deviation: higher
values indicate a stronger signal relative to blank variability. The star
marks the best **measured** position, not a guarantee of a global optimum.
This ratio requires at least two valid blank measurements and positive blank
noise.

### Calibration

![Synthetic calibration curve with weighted fit and error bars](docs/portal_examples/calibration.png)

Each point represents the mean response of a standard concentration; error
bars show its standard deviation. The line illustrates a weighted least-squares
fit, and R² describes how closely the points follow it. The portal's fit does
not subtract the blank from the sample levels. Its detection and quantification
limits are estimated as `LOD = 3 × SD_blank / slope` and
`LOQ = 10 × SD_blank / slope`, respectively. These depend on a meaningful
positive slope and blank variability; the illustrated values are not validated
performance claims.

### Inter-day stability

![Synthetic inter-day signal relative to a reference](docs/portal_examples/interday.png)

Here each point shows an example run's mean signal relative to a 100%
reference, with error bars indicating variability. Comparing runs across days
can reveal drift or changes in precision. The warning and failure lines are
illustrative only, not universal acceptance limits.

### Intra-day repeatability

![Synthetic repeatability bars and overlaid replicate spectra](docs/portal_examples/intraday.png)

The bars illustrate relative standard deviation (`%RSD = 100 × SD / mean`)
for repeated measurements: a lower value generally means better repeatability
when the mean is meaningful. The overlaid spectra below show how closely
replicates agree around a selected line. The dashed thresholds are examples,
not evidence of instrument certification.

---

## Repository Structure

```text
scgd-hardware-control-sim/
├── main.py                              # Tkinter desktop application (4 control tabs)
├── config.json                          # Simulated pump, spectrometer & demo schedule config
├── schedule_blocks.xlsx                 # Synthetic reusable schedule building blocks
├── schedule_sequences.xlsx              # Synthetic demo sequences (CALIBRATION_CHRONOGRAM, XY_SCAN, TUNNING)
├── data/dark_references/                # Synthetic dark-frame Excel fixtures
├── docs/portal_examples/                # Synthetic illustrations of portal analyses
├── gelp/
│   ├── ui/                              # Shared widgets, styles, live spectrum controller
│   ├── hardware/                        # Hardware-free stage, pump, valve & spectrometer simulators
│   ├── cloud/                           # Local in-memory Firestore & BigQuery simulation layer
│   └── workflows/                       # Chronogram, recovery, progress & upload journal logic
├── tests/                               # Unit tests for simulated hardware, cloud, workflows & UI smoke check
├── .github/workflows/ci.yml             # CI on Python 3.11 & 3.13 (xvfb + unittest + sanitization check)
├── requirements.txt
└── pyproject.toml
```

---

## Privacy & Synthetic Data Notice

- No real experimental spectra, calibration curves, laboratory files, vendor driver binaries (`.pyd` / `.so` / `.exe`), service-account credentials, internal IP addresses, or `google-cloud-*` runtime dependencies are included in this repository.
- All spectra, dark references, optimal coordinates, images (`logo.png`, `peristaltic_pump.png`), and Excel schedules are 100% synthetic fixtures generated solely for demonstrating the instrumentation UI and verification architecture.
