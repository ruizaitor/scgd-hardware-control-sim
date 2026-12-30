# SCGD-OES / GELP Backend, Simulator & Documentation

> **Official Web Portal:** **[https://lab-portal-474692018619.europe-west1.run.app/](https://lab-portal-474692018619.europe-west1.run.app/)**

This public repository brings together:
1. The **backend services** of the GELP laboratory portal (`app.py`, `portal/`, `bridge/`, and Google Cloud deployment/security files).
2. The **complete technical documentation** of the GELP system (`docs/portal/`, `docs/instrument/`, `docs/analysis/`).
3. A **hardware-free desktop simulator** (`main.py`, `gelp/`) that mirrors the Tkinter instrument-control interface without physical hardware or cloud credentials.

> **Note:** The web frontend (`templates/` and `static/` assets) is intentionally omitted from this repository. To explore the interactive web interface and live laboratory views, open the **[GELP LAB Portal](https://lab-portal-474692018619.europe-west1.run.app/)**.

---

## How the System Works

```text
Portable Instrument (or Local Simulator)
  ├── Configuration, sequences & run state ──► Cloud Firestore (v2: devices/{device_id}/...)
  └── Spectral measurements (1 row/spectrum) ─► BigQuery (v2: gelp_lab.measurements)
                                                      ▲
Web Portal (Cloud Run) ──► Flask Backend API ─────────┘
                            (app.py + portal/)
```

- The **instrument** acquires UV–Vis emission spectra and writes configuration/run metadata to **Firestore** and spectral arrays to **BigQuery**.
- The **Flask backend** (`app.py`, `portal/`) joins both sources by `configuration_id` and `sequence_run_id`, runs analytical calculations (SNR maps, WLS calibrations, sample quantification, tuning ANOVA), and manages admin-only remote scheduling.
- The **local simulator** (`main.py`, `gelp/`) runs completely offline with in-memory hardware and cloud mocks for hardware-free testing and demos.

---

## Services Overview

### Cloud & Infrastructure Services (Google Cloud — `europe-west1`)

| Service | Purpose | Configuration / Files |
| :--- | :--- | :--- |
| **Cloud Run (`lab-portal`)** | Hosts the Flask + Gunicorn portal backend (`1 vCPU`, `512 MiB`, concurrency `16`). | `Dockerfile`, `cloudbuild.yaml`, `app.py` |
| **BigQuery (`gelp_lab.measurements`, `sequence_manifests`)** | Nested v2 measurement store (1 row per spectrum with `wavelengths[]` / `intensities[]`, clustered by `configuration_id, timestamp`) and immutable sequence manifests. | `portal/cloud/clients.py`, `docs/portal/CLOUD_DATA.md` |
| **Cloud Firestore (v2)** | Hierarchical device store (`devices/{device_id}/configurations`, `sequences`, `saved_sequences`, `schedule_sequences`, `recovery_requests`) and live state. | `portal/cloud/firestore_schema.py`, `firestore.rules`, `firestore.indexes.json` |
| **Cloud Build & Artifact Registry** | Automated build and deployment pipeline from `main`, including `firestore.rules` publishing. | `cloudbuild.yaml`, `firebase.json` |
| **Secret Manager & IAM** | Injects admin secrets at runtime and isolates Guest/non-admin reads via a dedicated read-only service account (`PORTAL_VIEWER_SERVICE_ACCOUNT`). | `portal/auth.py`, `portal/cloud/clients.py` |
| **Calibration Recovery Worker** | Private Cloud Run worker triggered by Eventarc (`calibration-recovery-v2`) to recover interrupted calibrations. | `portal/calibrations/recovery.py`, `docs/instrument/RECOVERY.md` |

### Backend API Modules (`app.py`, `portal/`, `bridge/`)

| Module | Responsibility |
| :--- | :--- |
| **`app.py`** | Flask application factory, blueprint registration, gzip compression, security headers, and `/health` endpoint. |
| **`portal/auth.py`** | Server-backed Admin/Guest session management, CSRF validation, and sliding-window rate limiting. |
| **`portal/cloud/`** | BigQuery & Firestore clients (fail-closed Guest isolation), Firestore v2 schema helpers, TTL config cache, and bounded verified-spectra cache. |
| **`portal/devices/`** | Device discovery, configuration snapshots, and measurement listing APIs. |
| **`portal/measurements/`** | Spectral band extraction (NumPy binary search), signed-area integration, element definitions, and monthly summaries. |
| **`portal/spectral_blocks/`** | Incremental cursor-based spectral block streaming with session-bound validation. |
| **`portal/position_scan/`** | `XY_SCAN` execution discovery, duplicate review, spatial SNR map calculation, and optimal XYZ persistence. |
| **`portal/calibrations/`** | `CALIBRATION_CHRONOGRAM` analysis, pulse-window/foot detection, weighted least-squares (WLS) regression, and shared Firestore overrides. |
| **`portal/experimental/`** | `SAMPLE_CHRONOGRAM` quantification against saved calibration references, dilution/flow checks, and uncertainty/QC metrics. |
| **`portal/tuning/`** | Intraday and interday drift monitoring, SNR checks, and one-way ANOVA repeatability/reproducibility. |
| **`portal/remote_schedule/` & `portal/queue_order.py`** | Admin-only remote sequence queue (`schedule_sequences`), deterministic queue ordering, Server-Sent Events (SSE) stream, and exclusive plasma ON/OFF confirmation prompts. |
| **`bridge/`** | Firestore remote-schedule and plasma-prompt bridge adapters for the portable Raspberry Pi instrument. |

---

## Repository Structure

```text
scgd-hardware-control-sim/
├── app.py                        # Flask backend entry point (API + /health)
├── portal/                       # Backend API blueprints, analytics & cloud clients (no frontend)
│   ├── auth.py
│   ├── queue_order.py
│   ├── cloud/
│   ├── devices/
│   ├── measurements/
│   ├── spectral_blocks/
│   ├── position_scan/
│   ├── calibrations/
│   ├── experimental/
│   ├── tuning/
│   └── remote_schedule/
├── bridge/                       # Remote-schedule & plasma-prompt bridge for the portable system
├── Dockerfile                    # Cloud Run container definition
├── cloudbuild.yaml               # Cloud Build & Firestore rules deployment pipeline
├── firestore.rules               # Firestore role-based security rules
├── firestore.indexes.json        # Firestore composite indexes
├── firebase.json                 # Firebase rules deployment config
├── requirements-portal.txt       # Backend runtime dependencies
├── main.py                       # Hardware-free Tkinter desktop simulator
├── gelp/                         # Simulated hardware, cloud & workflow modules for local demos
├── tests/                        # Unit and smoke tests for the simulator
└── docs/                         # Full system, cloud, operations & development documentation
```

---

## Quick Start

### 1. Run the Hardware-Free Desktop Simulator & Tests

Requires Python 3.11+ and Tkinter (`python -m tkinter`).

```bash
git clone https://github.com/ruizaitor/scgd-hardware-control-sim.git
cd scgd-hardware-control-sim

python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux / macOS:      source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

Run the automated test suite:

```bash
python -m unittest discover -s tests -v
```

### 2. Install Backend Dependencies

```bash
pip install -r requirements-portal.txt
```

Running the backend against Google Cloud requires `BIGQUERY_PROJECT`, `PORTAL_SECRET_KEY`, and admin/viewer configuration as documented in [docs/portal/TECHNICAL.md](docs/portal/TECHNICAL.md).

---

## Documentation

- **[Web Portal (Live)](https://lab-portal-474692018619.europe-west1.run.app/)**
- **[Documentation Index](docs/README.md)**
- **[Cloud Data Architecture (BigQuery v2 & Firestore v2)](docs/portal/CLOUD_DATA.md)**
- **[Portal Technical Notes](docs/portal/TECHNICAL.md)** & **[Portal Guide](docs/portal/GUIDE.md)**
- **[Deployment & Cloud Run](docs/portal/DEPLOYMENT.md)**
- **[Chronograms & Analysis](docs/analysis/CHRONOGRAMS.md)** & **[Development](docs/analysis/DEVELOPMENT.md)**
- **[Instrument UI Guide](docs/instrument/UI_GUIDE.md)**, **[Setup](docs/instrument/SETUP.md)** & **[Operations](docs/instrument/OPERATIONS.md)**
- **[Hydraulics](docs/instrument/HYDRAULICS.md)** & **[Recovery](docs/instrument/RECOVERY.md)**
- **[Remote Bridge Integration](docs/instrument/REMOTE_BRIDGE.md)**

---

## Privacy & Credentials Notice

- No service-account keys, real password hashes, vendor driver binaries, or raw experimental datasets are stored in this repository.
- The local desktop simulator (`main.py`, `gelp/`, `data/dark_references/`) uses 100% synthetic fixtures and in-memory mocks.
