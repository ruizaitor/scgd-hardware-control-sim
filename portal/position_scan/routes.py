"""HTTP routes and request cache for spatial SNR scans."""

import hashlib
import math
import os
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from flask import Blueprint, current_app, jsonify, request, session
from google.cloud import firestore

from portal.auth import admin_required, csrf_required
from portal.cloud import firestore_schema as fs_schema
from portal.cloud.cache import TTLCache
from portal.measurements.elements import (
    ELEMENT_INTEGRATION_RANGES_NM,
    SPECTRAL_LINES,
    resolve_spectral_line,
)
from portal.measurements.months import selected_month_ranges
from portal.position_scan.acquisitions import _run_start, load_scan
from portal.position_scan.analysis import (
    build_area_review,
    build_fine_xy_scan_blocks,
    build_inventory,
    calculate_scan,
    combine_general_snr,
)
from portal.position_scan.registry import get_scan, list_scans

bp = Blueprint(
    "position_scan",
    __name__,
    static_folder="static",
    static_url_path="/static/position_scan",
)

GENERAL_OPTION = "General"


class _IneligibleScanError(Exception):
    def __init__(self, issues):
        super().__init__(
            "No eligible sample and blank acquisitions with known XYZ coordinates are available."
        )
        self.issues = issues


def init_app(app, *, bigquery_client, firestore_client, table_id, time_window, collection):
    app.extensions["position_scan"] = {
        "bigquery_client": bigquery_client,
        "firestore_client": firestore_client,
        "table_id": table_id,
        "time_window": time_window,
        "collection": collection,
    }
    app.register_blueprint(bp)


def _deps():
    return current_app.extensions["position_scan"]


_scan_cache = {}
_SCAN_CACHE_MAX_BYTES = 32 * 1024 * 1024
_INVENTORY_CACHE = TTLCache(ttl_seconds=30.0, max_entries=64)


def _scan_bytes(scan):
    return sum(
        getattr(measurement.get("spectrum"), "nbytes", 0)
        for measurement in scan.get("measurements", [])
    )


def _scan_identity(values):
    device_id = values.get("device_id")
    run_id = values.get("sequence_run_id")
    if not isinstance(device_id, str) or not device_id.strip():
        raise ValueError("device_id is required")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("sequence_run_id is required")
    return device_id.strip(), run_id.strip()


def _scan_element(values):
    element = values.get("element")
    if element == GENERAL_OPTION:
        return element
    try:
        resolve_spectral_line(element)
    except KeyError as exc:
        raise ValueError("Unknown element") from exc
    return element


def _load_requested_scan(values):
    device_id, run_id = _scan_identity(values)
    element = _scan_element(values)
    if element == GENERAL_OPTION:
        element = next(iter(ELEMENT_INTEGRATION_RANGES_NM))
    _, line = resolve_spectral_line(element)
    limits = {
        "wavelength_min": float(line["wavelength_min"]),
        "wavelength_max": float(line["wavelength_max"]),
    }
    client = _deps()["bigquery_client"]()
    if client is None:
        raise RuntimeError("BigQuery is unavailable; check the portal credentials")
    firestore_client = _deps()["firestore_client"]()
    record = get_scan(firestore_client, device_id, run_id)
    scan = load_scan(
        firestore_client,
        client,
        _deps()["collection"],
        _deps()["table_id"](client),
        device_id,
        run_id,
        limits["wavelength_min"],
        limits["wavelength_max"],
        configuration_ids=record["configuration_ids"],
        verified_acquisitions=record["verified_acquisitions"],
        use_manifest_join=(record.get("manifest_location") == "bigquery"),
        acquisition_count=record.get("acquisition_count"),
    )
    scan["registry_version"] = record["registry_version"]
    return scan


