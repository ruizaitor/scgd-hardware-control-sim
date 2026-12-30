"""Discovery and QC evaluation routes for daily Tunning runs."""

import hashlib
import math
import re
from datetime import UTC, datetime
from urllib.parse import quote

from flask import Blueprint, jsonify, request
from google.cloud import bigquery
from google.cloud.firestore_v1.base_query import FieldFilter

from portal.auth import admin_required, csrf_required
from portal.cloud import clients as cloud
from portal.cloud import firestore_schema as fs_schema
from portal.experimental.quantification import _extract_position
from portal.measurements.elements import SPECTRAL_LINES, resolve_spectral_line
from portal.measurements.months import (
    selected_month_ranges,
    selected_sequence_snapshots,
    selected_snapshots,
)
from portal.measurements.spectra import extract_spectrum_band
from portal.position_scan.analysis import integrate_spectrum
from portal.tuning.analysis import (
    DEFAULT_THRESHOLDS,
    analyze_tuning_run,
    evaluate_tuning_series,
)

bp = Blueprint(
    "tuning",
    __name__,
    static_folder="static",
    static_url_path="/static/tuning",
)

TUNING_SEQUENCE_NAMES = frozenset({"TUNNING", "TUNING"})


def _validate_device_id(device_id):
    if not isinstance(device_id, str) or not device_id.strip() or device_id != device_id.strip():
        raise ValueError("device_id is required")


def _parse_tuning_run_id(
    device_id, run_id, allowed_names=TUNING_SEQUENCE_NAMES, allowed_devices=None
):
    _validate_device_id(device_id)
    if not isinstance(run_id, str) or not run_id:
        return None
    candidates = allowed_devices or {device_id}
    matched_prefix = None
    for cand in candidates:
        cand_prefix = f"{quote(cand, safe='')}|"
        if run_id.startswith(cand_prefix):
            matched_prefix = cand_prefix
            break
    if matched_prefix is None:
        return None
    parts = run_id[len(matched_prefix) :].split("|")
    if len(parts) != 3:
        return None
    seq_name, started_str, suffix = parts
    if seq_name not in allowed_names:
        return None
    if not re.fullmatch(r"[1-9][0-9]{12}", started_str) or not re.fullmatch(
        r"[0-9a-f]{32}", suffix
    ):
        return None
    return seq_name, int(started_str)


def _is_dark_off(config):
    dark = config.get("dark_correction")
    if dark is False:
        return True
    if isinstance(dark, str) and dark.strip().lower() in {"false", "0", "off", "no"}:
        return True
    return False


def _config_role(config):
    meta = config.get("metadata") or {}
    role = meta.get("role")
    if isinstance(role, str):
        norm = role.strip().lower()
        if norm == "blank":
            return "blank"
        if norm in {"pattern", "sample", "tuning", "tunning"}:
            return "pattern"
    mpv = config.get("multiple_valve_position")
    if not isinstance(mpv, bool) and mpv is not None:
        try:
            mpv_int = int(float(mpv))
            if mpv_int == 1:
                return "blank"
            if mpv_int == 2:
                return "pattern"
        except (TypeError, ValueError):
            pass
    flow = config.get("flow")
    if isinstance(flow, dict):
        try:
            if float(flow.get("4", flow.get(4, 0.0)) or 0.0) > 0.0:
                return "pattern"
        except (TypeError, ValueError):
            pass
    return "pattern"


def _fs_client():
    client = cloud.get_firestore_client()
    if client is None:
        raise RuntimeError("Firestore is unavailable; check the portal credentials")
    return client


