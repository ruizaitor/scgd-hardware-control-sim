"""Read calibration execution metadata, acquisition counts, and chronogram analysis."""

import hashlib
import hmac
import re
from datetime import UTC, datetime
from urllib.parse import quote

import numpy as np
from flask import Blueprint, jsonify, request, session
from google.api_core.exceptions import AlreadyExists, Conflict, FailedPrecondition
from google.cloud import bigquery
from google.cloud.firestore_v1.base_query import FieldFilter

from portal.auth import admin_required, csrf_required, current_session_info
from portal.calibrations.analysis import (
    _normalize_excluded_zone_indices,
    _normalize_pulse_centers,
    _normalize_pulse_feet,
    analyze_calibration_chronogram,
)
from portal.calibrations.overrides import (
    build_pulse_summary_points,
    build_wls_summary,
    load_calibration_adjustment,
    load_calibration_adjustments_batch,
    load_pulse_summary,
    load_reference_calibration,
    sanitize_adjustment_payload,
    save_calibration_adjustment,
    save_pulse_summary,
)
from portal.cloud import clients as cloud
from portal.cloud import firestore_schema as fs_schema
from portal.cloud.cache import VERIFIED_SPECTRA_CACHE, verified_spectra_cache_key
from portal.measurements.elements import (
    ELEMENT_INTEGRATION_RANGES_NM,
    SPECTRAL_LINES,
    resolve_spectral_line,
)
from portal.measurements.months import selected_month_ranges, selected_snapshots
from portal.measurements.spectra import extract_spectrum_band
from portal.position_scan.analysis import _integration_curve, integrate_spectrum
from portal.position_scan.registry import _version

bp = Blueprint(
    "calibrations",
    __name__,
    static_folder="static",
    static_url_path="/static/calibrations",
)
SEQUENCE_NAME = "CALIBRATION_CHRONOGRAM"


def _pattern_area_review(measurements, zones, lower, upper, analysis_times=None):
    """Inspect only real acquisitions inside each calculated pattern window."""
    if not measurements:
        return []
    start_ms = min(int(item["timestamp"]) for item in measurements)
    windows = []
    for zone in zones:
        if zone.get("type") != "sample":
            continue
        left, right = zone.get("core_start_s"), zone.get("core_end_s")
        if left is None or right is None:
            continue
        group = {
            "zone_index": zone["zone_index"],
            "level_index": zone.get("level_index"),
            "repetition_index": zone.get("repetition_index"),
            "excluded": bool(zone.get("excluded", False)),
            "center_overridden": bool(zone.get("center_overridden", False)),
            "concentration": zone.get("concentration"),
            "start_time_s": left,
            "end_time_s": right,
            "series": [],
        }
        for measurement in measurements:
            relative = (analysis_times or {}).get(
                measurement["timestamp"], (int(measurement["timestamp"]) - start_ms) / 1000.0
            )
            if not left - 1e-12 <= relative <= right + 1e-12:
                continue
            item = {
                "measurement_id": measurement["measurement_id"],
                "timestamp": int(measurement["timestamp"]),
                "time_s": relative,
            }
            try:
                spectrum = measurement["spectrum"]
                x, y, first, last = _integration_curve(spectrum, lower, upper)
                corrected = y - (first + (last - first) * (x - lower) / (upper - lower))
                item["curve"] = [[float(a), float(b)] for a, b in zip(x, corrected, strict=True)]
                raw = np.asarray(spectrum, dtype=float)
                item["context"] = [
                    [float(a), float(b - (first + (last - first) * (a - lower) / (upper - lower)))]
                    for a, b in raw
                ]
                item["area"] = integrate_spectrum(spectrum, lower, upper, linear_baseline=True)
            except (ValueError, TypeError, OverflowError) as exc:
                item["error"] = str(exc)
            group["series"].append(item)
        windows.append(group)
    return windows


def _identity(device_id, run_id=None, allowed_devices=None):
    if not isinstance(device_id, str) or not device_id.strip() or device_id != device_id.strip():
        raise ValueError("device_id is required")
    candidates = allowed_devices or {device_id}
    prefix = f"{quote(device_id, safe='')}|{SEQUENCE_NAME}|"
    if run_id is None:
        return prefix
    if not isinstance(run_id, str):
        raise ValueError("Invalid calibration execution for this device")
    matched_prefix = None
    for cand in candidates:
        cand_prefix = f"{quote(cand, safe='')}|{SEQUENCE_NAME}|"
        if run_id.startswith(cand_prefix):
            matched_prefix = cand_prefix
            break
    if matched_prefix is None:
        raise ValueError("Invalid calibration execution for this device")
    rest = run_id[len(matched_prefix) :]
    if not re.fullmatch(r"[1-9][0-9]{12}\|[0-9a-f]{32}", rest):
        raise ValueError("Invalid calibration execution ID")
    return int(rest.split("|")[0])


