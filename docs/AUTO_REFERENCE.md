# Auto-Generated System Reference

> This file is automatically refreshed by the `sync-docs-on-commit` pre-commit hook
> (`tools/sync_docs_on_commit.py`). Do not edit manually.

## Portal HTTP & SSE Endpoints

| Method | Path | Handler | Source |
| --- | --- | --- | --- |
| `GET` | `/` | `index` | [`app.py`](../app.py) |
| `POST` | `/api/auth/guest` | `post_auth_guest` | [`portal/auth.py`](../portal/auth.py) |
| `POST` | `/api/auth/login` | `post_auth_login` | [`portal/auth.py`](../portal/auth.py) |
| `POST` | `/api/auth/logout` | `post_auth_logout` | [`portal/auth.py`](../portal/auth.py) |
| `GET` | `/api/auth/session` | `get_auth_session` | [`portal/auth.py`](../portal/auth.py) |
| `GET` | `/api/calibrations` | `list_calibrations` | [`portal/calibrations/routes.py`](../portal/calibrations/routes.py) |
| `POST` | `/api/calibrations/adjustment` | `save_calibration_adjustment_route` | [`portal/calibrations/routes.py`](../portal/calibrations/routes.py) |
| `POST` | `/api/calibrations/chronogram` | `calibration_chronogram` | [`portal/calibrations/routes.py`](../portal/calibrations/routes.py) |
| `GET` | `/api/calibrations/details` | `calibration_details` | [`portal/calibrations/routes.py`](../portal/calibrations/routes.py) |
| `GET` | `/api/calibrations/elements` | `calibration_elements` | [`portal/calibrations/routes.py`](../portal/calibrations/routes.py) |
| `GET` | `/api/calibrations/pulse-summary` | `calibration_pulse_summary` | [`portal/calibrations/routes.py`](../portal/calibrations/routes.py) |
| `GET` | `/api/device-data` | `device_data` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/device-integration-times` | `device_integration_times` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/device-latest` | `device_latest` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/device-spectrum` | `device_spectrum` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/device-timeseries` | `device_timeseries` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/device-timeseries-batch` | `device_timeseries_batch` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/devices` | `devices` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `POST` | `/api/experimental/quantify` | `experimental_quantify` | [`portal/experimental/routes.py`](../portal/experimental/routes.py) |
| `GET` | `/api/experimental/sample-points-summary` | `sample_points_summary` | [`portal/experimental/routes.py`](../portal/experimental/routes.py) |
| `GET` | `/api/experimental/sources` | `experimental_sources` | [`portal/experimental/routes.py`](../portal/experimental/routes.py) |
| `GET` | `/api/position-scans` | `position_scans` | [`portal/position_scan/routes.py`](../portal/position_scan/routes.py) |
| `GET` | `/api/position-scans/acquisitions` | `position_scan_acquisitions` | [`portal/position_scan/routes.py`](../portal/position_scan/routes.py) |
| `POST` | `/api/position-scans/areas` | `position_scan_areas` | [`portal/position_scan/routes.py`](../portal/position_scan/routes.py) |
| `POST` | `/api/position-scans/calculate` | `position_scan_calculate` | [`portal/position_scan/routes.py`](../portal/position_scan/routes.py) |
| `POST` | `/api/position-scans/generate-fine-sequence` | `generate_fine_xy_sequence` | [`portal/position_scan/routes.py`](../portal/position_scan/routes.py) |
| `POST` | `/api/position-scans/save-optimal-position` | `position_scan_save_optimal_position` | [`portal/position_scan/routes.py`](../portal/position_scan/routes.py) |
| `GET` | `/api/remote-schedule/agents` | `list_agents` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `GET` | `/api/remote-schedule/commands` | `list_commands` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `POST` | `/api/remote-schedule/commands` | `create_command` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `GET` | `/api/remote-schedule/commands/<command_id>` | `get_command` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `POST` | `/api/remote-schedule/commands/<command_id>/abort` | `abort_command` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `GET` | `/api/remote-schedule/commands/<command_id>/events` | `stream_command_events` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `POST` | `/api/remote-schedule/commands/<command_id>/prompts/<prompt_id>/respond` | `respond_prompt` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `GET` | `/api/remote-schedule/queue` | `get_queue` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `PUT` | `/api/remote-schedule/queue` | `reorder_queue` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `GET` | `/api/remote-schedule/remote-control` | `get_remote_control_state` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `POST` | `/api/remote-schedule/remote-control` | `set_remote_control_state` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `POST` | `/api/remote-schedule/resume` | `resume_remote_sequence` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `GET` | `/api/remote-schedule/sequences` | `list_saved_sequences` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `POST` | `/api/remote-schedule/sequences` | `save_cloud_sequence` | [`portal/remote_schedule/routes.py`](../portal/remote_schedule/routes.py) |
| `GET` | `/api/session-data` | `removed_session_api` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/session-timeseries` | `removed_session_api` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/sessions` | `removed_session_api` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `DELETE` | `/api/sessions/<session_id>` | `removed_session_delete` | [`portal/devices/routes.py`](../portal/devices/routes.py) |
| `GET` | `/api/spectral-blocks/available-periods` | `available_periods` | [`portal/spectral_blocks/routes.py`](../portal/spectral_blocks/routes.py) |
| `POST` | `/api/spectral-blocks/band-areas` | `band_areas` | [`portal/spectral_blocks/routes.py`](../portal/spectral_blocks/routes.py) |
| `POST` | `/api/spectral-blocks/next` | `next_page` | [`portal/spectral_blocks/routes.py`](../portal/spectral_blocks/routes.py) |
| `GET` | `/api/spectral-blocks/sample-runs` | `sample_runs` | [`portal/spectral_blocks/routes.py`](../portal/spectral_blocks/routes.py) |
| `POST` | `/api/spectral-blocks/start` | `start` | [`portal/spectral_blocks/routes.py`](../portal/spectral_blocks/routes.py) |
| `POST` | `/api/tuning/evaluate` | `tuning_evaluate` | [`portal/tuning/routes.py`](../portal/tuning/routes.py) |
| `GET` | `/api/tuning/runs` | `tuning_runs` | [`portal/tuning/routes.py`](../portal/tuning/routes.py) |
| `POST` | `/api/tuning/wasted` | `tuning_set_wasted` | [`portal/tuning/routes.py`](../portal/tuning/routes.py) |
| `GET` | `/health` | `health` | [`app.py`](../app.py) |
| `GET` | `/logo.png` | `logo` | [`app.py`](../app.py) |

## Saved Schedule Sequences (`schedule_sequences.json`)

| Sequence | Blocks | Estimated Duration (min) |
| --- | :---: | :---: |
| `CALIBRATION_CHRONOGRAM` | 3 | 0.0 |
| `CHANGE MPV` | 2 | 2.3 |
| `FINE_XY_SCAN` | 104 | 62.0 |
| `Quick dark test` | 9 | 3.8 |
| `SAMPLE_CHRONOGRAM` | 3 | 0.0 |
| `TUNNING` | 7 | 6.0 |
| `XYZ_SCAN` | 64 | 38.7 |
| `XY_SCAN` | 99 | 59.7 |

## Repository Documentation Index

- [`api-load-report.md`](../api-load-report.md)
- [`README.md`](../README.md)
- [`docs/AUTO_REFERENCE.md`](AUTO_REFERENCE.md)
- [`docs/README.md`](README.md)
- [`docs/TO_DO.md`](TO_DO.md)
