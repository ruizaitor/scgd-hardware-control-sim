"""Experimental sample chronogram discovery, quantification, and QC routes."""

import hashlib
import math
import re
from datetime import UTC, datetime
from urllib.parse import quote

import numpy as np
from flask import Blueprint, jsonify, request
from google.cloud import bigquery
from google.cloud.firestore_v1.base_query import FieldFilter

from portal.calibrations.analysis import (
    _normalize_excluded_zone_indices,
    _normalize_pulse_centers,
    _normalize_pulse_feet,
    _parse_chronogram_plan_field,
    _parse_composition_ppm,
    _parse_stage_duration,
)
from portal.calibrations.overrides import (
    build_pulse_summary_points,
    build_sample_pulse_points,
    build_wls_summary,
    load_calibration_adjustment,
    load_calibration_adjustments_batch,
    load_pulse_summaries_batch,
    load_reference_calibration,
    save_pulse_summary,
)
from portal.cloud import clients as cloud
from portal.cloud import firestore_schema as fs_schema
from portal.cloud.cache import VERIFIED_SPECTRA_CACHE, TTLCache, verified_spectra_cache_key
from portal.experimental.quantification import (
    DEFAULT_VALIDATION_COMPOSITION,
    _extract_position,
    _primary_config,
    check_instrumental_compatibility,
    quantify_sample_against_calibration,
)
from portal.measurements.elements import SPECTRAL_LINES, resolve_spectral_line
from portal.measurements.months import (
    selected_month_ranges,
    selected_sequence_snapshots,
    selected_snapshots,
)
from portal.measurements.spectra import extract_spectrum_band
from portal.position_scan.registry import _version

bp = Blueprint(
    "experimental",
    __name__,
    static_folder="static",
    static_url_path="/static/experimental",
)

ALLOWED_CALIBRATION_SEQUENCES = frozenset({"CALIBRATION_CHRONOGRAM"})
ALLOWED_SAMPLE_SEQUENCES = frozenset({"SAMPLE_CHRONOGRAM"})
SOURCE_SEQUENCES = ALLOWED_SAMPLE_SEQUENCES | ALLOWED_CALIBRATION_SEQUENCES
_SAMPLE_SUMMARY_CACHE = TTLCache(ttl_seconds=15.0, max_entries=128)


def _validate_device_id(device_id):
    if not isinstance(device_id, str) or not device_id.strip() or device_id != device_id.strip():
        raise ValueError("device_id is required")


def _parse_run_identity(device_id, run_id, allowed_sequences, allowed_devices=None):
    _validate_device_id(device_id)
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("sequence_run_id is required")
    candidates = allowed_devices or {device_id}
    matched_prefix = None
    for cand in candidates:
        cand_prefix = f"{quote(cand, safe='')}|"
        if run_id.startswith(cand_prefix):
            matched_prefix = cand_prefix
            break
    if matched_prefix is None:
        raise ValueError("Invalid execution for this device")
    parts = run_id[len(matched_prefix) :].split("|")
    if len(parts) != 3:
        raise ValueError("Invalid execution ID")
    seq_name, started_str, suffix = parts
    if seq_name not in allowed_sequences:
        raise ValueError("Unsupported sequence type")
    if not re.fullmatch(r"[1-9][0-9]{12}", started_str) or not re.fullmatch(
        r"[0-9a-f]{32}", suffix
    ):
        raise ValueError("Invalid execution ID")
    return seq_name, int(started_str)


def _client():
    client = cloud.get_firestore_client()
    if client is None:
        raise RuntimeError("Firestore is unavailable; check the portal credentials")
    return client


def _registry_record(snapshot, device_id, allowed_sequences, allowed_devices=None):
    data = snapshot.to_dict() or {}
    run = data.get("sequence_run_id")
    allowed = allowed_devices or {device_id}
    seq_name, started = _parse_run_identity(
        device_id, run, allowed_sequences, allowed_devices=allowed
    )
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
        or data.get("sequence_name") != seq_name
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
        raise ValueError("Invalid or unapproved sequence record")

    accepted = set()
    if isinstance(pairs, list) and pairs:
        for item in pairs:
            if not isinstance(item, dict):
                raise ValueError("Invalid sequence acquisition")
            cid, timestamp = item.get("configuration_id"), item.get("timestamp")
            if (
                cid not in ids
                or type(timestamp) is not int
                or not 0 < timestamp < 10**13
                or (cid, timestamp) in accepted
            ):
                raise ValueError("Invalid or duplicate sequence acquisition")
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
            raise ValueError("Invalid sequence gap metadata")
        blocks, missing = set(), set()
        for entry in missing_frames:
            if not isinstance(entry, dict):
                raise ValueError("Invalid sequence gap")
            block, frame = entry.get("block_index"), entry.get("frame_index")
            if (
                type(block) is not int
                or block < 0
                or type(frame) is not int
                or not 1 <= frame <= expected
                or frame in missing
                or entry.get("reason") not in {"missing_spectrum", "incomplete_spectrum"}
            ):
                raise ValueError("Invalid sequence gap")
            blocks.add(block)
            missing.add(frame)
        if len(blocks) != 1:
            raise ValueError("Sequence gaps span multiple blocks")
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
                raise ValueError("Sequence frame positions are inconsistent")
        ordered = sorted(missing)
        streak = 0
        previous = None
        for index in ordered:
            streak = streak + 1 if previous is not None and index == previous + 1 else 1
            if streak >= 5:
                raise ValueError("Sequence has five consecutive missing frames")
            previous = index
    elif missing_frames or (
        status == "verified" and data.get("completeness", "complete") != "complete"
    ):
        raise ValueError("Unexpected sequence gaps")
    if accepted and {cid for cid, _ in accepted} != set(ids):
        raise ValueError("Sequence configuration has no approved acquisitions")

    return {
        "sequence_run_id": run,
        "sequence_name": seq_name,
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


def _get_registered(device_id, run_id, allowed_sequences):
    fs = _client()
    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs, device_id) if use_v2 else (device_id, {device_id})
    )
    _parse_run_identity(device_id, run_id, allowed_sequences, allowed_devices=allowed)
    doc_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    ref = (
        fs_schema.sequences_collection(fs, canonical_id).document(doc_id)
        if use_v2
        else fs.collection("analysis_sequences").document(doc_id)
    )
    snapshot = ref.get()
    if not snapshot.exists:
        raise LookupError("Approved sequence execution not found")
    try:
        item = _registry_record(
            snapshot,
            canonical_id if use_v2 else device_id,
            allowed_sequences,
            allowed_devices=allowed,
        )
    except (ValueError, TypeError) as exc:
        raise LookupError("Sequence execution is invalid or not approved") from exc
    if item["sequence_run_id"] != run_id:
        raise LookupError("Sequence execution does not match its registry entry")
    return item