def _get_or_load_scan(values, refresh=False):
    key = (*_scan_identity(values), _scan_element(values))
    if not refresh and key in _scan_cache:
        cached = _scan_cache[key]
        try:
            record = get_scan(_deps()["firestore_client"](), key[0], key[1])
            if record["registry_version"] != cached["registry_version"]:
                raise LookupError("The sequence registry changed; reload the execution")
        except Exception:
            _scan_cache.pop(key, None)
            raise
        return cached
    scan = _load_requested_scan(values)
    size = _scan_bytes(scan)
    _scan_cache.pop(key, None)
    if size <= _SCAN_CACHE_MAX_BYTES:
        while _scan_cache and (
            len(_scan_cache) >= 8
            or sum(_scan_bytes(item) for item in _scan_cache.values()) + size
            > _SCAN_CACHE_MAX_BYTES
        ):
            _scan_cache.pop(next(iter(_scan_cache)))
        _scan_cache[key] = scan
    return scan


def _scan_error(exc):
    if isinstance(exc, _IneligibleScanError):
        return jsonify({"error": str(exc), "issues": exc.issues}), 422
    if isinstance(exc, ValueError):
        return jsonify({"error": str(exc)}), 400
    if isinstance(exc, LookupError):
        return jsonify({"error": str(exc)}), 404
    current_app.logger.warning("Position scan failed: %s", exc)
    return jsonify({"error": f"Position scan data unavailable: {exc}"}), 503


def _calculate_requested_scan(values):
    _scan_identity(values)
    element = _scan_element(values)
    excluded_configurations = values.get("excluded_configurations") or []
    if not isinstance(excluded_configurations, list) or not all(
        isinstance(value, str) for value in excluded_configurations
    ):
        raise ValueError("Invalid manual review decisions")
    scan = _get_or_load_scan(values, refresh=False)
    inventory = build_inventory(scan, excluded_configurations)
    if not inventory["can_calculate"]:
        raise _IneligibleScanError(inventory.get("issues", []))
    if element == GENERAL_OPTION:
        limits = ELEMENT_INTEGRATION_RANGES_NM
    else:
        _, line = resolve_spectral_line(element)
        limits = {
            "wavelength_min": float(line["wavelength_min"]),
            "wavelength_max": float(line["wavelength_max"]),
        }
    threshold = float(os.environ.get("SNR_NEGATIVE_AREA_WARNING_THRESHOLD", "250"))
    if not math.isfinite(threshold) or threshold <= 0:
        raise RuntimeError("SNR_NEGATIVE_AREA_WARNING_THRESHOLD must be positive and finite")
    if element == GENERAL_OPTION:
        results = {}
        for index, (name, bounds) in enumerate(ELEMENT_INTEGRATION_RANGES_NM.items()):
            element_scan = scan if index == 0 else _get_or_load_scan({**values, "element": name})
            if element_scan["registry_version"] != scan["registry_version"]:
                raise LookupError("The sequence registry changed; reload the execution")
            results[name] = calculate_scan(
                element_scan,
                bounds["wavelength_min"],
                bounds["wavelength_max"],
                negative_area_warning_threshold=threshold,
                excluded_configurations=excluded_configurations,
            )
        result = combine_general_snr(results)
    else:
        result = calculate_scan(
            scan,
            limits["wavelength_min"],
            limits["wavelength_max"],
            negative_area_warning_threshold=threshold,
            excluded_configurations=excluded_configurations,
        )
    device_id, run_id = _scan_identity(values)
    record = get_scan(_deps()["firestore_client"](), device_id, run_id)
    if record["registry_version"] != scan["registry_version"]:
        raise LookupError("The sequence registry changed; reload the execution")
    return scan, element, limits, threshold, result


def _optimal_position_document_id(device_id):
    digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
    return f"optimal_positions_{digest}"


def _measurement_start_label(run_id, device_id):
    started_ms = _run_start(run_id, device_id)
    started = datetime.fromtimestamp(started_ms / 1000, UTC).astimezone(ZoneInfo("Europe/Madrid"))
    tenths = started.microsecond // 100000
    return started.strftime("%d/%m/%y %H:%M:%S") + f".{tenths}"


