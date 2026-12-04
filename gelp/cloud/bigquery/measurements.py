"""Simulated BigQuery measurement ingestion (GCP-free demo backend)."""

from __future__ import annotations

from datetime import datetime, timezone
import os
import uuid

from gelp.cloud._sim_store import SimulatedBigQueryClient, get_sim_store

DATASET_ID = os.environ.get("GELP_BIGQUERY_DATASET", "sim_gelp_lab")
TABLE_ID = os.environ.get("GELP_BIGQUERY_MEASUREMENTS_TABLE", "measurements")
INSERT_CHUNK_SIZE = 5000
MEASUREMENT_BATCH_SECONDS = float(os.environ.get("GELP_BIGQUERY_BATCH_SECONDS", "30"))

SCHEMA_FIELDS = (
    ("timestamp", "INTEGER", "REQUIRED"),
    ("wavelength", "FLOAT", "REQUIRED"),
    ("intensity", "FLOAT", "REQUIRED"),
    ("configuration_id", "STRING", "REQUIRED"),
)


def frame_to_measurement(frame):
    """Convert one spectrometer frame to the simulated measurement payload."""
    wavelengths = frame.get("wavelength", [])
    intensities = frame.get("intensity", [])
    if not wavelengths or len(wavelengths) != len(intensities):
        raise ValueError("spectrometer frame contains invalid spectrum data")
    captured_at = frame.get("timestamp")
    if captured_at is None:
        captured_at = datetime.now(timezone.utc)
    return {
        "measurement_id": str(uuid.uuid4()),
        "captured_at": _epoch_milliseconds(captured_at),
        "spectrum": [
            {"wavelength_nm": wavelength, "intensity": intensity}
            for wavelength, intensity in zip(wavelengths, intensities)
        ],
    }


def get_bigquery_client(credentials_path=None):
    """Return a local simulated BigQuery client."""
    return SimulatedBigQueryClient(get_sim_store(), project="sim-demo")


def table_path(client) -> str:
    return f"{client.project}.{DATASET_ID}.{TABLE_ID}"


def ensure_measurements_table(client=None):
    """Return the simulated BigQuery destination table path."""
    bigquery_client = client or get_bigquery_client()
    return table_path(bigquery_client)


def _flatten_measurements(measurements, configuration_id):
    configuration_id = str(configuration_id or "").strip()
    if not configuration_id:
        raise ValueError("configuration_id is required")

    rows = []
    row_ids = []
    for measurement in measurements:
        captured_at = measurement.get("captured_at")
        if not captured_at:
            raise ValueError("measurement captured_at is required")
        timestamp = _epoch_milliseconds(captured_at)
        measurement_id = str(measurement.get("measurement_id") or "").strip()
        spectrum = measurement.get("spectrum") or []
        if not measurement_id:
            raise ValueError("measurement_id is required for idempotent insertion")
        if not spectrum:
            raise ValueError(f"measurement {measurement_id} has no spectrum points")
        for index, point in enumerate(spectrum):
            rows.append(
                {
                    "timestamp": timestamp,
                    "wavelength": float(point["wavelength_nm"]),
                    "intensity": float(point["intensity"]),
                    "configuration_id": configuration_id,
                }
            )
            row_ids.append(f"{measurement_id}:{index}")
    return rows, row_ids


def _epoch_milliseconds(value):
    """Normalize an ISO datetime, datetime, or epoch value to 13-digit ms."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        numeric = float(value)
        milliseconds = int(numeric if numeric >= 1_000_000_000_000 else numeric * 1000)
        if len(str(abs(milliseconds))) != 13:
            raise ValueError(f"timestamp must resolve to 13-digit epoch ms: {value}")
        return milliseconds
    else:
        text = str(value).strip()
        if text.isdigit():
            return _epoch_milliseconds(int(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid measurement timestamp: {value}") from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    milliseconds = int(parsed.timestamp() * 1000)
    if len(str(abs(milliseconds))) != 13:
        raise ValueError(f"timestamp must resolve to 13-digit epoch ms: {value}")
    return milliseconds


def write_measurements(
    measurements,
    configuration_id,
    logger=None,
    client=None,
    before_insert=None,
    rejected_rows=None,
    responded_rows=None,
):
    """Simulate flattening and uploading spectra to BigQuery, returning verification status."""
    measurements = list(measurements or [])
    if not measurements:
        return True
    try:
        bigquery_client = client or get_bigquery_client()
        full_table_id = ensure_measurements_table(bigquery_client)
        rows, row_ids = _flatten_measurements(measurements, configuration_id)
        for offset in range(0, len(rows), INSERT_CHUNK_SIZE):
            chunk_ids = row_ids[offset : offset + INSERT_CHUNK_SIZE]
            if before_insert is not None:
                before_insert(chunk_ids)
            errors = bigquery_client.insert_rows_json(
                full_table_id,
                rows[offset : offset + INSERT_CHUNK_SIZE],
                row_ids=chunk_ids,
            )
            if errors:
                if rejected_rows is not None:
                    rejected_rows(
                        [
                            chunk_ids[e["index"]]
                            for e in errors
                            if isinstance(e, dict)
                            and type(e.get("index")) is int
                            and 0 <= e["index"] < len(chunk_ids)
                        ]
                    )
                if responded_rows is not None:
                    responded_rows(chunk_ids)
                raise RuntimeError(f"row insertion errors: {errors}")
            if responded_rows is not None:
                responded_rows(chunk_ids)
        if logger is not None:
            logger(
                f"-> BigQuery (simulated): uploaded and verified {len(rows)} points "
                f"from {len(measurements)} measurements into {full_table_id}"
            )
        return True
    except Exception as exc:
        if logger is not None:
            logger(f"-> BigQuery (simulated) write error: {exc}")
        return False