def _client():
    client = cloud.get_firestore_client()
    if client is None:
        raise RuntimeError("Firestore is unavailable; check the portal credentials")
    return client


def _registry_record(snapshot, device_id, allowed_devices=None):
    data = snapshot.to_dict() or {}
    run = data.get("sequence_run_id")
    allowed = allowed_devices or {device_id}
    started = _identity(device_id, run, allowed_devices=allowed)
    if not isinstance(run, str):
        raise ValueError("Invalid calibration execution ID")
    ids, pairs = data.get("configuration_ids"), data.get("verified_acquisitions")
    manifest_in_bq = data.get("manifest_location") == "bigquery"
    acq_count = data.get("acquisition_count")
    status, verification = data.get("status"), data.get("verification")
    valid_verified = status == "verified" and verification in {
        "complete_points_sha256",
        "available_points_sha256_with_gaps",
    }
    valid_reviewed = (
        status == "reviewed"
        and isinstance(verification, dict)
        and verification.get("method") == "manual_historical_review"
    )
    if manifest_in_bq:
        pairs = []
    has_manifest = (
        type(acq_count) is int and acq_count > 0
        if manifest_in_bq
        else isinstance(pairs, list) and bool(pairs)
    )
    if (
        snapshot.id != hashlib.sha256(run.encode("utf-8")).hexdigest()
        or data.get("device_id") not in allowed
        or data.get("sequence_name") != SEQUENCE_NAME
        or type(data.get("started_at_ms")) is not int
        or data["started_at_ms"] != started
        or status not in {"verified", "reviewed"}
        or (status == "verified" and not valid_verified)
        or (status == "reviewed" and not valid_reviewed)
        or not isinstance(ids, list)
        or not ids
        or any(
            not isinstance(cid, str) or not cid.strip() or cid != cid.strip() or "/" in cid
            for cid in ids
        )
        or len(set(ids)) != len(ids)
        or not has_manifest
    ):
        raise ValueError("Invalid or unapproved calibration record")
    accepted = set()
    if isinstance(pairs, list) and pairs:
        for item in pairs:
            if not isinstance(item, dict):
                raise ValueError("Invalid calibration acquisition")
            cid, timestamp = item.get("configuration_id"), item.get("timestamp")
            if (
                cid not in ids
                or type(timestamp) is not int
                or not 0 < timestamp < 10**13
                or (cid, timestamp) in accepted
            ):
                raise ValueError("Invalid or duplicate calibration acquisition")
            accepted.add((cid, timestamp))
    missing_frames = data.get("missing_frames", [])
    if verification == "available_points_sha256_with_gaps":
        expected = data.get("expected_frame_count")
        if (
            data.get("completeness") != "complete_with_gaps"
            or type(expected) is not int
            or expected < 2
            or not isinstance(missing_frames, list)
            or not missing_frames
        ):
            raise ValueError("Invalid calibration gap metadata")
        blocks, missing = set(), set()
        for entry in missing_frames:
            if not isinstance(entry, dict):
                raise ValueError("Invalid calibration gap")
            block, frame = entry.get("block_index"), entry.get("frame_index")
            if (
                type(block) is not int
                or block < 0
                or type(frame) is not int
                or not 1 <= frame <= expected
                or frame in missing
                or entry.get("reason") not in {"missing_spectrum", "incomplete_spectrum"}
            ):
                raise ValueError("Invalid calibration gap")
            blocks.add(block)
            missing.add(frame)
        if len(blocks) != 1:
            raise ValueError("Calibration gaps span multiple blocks")
        if isinstance(pairs, list) and pairs:
            block = next(iter(blocks))
            present = [
                entry.get("frame_index") for entry in pairs if entry.get("block_index") == block
            ]
            if (
                any(type(index) is not int or not 1 <= index <= expected for index in present)
                or len(present) != len(set(present))
                or set(present) & missing
                or len(present) + len(missing) != expected
            ):
                raise ValueError("Calibration frame positions are inconsistent")
        ordered = sorted(missing)
        streak = 0
        previous = None
        for index in ordered:
            streak = streak + 1 if previous is not None and index == previous + 1 else 1
            if streak >= 5:
                raise ValueError("Calibration has five consecutive missing frames")
            previous = index
    elif missing_frames or (
        status == "verified" and data.get("completeness", "complete") != "complete"
    ):
        raise ValueError("Unexpected calibration gaps")
    if accepted and {cid for cid, _ in accepted} != set(ids):
        raise ValueError("Calibration configuration has no approved acquisitions")
    return {
        "sequence_run_id": run,
        "started_at_ms": started,
        "started_at": datetime.fromtimestamp(started / 1000, UTC).isoformat(),
        "configuration_count": len(ids),
        "acquisition_count": acq_count if type(acq_count) is int else len(pairs or ()),
        "configuration_ids": ids,
        "verified_acquisitions": pairs or [],
        "status": status,
        "completeness": data.get("completeness", "complete"),
        "missing_frames": missing_frames,
        "manifest_location": data.get("manifest_location"),
        "registry_version": _version(snapshot),
    }