def _save_optimal_position(
    fs_client, collection, device_id, element, run_id, entry, registry_version
):
    if fs_client is None:
        raise RuntimeError("Firestore is unavailable; check the portal credentials")
    use_v2 = fs_schema.is_v2_client(fs_client)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs_client, device_id)
        if use_v2
        else (device_id, {device_id})
    )
    document = (
        fs_schema.device_ref(fs_client, canonical_id)
        if use_v2
        else fs_client.collection(collection).document(_optimal_position_document_id(device_id))
    )
    transaction = fs_client.transaction()

    @firestore.transactional
    def update(transaction):
        record = get_scan(fs_client, device_id, run_id, transaction=transaction)
        if record["registry_version"] != registry_version:
            raise LookupError("The sequence registry changed; recalculate the SNR map")
        snapshot = document.get(transaction=transaction)
        data = snapshot.to_dict() or {} if snapshot.exists else {}
        if not use_v2 and data.get("device_id") not in (None, device_id):
            raise RuntimeError("Optimal-position document belongs to another device")
        positions = data.get("optimal_positions")
        if not isinstance(positions, dict):
            positions = {}
        history = positions.get(element)
        if not isinstance(history, list):
            history = []
        history = [
            item
            for item in history
            if isinstance(item, dict) and item.get("sequence_run_id") != run_id
        ]
        history.append(entry)
        history.sort(
            key=lambda item: _run_start(item["sequence_run_id"], device_id, allowed_devices=allowed)
        )
        positions = {**positions, element: history[-10:]}
        if use_v2:
            transaction.set(
                document,
                {"optimal_positions": positions},
                merge=True,
            )
            return
        transaction.set(
            document,
            {
                **data,
                "device_id": device_id,
                "record_type": "optimal_positions",
                "optimal_positions": positions,
            },
        )

    update(transaction)


@bp.get("/api/position-scans")
def position_scans():
    try:
        device_id = request.args.get("device_id", "").strip()
        if not device_id:
            raise ValueError("device_id is required")
        ranges = selected_month_ranges(request.args)
        scans = (
            list_scans(_deps()["firestore_client"](), device_id)
            if ranges is None
            else list_scans(_deps()["firestore_client"](), device_id, ranges)
        )
        return jsonify(
            {
                "scans": scans,
                "elements": ELEMENT_INTEGRATION_RANGES_NM,
                "spectral_lines": SPECTRAL_LINES,
            }
        )
    except Exception as exc:
        return _scan_error(exc)


@bp.get("/api/position-scans/acquisitions")
def position_scan_acquisitions():
    try:
        refresh = request.args.get("refresh", "").strip().lower() in {"1", "true", "yes"}
        scan = _get_or_load_scan(request.args, refresh=refresh)
        cache_key = (
            id(_deps()["firestore_client"]()),
            scan["device_id"],
            scan["sequence_run_id"],
            _scan_element(request.args),
            scan.get("registry_version"),
        )
        if not refresh:
            hit, cached_payload = _INVENTORY_CACHE.get(cache_key)
            if hit and cached_payload is not None:
                return jsonify(cached_payload)
        payload = {
            **build_inventory(scan),
            "device_id": scan["device_id"],
            "sequence_run_id": scan["sequence_run_id"],
        }
        _INVENTORY_CACHE.set(cache_key, payload)
        return jsonify(payload)
    except Exception as exc:
        return _scan_error(exc)


@bp.post("/api/position-scans/calculate")
def position_scan_calculate():
    try:
        values = request.get_json(silent=True)
        if not isinstance(values, dict):
            raise ValueError("A JSON object is required")
        scan, element, limits, threshold, result = _calculate_requested_scan(values)
        can_save = element == GENERAL_OPTION or bool(
            resolve_spectral_line(element)[1].get("primary")
        )
        auto_fine = None
        if element == GENERAL_OPTION and session.get("role") == "admin":
            auto_fine = _maybe_auto_save_fine_xy_sequence(
                _deps()["firestore_client"](),
                scan["device_id"],
                scan["sequence_run_id"],
                result,
                updated_by=str(session.get("username") or "portal_admin"),
                source="portal_auto_general_snr",
            )
        return jsonify(
            {
                **result,
                "device_id": scan["device_id"],
                "sequence_run_id": scan["sequence_run_id"],
                "element": element,
                "limits": limits,
                "can_save_optimal": can_save,
                "negative_area_warning_threshold": threshold,
                "registry_version": scan["registry_version"],
                **({"auto_fine_sequence": auto_fine} if auto_fine else {}),
            }
        )
    except Exception as exc:
        return _scan_error(exc)