def _direct_sample_configs(device_id, run_id):
    """Find sample chronogram configurations when no verification manifest exists."""
    fs = _client()
    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs, device_id) if use_v2 else (device_id, {device_id})
    )
    _parse_run_identity(device_id, run_id, ALLOWED_SAMPLE_SEQUENCES, allowed_devices=allowed)
    query = (
        fs_schema.configurations_collection(fs, canonical_id).where(
            filter=FieldFilter("sequence_run_id", "==", run_id)
        )
        if use_v2
        else fs.collection(cloud.FIRESTORE_COLLECTION)
        .where(filter=FieldFilter("device_id", "==", device_id))
        .where(filter=FieldFilter("sequence_run_id", "==", run_id))
    )
    configs = {}
    for doc in query.stream():
        data = doc.to_dict() or {}
        meta = data.get("metadata") or {}
        if (
            data.get("device_id") in allowed
            and data.get("sequence_run_id") == run_id
            and isinstance(meta, dict)
            and meta.get("measurement_type") in {None, "", "chronogram"}
            and data.get("dark_correction") is not False
        ):
            configs[doc.id] = {**data, "configuration_id": doc.id}
    return configs


def _get_sample(device_id, run_id):
    fs = _client()
    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs, device_id) if use_v2 else (device_id, {device_id})
    )
    _parse_run_identity(device_id, run_id, ALLOWED_SAMPLE_SEQUENCES, allowed_devices=allowed)
    doc_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    ref = (
        fs_schema.sequences_collection(fs, canonical_id).document(doc_id)
        if use_v2
        else fs.collection("analysis_sequences").document(doc_id)
    )
    if ref.get().exists:
        record = _get_registered(device_id, run_id, ALLOWED_SAMPLE_SEQUENCES)
        return record, _load_configurations(device_id, run_id, record["configuration_ids"])
    configs = _direct_sample_configs(device_id, run_id)
    if not configs:
        raise LookupError("Sample chronogram configuration not found")
    _, started = _parse_run_identity(
        device_id, run_id, ALLOWED_SAMPLE_SEQUENCES, allowed_devices=allowed
    )
    return {
        "sequence_run_id": run_id,
        "sequence_name": "SAMPLE_CHRONOGRAM",
        "started_at_ms": started,
        "started_at": datetime.fromtimestamp(started / 1000, UTC).isoformat(),
        "configuration_ids": sorted(configs),
        "configuration_count": len(configs),
        "acquisition_count": None,
        "status": "unverified",
        "completeness": "unknown",
        "missing_frames": [],
        "registry_version": None,
    }, configs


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
            raise LookupError("A registered configuration is unavailable")
        data = doc.to_dict() or {}
        if data.get("device_id") not in allowed or data.get("sequence_run_id") != run_id:
            raise ValueError("Inconsistent configuration metadata")
        configs[doc.id] = {**data, "configuration_id": doc.id}
    if set(configs) != set(configuration_ids):
        raise LookupError("A registered configuration is unavailable")
    return configs


def _summarize_run_config(configs):
    cfg = _primary_config(configs) or {}
    meta = cfg.get("metadata") or {}
    plan = _parse_chronogram_plan_field(meta.get("chronogram_plan"))
    durations = []
    if plan:
        for stage in plan:
            if isinstance(stage, dict):
                dur = _parse_stage_duration(stage)
                if dur is not None:
                    durations.append(dur)
    unique_durations = sorted({round(d, 3) for d in durations})

    comp_raw = meta.get("pattern_composition")
    composition = {}
    if isinstance(comp_raw, dict):
        for symbol in comp_raw:
            if symbol == "HNO_3":
                continue
            val = _parse_composition_ppm(comp_raw, symbol)
            if val is not None:
                composition[str(symbol)] = val

    return {
        "spectrometer": str(cfg.get("spectrometer") or "").strip() or None,
        "integration_time_ms": cfg.get("integration_time_ms"),
        "dark_correction": cfg.get("dark_correction"),
        "position": _extract_position(cfg),
        "stage_count": len(plan) if plan else 0,
        "stage_durations_s": unique_durations,
        "pattern_composition": composition or None,
    }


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


