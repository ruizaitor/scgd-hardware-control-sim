# Documentation index

[Home](../README.md) · [Portal guide](portal/GUIDE.md) · [UI guide](instrument/UI_GUIDE.md) · [Auto-generated reference](AUTO_REFERENCE.md)

## Web portal & Google Cloud

- [Portal user guide](portal/GUIDE.md) — Overview, Spectrum Analysis, Position Scan, Calibrations, Quantification, Tunning and Schedule Testing
- [Portal technical notes](portal/TECHNICAL.md) — internal architecture, causal calibration-sample linking, 2-version adjustment history and caching
- [Cloud data architecture (BigQuery v2 & Firestore v2)](portal/CLOUD_DATA.md) — schema, collections (`devices`, `remote_device_agents`, `schedule_sequences`), BigQuery layout and costs
- [Portal deployment & local access](portal/DEPLOYMENT.md) — Cloud Build, Cloud Run (`lab-portal`) and local impersonated launcher

## Portable instrument (Raspberry Pi)

- [Instrument UI guide](instrument/UI_GUIDE.md) — desktop pages and acquisition workflow
- [Setup and configuration](instrument/SETUP.md) — Raspberry Pi environment and hardware setup
- [Operator runbook](instrument/OPERATIONS.md) — operating checks and daily procedures
- [Hydraulic system](instrument/HYDRAULICS.md) — pumps, MPV, valves and tubing topology
- [Schedule & calibration recovery](instrument/RECOVERY.md) — interrupted sequence resume, spectrometer reconnection and recovery worker
- [Remote bridge integration](instrument/REMOTE_BRIDGE.md) — Firestore `on_snapshot` bridge and plasma prompt handshake

## Analysis, development & references

- [Chronograms, run identity & review](analysis/CHRONOGRAMS.md) — sample/calibration chronograms, `sequence_run_id` and historical review
- [Development and test commands](analysis/DEVELOPMENT.md) — local testing, linting and maintenance
- [Pending work](TODO.md)
- [Hydraulic stage diagrams, December 2026](references/hydraulics/Solution_provider_16_12_2026.pdf) ([LaTeX source](references/hydraulics/Solution_provider_16_12_2026.tex))
- [Solution-provider diagrams, 2024 historical configuration](references/hydraulics/Solutionprovider_14-05-24.pdf)
- [Scientific article notes (SCGD-AES)](references/SCGD_AES_glucose_oral_solution.md)