@bp.post("/api/position-scans/save-optimal-position")
@admin_required
@csrf_required
def position_scan_save_optimal_position():
    try:
        values = request.get_json(silent=True)
        if not isinstance(values, dict):
            raise ValueError("A JSON object is required")
        requested_element = _scan_element(values)
        if requested_element != GENERAL_OPTION and not resolve_spectral_line(requested_element)[
            1
        ].get("primary"):
            raise ValueError(
                "Optimal position can only be saved for primary spectral lines or General."
            )
        scan, element, _, _, result = _calculate_requested_scan(values)
        registry_version = values.get("registry_version")
        if not isinstance(registry_version, str) or registry_version != scan["registry_version"]:
            raise LookupError("The sequence registry changed; recalculate the SNR map")
        best_positions = result.get("best_positions") or []
        best_snr = result.get("best_snr")
        if (
            not best_positions
            or not isinstance(best_snr, (int, float))
            or not math.isfinite(best_snr)
        ):
            raise LookupError("No computable optimal position is available for this scan.")
        device_id, run_id = _scan_identity(values)
        position = best_positions[0]
        entry = {
            "position": {axis: float(position[axis]) for axis in ("x", "y", "z")},
            "snr": float(best_snr),
            "date": _measurement_start_label(run_id, device_id),
            "sequence_run_id": run_id,
        }
        if element == GENERAL_OPTION:
            storage_key = GENERAL_OPTION
            best_point = next(
                p
                for p in result["points"]
                if p["blank_position"] == position and p["snr"] == best_snr
            )
            entry.update(
                {
                    "snr_by_element": best_point["snr_by_element"],
                    "limiting_elements": best_point["limiting_elements"],
                    "integration_ranges_nm": ELEMENT_INTEGRATION_RANGES_NM,
                    "criterion": "max_min_absolute_snr",
                    "policy_version": result["policy_version"],
                    "registry_version": registry_version,
                    "excluded_configurations": values.get("excluded_configurations") or [],
                }
            )
        else:
            line_id, line = resolve_spectral_line(element)
            storage_key = str(line["element"])
            entry["line_id"] = line_id
        _save_optimal_position(
            _deps()["firestore_client"](),
            _deps()["collection"],
            device_id,
            storage_key,
            run_id,
            entry,
            registry_version,
        )
        auto_fine = None
        if element == GENERAL_OPTION:
            auto_fine = _maybe_auto_save_fine_xy_sequence(
                _deps()["firestore_client"](),
                device_id,
                run_id,
                result,
                updated_by=str(session.get("username") or "portal_admin"),
                source="portal_auto_general_snr",
            )
        return jsonify(
            {
                "saved": True,
                "element": storage_key,
                **entry,
                **({"auto_fine_sequence": auto_fine} if auto_fine else {}),
            }
        )
    except Exception as exc:
        return _scan_error(exc)


@bp.post("/api/position-scans/areas")
def position_scan_areas():
    try:
        values = request.get_json(silent=True)
        if not isinstance(values, dict):
            raise ValueError("A JSON object is required")
        _scan_identity(values)
        element = _scan_element(values)
        excluded = values.get("excluded_configurations") or []
        if not isinstance(excluded, list) or not all(isinstance(v, str) for v in excluded):
            raise ValueError("Invalid manual review decisions")
        if element == GENERAL_OPTION:
            return jsonify(
                {
                    "element_reviews": {
                        name: build_area_review(
                            _get_or_load_scan({**values, "element": name}),
                            bounds["wavelength_min"],
                            bounds["wavelength_max"],
                            excluded,
                        )
                        for name, bounds in ELEMENT_INTEGRATION_RANGES_NM.items()
                    }
                }
            )
        _, limits = resolve_spectral_line(element)
        scan = _get_or_load_scan(values)
        return jsonify(
            build_area_review(
                scan, float(limits["wavelength_min"]), float(limits["wavelength_max"]), excluded
            )
        )
    except Exception as exc:
        return _scan_error(exc)