def _fetch_spectra(bq_client, table, record, w_min, w_max):
    accepted = record.get("verified_acquisitions") or []
    run_id = record.get("sequence_run_id")
    registry_version = record.get("registry_version")
    use_manifest_join = record.get("manifest_location") == "bigquery" and bool(run_id)
    cache_key = (
        verified_spectra_cache_key(
            bq_client,
            table,
            record["configuration_ids"],
            accepted,
            w_min,
            w_max,
            registry_version=registry_version,
            sequence_run_id=run_id if use_manifest_join else None,
        )
        if run_id is not None and registry_version is not None and (accepted or use_manifest_join)
        else None
    )
    if cache_key is not None:
        hit, cached = VERIFIED_SPECTRA_CACHE.get(cache_key)
        if hit:
            return [dict(item) for item in cached]
    if use_manifest_join:
        manifest_table = cloud.sequence_manifest_source(bq_client)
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
            bigquery.ScalarQueryParameter("sequence_run_id", "STRING", run_id),
            bigquery.ArrayQueryParameter(
                "configuration_ids", "STRING", sorted(record["configuration_ids"])
            ),
            bigquery.ScalarQueryParameter("wl_min", "FLOAT64", float(w_min) - 0.5),
            bigquery.ScalarQueryParameter("wl_max", "FLOAT64", float(w_max) + 0.5),
        ]
        job_config = bigquery.QueryJobConfig(query_parameters=params)
        measurements = []
        for row in bq_client.query(sql, job_config=job_config).result(page_size=250):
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
        cloud.validate_sequence_acquisitions(measurements, record.get("acquisition_count"))
        if cache_key is not None:
            total_bytes = 0
            for item in measurements:
                item["spectrum"].setflags(write=False)
                total_bytes += int(item["spectrum"].nbytes)
            VERIFIED_SPECTRA_CACHE.set(
                cache_key, [dict(item) for item in measurements], total_bytes
            )
        return measurements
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
    timestamps = [int(item["timestamp"]) for item in accepted]
    params = _accepted_params(record["configuration_ids"], accepted) + [
        bigquery.ScalarQueryParameter("min_ts", "INT64", min(timestamps)),
        bigquery.ScalarQueryParameter("max_ts", "INT64", max(timestamps)),
        bigquery.ScalarQueryParameter("wl_min", "FLOAT64", float(w_min) - 0.5),
        bigquery.ScalarQueryParameter("wl_max", "FLOAT64", float(w_max) + 0.5),
    ]
    job_config = bigquery.QueryJobConfig(query_parameters=params)

    measurements = []
    allowed_pairs = {(item["configuration_id"], item["timestamp"]) for item in accepted}
    captures = {(item["configuration_id"], item["timestamp"]): item for item in accepted}
    for row in bq_client.query(sql, job_config=job_config).result(page_size=250):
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
        raise LookupError("A registered acquisition is unavailable in BigQuery")
    if cache_key is not None:
        total_bytes = 0
        for item in measurements:
            item["spectrum"].setflags(write=False)
            total_bytes += int(item["spectrum"].nbytes)
        VERIFIED_SPECTRA_CACHE.set(cache_key, [dict(item) for item in measurements], total_bytes)
    return measurements


def _public_run_summary(record, summary):
    return {
        "sequence_run_id": record["sequence_run_id"],
        "sequence_name": record["sequence_name"],
        "started_at_ms": record["started_at_ms"],
        "started_at": record["started_at"],
        "configuration_count": record["configuration_count"],
        "acquisition_count": record["acquisition_count"],
        "status": record["status"],
        "completeness": record["completeness"],
        **(summary or {}),
    }


