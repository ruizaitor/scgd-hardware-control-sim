"""Execution-scoped, complete retrieval for spatial scan analysis."""

import re
from urllib.parse import quote

import numpy as np
from google.cloud import bigquery

from portal.cloud import firestore_schema as fs_schema
from portal.measurements.spectra import extract_spectrum_band


def _device(device_id):
    if not isinstance(device_id, str) or not device_id.strip() or device_id != device_id.strip():
        raise ValueError("device_id is required")
    return device_id


POSITION_SCAN_SEQUENCES = frozenset({"XY_SCAN", "XYZ_SCAN", "FINE_XY_SCAN"})


def _run_start(run_id, device_id, allowed_devices=None):
    """Reject noncanonical and cross-device IDs before touching cloud data."""
    if not isinstance(run_id, str):
        raise ValueError("Invalid XY_SCAN sequence_run_id")
    parts = run_id.split("|")
    valid_prefixes = {quote(cand, safe="") for cand in (allowed_devices or {device_id})}
    if (
        len(parts) != 4
        or parts[0] not in valid_prefixes
        or parts[1] not in POSITION_SCAN_SEQUENCES
        or not re.fullmatch(r"[1-9][0-9]{12}", parts[2])
        or not re.fullmatch(r"[0-9a-f]{32}", parts[3])
    ):
        raise ValueError("Invalid XY_SCAN sequence_run_id for this device")
    return int(parts[2])