def _scan_sequence_name(run_id: str) -> str:
    parts = str(run_id or "").split("|")
    return parts[1] if len(parts) == 4 else ""


def _save_fine_xy_sequence(
    fs,
    device_id: str,
    center: dict,
    *,
    step_mm=0.25,
    grid_size=5,
    sequence_name: str = "FINE_XY_SCAN",
    updated_by: str = "portal_admin",
    source: str = "portal_fine_xy_generator",
    source_run_id: str | None = None,
) -> dict:
    blocks, summary = build_fine_xy_scan_blocks(
        center.get("x"),
        center.get("y"),
        center.get("z"),
        step_mm=step_mm,
        grid_size=grid_size,
    )
    canonical_id = fs_schema.resolve_device_id(fs, device_id)
    doc_id = hashlib.sha256(sequence_name.encode("utf-8")).hexdigest()[:24]
    now_ms = int(time.time() * 1000)
    doc_data = {
        "sequence_id": doc_id,
        "sequence_name": sequence_name,
        "device_id": canonical_id,
        "block_count": len(blocks),
        "blocks": blocks,
        "updated_at_ms": now_ms,
        "updated_by": str(updated_by or "portal_admin"),
        "source": source,
        "geometry": summary,
        **({"source_run_id": source_run_id} if source_run_id else {}),
    }
    fs_schema.saved_sequences_collection(fs, canonical_id).document(doc_id).set(
        doc_data, merge=True
    )
    return {
        "saved": True,
        "device_id": canonical_id,
        "sequence_name": sequence_name,
        "block_count": len(blocks),
        **summary,
    }


def _maybe_auto_save_fine_xy_sequence(
    fs,
    device_id: str,
    run_id: str,
    result: dict,
    *,
    updated_by: str = "portal_admin",
    source: str = "portal_auto_general_snr",
) -> dict | None:
    if fs is None or _scan_sequence_name(run_id) not in {"XYZ_SCAN", "XY_SCAN"}:
        return None
    best_positions = result.get("best_positions") or []
    best_snr = result.get("best_snr")
    if not best_positions or not isinstance(best_snr, (int, float)) or not math.isfinite(best_snr):
        return None
    try:
        return _save_fine_xy_sequence(
            fs,
            device_id,
            best_positions[0],
            sequence_name="FINE_XY_SCAN",
            updated_by=updated_by,
            source=source,
            source_run_id=run_id,
        )
    except Exception:
        current_app.logger.warning(
            "Auto-generation of FINE_XY_SCAN failed for %s", run_id, exc_info=True
        )
        return None


@bp.post("/api/position-scans/generate-fine-sequence")
@admin_required
@csrf_required
def generate_fine_xy_sequence():
    """Generate and save a 5x5 fine XY_SCAN (Geometry C) centered on optimal (x, y, z)."""
    try:
        values = request.get_json(silent=True)
        if not isinstance(values, dict):
            raise ValueError("A JSON object is required")
        device_id = str(values.get("device_id") or "").strip()
        if not device_id:
            raise ValueError("device_id is required")
        center = values.get("center")
        if not isinstance(center, dict):
            raise ValueError("center {x, y, z} is required")
        step_mm = values.get("step_mm", 0.25)
        grid_size = values.get("grid_size", 5)
        sequence_name = str(values.get("sequence_name") or "FINE_XY_SCAN").strip() or "FINE_XY_SCAN"
        if sequence_name not in {"FINE_XY_SCAN", "XY_SCAN", "XYZ_SCAN"}:
            raise ValueError("sequence_name must be FINE_XY_SCAN, XY_SCAN, or XYZ_SCAN")

        fs = _deps()["firestore_client"]()
        if fs is None:
            return jsonify({"error": "Firestore is unavailable"}), 503
        saved = _save_fine_xy_sequence(
            fs,
            device_id,
            center,
            step_mm=step_mm,
            grid_size=grid_size,
            sequence_name=sequence_name,
            updated_by=str(session.get("username") or "portal_admin"),
            source="portal_fine_xy_generator",
        )
        return jsonify(saved), 201
    except Exception as exc:
        return _scan_error(exc)