def _select_auto_calibration(device_id, sample_record, sample_configs):
    """Select the compatible calibration causally linked to ``sample_record``.

    Causal calibration-sample linking rule:
      - Every ``SAMPLE_CHRONOGRAM`` is calibrated against the latest compatible
        calibration acquired at or before that sample
        (``cal.started_at_ms <= sample.started_at_ms``).
      - Acquiring a newer calibration never retroactively alters samples
        measured earlier; only samples measured after the new calibration use it.
      - Modifying a calibration's adjustments (windows, feet, exclusions)
        automatically updates every sample linked to that calibration without
        affecting other calibrations or their linked samples.
    """
    sample_summary = _summarize_run_config(sample_configs)
    smp_spec = sample_summary["spectrometer"]
    smp_int = sample_summary["integration_time_ms"]
    sample_started = int(sample_record.get("started_at_ms") or 0)

    fs = _client()
    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs, device_id) if use_v2 else (device_id, {device_id})
    )
    query = (
        fs_schema.sequences_collection(fs, canonical_id)
        if use_v2
        else fs.collection("analysis_sequences").where(
            filter=FieldFilter("device_id", "==", device_id)
        )
    )
    if use_v2 and hasattr(query, "where"):
        try:
            query = query.where(filter=FieldFilter("sequence_name", "==", "CALIBRATION_CHRONOGRAM"))
        except Exception:
            pass
    candidates = []
    for snapshot in query.stream():
        try:
            rec = _registry_record(
                snapshot,
                canonical_id if use_v2 else device_id,
                ALLOWED_CALIBRATION_SEQUENCES,
                allowed_devices=allowed,
            )
        except (ValueError, TypeError):
            continue
        candidates.append(rec)
    candidates.sort(key=lambda r: (r["started_at_ms"], r["sequence_run_id"]), reverse=True)
    if not candidates:
        raise LookupError("No verified or reviewed calibration found for this device")

    # Batch-load all candidate configs to match spectrometer and integration time.
    all_cids = list({cid for rec in candidates for cid in rec["configuration_ids"]})
    cfg_col = (
        fs_schema.configurations_collection(fs, canonical_id)
        if use_v2
        else fs.collection(cloud.FIRESTORE_COLLECTION)
    )
    refs = [cfg_col.document(cid) for cid in all_cids]
    cfg_docs = {}
    for doc in fs.get_all(refs):
        if doc.exists:
            cfg_docs[doc.id] = {**(doc.to_dict() or {}), "configuration_id": doc.id}

    compatible = []
    fallback = None
    for rec in candidates:
        cfgs = {}
        valid = True
        for cid in rec["configuration_ids"]:
            data = cfg_docs.get(cid)
            if (
                data is None
                or data.get("device_id") not in allowed
                or data.get("sequence_run_id") != rec["sequence_run_id"]
            ):
                valid = False
                break
            cfgs[cid] = data
        if not valid:
            continue
        if fallback is None:
            fallback = (rec, cfgs)
        summary = _summarize_run_config(cfgs)
        spec_ok = not smp_spec or not summary["spectrometer"] or summary["spectrometer"] == smp_spec
        int_ok = (
            smp_int is None
            or summary["integration_time_ms"] is None
            or math.isclose(float(summary["integration_time_ms"]), float(smp_int), abs_tol=1e-6)
        )
        if spec_ok and int_ok:
            compatible.append((rec, cfgs))

    ref_run_id = load_reference_calibration(fs, device_id)

    # Strictly causal selection: pick the latest compatible calibration acquired
    # at or before this sample's start timestamp so newer calibrations never
    # alter historical samples.
    prior_compatible = [
        (rec, cfgs)
        for rec, cfgs in compatible
        if rec["sequence_run_id"] != sample_record["sequence_run_id"]
        and (sample_started <= 0 or int(rec.get("started_at_ms") or 0) <= sample_started)
    ]
    if prior_compatible:
        rec, cfgs = prior_compatible[0]
        mode = (
            "saved_reference"
            if ref_run_id and rec["sequence_run_id"] == ref_run_id
            else "auto_latest_compatible"
        )
        return rec, cfgs, mode

    # Fallback only if no compatible calibration existed prior to this sample.
    if ref_run_id:
        for rec, cfgs in compatible:
            if (
                rec["sequence_run_id"] == ref_run_id
                and rec["sequence_run_id"] != sample_record["sequence_run_id"]
            ):
                return rec, cfgs, "saved_reference"
        for rec, cfgs in compatible:
            if rec["sequence_run_id"] == ref_run_id:
                return rec, cfgs, "saved_reference"

    for rec, cfgs in compatible:
        if rec["sequence_run_id"] != sample_record["sequence_run_id"]:
            return rec, cfgs, "auto_latest_compatible"
    if compatible:
        return compatible[0][0], compatible[0][1], "auto_latest_compatible"
    if fallback is not None:
        return fallback[0], fallback[1], "auto_latest_compatible"
    raise LookupError("No usable calibration configuration found for this device")


def _error(exc):
    if isinstance(exc, ValueError):
        return jsonify({"error": str(exc)}), 400
    if isinstance(exc, LookupError):
        return jsonify({"error": str(exc)}), 404
    return jsonify({"error": str(exc)}), 503