def _valid_registry_record(snapshot, device_id, allowed_names, allowed_devices=None):
    data = snapshot.to_dict() or {}
    run = data.get("sequence_run_id")
    allowed = allowed_devices or {device_id}
    parsed = _parse_tuning_run_id(
        device_id, run, allowed_names=allowed_names, allowed_devices=allowed
    )
    if parsed is None:
        return None
    seq_name, started = parsed
    status = data.get("status")
    verification = data.get("verification")
    valid_verified = status == "verified" and verification in {
        "complete_points_sha256",
        "available_points_sha256_with_gaps",
    }
    valid_reviewed = (
        status == "reviewed"
        and isinstance(verification, dict)
        and verification.get("method") == "manual_historical_review"
    )
    ids = data.get("configuration_ids")
    pairs = data.get("verified_acquisitions")
    manifest_in_bq = data.get("manifest_location") == "bigquery"
    acq_count = data.get("acquisition_count")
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
        or not has_manifest
    ):
        return None
    return {
        "sequence_run_id": run,
        "sequence_name": seq_name,
        "started_at_ms": started,
        "started_at": datetime.fromtimestamp(started / 1000, UTC).isoformat(),
        "configuration_ids": ids,
        "verified_acquisitions": pairs or [],
        "manifest_location": data.get("manifest_location"),
        "acquisition_count": acq_count,
        "registry_version": getattr(snapshot, "update_time", None),
        "status": status,
        "is_test_mode": seq_name == "CALIBRATION_CHRONOGRAM",
    }


def _run_summary_from_configs(run_entry, cfg_map):
    ordered_cids = sorted(
        run_entry["configuration_ids"],
        key=lambda cid: int((cfg_map.get(cid) or {}).get("timestamp") or 0),
    )
    pattern_cids = []
    blank_cids = []
    for cid in ordered_cids:
        cfg = cfg_map.get(cid)
        if not cfg:
            continue
        if _config_role(cfg) == "blank":
            blank_cids.append(cid)
        else:
            pattern_cids.append(cid)
    if not pattern_cids and blank_cids:
        pattern_cids, blank_cids = blank_cids, []

    primary_cid = pattern_cids[0] if pattern_cids else (ordered_cids[0] if ordered_cids else None)
    primary = cfg_map.get(primary_cid, {}) if primary_cid else {}

    return {
        "manifest_record": run_entry if run_entry.get("manifest_location") == "bigquery" else None,
        "sequence_run_id": run_entry["sequence_run_id"],
        "sequence_name": run_entry["sequence_name"],
        "started_at_ms": run_entry["started_at_ms"],
        "started_at": run_entry["started_at"],
        "is_test_mode": bool(run_entry.get("is_test_mode", False)),
        "pattern_cids": pattern_cids,
        "blank_cids": blank_cids,
        "spectrometer": str(primary.get("spectrometer") or "").strip() or None,
        "integration_time_ms": primary.get("integration_time_ms"),
        "scans_avg": primary.get("scans_avg"),
        "xtiming": primary.get("xtiming"),
        "smooth": primary.get("smooth"),
        "dark_correction": primary.get("dark_correction"),
        "position": _extract_position(primary),
        "repetitions": primary.get("repetitions"),
    }