def _get_registered(device_id, run_id):
    fs = _client()
    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs, device_id) if use_v2 else (device_id, {device_id})
    )
    _identity(device_id, run_id, allowed_devices=allowed)
    doc_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    ref = (
        fs_schema.sequences_collection(fs, canonical_id).document(doc_id)
        if use_v2
        else fs.collection("analysis_sequences").document(doc_id)
    )
    snapshot = ref.get()
    if not snapshot.exists:
        raise LookupError("Approved calibration execution not found")
    try:
        item = _registry_record(
            snapshot, canonical_id if use_v2 else device_id, allowed_devices=allowed
        )
    except (ValueError, TypeError) as exc:
        raise LookupError("Calibration execution is invalid or not approved") from exc
    if item["sequence_run_id"] != run_id:
        raise LookupError("Calibration execution does not match its registry entry")
    return item


def _error(exc):
    if (
        isinstance(exc, (Conflict, FailedPrecondition, AlreadyExists, RuntimeError))
        and "reload" in str(exc).lower()
    ):
        return jsonify({"error": str(exc)}), 409
    if isinstance(exc, (Conflict, FailedPrecondition, AlreadyExists)):
        return jsonify({"error": "Shared calibration changed; reload before saving."}), 409
    if isinstance(exc, ValueError):
        return jsonify({"error": str(exc)}), 400
    if isinstance(exc, LookupError):
        return jsonify({"error": str(exc)}), 404
    return jsonify({"error": str(exc)}), 503


def _load_configurations(device_id, run_id, configuration_ids):
    fs = _client()
    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs, device_id) if use_v2 else (device_id, {device_id})
    )
    col = (
        fs_schema.configurations_collection(fs, canonical_id)
        if use_v2
        else fs.collection(cloud.FIRESTORE_COLLECTION)
    )
    references = [col.document(cid) for cid in configuration_ids]
    configs = {}
    for doc in fs.get_all(references):
        if not doc.exists:
            raise LookupError("A registered calibration configuration is unavailable")
        data = doc.to_dict() or {}
        if data.get("device_id") not in allowed or data.get("sequence_run_id") != run_id:
            raise ValueError("Inconsistent calibration configuration metadata")
        configs[doc.id] = {**data, "configuration_id": doc.id}
    if set(configs) != set(configuration_ids):
        raise LookupError("A registered calibration configuration is unavailable")
    return configs


def _accepted_params(configuration_ids, accepted):
    return [
        bigquery.ArrayQueryParameter("configuration_ids", "STRING", sorted(configuration_ids)),
        bigquery.ArrayQueryParameter(
            "accepted",
            "STRUCT",
            [
                bigquery.StructQueryParameter(
                    None,
                    bigquery.ScalarQueryParameter(
                        "configuration_id", "STRING", item["configuration_id"]
                    ),
                    bigquery.ScalarQueryParameter("timestamp", "INT64", item["timestamp"]),
                )
                for item in accepted
            ],
        ),
    ]


@bp.get("/api/calibrations/elements")
def calibration_elements():
    return jsonify(
        {
            "elements": ELEMENT_INTEGRATION_RANGES_NM,
            "spectral_lines": SPECTRAL_LINES,
        }
    )