@bp.get("/api/experimental/sources")
def experimental_sources():
    try:
        device = request.args.get("device_id", "").strip()
        _validate_device_id(device)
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
        records = []
        for snapshot in selected_snapshots(query, ranges):
            try:
                rec = _registry_record(
                    snapshot,
                    canonical_id if use_v2 else device,
                    SOURCE_SEQUENCES,
                    allowed_devices=allowed,
                )
            except (ValueError, TypeError):
                continue
            records.append(rec)
        # A saved reference is allowed outside the selected sample months: the
        # reference is selected explicitly and fetched by document ID, never by
        # scanning every historic calibration.
        ref_run_id = load_reference_calibration(fs, device)
        if (
            ranges is not None
            and ref_run_id
            and all(r["sequence_run_id"] != ref_run_id for r in records)
        ):
            try:
                records.append(_get_registered(device, ref_run_id, ALLOWED_CALIBRATION_SEQUENCES))
            except (LookupError, ValueError, TypeError):
                pass
        records.sort(
            key=lambda item: (item["started_at_ms"], item["sequence_run_id"]), reverse=True
        )

        # Fetch all needed configurations in a single batch for metadata display.
        cfg_col = (
            fs_schema.configurations_collection(fs, canonical_id)
            if use_v2
            else fs.collection(cloud.FIRESTORE_COLLECTION)
        )
        all_cids = list({cid for rec in records for cid in rec["configuration_ids"]})
        cfg_by_id = {}
        if all_cids:
            refs = [cfg_col.document(cid) for cid in all_cids]
            for doc in fs.get_all(refs):
                if doc.exists:
                    cfg_by_id[doc.id] = {**(doc.to_dict() or {}), "configuration_id": doc.id}

        calibrations = []
        sample_runs = []
        test_runs = []
        for rec in records:
            cfgs = {cid: cfg_by_id[cid] for cid in rec["configuration_ids"] if cid in cfg_by_id}
            summary = _summarize_run_config(cfgs) if cfgs else {}
            item = _public_run_summary(rec, summary)
            if rec["sequence_name"] == "CALIBRATION_CHRONOGRAM":
                calibrations.append(item)
            elif rec["sequence_name"] == "SAMPLE_CHRONOGRAM":
                sample_runs.append(item)
            if rec["sequence_name"] == "SAMPLE_CHRONOGRAM":
                test_runs.append(item)

        # A newly acquired run may have configuration metadata before its verified
        # acquisition manifest is published. Show it as pending, never as verified.
        registered_ids = {item["sequence_run_id"] for item in sample_runs}
        pending_by_id = {}
        config_query = (
            cfg_col
            if use_v2
            else fs.collection(cloud.FIRESTORE_COLLECTION).where(
                filter=FieldFilter("device_id", "==", device)
            )
        )
        pending_docs = (
            config_query.stream()
            if use_v2 and ranges is None
            else (
                [
                    d
                    for ident in allowed
                    for d in selected_sequence_snapshots(
                        config_query, ranges, ident, ALLOWED_SAMPLE_SEQUENCES
                    )
                ]
                if use_v2
                else selected_sequence_snapshots(
                    config_query, ranges, device, ALLOWED_SAMPLE_SEQUENCES
                )
            )
        )
        for doc in pending_docs:
            config = doc.to_dict() or {}
            run_id = config.get("sequence_run_id")
            meta = config.get("metadata") or {}
            if (
                config.get("device_id") not in allowed
                or run_id in registered_ids
                or not isinstance(meta, dict)
                or meta.get("measurement_type") != "chronogram"
                or config.get("dark_correction") is False
            ):
                continue
            try:
                _, started = _parse_run_identity(
                    device, run_id, ALLOWED_SAMPLE_SEQUENCES, allowed_devices=allowed
                )
            except (ValueError, TypeError):
                continue
            pending_by_id[run_id] = {
                "sequence_run_id": run_id,
                "sequence_name": "SAMPLE_CHRONOGRAM",
                "started_at_ms": started,
                "started_at": datetime.fromtimestamp(started / 1000, UTC).isoformat(),
                "status": "pending_verification",
            }
        pending_samples = sorted(
            pending_by_id.values(),
            key=lambda item: (item["started_at_ms"], item["sequence_run_id"]),
            reverse=True,
        )

        cal_ids = [item["sequence_run_id"] for item in calibrations]
        adj_map = load_calibration_adjustments_batch(fs, device, cal_ids)
        for item in calibrations:
            rid = item["sequence_run_id"]
            item["is_reference"] = rid == ref_run_id
            item["has_saved_adjustment"] = rid in adj_map
            item["saved_adjustment"] = adj_map.get(rid)

        return jsonify(
            {
                "device_id": device,
                "calibrations": calibrations,
                "sample_runs": sample_runs,
                "pending_samples": pending_samples,
                "test_runs": test_runs,
                "latest_calibration": calibrations[0] if calibrations else None,
                "reference_calibration_run_id": ref_run_id,
                "spectral_lines": SPECTRAL_LINES,
                "default_validation_composition": DEFAULT_VALIDATION_COMPOSITION,
            }
        )
    except Exception as exc:
        return _error(exc)