def load_scan(
    fs_client,
    bq_client,
    collection_name,
    table_id,
    device_id,
    run_id,
    wavelength_min,
    wavelength_max,
    *,
    configuration_ids,
    verified_acquisitions,
    use_manifest_join=False,
    acquisition_count=None,
):
    """Read every acquisition, limited to the integration window and its neighbors.

    Fetch bounded result pages and keep spectra in compact arrays.
    No acquisition date filter or LIMIT is applied, including for runs resumed
    after midnight. Cloud errors propagate rather than masquerading as empty data.
    """
    _device(device_id)
    use_v2 = fs_schema.is_v2_client(fs_client)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs_client, device_id)
        if use_v2
        else (device_id, {device_id})
    )
    _run_start(run_id, device_id, allowed_devices=allowed)
    if (
        not isinstance(wavelength_min, (int, float))
        or not isinstance(wavelength_max, (int, float))
        or not np.isfinite(wavelength_min)
        or not np.isfinite(wavelength_max)
        or wavelength_min >= wavelength_max
    ):
        raise ValueError("Invalid integration interval")
    if fs_client is None or bq_client is None:
        raise RuntimeError("Firestore and BigQuery clients are required")
    if not isinstance(table_id, str) or not re.fullmatch(r"`[A-Za-z0-9_.:-]+`", table_id):
        raise ValueError("Invalid measurements table identifier")
    if not configuration_ids or (not verified_acquisitions and not use_manifest_join):
        raise ValueError("Registered configurations and verified acquisitions are required")
    col = (
        fs_schema.configurations_collection(fs_client, canonical_id)
        if use_v2
        else fs_client.collection(collection_name)
    )
    references = [col.document(cid) for cid in configuration_ids]
    query = fs_client.get_all(references)
    configs = {}
    for document in query:
        if not document.exists:
            raise LookupError("A registered configuration is unavailable")
        data = document.to_dict() or {}
        if data.get("sequence_run_id") != run_id or data.get("device_id") not in allowed:
            raise ValueError("Inconsistent execution membership in configuration metadata")
        configs[document.id] = {**data, "configuration_id": document.id}
    if set(configs) != set(configuration_ids):
        raise LookupError("Registered configurations are unavailable")
    if not configs:
        raise LookupError("XY_SCAN execution not found for this device")
    if use_manifest_join:
        from portal.cloud import clients as cloud

        manifest_table = cloud.sequence_manifest_source(bq_client)
        sql = f"""
            SELECT
                source.timestamp,
                source.configuration_id,
                ARRAY(
                    SELECT w
                    FROM UNNEST(source.wavelengths) AS w WITH OFFSET idx
                    WHERE w BETWEEN @wl_min AND @wl_max
                    ORDER BY idx
                ) AS wavelengths,
                ARRAY(
                    SELECT source.intensities[OFFSET(idx)]
                    FROM UNNEST(source.wavelengths) AS w WITH OFFSET idx
                    WHERE w BETWEEN @wl_min AND @wl_max
                    ORDER BY idx
                ) AS intensities
            FROM {manifest_table} AS m
            INNER JOIN {table_id} AS source
              ON source.configuration_id = m.configuration_id
             AND source.timestamp = m.timestamp
            WHERE source.configuration_id IN UNNEST(@configuration_ids)
            ORDER BY source.timestamp ASC, source.configuration_id ASC
        """
        query_parameters = [
            bigquery.ScalarQueryParameter("sequence_run_id", "STRING", run_id),
            bigquery.ArrayQueryParameter("configuration_ids", "STRING", sorted(configs)),
            bigquery.ScalarQueryParameter("wl_min", "FLOAT64", float(wavelength_min) - 0.5),
            bigquery.ScalarQueryParameter("wl_max", "FLOAT64", float(wavelength_max) + 0.5),
        ]
        job_config = bigquery.QueryJobConfig(query_parameters=query_parameters)
        measurements = []
        for row in bq_client.query(sql, job_config=job_config).result(page_size=250):
            config_id = str(row["configuration_id"])
            if config_id not in configs:
                raise ValueError("Measurement does not belong to selected execution")
            timestamp = int(row["timestamp"])
            spectrum = extract_spectrum_band(row, float(wavelength_min), float(wavelength_max))
            measurements.append(
                {
                    "measurement_id": f"{config_id}:{timestamp}",
                    "configuration_id": config_id,
                    "timestamp": timestamp,
                    "spectrum": spectrum,
                }
            )
        cloud.validate_sequence_acquisitions(measurements, acquisition_count)
        return {
            "sequence_run_id": run_id,
            "device_id": device_id,
            "configurations": [configs[key] for key in sorted(configs)],
            "measurements": sorted(
                measurements, key=lambda item: (item["timestamp"], item["configuration_id"])
            ),
        }

    verified_filter = """AND EXISTS (
              SELECT 1 FROM UNNEST(@verified_acquisitions) AS accepted
              WHERE accepted.configuration_id = source.configuration_id
                AND accepted.timestamp = source.timestamp
            )"""
    sql = f"""
        SELECT
            timestamp,
            configuration_id,
            ARRAY(
                SELECT w
                FROM UNNEST(source.wavelengths) AS w WITH OFFSET idx
                WHERE w BETWEEN @wl_min AND @wl_max
                ORDER BY idx
            ) AS wavelengths,
            ARRAY(
                SELECT source.intensities[OFFSET(idx)]
                FROM UNNEST(source.wavelengths) AS w WITH OFFSET idx
                WHERE w BETWEEN @wl_min AND @wl_max
                ORDER BY idx
            ) AS intensities
        FROM {table_id} AS source
        WHERE configuration_id IN UNNEST(@configuration_ids)
          AND timestamp BETWEEN @min_ts AND @max_ts
          {verified_filter}
        ORDER BY timestamp ASC, configuration_id ASC
    """
    timestamps = [int(item["timestamp"]) for item in verified_acquisitions]
    query_parameters = [
        bigquery.ArrayQueryParameter("configuration_ids", "STRING", sorted(configs)),
        bigquery.ScalarQueryParameter("min_ts", "INT64", min(timestamps)),
        bigquery.ScalarQueryParameter("max_ts", "INT64", max(timestamps)),
        bigquery.ScalarQueryParameter("wl_min", "FLOAT64", float(wavelength_min) - 0.5),
        bigquery.ScalarQueryParameter("wl_max", "FLOAT64", float(wavelength_max) + 0.5),
    ]
    query_parameters.append(
        bigquery.ArrayQueryParameter(
            "verified_acquisitions",
            "STRUCT",
            [
                bigquery.StructQueryParameter(
                    None,
                    bigquery.ScalarQueryParameter(
                        "configuration_id", "STRING", item["configuration_id"]
                    ),
                    bigquery.ScalarQueryParameter("timestamp", "INT64", item["timestamp"]),
                )
                for item in verified_acquisitions
            ],
        )
    )
    job_config = bigquery.QueryJobConfig(query_parameters=query_parameters)
    measurements = []
    allowed_pairs = {
        (item["configuration_id"], item["timestamp"]) for item in verified_acquisitions
    }
    for row in bq_client.query(sql, job_config=job_config).result(page_size=250):
        config_id = str(row["configuration_id"])
        if config_id not in configs:
            raise ValueError("Measurement does not belong to selected execution")
        timestamp = int(row["timestamp"])
        if (config_id, timestamp) not in allowed_pairs:
            raise ValueError("Measurement is not a verified acquisition")
        # Preserve missing/nonfinite values for per-acquisition analysis diagnostics.
        spectrum = extract_spectrum_band(row, float(wavelength_min), float(wavelength_max))
        measurements.append(
            {
                "measurement_id": f"{config_id}:{timestamp}",
                "configuration_id": config_id,
                "timestamp": timestamp,
                "spectrum": spectrum,
            }
        )
    if {(item["configuration_id"], item["timestamp"]) for item in measurements} != allowed_pairs:
        raise LookupError("A registered acquisition is unavailable in BigQuery")
    return {
        "sequence_run_id": run_id,
        "device_id": device_id,
        "configurations": [configs[key] for key in sorted(configs)],
        "measurements": sorted(
            measurements, key=lambda item: (item["timestamp"], item["configuration_id"])
        ),
    }