@bp.get("/api/calibrations")
def list_calibrations():
    try:
        device = request.args.get("device_id", "").strip()
        _identity(device)
        fs = _client()
        use_v2 = fs_schema.is_v2_client(fs)
        canonical_id, allowed = (
            fs_schema.resolve_device_context(fs, device) if use_v2 else (device, {device})
        )
        query = (
            fs_schema.sequences_collection(fs, canonical_id)
            if use_v2
            else fs.collection("analysis_sequences").where(
                filter=FieldFilter("device_id", "==", device)
            )
        )
        ranges = selected_month_ranges(request.args)
        runs = []
        for snapshot in selected_snapshots(query, ranges):
            try:
                item = _registry_record(
                    snapshot, canonical_id if use_v2 else device, allowed_devices=allowed
                )
            except (ValueError, TypeError):
                continue
            runs.append(
                {
                    key: value
                    for key, value in item.items()
                    if key not in {"configuration_ids", "verified_acquisitions", "registry_version"}
                }
            )
        ordered = sorted(
            runs, key=lambda item: (item["started_at_ms"], item["sequence_run_id"]), reverse=True
        )
        ref_run_id = load_reference_calibration(fs, device)
        adj_map = load_calibration_adjustments_batch(
            fs, device, [item["sequence_run_id"] for item in ordered]
        )
        for item in ordered:
            rid = item["sequence_run_id"]
            item["is_reference"] = rid == ref_run_id
            item["has_saved_adjustment"] = rid in adj_map
        return jsonify({"calibrations": ordered, "reference_run_id": ref_run_id})
    except Exception as exc:
        return _error(exc)


@bp.get("/api/calibrations/details")
def calibration_details():
    try:
        device = request.args.get("device_id", "").strip()
        run = request.args.get("sequence_run_id", "")
        fs_client = cloud.get_firestore_client()
        allowed_devices = (
            fs_schema.resolve_device_context(fs_client, device)[1]
            if fs_schema.is_v2_client(fs_client)
            else {device}
        )
        _identity(device, run, allowed_devices=allowed_devices)
        record = _get_registered(device, run)
        configs = _load_configurations(device, run, record["configuration_ids"])
        client = cloud.get_bigquery_client()
        if client is None:
            raise RuntimeError("BigQuery is unavailable; check the portal credentials")
        table = cloud._measurements_table_id(client)
        if not re.fullmatch(r"`[A-Za-z0-9_.:-]+`", table):
            raise ValueError("Invalid measurements table identifier")
        use_manifest_join = record.get("manifest_location") == "bigquery"
        if use_manifest_join:
            manifest_table = cloud.sequence_manifest_source(client)
            sql = f"""SELECT source.configuration_id, source.timestamp
                      FROM {manifest_table} AS m
                      INNER JOIN {table} AS source
                        ON source.configuration_id = m.configuration_id
                       AND source.timestamp = m.timestamp
                      WHERE source.configuration_id IN UNNEST(@configuration_ids)
                      GROUP BY source.configuration_id, source.timestamp"""
            config = bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("sequence_run_id", "STRING", run),
                    bigquery.ArrayQueryParameter("configuration_ids", "STRING", sorted(configs)),
                ]
            )
        else:
            sql = f"""SELECT configuration_id, timestamp
                      FROM {table} AS source
                      WHERE configuration_id IN UNNEST(@configuration_ids)
                      AND EXISTS (SELECT 1 FROM UNNEST(@accepted) AS entry
                        WHERE entry.configuration_id = source.configuration_id
                        AND entry.timestamp = source.timestamp)
                      GROUP BY configuration_id, timestamp"""
            accepted = record["verified_acquisitions"]
            config = bigquery.QueryJobConfig(query_parameters=_accepted_params(configs, accepted))
        observed = {
            (str(row["configuration_id"]), int(row["timestamp"]))
            for row in client.query(sql, job_config=config).result()
        }
        if not use_manifest_join:
            if observed != {(item["configuration_id"], item["timestamp"]) for item in accepted}:
                raise LookupError("A registered calibration acquisition is unavailable in BigQuery")
        elif len(observed) != record["acquisition_count"]:
            raise LookupError("A registered calibration acquisition is unavailable in BigQuery")
        if _get_registered(device, run)["registry_version"] != record["registry_version"]:
            raise LookupError("The calibration registry changed; select the execution again")
        counts = {}
        for cid, timestamp in observed:
            entry = counts.setdefault(
                cid,
                {"acquisitions": 0, "first_timestamp": timestamp, "last_timestamp": timestamp},
            )
            entry["acquisitions"] += 1
            entry["first_timestamp"] = min(entry["first_timestamp"], timestamp)
            entry["last_timestamp"] = max(entry["last_timestamp"], timestamp)
        result = []
        for cid, data in sorted(configs.items()):
            obs = counts.get(cid, {})
            result.append(
                {
                    "configuration_id": cid,
                    "position": data.get("position"),
                    "spectrometer": data.get("spectrometer"),
                    "repetitions": data.get("repetitions"),
                    "integration_time_ms": data.get("integration_time_ms"),
                    "multiple_valve_position": data.get("multiple_valve_position"),
                    "line": data.get("line"),
                    "flow": data.get("flow"),
                    "metadata": data.get("metadata"),
                    "acquisition_count": obs.get("acquisitions", 0),
                    "first_timestamp": obs.get("first_timestamp"),
                    "last_timestamp": obs.get("last_timestamp"),
                }
            )
        fs = _client()
        saved_adjustment = load_calibration_adjustment(fs, device, run)
        reference_run_id = load_reference_calibration(fs, device)
        is_reference = reference_run_id == run
        return jsonify(
            {
                "device_id": device,
                "sequence_run_id": run,
                "status": record["status"],
                "completeness": record["completeness"],
                "missing_frames": record["missing_frames"],
                "configurations": result,
                "measurement_count": sum(item["acquisition_count"] for item in result),
                "saved_adjustment": saved_adjustment,
                "is_reference": is_reference,
                "reference_run_id": reference_run_id,
            }
        )
    except Exception as exc:
        return _error(exc)