@bp.post("/api/experimental/quantify")
def experimental_quantify():
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("JSON request body is required")
        device = payload.get("device_id", "")
        if isinstance(device, str):
            device = device.strip()
        sample_run_id = payload.get("sample_run_id", "")
        fs_client = cloud.get_firestore_client()
        allowed_devices = (
            fs_schema.resolve_device_context(fs_client, device)[1]
            if fs_schema.is_v2_client(fs_client)
            else {device}
        )
        _parse_run_identity(
            device, sample_run_id, ALLOWED_SAMPLE_SEQUENCES, allowed_devices=allowed_devices
        )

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

        known_mother = None
        raw_known = payload.get("known_mother_conc_mg_l")
        if raw_known is not None and raw_known != "":
            if isinstance(raw_known, bool) or not isinstance(raw_known, (int, float)):
                raise ValueError("known_mother_conc_mg_l must be a number")
            val = float(raw_known)
            if not math.isfinite(val) or val < 0:
                raise ValueError("known_mother_conc_mg_l must be non-negative")
            known_mother = val if val > 0 else None
        elif isinstance(payload.get("known_composition"), dict):
            parsed = _parse_composition_ppm(payload["known_composition"], element)
            if parsed is not None and parsed > 0:
                known_mother = parsed

        manual_flows = payload.get("manual_flows")
        has_explicit_cal_excluded = (
            "cal_excluded_zone_indices" in payload
            and payload["cal_excluded_zone_indices"] is not None
        )
        explicit_cal_excluded = (
            _normalize_excluded_zone_indices(payload["cal_excluded_zone_indices"])
            if has_explicit_cal_excluded
            else None
        )
        has_explicit_cal_centers = (
            "cal_pulse_centers_s" in payload and payload["cal_pulse_centers_s"] is not None
        )
        explicit_cal_centers = (
            _normalize_pulse_centers(payload["cal_pulse_centers_s"])
            if has_explicit_cal_centers
            else None
        )
        sample_pulse_feet_s = (
            _normalize_pulse_feet(payload["sample_pulse_feet_s"])
            if payload.get("sample_pulse_feet_s") is not None
            else None
        )

        sample_record, sample_configs = _get_sample(device, sample_run_id)

        raw_cal_id = payload.get("calibration_run_id")
        if isinstance(raw_cal_id, str):
            raw_cal_id = raw_cal_id.strip()
        if not raw_cal_id or raw_cal_id.lower() == "auto":
            cal_record, cal_configs, cal_selection_mode = _select_auto_calibration(
                device, sample_record, sample_configs
            )
        else:
            cal_selection_mode = "manual"
            cal_record = _get_registered(device, raw_cal_id, ALLOWED_CALIBRATION_SEQUENCES)
            cal_configs = _load_configurations(device, raw_cal_id, cal_record["configuration_ids"])

        fs = _client()
        saved_adj = load_calibration_adjustment(fs, device, cal_record["sequence_run_id"])
        ref_run_id = load_reference_calibration(fs, device)

        cal_excluded_zone_indices = (
            explicit_cal_excluded
            if has_explicit_cal_excluded
            else (saved_adj["excluded_zone_indices"] if saved_adj else None)
        )
        cal_pulse_centers_s = (
            explicit_cal_centers
            if has_explicit_cal_centers
            else (saved_adj["pulse_centers_s"] if saved_adj else None)
        )
        effective_window_duration_s = (
            window_duration_s
            if window_duration_s is not None
            else (saved_adj.get("window_duration_s") if saved_adj else None)
        )

        bq_client = cloud.get_bigquery_client()
        if bq_client is None:
            raise RuntimeError("BigQuery is unavailable; check the portal credentials")
        table = cloud._measurements_table_id(bq_client)
        if not re.fullmatch(r"`[A-Za-z0-9_.:-]+`", table):
            raise ValueError("Invalid measurements table identifier")

        if sample_record["status"] == "unverified":
            from portal.tuning.routes import _fetch_spectra_for_configs

            by_config = _fetch_spectra_for_configs(
                bq_client, table, sample_record["configuration_ids"], w_min, w_max
            )
            sample_measurements = sorted(
                (point for values in by_config.values() for point in values),
                key=lambda point: point["timestamp"],
            )
            if len(sample_measurements) < 2:
                raise LookupError("Sample chronogram has fewer than two spectra in BigQuery")
            sample_record["acquisition_count"] = len(sample_measurements)
        else:
            sample_measurements = _fetch_spectra(bq_client, table, sample_record, w_min, w_max)
        if cal_record["sequence_run_id"] == sample_record["sequence_run_id"]:
            cal_measurements = sample_measurements
        else:
            cal_measurements = _fetch_spectra(bq_client, table, cal_record, w_min, w_max)

        # Re-verify registry versions after reading BigQuery.
        if (
            sample_record["status"] != "unverified"
            and _get_registered(device, sample_record["sequence_run_id"], ALLOWED_SAMPLE_SEQUENCES)[
                "registry_version"
            ]
            != sample_record["registry_version"]
        ):
            raise LookupError("The sample registry changed; select the execution again")
        if (
            _get_registered(device, cal_record["sequence_run_id"], ALLOWED_CALIBRATION_SEQUENCES)[
                "registry_version"
            ]
            != cal_record["registry_version"]
        ):
            raise LookupError("The calibration registry changed; select the execution again")

        result = quantify_sample_against_calibration(
            cal_measurements,
            sample_measurements,
            w_min,
            w_max,
            cal_configurations=cal_configs,
            sample_configurations=sample_configs,
            cal_missing_frames=cal_record["missing_frames"],
            sample_missing_frames=sample_record["missing_frames"],
            smoothing_window=smoothing_window,
            detection_mode=detection_mode,
            element=element,
            window_duration_s=effective_window_duration_s,
            known_mother_conc_mg_l=known_mother,
            manual_flows=manual_flows,
            cal_excluded_zone_indices=cal_excluded_zone_indices,
            cal_pulse_centers_s=cal_pulse_centers_s,
            cal_pulse_feet_s=saved_adj.get("pulse_feet_s") if saved_adj else None,
            sample_pulse_feet_s=sample_pulse_feet_s,
        )

        cal_analysis = result["calibration_analysis"]
        smp_analysis = result["sample_analysis"]
        if sample_record["status"] == "unverified":
            smp_analysis["warnings"].append(
                "This sample has no verified acquisition manifest. BigQuery spectra are shown "
                "as available; completeness and integrity have not been verified."
            )
        elif sample_record["status"] == "reviewed":
            smp_analysis["warnings"].append(
                "Sample manually reviewed; completeness and integrity against the original "
                "acquisition manifest are not guaranteed."
            )

        compatibility = check_instrumental_compatibility(
            cal_configs,
            sample_configs,
            cal_window_s=cal_analysis["window_duration_s"],
            sample_natural_window_s=smp_analysis["natural_window_s"],
            cal_total_flow=cal_analysis["total_flow_ml_min"],
            sample_total_flow=smp_analysis["total_flow_ml_min"],
        )

        cal_summary = _summarize_run_config(cal_configs)
        smp_summary = _summarize_run_config(sample_configs)

        return jsonify(
            {
                "device_id": device,
                "element": element,
                "line_id": line_id,
                "line_label": line["label"],
                "wavelength_min": w_min,
                "wavelength_max": w_max,
                "smoothing_window": smoothing_window,
                "calibration": {
                    **_public_run_summary(cal_record, cal_summary),
                    "selection_mode": cal_selection_mode,
                    "is_reference": cal_record["sequence_run_id"] == ref_run_id,
                    "saved_adjustment": saved_adj,
                    **cal_analysis,
                },
                "sample": {
                    **_public_run_summary(sample_record, smp_summary),
                    **smp_analysis,
                },
                "compatibility": compatibility,
                "quantification": {
                    "known_mother_conc_mg_l": known_mother,
                    "pulses": result["pulses"],
                    "groups": result["groups"],
                    "overall": result["overall"],
                },
            }
        )
    except Exception as exc:
        return _error(exc)