def _discover_tuning_runs(device_id, *, days=None, include_test=False, ranges=None):
    _validate_device_id(device_id)
    fs = _fs_client()

    allowed_seq = set(TUNING_SEQUENCE_NAMES)
    if include_test:
        allowed_seq.add("CALIBRATION_CHRONOGRAM")

    runs_by_id = {}

    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs, device_id) if use_v2 else (device_id, {device_id})
    )

    # 1. Read verified/reviewed entries from sequences.
    seq_query = (
        fs_schema.sequences_collection(fs, canonical_id)
        if use_v2
        else fs.collection("analysis_sequences").where(
            filter=FieldFilter("device_id", "==", device_id)
        )
    )
    for snap in selected_snapshots(seq_query, ranges):
        rec = _valid_registry_record(
            snap, canonical_id if use_v2 else device_id, allowed_seq, allowed_devices=allowed
        )
        if rec is not None:
            runs_by_id[rec["sequence_run_id"]] = rec

    # 2. Read TUNNING/TUNING configs directly from configurations.
    cfg_col = (
        fs_schema.configurations_collection(fs, canonical_id)
        if use_v2
        else fs.collection(cloud.FIRESTORE_COLLECTION)
    )
    cfg_query = (
        cfg_col if use_v2 else cfg_col.where(filter=FieldFilter("device_id", "==", device_id))
    )
    cfg_docs = (
        cfg_query.stream()
        if use_v2 and ranges is None
        else (
            [
                d
                for ident in allowed
                for d in selected_sequence_snapshots(
                    cfg_query, ranges, ident, TUNING_SEQUENCE_NAMES
                )
            ]
            if use_v2
            else selected_sequence_snapshots(cfg_query, ranges, device_id, TUNING_SEQUENCE_NAMES)
        )
    )
    all_configs = {}
    tuning_groups = {}
    for doc in cfg_docs:
        data = doc.to_dict() or {}
        if data.get("record_type") == "optimal_positions":
            continue
        data["configuration_id"] = doc.id
        all_configs[doc.id] = data
        run_id = data.get("sequence_run_id")
        parsed = _parse_tuning_run_id(
            device_id, run_id, TUNING_SEQUENCE_NAMES, allowed_devices=allowed
        )
        if parsed is None:
            continue
        if _is_dark_off(data):
            continue
        seq_name, started_ms = parsed
        group = tuning_groups.setdefault(
            run_id,
            {
                "sequence_run_id": run_id,
                "sequence_name": seq_name,
                "started_at_ms": started_ms,
                "started_at": datetime.fromtimestamp(started_ms / 1000, UTC).isoformat(),
                "configuration_ids": [],
                "status": "direct",
                "is_test_mode": False,
            },
        )
        group["configuration_ids"].append(doc.id)

    for run_id, group in tuning_groups.items():
        if run_id not in runs_by_id:
            runs_by_id[run_id] = group

    if days is not None:
        cutoff_ms = int(datetime.now(UTC).timestamp() * 1000) - int(days) * 86_400_000
        runs_by_id = {
            rid: r for rid, r in runs_by_id.items() if int(r["started_at_ms"]) >= cutoff_ms
        }

    # Ensure every referenced configuration_id is available (if any were missed).
    missing_cids = list(
        {
            cid
            for r in runs_by_id.values()
            for cid in r["configuration_ids"]
            if cid not in all_configs
        }
    )
    if missing_cids:
        refs = [cfg_col.document(cid) for cid in missing_cids]
        for doc in fs.get_all(refs):
            if doc.exists:
                data = doc.to_dict() or {}
                all_configs[doc.id] = {**data, "configuration_id": doc.id}

    summaries = []
    for r in runs_by_id.values():
        cfg_map = {
            cid: all_configs[cid]
            for cid in r["configuration_ids"]
            if cid in all_configs and not _is_dark_off(all_configs[cid])
        }
        if not cfg_map:
            continue
        summaries.append(_run_summary_from_configs(r, cfg_map))

    summaries.sort(key=lambda item: (item["started_at_ms"], item["sequence_run_id"]))
    return summaries


