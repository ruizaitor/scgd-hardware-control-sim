"""Firestore side-collection helpers for calibration window adjustments and active references."""

from __future__ import annotations

import hashlib
import math
from datetime import UTC, datetime

from portal.calibrations.analysis import (
    _normalize_excluded_zone_indices,
    _normalize_pulse_centers,
    _normalize_pulse_feet,
)
from portal.cloud import firestore_schema as fs_schema

ADJUSTMENTS_COLLECTION = "calibration_adjustments"
REFERENCES_COLLECTION = "calibration_references"
PULSE_SUMMARIES_COLLECTION = "calibration_pulse_summaries"
MAX_ADJUSTMENT_VERSIONS = 2
_VALID_MODES = frozenset({"auto", "primary", "backup"})


def adjustment_doc_id(run_id):
    """Return the deterministic Firestore document ID for a calibration adjustment."""
    return hashlib.sha256(str(run_id).encode("utf-8")).hexdigest()


def reference_doc_id(device_id):
    """Return the deterministic Firestore document ID for a device's reference calibration."""
    return hashlib.sha256(str(device_id).encode("utf-8")).hexdigest()


def sanitize_adjustment_payload(data):
    """Validate and normalize calibration adjustment parameters."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Adjustment payload must be a JSON object")

    centers = _normalize_pulse_centers(data.get("pulse_centers_s"))
    feet = _normalize_pulse_feet(data.get("pulse_feet_s"))
    excluded = _normalize_excluded_zone_indices(data.get("excluded_zone_indices"))

    raw_win = data.get("window_duration_s")
    window_duration_s = None
    if raw_win is not None and raw_win != "":
        if isinstance(raw_win, bool) or not isinstance(raw_win, (int, float)):
            raise ValueError("window_duration_s must be a positive number")
        window_duration_s = float(raw_win)
        if not math.isfinite(window_duration_s) or window_duration_s <= 0:
            raise ValueError("window_duration_s must be a positive number")

    raw_smooth = data.get("smoothing_window", 15)
    if raw_smooth is None or raw_smooth == "":
        raw_smooth = 15
    if isinstance(raw_smooth, bool) or not isinstance(raw_smooth, int):
        raise ValueError("smoothing_window must be an integer")
    smoothing_window = max(3, min(51, int(raw_smooth)))
    if smoothing_window % 2 == 0:
        smoothing_window = min(51, smoothing_window + 1)

    detection_mode = data.get("detection_mode", "auto")
    if detection_mode is None or detection_mode == "":
        detection_mode = "auto"
    if detection_mode not in _VALID_MODES:
        raise ValueError("Invalid detection_mode")

    raw_line = data.get("reference_line_id")
    reference_line_id = raw_line.strip() if isinstance(raw_line, str) and raw_line.strip() else None

    return {
        "pulse_centers_s": {str(k): float(v) for k, v in centers.items()},
        "pulse_feet_s": {str(k): v for k, v in feet.items()},
        "excluded_zone_indices": excluded,
        "window_duration_s": window_duration_s,
        "smoothing_window": smoothing_window,
        "detection_mode": detection_mode,
        "reference_line_id": reference_line_id,
    }


def _extract_public_adjustment(data, device_id, run_id):
    if (
        not isinstance(data, dict)
        or data.get("record_type") != "calibration_adjustment"
        or data.get("device_id") != device_id
        or data.get("sequence_run_id") != run_id
    ):
        return None
    sanitized = sanitize_adjustment_payload(data)
    updated_at_ms = data.get("updated_at_ms")
    if not isinstance(updated_at_ms, int) or isinstance(updated_at_ms, bool):
        updated_at_ms = None
    updated_at = data.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at:
        updated_at = None
    raw_versions = data.get("adjustment_versions")
    versions = []
    if isinstance(raw_versions, list):
        for item in raw_versions:
            if not isinstance(item, dict):
                continue
            try:
                v_clean = sanitize_adjustment_payload(item)
            except ValueError:
                continue
            versions.append(
                {
                    **v_clean,
                    "version_id": item.get("version_id"),
                    "updated_at_ms": item.get("updated_at_ms"),
                    "updated_at": item.get("updated_at"),
                    "updated_by": item.get("updated_by"),
                }
            )
    if not versions:
        versions = [
            {
                **sanitized,
                "version_id": data.get("version_id") or "v1",
                "updated_at_ms": updated_at_ms,
                "updated_at": updated_at,
                "updated_by": data.get("updated_by"),
            }
        ]
    return {
        **sanitized,
        "updated_at_ms": updated_at_ms,
        "updated_at": updated_at,
        "updated_by": data.get("updated_by"),
        "versions": versions[-MAX_ADJUSTMENT_VERSIONS:],
    }


def load_calibration_adjustment(fs, device_id, run_id):
    """Load saved window/center/exclusion adjustments for a single calibration run."""
    if fs is None or not device_id or not run_id:
        return None
    if fs_schema.is_v2_client(fs):
        canonical_id = fs_schema.resolve_device_id(fs, device_id)
        ref = fs_schema.sequences_collection(fs, canonical_id).document(adjustment_doc_id(run_id))
        snap = ref.get()
        if getattr(snap, "exists", False) is not True:
            return None
        seq_data = snap.to_dict() or {}
        adj = seq_data.get("adjustments")
        if not isinstance(adj, dict):
            return None
        return _extract_public_adjustment(
            {
                **adj,
                "adjustment_versions": seq_data.get("adjustment_versions"),
                "record_type": "calibration_adjustment",
                "device_id": device_id,
                "sequence_run_id": run_id,
            },
            device_id,
            run_id,
        )
    ref = fs.collection(ADJUSTMENTS_COLLECTION).document(adjustment_doc_id(run_id))
    if not hasattr(ref, "get"):
        return None
    snap = ref.get()
    if getattr(snap, "exists", False) is not True:
        return None
    return _extract_public_adjustment(snap.to_dict(), device_id, run_id)


def load_calibration_adjustments_batch(fs, device_id, run_ids):
    """Batch-load saved adjustments for multiple calibration run IDs."""
    if fs is None or not device_id or not run_ids:
        return {}
    unique_ids = list(dict.fromkeys(rid for rid in run_ids if isinstance(rid, str) and rid))
    if not unique_ids:
        return {}
    if fs_schema.is_v2_client(fs):
        canonical_id = fs_schema.resolve_device_id(fs, device_id)
        col = fs_schema.sequences_collection(fs, canonical_id)
        refs = [col.document(adjustment_doc_id(rid)) for rid in unique_ids]
        id_to_run = {adjustment_doc_id(rid): rid for rid in unique_ids}
        adjustments = {}
        for snap in fs.get_all(refs):
            if getattr(snap, "exists", False) is not True:
                continue
            run_id = id_to_run.get(getattr(snap, "id", ""))
            if not run_id:
                continue
            seq_data = snap.to_dict() or {}
            adj = seq_data.get("adjustments")
            if not isinstance(adj, dict):
                continue
            parsed = _extract_public_adjustment(
                {
                    **adj,
                    "adjustment_versions": seq_data.get("adjustment_versions"),
                    "record_type": "calibration_adjustment",
                    "device_id": device_id,
                    "sequence_run_id": run_id,
                },
                device_id,
                run_id,
            )
            if parsed is not None:
                adjustments[run_id] = parsed
        return adjustments
    col = fs.collection(ADJUSTMENTS_COLLECTION)
    refs = [col.document(adjustment_doc_id(rid)) for rid in unique_ids]
    if not all(isinstance(getattr(ref, "id", None), str) and hasattr(ref, "get") for ref in refs):
        return {}
    id_to_run = {adjustment_doc_id(rid): rid for rid in unique_ids}
    adjustments = {}
    for snap in fs.get_all(refs):
        if getattr(snap, "exists", False) is not True:
            continue
        run_id = id_to_run.get(getattr(snap, "id", ""))
        if not run_id:
            continue
        parsed = _extract_public_adjustment(snap.to_dict(), device_id, run_id)
        if parsed is not None:
            adjustments[run_id] = parsed
    return adjustments


def load_reference_calibration(fs, device_id):
    """Return the sequence_run_id marked as active quantification reference for a device."""
    if fs is None or not device_id:
        return None
    if fs_schema.is_v2_client(fs):
        canonical_id = fs_schema.resolve_device_id(fs, device_id)
        snap = fs_schema.device_ref(fs, canonical_id).get()
        if getattr(snap, "exists", False) is not True:
            return None
        ref_data = (snap.to_dict() or {}).get("active_calibration_reference")
        if not isinstance(ref_data, dict):
            return None
        run_id = ref_data.get("sequence_run_id")
        return run_id if isinstance(run_id, str) and run_id else None
    ref = fs.collection(REFERENCES_COLLECTION).document(reference_doc_id(device_id))
    if not hasattr(ref, "get"):
        return None
    snap = ref.get()
    if getattr(snap, "exists", False) is not True:
        return None
    data = snap.to_dict()
    if (
        not isinstance(data, dict)
        or data.get("record_type") != "calibration_reference"
        or data.get("device_id") != device_id
    ):
        return None
    run_id = data.get("sequence_run_id")
    return run_id if isinstance(run_id, str) and run_id else None


def save_calibration_adjustment(
    fs,
    device_id,
    run_id,
    *,
    pulse_centers_s=None,
    pulse_feet_s=None,
    excluded_zone_indices=None,
    window_duration_s=None,
    smoothing_window=15,
    detection_mode="auto",
    reference_line_id=None,
    set_as_reference=True,
    expected_updated_at_ms=None,
    expected_reference_run_id=None,
    updated_by=None,
    confirm_overwrite_oldest=False,
):
    """Persist calibration temporal adjustments and optionally set as quantification reference."""
    if fs is None:
        raise RuntimeError("Firestore is unavailable; check the portal credentials")
    sanitized = sanitize_adjustment_payload(
        {
            "pulse_centers_s": pulse_centers_s,
            "pulse_feet_s": pulse_feet_s,
            "excluded_zone_indices": excluded_zone_indices,
            "window_duration_s": window_duration_s,
            "smoothing_window": smoothing_window,
            "detection_mode": detection_mode,
            "reference_line_id": reference_line_id,
        }
    )
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    now_iso = now.isoformat().replace("+00:00", "Z")

    if fs_schema.is_v2_client(fs):
        canonical_id = fs_schema.resolve_device_id(fs, device_id)
        seq_ref = fs_schema.sequences_collection(fs, canonical_id).document(
            adjustment_doc_id(run_id)
        )
        dev_ref = fs_schema.device_ref(fs, canonical_id)
        old_seq = seq_ref.get()
        old_dev = dev_ref.get()
        old_seq_dict = old_seq.to_dict() if old_seq.exists else {}
        old_adj = (old_seq_dict or {}).get("adjustments")
        old_versions_raw = (old_seq_dict or {}).get("adjustment_versions")
        existing_versions = (
            [dict(v) for v in old_versions_raw if isinstance(v, dict)]
            if isinstance(old_versions_raw, list) and old_versions_raw
            else ([dict(old_adj)] if isinstance(old_adj, dict) else [])
        )
        old_ref_data = (
            (old_dev.to_dict() or {}).get("active_calibration_reference")
            if old_dev.exists
            else None
        )
        if (old_adj or {}).get("updated_at_ms") != expected_updated_at_ms:
            raise RuntimeError(
                "Calibration was changed by another administrator; reload before saving."
            )
        if (
            set_as_reference
            and (old_ref_data or {}).get("sequence_run_id") != expected_reference_run_id
        ):
            raise RuntimeError("The shared reference changed; reload before saving.")
        if len(existing_versions) >= MAX_ADJUSTMENT_VERSIONS and not confirm_overwrite_oldest:
            raise RuntimeError(
                "Maximum 2 modified versions per calibration. Confirm to save and delete "
                "the 1st modification (the original remains untouched); reload if needed."
            )
        next_version_num = len(existing_versions) + 1
        v2_adj = {
            **sanitized,
            "version_id": f"v{next_version_num}",
            "updated_at_ms": now_ms,
            "updated_at": now_iso,
            "updated_by": updated_by,
        }
        updated_versions = (existing_versions + [v2_adj])[-MAX_ADJUSTMENT_VERSIONS:]
        batch = fs.batch()
        if old_seq.exists:
            batch.update(
                seq_ref,
                {"adjustments": v2_adj, "adjustment_versions": updated_versions},
            )
        else:
            batch.set(
                seq_ref,
                {"adjustments": v2_adj, "adjustment_versions": updated_versions},
                merge=True,
            )
        if set_as_reference:
            batch.set(
                dev_ref,
                {
                    "active_calibration_reference": {
                        "sequence_run_id": run_id,
                        "sequence_doc_id": adjustment_doc_id(run_id),
                        "updated_at_ms": now_ms,
                        "updated_at": now_iso,
                        "updated_by": updated_by,
                    }
                },
                merge=True,
            )
        batch.commit()
        invalidate_pulse_summaries(fs, device_id, run_id)
        return {**v2_adj, "versions": updated_versions}

    adj_doc = {
        "record_type": "calibration_adjustment",
        "device_id": device_id,
        "sequence_run_id": run_id,
        **sanitized,
        "updated_at_ms": now_ms,
        "updated_at": now_iso,
        "updated_by": updated_by,
    }
    adjustment_ref = fs.collection(ADJUSTMENTS_COLLECTION).document(adjustment_doc_id(run_id))
    reference_ref = fs.collection(REFERENCES_COLLECTION).document(reference_doc_id(device_id))
    old_adjustment = adjustment_ref.get()
    old_reference = reference_ref.get()
    old_data = old_adjustment.to_dict() if old_adjustment.exists else None
    old_ref_data = old_reference.to_dict() if old_reference.exists else None
    if (old_data or {}).get("updated_at_ms") != expected_updated_at_ms:
        raise RuntimeError(
            "Calibration was changed by another administrator; reload before saving."
        )
    if (
        set_as_reference
        and (old_ref_data or {}).get("sequence_run_id") != expected_reference_run_id
    ):
        raise RuntimeError("The shared reference changed; reload before saving.")
    batch = fs.batch()
    if old_adjustment.exists:
        batch.update(
            adjustment_ref,
            adj_doc,
            option=fs.write_option(last_update_time=old_adjustment.update_time),
        )
    else:
        batch.create(adjustment_ref, adj_doc)
    if set_as_reference:
        ref_doc = {
            "record_type": "calibration_reference",
            "device_id": device_id,
            "sequence_run_id": run_id,
            "updated_at_ms": now_ms,
            "updated_at": now_iso,
            "updated_by": updated_by,
        }
        if old_reference.exists:
            batch.update(
                reference_ref,
                ref_doc,
                option=fs.write_option(last_update_time=old_reference.update_time),
            )
        else:
            batch.create(reference_ref, ref_doc)
    batch.commit()
    invalidate_pulse_summaries(fs, device_id, run_id)

    return {
        **sanitized,
        "updated_at_ms": now_ms,
        "updated_at": now_iso,
        "updated_by": updated_by,
    }


def build_pulse_summary_points(zones):
    """Extract minimal discrete pulse points {label: {v, t, s?}} from calibration zones."""
    points = {}
    if not isinstance(zones, list):
        return points
    for idx, zone in enumerate(zones):
        if not isinstance(zone, dict) or zone.get("type") != "sample":
            continue
        area = zone.get("area")
        if isinstance(area, bool) or not isinstance(area, (int, float)) or not math.isfinite(area):
            continue
        center_s = zone.get("center_s")
        if (
            isinstance(center_s, bool)
            or not isinstance(center_s, (int, float))
            or not math.isfinite(center_s)
        ):
            left = zone.get("core_start_s")
            right = zone.get("core_end_s")
            if (
                isinstance(left, (int, float))
                and isinstance(right, (int, float))
                and math.isfinite(left)
                and math.isfinite(right)
            ):
                center_s = (float(left) + float(right)) / 2.0
            else:
                continue
        lvl = zone.get("level_index")
        rep = zone.get("repetition_index")
        if isinstance(lvl, int) and isinstance(rep, int) and lvl > 0 and rep > 0:
            label = f"L{lvl}-R{rep}"
        else:
            label = f"P{idx + 1}"
        if label in points:
            label = f"{label}_{idx + 1}"
        entry = {"v": round(float(area), 4), "t": round(float(center_s), 3)}
        if zone.get("excluded"):
            entry["s"] = "excluded"
        elif zone.get("center_overridden") or zone.get("feet_overridden"):
            entry["s"] = "modified"
        points[label] = entry
    return points


def build_wls_summary(enriched_reg, window_duration_s=None):
    """Extract the 5 minimal WLS coefficients + window_s needed for exact projection."""
    if not isinstance(enriched_reg, dict):
        return None
    keys = ("slope", "intercept", "slope_err", "intercept_err", "cov_slope_intercept")
    wls = {}
    for k in keys:
        val = enriched_reg.get(k)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            return None
        wls[k] = float(val)
    if (
        isinstance(window_duration_s, (int, float))
        and not isinstance(window_duration_s, bool)
        and math.isfinite(window_duration_s)
        and window_duration_s > 0
    ):
        wls["window_s"] = round(float(window_duration_s), 4)
    return wls


def build_sample_pulse_points(pulses):
    """Extract minimal sample pulse points {P1: {v, t, d?}} for fast WLS re-projection."""
    points = {}
    if not isinstance(pulses, list):
        return points
    for idx, p in enumerate(pulses):
        if not isinstance(p, dict):
            continue
        area = p.get("area")
        if isinstance(area, bool) or not isinstance(area, (int, float)) or not math.isfinite(area):
            continue
        center_s = p.get("center_s")
        if (
            isinstance(center_s, bool)
            or not isinstance(center_s, (int, float))
            or not math.isfinite(center_s)
        ):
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
        label = f"P{p.get('pulse_index', idx + 1)}"
        entry = {"v": round(float(area), 4), "t": round(float(center_s), 3)}
        fdil = p.get("dilution_factor")
        if (
            isinstance(fdil, (int, float))
            and not isinstance(fdil, bool)
            and math.isfinite(fdil)
            and fdil > 0
        ):
            entry["d"] = round(float(fdil), 6)
        points[label] = entry
    return points


def _legacy_pulse_summary_doc_id(run_id, line_id):
    return hashlib.sha256(f"{run_id}:{line_id}".encode()).hexdigest()


def load_pulse_summary(fs, device_id, run_id, line_id):
    """Load minimal saved pulse summary for one calibration or sample sequence and spectral line."""
    if fs is None or not device_id or not run_id or not line_id:
        return None
    if fs_schema.is_v2_client(fs):
        canonical_id = fs_schema.resolve_device_id(fs, device_id)
        ref = fs_schema.pulse_summaries_collection(fs, canonical_id, run_id).document(str(line_id))
    else:
        ref = fs.collection(PULSE_SUMMARIES_COLLECTION).document(
            _legacy_pulse_summary_doc_id(run_id, line_id)
        )
    if not hasattr(ref, "get"):
        return None
    snap = ref.get()
    if getattr(snap, "exists", False) is not True:
        return None
    data = snap.to_dict() or {}
    if data.get("sequence_id") != run_id or not isinstance(data.get("points"), dict):
        return None
    out = {"sequence_id": run_id, "points": data["points"]}
    if isinstance(data.get("wls"), dict):
        out["wls"] = data["wls"]
    if isinstance(data.get("window_s"), (int, float)) and math.isfinite(data["window_s"]):
        out["window_s"] = float(data["window_s"])
    return out


def load_pulse_summaries_batch(fs, device_id, run_ids, line_id):
    """Load saved pulse summaries for multiple runs in a single Firestore get_all RPC."""
    if fs is None or not device_id or not run_ids or not line_id:
        return {}
    unique_ids = list(dict.fromkeys(r for r in run_ids if isinstance(r, str) and r))
    if not unique_ids:
        return {}
    if not hasattr(fs, "get_all"):
        return {rid: load_pulse_summary(fs, device_id, rid, line_id) for rid in unique_ids}
    use_v2 = fs_schema.is_v2_client(fs)
    canonical_id = fs_schema.resolve_device_id(fs, device_id) if use_v2 else device_id
    refs = [
        (
            fs_schema.pulse_summaries_collection(fs, canonical_id, rid).document(str(line_id))
            if use_v2
            else fs.collection(PULSE_SUMMARIES_COLLECTION).document(
                _legacy_pulse_summary_doc_id(rid, line_id)
            )
        )
        for rid in unique_ids
    ]
    results = {}
    for rid, snap in zip(unique_ids, fs.get_all(refs), strict=False):
        if getattr(snap, "exists", False) is not True:
            results[rid] = None
            continue
        data = snap.to_dict() or {}
        if data.get("sequence_id") != rid or not isinstance(data.get("points"), dict):
            results[rid] = None
            continue
        out = {"sequence_id": rid, "points": data["points"]}
        if isinstance(data.get("wls"), dict):
            out["wls"] = data["wls"]
        if isinstance(data.get("window_s"), (int, float)) and math.isfinite(data["window_s"]):
            out["window_s"] = float(data["window_s"])
        results[rid] = out
    return results


def save_pulse_summary(fs, device_id, run_id, line_id, points, *, wls=None, window_s=None):
    """Persist minimal pulse summary {sequence_id, points, (wls?), (window_s?)}."""
    if fs is None or not device_id or not run_id or not line_id or not isinstance(points, dict):
        return None
    doc = {"sequence_id": run_id, "points": points}
    if isinstance(wls, dict) and wls:
        doc["wls"] = wls
    if (
        isinstance(window_s, (int, float))
        and not isinstance(window_s, bool)
        and math.isfinite(window_s)
        and window_s > 0
    ):
        doc["window_s"] = round(float(window_s), 4)
    if fs_schema.is_v2_client(fs):
        canonical_id = fs_schema.resolve_device_id(fs, device_id)
        ref = fs_schema.pulse_summaries_collection(fs, canonical_id, run_id).document(str(line_id))
    else:
        ref = fs.collection(PULSE_SUMMARIES_COLLECTION).document(
            _legacy_pulse_summary_doc_id(run_id, line_id)
        )
    if hasattr(ref, "set"):
        ref.set(doc)
    return doc


def invalidate_pulse_summaries(fs, device_id, run_id):
    """Delete cached pulse summaries for a calibration run after its adjustments change."""
    if fs is None or not device_id or not run_id:
        return
    try:
        if fs_schema.is_v2_client(fs):
            canonical_id = fs_schema.resolve_device_id(fs, device_id)
            col = fs_schema.pulse_summaries_collection(fs, canonical_id, run_id)
            for snap in col.stream():
                snap.reference.delete()
    except Exception:
        return