@bp.get("/api/experimental/sample-points-summary")
def sample_points_summary():
    """Return compact per-repetition concentration ± error & AUC points for Overview."""
    try:
        device = request.args.get("device_id", "").strip()
        sample_run_id = request.args.get("sequence_run_id", "").strip()
        raw_line = (request.args.get("line_id") or request.args.get("element") or "").strip()
        if not device or not sample_run_id or not raw_line:
            raise ValueError("device_id, sequence_run_id and line_id are required")
        _validate_device_id(device)
        try:
            line_id, line = resolve_spectral_line(raw_line)
        except KeyError as exc:
            raise ValueError(f"Unsupported spectral line: {raw_line}") from exc

        element = str(line["element"])
        w_min = float(line["wavelength_min"])
        w_max = float(line["wavelength_max"])

        sample_record, sample_configs = _get_sample(device, sample_run_id)
        cal_record, cal_configs, _ = _select_auto_calibration(device, sample_record, sample_configs)

        fs = _client()
        cal_run_id = cal_record["sequence_run_id"]
        cal_started_ms = int(cal_record.get("started_at_ms") or 0)
        cal_date = (
            datetime.fromtimestamp(cal_started_ms / 1000, UTC).strftime("%d/%m/%Y")
            if cal_started_ms > 0
            else ""
        )

        # Fast path: project cached sample AUC points through cached calibration WLS (0 BigQuery).
        summary_cache_key = (
            id(fs),
            device,
            sample_run_id,
            cal_run_id,
            line_id,
            sample_record.get("registry_version"),
            cal_record.get("registry_version"),
        )
        hit, cached_summary = _SAMPLE_SUMMARY_CACHE.get(summary_cache_key)
        if hit and cached_summary is not None:
            return jsonify(cached_summary)

        summaries = load_pulse_summaries_batch(fs, device, [cal_run_id, sample_run_id], line_id)
        cal_doc = summaries.get(cal_run_id)
        smp_doc = summaries.get(sample_run_id)
        cal_wls = (cal_doc or {}).get("wls")
        cal_win = (cal_wls or {}).get("window_s")
        smp_win = (smp_doc or {}).get("window_s")
        win_matches = (
            cal_win is None
            or smp_win is None
            or math.isclose(float(cal_win), float(smp_win), abs_tol=1e-3)
        )
        if isinstance(cal_wls, dict) and cal_wls and smp_doc and win_matches:
            from portal.experimental.quantification import _predict_single

            fast_points = []
            for label, item in (smp_doc.get("points") or {}).items():
                if not isinstance(item, dict):
                    continue
                auc = item.get("v")
                t_val = item.get("t")
                if not isinstance(auc, (int, float)) or not isinstance(t_val, (int, float)):
                    continue
                c_plasma, c_plasma_err = _predict_single(float(auc), 0.0, cal_wls)
                fdil = item.get("d")
                use_mother = isinstance(fdil, (int, float)) and fdil > 0
                conc = c_plasma / float(fdil) if use_mother else c_plasma
                err = c_plasma_err / float(fdil) if use_mother else c_plasma_err
                fast_points.append(
                    {
                        "label": label,
                        "t": round(float(t_val), 3),
                        "c": round(float(conc), 4) if math.isfinite(conc) else None,
                        "err": round(float(err), 4) if math.isfinite(err) else 0.0,
                        "auc": round(float(auc), 4),
                        "conc_kind": "C_mother" if use_mother else "C_plasma",
                    }
                )
            fast_points.sort(key=lambda p: p["t"])
            fast_payload = {
                "sequence_id": sample_run_id,
                "sample_started_at_ms": int(sample_record.get("started_at_ms") or 0),
                "line_id": line_id,
                "line_label": line["label"],
                "calibration_run_id": cal_run_id,
                "calibration_started_at_ms": cal_started_ms,
                "calibration_date": cal_date,
                "points": fast_points,
                "cached": True,
            }
            _SAMPLE_SUMMARY_CACHE.set(summary_cache_key, fast_payload)
            return jsonify(fast_payload)

        saved_adj = load_calibration_adjustment(fs, device, cal_run_id) or {}
        smoothing_window = int(saved_adj.get("smoothing_window") or 15)
        detection_mode = saved_adj.get("detection_mode") or "auto"
        window_duration_s = saved_adj.get("window_duration_s")

        bq_client = cloud.get_bigquery_client()
        if bq_client is None:
            raise RuntimeError("BigQuery is unavailable; check the portal credentials")
        table = cloud._measurements_table_id(bq_client)
        cal_measurements = _fetch_spectra(bq_client, table, cal_record, w_min, w_max)
        if sample_record["status"] == "unverified":
            from portal.tuning.routes import _fetch_spectra_for_configs

            by_config = _fetch_spectra_for_configs(
                bq_client, table, sample_record["configuration_ids"], w_min, w_max
            )
            sample_measurements = sorted(
                (point for values in by_config.values() for point in values),
                key=lambda point: point["timestamp"],
            )
            if len(sample_measurements) < 2:
                raise LookupError("Sample chronogram has fewer than two spectra in BigQuery")
        else:
            sample_measurements = _fetch_spectra(bq_client, table, sample_record, w_min, w_max)

        result = quantify_sample_against_calibration(
            cal_measurements,
            sample_measurements,
            w_min,
            w_max,
            cal_configurations=cal_configs,
            sample_configurations=sample_configs,
            cal_missing_frames=cal_record["missing_frames"],
            sample_missing_frames=sample_record["missing_frames"],
            smoothing_window=smoothing_window,
            detection_mode=detection_mode,
            element=element,
            window_duration_s=window_duration_s,
            cal_excluded_zone_indices=saved_adj.get("excluded_zone_indices"),
            cal_pulse_centers_s=saved_adj.get("pulse_centers_s"),
            cal_pulse_feet_s=saved_adj.get("pulse_feet_s"),
        )

        # Write-through minimal summaries for both calibration (with WLS) and sample (with AUC/fdil)
        try:
            cal_an = result.get("calibration_analysis") or {}
            cal_pts = build_pulse_summary_points(cal_an.get("zones"))
            cal_wls_new = build_wls_summary(
                cal_an.get("regression"), cal_an.get("window_duration_s")
            )
            if cal_pts and cal_wls_new:
                save_pulse_summary(fs, device, cal_run_id, line_id, cal_pts, wls=cal_wls_new)
            smp_pts = build_sample_pulse_points(result.get("pulses"))
            if smp_pts:
                save_pulse_summary(
                    fs,
                    device,
                    sample_run_id,
                    line_id,
                    smp_pts,
                    window_s=cal_an.get("window_duration_s"),
                )
        except Exception:
            pass

        points = []
        for p in result.get("pulses") or []:
            center_s = p.get("center_s")
            if not isinstance(center_s, (int, float)) or not math.isfinite(center_s):
                left = p.get("core_start_s")
                right = p.get("core_end_s")
                if (
                    isinstance(left, (int, float))
                    and isinstance(right, (int, float))
                    and math.isfinite(left)
                    and math.isfinite(right)
                ):
                    center_s = (float(left) + float(right)) / 2.0
                else:
                    continue
            use_mother = isinstance(p.get("c_mother_pred"), (int, float)) and math.isfinite(
                p["c_mother_pred"]
            )
            conc = p.get("c_mother_pred") if use_mother else p.get("c_plasma_pred")
            err = p.get("c_mother_err") if use_mother else p.get("c_plasma_err")
            auc = p.get("area")
            points.append(
                {
                    "label": f"P{p.get('pulse_index', len(points) + 1)}",
                    "t": round(float(center_s), 3),
                    "c": round(float(conc), 4)
                    if isinstance(conc, (int, float)) and math.isfinite(conc)
                    else None,
                    "err": round(float(err), 4)
                    if isinstance(err, (int, float)) and math.isfinite(err)
                    else 0.0,
                    "auc": round(float(auc), 4)
                    if isinstance(auc, (int, float)) and math.isfinite(auc)
                    else None,
                    "conc_kind": "C_mother" if use_mother else "C_plasma",
                }
            )

        return jsonify(
            {
                "sequence_id": sample_run_id,
                "sample_started_at_ms": int(sample_record.get("started_at_ms") or 0),
                "line_id": line_id,
                "line_label": line["label"],
                "calibration_run_id": cal_run_id,
                "calibration_started_at_ms": cal_started_ms,
                "calibration_date": cal_date,
                "points": points,
                "cached": False,
            }
        )
    except Exception as exc:
        return _error(exc)