def _fetch_spectra_for_configs(bq_client, table, config_ids, w_min, w_max):
    if not config_ids:
        return {}
    sql = f"""
        SELECT timestamp, configuration_id, wavelengths, intensities
        FROM {table}
        WHERE configuration_id IN UNNEST(@configuration_ids)
        ORDER BY configuration_id ASC, timestamp ASC
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ArrayQueryParameter("configuration_ids", "STRING", sorted(set(config_ids))),
        ]
    )
    by_config = {}
    for row in bq_client.query(sql, job_config=job_config).result(page_size=250):
        cid = str(row["configuration_id"])
        ts = int(row["timestamp"])
        try:
            spectrum = extract_spectrum_band(row, w_min, w_max)
        except LookupError:
            continue
        by_config.setdefault(cid, []).append(
            {
                "measurement_id": f"{cid}:{ts}",
                "configuration_id": cid,
                "timestamp": ts,
                "spectrum": spectrum,
            }
        )
    return by_config


def _pick_peak_four_spectra(measurements, w_min, w_max):
    """Select 4 consecutive plateau spectra around max AUC for test-mode calibration runs."""
    if len(measurements) <= 4:
        return measurements
    ordered = sorted(measurements, key=lambda m: int(m["timestamp"]))
    scores = []
    for idx, m in enumerate(ordered):
        try:
            auc = integrate_spectrum(m["spectrum"], w_min, w_max, linear_baseline=True)
        except (ValueError, TypeError, OverflowError):
            auc = -math.inf
        scores.append((auc, idx))
    best_idx = max(scores, key=lambda item: item[0])[1]
    start = max(0, min(best_idx - 1, len(ordered) - 4))
    return ordered[start : start + 4]


def _error(exc):
    if isinstance(exc, ValueError):
        return jsonify({"error": str(exc)}), 400
    if isinstance(exc, LookupError):
        return jsonify({"error": str(exc)}), 404
    return jsonify({"error": str(exc)}), 503


def _wasted_ids(device):
    fs = _fs_client()
    if fs_schema.is_v2_client(fs):
        canonical_id, allowed = fs_schema.resolve_device_context(fs, device)
        docs = (
            fs_schema.sequences_collection(fs, canonical_id)
            .where(filter=FieldFilter("wasted", "==", True))
            .stream()
        )
        return {
            data["sequence_run_id"]
            for doc in docs
            if (data := doc.to_dict() or {}).get("sequence_run_id")
            and _parse_tuning_run_id(
                device,
                data.get("sequence_run_id"),
                TUNING_SEQUENCE_NAMES | {"CALIBRATION_CHRONOGRAM"},
                allowed_devices=allowed,
            )
        }
    docs = (
        fs.collection("tuning_wasted").where(filter=FieldFilter("device_id", "==", device)).stream()
    )
    return {
        data["sequence_run_id"]
        for doc in docs
        if (data := doc.to_dict() or {}).get("device_id") == device
        and _parse_tuning_run_id(
            device, data.get("sequence_run_id"), TUNING_SEQUENCE_NAMES | {"CALIBRATION_CHRONOGRAM"}
        )
        and doc.id == hashlib.sha256(data["sequence_run_id"].encode("utf-8")).hexdigest()
    }


@bp.post("/api/tuning/wasted")
@admin_required
@csrf_required
def tuning_set_wasted():
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("JSON request body is required")
        device = payload.get("device_id")
        _validate_device_id(device)
        fs = _fs_client()
        use_v2 = fs_schema.is_v2_client(fs)
        canonical_id, allowed = (
            fs_schema.resolve_device_context(fs, device) if use_v2 else (device, {device})
        )
        run_id = payload.get("sequence_run_id")
        if not _parse_tuning_run_id(
            device,
            run_id,
            TUNING_SEQUENCE_NAMES | {"CALIBRATION_CHRONOGRAM"},
            allowed_devices=allowed,
        ):
            raise ValueError("Invalid sequence_run_id")
        wasted = payload.get("wasted")
        if not isinstance(wasted, bool):
            raise ValueError("wasted must be a boolean")
        if wasted and not any(
            r["sequence_run_id"] == run_id for r in _discover_tuning_runs(device, include_test=True)
        ):
            raise LookupError("Sequence not found")
        doc_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        if use_v2:
            ref = fs_schema.sequences_collection(fs, canonical_id).document(doc_id)
            if wasted:
                ref.set(
                    {
                        "device_id": canonical_id,
                        "sequence_run_id": run_id,
                        "wasted": True,
                        "discarded_at": datetime.now(UTC).isoformat(),
                    },
                    merge=True,
                )
            else:
                ref.set({"wasted": False, "discarded_at": None}, merge=True)
            return jsonify({"sequence_run_id": run_id, "wasted": wasted})
        ref = fs.collection("tuning_wasted").document(doc_id)
        if wasted:
            ref.set(
                {
                    "device_id": device,
                    "sequence_run_id": run_id,
                    "discarded_at": datetime.now(UTC).isoformat(),
                }
            )
        else:
            ref.delete()
        return jsonify({"sequence_run_id": run_id, "wasted": wasted})
    except Exception as exc:
        return _error(exc)


@bp.get("/api/tuning/runs")
def tuning_runs():
    try:
        device = request.args.get("device_id", "").strip()
        include_test = request.args.get("include_test", "0").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        ranges = selected_month_ranges(request.args)
        runs = (
            _discover_tuning_runs(device, include_test=include_test)
            if ranges is None
            else _discover_tuning_runs(device, include_test=include_test, ranges=ranges)
        )
        wasted_ids = _wasted_ids(device)
        public_runs = [
            {
                "sequence_run_id": r["sequence_run_id"],
                "sequence_name": r["sequence_name"],
                "started_at_ms": r["started_at_ms"],
                "started_at": r["started_at"],
                "is_test_mode": r["is_test_mode"],
                "wasted": r["sequence_run_id"] in wasted_ids,
                "has_blank_config": bool(r["blank_cids"]),
                "spectrometer": r["spectrometer"],
                "integration_time_ms": r["integration_time_ms"],
                "scans_avg": r["scans_avg"],
                "xtiming": r["xtiming"],
                "smooth": r["smooth"],
                "position": r["position"],
            }
            for r in reversed(runs)
        ]
        return jsonify(
            {
                "device_id": device,
                "runs": public_runs,
                "spectral_lines": SPECTRAL_LINES,
                "default_thresholds": DEFAULT_THRESHOLDS,
            }
        )
    except Exception as exc:
        return _error(exc)


@bp.post("/api/tuning/evaluate")
def tuning_evaluate():
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("JSON request body is required")
        device = payload.get("device_id", "")
        if isinstance(device, str):
            device = device.strip()
        _validate_device_id(device)

        try:
            line_id, line = resolve_spectral_line(payload.get("element"))
        except KeyError as exc:
            raise ValueError("Unknown element") from exc
        element = str(line["element"])
        w_min = float(line["wavelength_min"])
        w_max = float(line["wavelength_max"])

        raw_days = payload.get("days")
        days = None
        if raw_days is not None and raw_days != "":
            if isinstance(raw_days, bool) or not isinstance(raw_days, int) or raw_days <= 0:
                raise ValueError("days must be a positive integer")
            days = raw_days

        include_test = bool(payload.get("include_test", False))
        reference_mode = payload.get("reference_mode", "first") or "first"
        reference_run_id = payload.get("reference_run_id")
        thresholds = payload.get("thresholds")

        ranges = selected_month_ranges(payload)
        run_entries = (
            _discover_tuning_runs(device, days=days, include_test=include_test)
            if ranges is None
            else _discover_tuning_runs(device, days=days, include_test=include_test, ranges=ranges)
        )
        wasted_ids = _wasted_ids(device)
        run_entries = [r for r in run_entries if r["sequence_run_id"] not in wasted_ids]
        all_cids = [cid for r in run_entries for cid in (r["pattern_cids"] + r["blank_cids"])]

        if not all_cids:
            evaluated = evaluate_tuning_series(
                [],
                reference_mode=reference_mode,
                reference_run_id=reference_run_id,
                thresholds=thresholds,
            )
            return jsonify(
                {
                    "device_id": device,
                    "element": element,
                    "line_id": line_id,
                    "line_label": line["label"],
                    "wavelength_min": w_min,
                    "wavelength_max": w_max,
                    "include_test": include_test,
                    "skipped_empty_runs": 0,
                    **evaluated,
                }
            )

        bq_client = cloud.get_bigquery_client()
        if bq_client is None:
            raise RuntimeError("BigQuery is unavailable; check the portal credentials")
        table = cloud._measurements_table_id(bq_client)
        if not re.fullmatch(r"`[A-Za-z0-9_.:-]+`", table):
            raise ValueError("Invalid measurements table identifier")

        direct_cids = [
            cid
            for entry in run_entries
            if not entry.get("manifest_record")
            for cid in entry["pattern_cids"] + entry["blank_cids"]
        ]
        by_config = _fetch_spectra_for_configs(bq_client, table, direct_cids, w_min, w_max)

        manifest_entries = [entry for entry in run_entries if entry.get("manifest_record")]
        manifest_by_run = {}
        if manifest_entries:
            manifest_table = cloud._manifest_table_id(bq_client)
            run_ids = sorted({entry["sequence_run_id"] for entry in manifest_entries})
            manifest_cids = sorted(
                {
                    cid
                    for entry in manifest_entries
                    for cid in entry["pattern_cids"] + entry["blank_cids"]
                }
            )
            if run_ids and manifest_cids:
                batch_sql = f"""
                    SELECT
                        m.sequence_run_id,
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
                    FROM (
                        SELECT DISTINCT sequence_run_id, configuration_id, timestamp
                        FROM {manifest_table}
                        WHERE sequence_run_id IN UNNEST(@sequence_run_ids)
                          AND configuration_id IN UNNEST(@configuration_ids)
                    ) AS m
                    INNER JOIN {table} AS source
                      ON source.configuration_id = m.configuration_id
                     AND source.timestamp = m.timestamp
                    WHERE source.configuration_id IN UNNEST(@configuration_ids)
                    ORDER BY m.sequence_run_id ASC, source.timestamp ASC,
                             source.configuration_id ASC
                """
                batch_cfg = bigquery.QueryJobConfig(
                    query_parameters=[
                        bigquery.ArrayQueryParameter("sequence_run_ids", "STRING", run_ids),
                        bigquery.ArrayQueryParameter("configuration_ids", "STRING", manifest_cids),
                        bigquery.ScalarQueryParameter("wl_min", "FLOAT64", float(w_min) - 0.5),
                        bigquery.ScalarQueryParameter("wl_max", "FLOAT64", float(w_max) + 0.5),
                    ]
                )
                for row in bq_client.query(batch_sql, job_config=batch_cfg).result(page_size=250):
                    rid = str(row["sequence_run_id"])
                    cid = str(row["configuration_id"])
                    ts = int(row["timestamp"])
                    spectrum = extract_spectrum_band(row, w_min, w_max)
                    manifest_by_run.setdefault(rid, {}).setdefault(cid, []).append(
                        {
                            "measurement_id": f"{cid}:{ts}",
                            "configuration_id": cid,
                            "timestamp": ts,
                            "spectrum": spectrum,
                        }
                    )

        analyzed_runs = []
        skipped_empty = 0
        for entry in run_entries:
            run_spectra = (
                manifest_by_run.get(entry["sequence_run_id"], {})
                if entry.get("manifest_record")
                else by_config
            )
            pat_meas = []
            for cid in entry["pattern_cids"]:
                pat_meas.extend(run_spectra.get(cid, []))
            blk_meas = []
            for cid in entry["blank_cids"]:
                blk_meas.extend(run_spectra.get(cid, []))

            if entry["is_test_mode"] and pat_meas:
                pat_meas = _pick_peak_four_spectra(pat_meas, w_min, w_max)

            if not pat_meas:
                skipped_empty += 1
                continue

            meta = {
                "sequence_run_id": entry["sequence_run_id"],
                "sequence_name": entry["sequence_name"],
                "started_at_ms": entry["started_at_ms"],
                "started_at": entry["started_at"],
                "is_test_mode": entry["is_test_mode"],
                "spectrometer": entry["spectrometer"],
                "integration_time_ms": entry["integration_time_ms"],
                "scans_avg": entry["scans_avg"],
                "xtiming": entry["xtiming"],
                "smooth": entry["smooth"],
                "dark_correction": entry["dark_correction"],
                "position": entry["position"],
            }
            analyzed = analyze_tuning_run(
                pat_meas, w_min, w_max, blank_measurements=blk_meas or None, run_meta=meta
            )
            if analyzed["n_replicates"] == 0:
                skipped_empty += 1
                continue
            analyzed_runs.append(analyzed)

        evaluated = evaluate_tuning_series(
            analyzed_runs,
            reference_mode=reference_mode,
            reference_run_id=reference_run_id,
            thresholds=thresholds,
        )

        return jsonify(
            {
                "device_id": device,
                "element": element,
                "line_id": line_id,
                "line_label": line["label"],
                "wavelength_min": w_min,
                "wavelength_max": w_max,
                "include_test": include_test,
                "skipped_empty_runs": skipped_empty,
                **evaluated,
            }
        )
    except Exception as exc:
        return _error(exc)