def _load_verified_measurements(
    client,
    configs,
    accepted,
    w_min,
    w_max,
    *,
    registry_version=None,
    sequence_run_id=None,
    use_manifest_join=False,
    acquisition_count=None,
):
    table = cloud._measurements_table_id(client)
    if not re.fullmatch(r"`[A-Za-z0-9_.:-]+`", table):
        raise ValueError("Invalid measurements table identifier")

    cache_key = verified_spectra_cache_key(
        client,
        table,
        configs,
        accepted or [],
        w_min,
        w_max,
        registry_version=registry_version,
        sequence_run_id=sequence_run_id if use_manifest_join else None,
    )
    hit, cached = VERIFIED_SPECTRA_CACHE.get(cache_key)
    if hit:
        return [dict(item) for item in cached]

    if use_manifest_join and sequence_run_id:
        manifest_table = cloud.sequence_manifest_source(client)
        sql = f"""
            SELECT
                source.timestamp,
                source.configuration_id,
                m.frame_index,
                m.segment_attempt,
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
            INNER JOIN {table} AS source
              ON source.configuration_id = m.configuration_id
             AND source.timestamp = m.timestamp
            WHERE source.configuration_id IN UNNEST(@configuration_ids)
            ORDER BY source.timestamp ASC, source.configuration_id ASC
        """
        params = [
            bigquery.ScalarQueryParameter("sequence_run_id", "STRING", sequence_run_id),
            bigquery.ArrayQueryParameter("configuration_ids", "STRING", sorted(configs)),
            bigquery.ScalarQueryParameter("wl_min", "FLOAT64", float(w_min) - 0.5),
            bigquery.ScalarQueryParameter("wl_max", "FLOAT64", float(w_max) + 0.5),
        ]
        job_config = bigquery.QueryJobConfig(query_parameters=params)
        measurements = []
        for row in client.query(sql, job_config=job_config).result(page_size=250):
            cid = str(row["configuration_id"])
            ts = int(row["timestamp"])
            spectrum = extract_spectrum_band(row, w_min, w_max)
            measurements.append(
                {
                    "measurement_id": f"{cid}:{ts}",
                    "configuration_id": cid,
                    "timestamp": ts,
                    "frame_index": row["frame_index"],
                    "segment_attempt": row["segment_attempt"],
                    "spectrum": spectrum,
                }
            )
        cloud.validate_sequence_acquisitions(measurements, acquisition_count)
        total_bytes = 0
        for item in measurements:
            item["spectrum"].setflags(write=False)
            total_bytes += int(item["spectrum"].nbytes)
        VERIFIED_SPECTRA_CACHE.set(cache_key, [dict(item) for item in measurements], total_bytes)
        return measurements

    timestamps = [int(item["timestamp"]) for item in accepted]
    min_ts, max_ts = min(timestamps), max(timestamps)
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
        FROM {table} AS source
        WHERE configuration_id IN UNNEST(@configuration_ids)
          AND timestamp BETWEEN @min_ts AND @max_ts
          AND EXISTS (SELECT 1 FROM UNNEST(@accepted) AS entry
            WHERE entry.configuration_id = source.configuration_id
            AND entry.timestamp = source.timestamp)
        ORDER BY timestamp ASC, configuration_id ASC
    """
    params = _accepted_params(configs, accepted) + [
        bigquery.ScalarQueryParameter("min_ts", "INT64", min_ts),
        bigquery.ScalarQueryParameter("max_ts", "INT64", max_ts),
        bigquery.ScalarQueryParameter("wl_min", "FLOAT64", float(w_min) - 0.5),
        bigquery.ScalarQueryParameter("wl_max", "FLOAT64", float(w_max) + 0.5),
    ]
    job_config = bigquery.QueryJobConfig(query_parameters=params)

    measurements = []
    allowed_pairs = {(item["configuration_id"], item["timestamp"]) for item in accepted}
    captures = {(item["configuration_id"], item["timestamp"]): item for item in accepted}
    for row in client.query(sql, job_config=job_config).result(page_size=250):
        cid = str(row["configuration_id"])
        ts = int(row["timestamp"])
        if (cid, ts) not in allowed_pairs:
            raise ValueError("Measurement is not a verified acquisition")
        spectrum = extract_spectrum_band(row, w_min, w_max)
        measurements.append(
            {
                "measurement_id": f"{cid}:{ts}",
                "configuration_id": cid,
                "timestamp": ts,
                "frame_index": captures[(cid, ts)].get("frame_index"),
                "segment_attempt": captures[(cid, ts)].get("segment_attempt"),
                "spectrum": spectrum,
            }
        )

    observed = {(item["configuration_id"], item["timestamp"]) for item in measurements}
    if observed != allowed_pairs:
        raise LookupError("A registered calibration acquisition is unavailable in BigQuery")
    total_bytes = 0
    for item in measurements:
        item["spectrum"].setflags(write=False)
        total_bytes += int(item["spectrum"].nbytes)
    VERIFIED_SPECTRA_CACHE.set(cache_key, [dict(item) for item in measurements], total_bytes)
    return measurements


@bp.post("/api/calibrations/chronogram")
def calibration_chronogram():
    # Reject oversized or unknown-length bodies before parsing or allocating
    # JSON. This cap protects Cloud Run's bounded memory for previews and the
    # original endpoint; callers receive an explicit error, never truncation.
    if request.content_length is None:
        return jsonify({"error": "Content-Length is required"}), 411
    if request.content_length > 16 * 1024 * 1024:
        return jsonify({"error": "Request exceeds the supported size"}), 413
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("JSON request body is required")
        device = payload.get("device_id", "")
        if isinstance(device, str):
            device = device.strip()
        run = payload.get("sequence_run_id", "")
        fs_client = _client()
        use_v2 = fs_schema.is_v2_client(fs_client)
        _, allowed_devices = (
            fs_schema.resolve_device_context(fs_client, device) if use_v2 else (device, {device})
        )
        _identity(device, run, allowed_devices=allowed_devices)

        try:
            line_id, line = resolve_spectral_line(payload.get("element"))
        except KeyError as exc:
            raise ValueError("Unknown element") from exc
        element = str(line["element"])
        w_min = float(line["wavelength_min"])
        w_max = float(line["wavelength_max"])

        raw_window = payload.get("smoothing_window", 15)
        if raw_window is None:
            raw_window = 15
        if isinstance(raw_window, bool) or not isinstance(raw_window, int):
            raise ValueError("smoothing_window must be an integer")
        smoothing_window = max(3, min(51, raw_window))
        if smoothing_window % 2 == 0:
            smoothing_window = min(51, smoothing_window + 1)

        detection_mode = payload.get("detection_mode", "auto")
        if detection_mode is None:
            detection_mode = "auto"
        if detection_mode not in {"auto", "primary", "backup"}:
            raise ValueError("Invalid detection_mode")

        raw_window_s = payload.get("window_duration_s")
        window_duration_s = None
        if raw_window_s is not None and raw_window_s != "":
            if isinstance(raw_window_s, bool) or not isinstance(raw_window_s, (int, float)):
                raise ValueError("window_duration_s must be a positive number")
            window_duration_s = float(raw_window_s)
            if not np.isfinite(window_duration_s) or window_duration_s <= 0:
                raise ValueError("window_duration_s must be a positive number")

        excluded_zone_indices = _normalize_excluded_zone_indices(
            payload.get("excluded_zone_indices")
        )
        pulse_centers_s = _normalize_pulse_centers(payload.get("pulse_centers_s"))
        pulse_feet_s = _normalize_pulse_feet(payload.get("pulse_feet_s"))

        record = _get_registered(device, run)
        configs = _load_configurations(device, run, record["configuration_ids"])

        # Browser-computed areas are an explicitly untrusted, read-only preview.
        # Never publish them as cloud verification or persist them as evidence.
        client_areas = payload.get("client_areas")
        precomputed = None
        if client_areas is not None:
            info = current_session_info()
            expected_csrf = session.get("csrf_token")
            provided_csrf = request.headers.get("X-CSRF-Token", "")
            if (
                not info.get("authenticated")
                or not isinstance(expected_csrf, str)
                or not expected_csrf
                or not provided_csrf
                or not hmac.compare_digest(expected_csrf, provided_csrf)
            ):
                return jsonify({"error": "Authenticated session and CSRF token required"}), 403
            if payload.get("registry_version") != record["registry_version"]:
                return jsonify(
                    {"error": "The calibration registry changed; select the execution again"}
                ), 409
            if payload.get("include_area_review") is True:
                raise ValueError("Area review requires original spectra")
            manifest_entries = record.get("verified_acquisitions") or []
            if record.get("manifest_location") == "bigquery":
                manifest_entries = cloud.load_sequence_manifest(
                    cloud.get_bigquery_client(),
                    run,
                    record["configuration_ids"],
                    expected_count=record["acquisition_count"],
                )
            accepted = {(a["configuration_id"], a["timestamp"]): a for a in manifest_entries}
            if not isinstance(client_areas, list) or len(client_areas) != len(accepted):
                raise ValueError("Areas must cover exactly the approved acquisition set")
            precomputed = {}
            for item in client_areas:
                if not isinstance(item, dict) or type(item.get("timestamp")) is not int:
                    raise ValueError("Invalid area identity")
                key = (item.get("configuration_id"), item["timestamp"])
                value = item.get("area")
                if (
                    key not in accepted
                    or key in precomputed
                    or isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not np.isfinite(value)
                ):
                    raise ValueError("Invalid or duplicated acquisition area")
                precomputed[key] = float(value)
            if set(precomputed) != set(accepted):
                raise ValueError("Areas do not match the approved acquisition set")
            measurements = [
                {
                    "configuration_id": cid,
                    "timestamp": ts,
                    "frame_index": accepted[(cid, ts)].get("frame_index"),
                    "segment_attempt": accepted[(cid, ts)].get("segment_attempt"),
                }
                for cid, ts in accepted
            ]
        else:
            client = cloud.get_bigquery_client()
            if client is None:
                raise RuntimeError("BigQuery is unavailable; check the portal credentials")
            measurements = _load_verified_measurements(
                client,
                configs,
                record["verified_acquisitions"],
                w_min,
                w_max,
                registry_version=record.get("registry_version"),
                sequence_run_id=run,
                use_manifest_join=(record.get("manifest_location") == "bigquery"),
                acquisition_count=record.get("acquisition_count"),
            )
        if _get_registered(device, run)["registry_version"] != record["registry_version"]:
            raise LookupError("The calibration registry changed; select the execution again")

        analysis = analyze_calibration_chronogram(
            measurements,
            w_min,
            w_max,
            configurations=configs,
            missing_frames=record["missing_frames"],
            smoothing_window=smoothing_window,
            detection_mode=detection_mode,
            element=element,
            window_duration_s=window_duration_s,
            excluded_zone_indices=excluded_zone_indices,
            pulse_centers_s=pulse_centers_s,
            pulse_feet_s=pulse_feet_s,
            precomputed_areas=precomputed,
        )

        response = {
            "client_derived_preview": precomputed is not None,
            "device_id": device,
            "sequence_run_id": run,
            "element": element,
            "line_id": line_id,
            "line_label": line["label"],
            "wavelength_min": w_min,
            "wavelength_max": w_max,
            "smoothing_window": smoothing_window,
            "window_duration_s": analysis["window_duration_s"],
            "total_flow_ml_min": analysis["total_flow_ml_min"],
            "pulse_volume_ml": analysis["pulse_volume_ml"],
            "excluded_zone_indices": analysis["excluded_zone_indices"],
            "pulse_centers_s": analysis["pulse_centers_s"],
            "pulse_feet_s": analysis.get("pulse_feet_s", {}),
            "method_used": analysis["method_used"],
            "warnings": analysis["warnings"],
            "points": analysis["points"],
            "zones": analysis["zones"],
            "blank": analysis["blank"],
            "levels": analysis["levels"],
            "regression": analysis["regression"],
        }
        if payload.get("include_area_review") is True:
            response["area_review"] = _pattern_area_review(
                measurements,
                analysis["zones"],
                w_min,
                w_max,
                {p["timestamp"]: p["time_s"] for p in analysis["points"]},
            )
        if precomputed is None and not any(
            k in payload
            for k in (
                "excluded_zone_indices",
                "pulse_centers_s",
                "pulse_feet_s",
                "window_duration_s",
            )
        ):
            try:
                from portal.experimental.quantification import enrich_wls_regression

                pts = build_pulse_summary_points(analysis["zones"])
                enriched = enrich_wls_regression(
                    analysis.get("levels") or [], analysis.get("regression")
                )
                wls = build_wls_summary(enriched, analysis.get("window_duration_s"))
                if pts:
                    save_pulse_summary(_client(), device, run, line_id, pts, wls=wls)
            except Exception:
                pass
        return jsonify(response)
    except Exception as exc:
        return _error(exc)


@bp.post("/api/calibrations/adjustment")
@admin_required
@csrf_required
def save_calibration_adjustment_route():
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("Invalid JSON payload")
        raw_device = payload.get("device_id")
        device = raw_device.strip() if isinstance(raw_device, str) else ""
        run = payload.get("sequence_run_id") or ""
        fs_client = cloud.get_firestore_client()
        allowed_devices = (
            fs_schema.resolve_device_context(fs_client, device)[1]
            if fs_schema.is_v2_client(fs_client)
            else {device}
        )
        _identity(device, run, allowed_devices=allowed_devices)
        set_as_reference = payload.get("set_as_reference", True)
        if not isinstance(set_as_reference, bool):
            raise ValueError("set_as_reference must be a boolean")
        sanitized = sanitize_adjustment_payload(payload)
        if "expected_updated_at_ms" not in payload or "expected_reference_run_id" not in payload:
            raise ValueError("Reload the calibration before saving shared changes")
        _get_registered(device, run)
        saved = save_calibration_adjustment(
            _client(),
            device,
            run,
            **sanitized,
            set_as_reference=set_as_reference,
            expected_updated_at_ms=payload["expected_updated_at_ms"],
            expected_reference_run_id=payload["expected_reference_run_id"],
            updated_by=session.get("username"),
            confirm_overwrite_oldest=bool(payload.get("confirm_overwrite_oldest", False)),
        )
        return jsonify(
            {
                "device_id": device,
                "sequence_run_id": run,
                "saved_adjustment": saved,
                "is_reference": set_as_reference,
            }
        )
    except Exception as exc:
        return _error(exc)


@bp.get("/api/calibrations/pulse-summary")
def calibration_pulse_summary():
    """Return minimal discrete pulse points {L1-R1: {v, t, s?}} for a calibration run."""
    try:
        device = request.args.get("device_id", "").strip()
        run = request.args.get("sequence_run_id", "").strip()
        raw_line = (request.args.get("line_id") or request.args.get("element") or "").strip()
        if not device or not run or not raw_line:
            raise ValueError("device_id, sequence_run_id and line_id are required")
        try:
            line_id, line = resolve_spectral_line(raw_line)
        except KeyError as exc:
            raise ValueError(f"Unsupported spectral line: {raw_line}") from exc

        fs = _client()
        cached = load_pulse_summary(fs, device, run, line_id)
        if cached is not None:
            return jsonify(
                {
                    "sequence_id": cached["sequence_id"],
                    "line_id": line_id,
                    "line_label": line["label"],
                    "points": cached["points"],
                    "cached": True,
                }
            )

        record = _get_registered(device, run)
        configs = _load_configurations(device, run, record["configuration_ids"])
        saved_adj = load_calibration_adjustment(fs, device, run) or {}
        client = cloud.get_bigquery_client()
        if client is None:
            raise RuntimeError("BigQuery is unavailable; check the portal credentials")
        w_min = float(line["wavelength_min"])
        w_max = float(line["wavelength_max"])
        measurements = _load_verified_measurements(
            client,
            configs,
            record["verified_acquisitions"],
            w_min,
            w_max,
            registry_version=record.get("registry_version"),
            sequence_run_id=run,
            use_manifest_join=(record.get("manifest_location") == "bigquery"),
            acquisition_count=record.get("acquisition_count"),
        )
        analysis = analyze_calibration_chronogram(
            measurements,
            w_min,
            w_max,
            configurations=configs,
            missing_frames=record["missing_frames"],
            smoothing_window=int(saved_adj.get("smoothing_window") or 15),
            detection_mode=saved_adj.get("detection_mode") or "auto",
            element=str(line["element"]),
            window_duration_s=saved_adj.get("window_duration_s"),
            excluded_zone_indices=saved_adj.get("excluded_zone_indices"),
            pulse_centers_s=saved_adj.get("pulse_centers_s"),
            pulse_feet_s=saved_adj.get("pulse_feet_s"),
        )
        points = build_pulse_summary_points(analysis["zones"])
        try:
            save_pulse_summary(fs, device, run, line_id, points)
        except Exception:
            pass
        return jsonify(
            {
                "sequence_id": run,
                "line_id": line_id,
                "line_label": line["label"],
                "points": points,
                "cached": False,
            }
        )
    except Exception as exc:
        return _error(exc)
