"""Simulated optimal positions store (replaces cloud Firestore lookup)."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import math
import os

from gelp.cloud.firestore.sequence_run import parse_sequence_run_id
from gelp.workflows.schedule_recovery import checked_position

COLLECTION_NAME = os.environ.get("FIRESTORE_COLLECTION", "device_configuration")
FIELD_NAME = "optimal_positions"


def _device_id(value) -> str:
    result = str(value or "").strip()
    if not result:
        raise ValueError("device_id is required")
    return result


def _element(value) -> str:
    result = str(value or "").strip()
    if not result:
        raise ValueError("element is required")
    return result


def _portal_document_id(device_id):
    digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
    return f"optimal_positions_{digest}"


def _portal_entry(entry, device_id):
    if not isinstance(entry, Mapping):
        return None
    run_id = entry.get("sequence_run_id")
    try:
        run = parse_sequence_run_id(run_id)
        if run["device_id"] != device_id or run["sequence_name"] != "XY_SCAN":
            return None
        raw_position = entry.get("position")
        if not isinstance(raw_position, Mapping):
            return None
        position = checked_position(
            {
                axis: raw_position.get(axis, raw_position.get(axis.lower()))
                for axis in ("X", "Y", "Z")
            }
        )
    except (TypeError, ValueError):
        return None

    normalized = {
        "position": {axis.lower(): position[axis] for axis in ("X", "Y", "Z")},
        "optimized_at_ms": run["sequence_started_at"],
        "sequence_run_id": run_id,
        "source_sequence_run_id": run_id,
    }
    if "date" in entry:
        normalized["date"] = str(entry["date"])
    try:
        snr = float(entry["snr"])
        if math.isfinite(snr):
            normalized["snr"] = snr
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return normalized


def get_latest_optimal_position(device_id, element, client=None) -> dict:
    """Return the latest simulated optimal XYZ position for one device and element."""
    device = _device_id(device_id)
    symbol = _element(element)
    if client is None:
        from gelp.cloud.firestore.device_configuration import get_firestore_client

        client = get_firestore_client()

    snapshot = client.collection(COLLECTION_NAME).document(_portal_document_id(device)).get()
    if not getattr(snapshot, "exists", False):
        raise LookupError(f"No optimal positions are stored for device {device}")
    payload = snapshot.to_dict() or {}
    if payload.get("device_id") != device:
        raise ValueError("Optimal-position document belongs to another device")
    if payload.get("record_type") != "optimal_positions":
        raise ValueError("Simulated record is not an optimal-position document")
    histories = payload.get(FIELD_NAME)
    values = histories.get(symbol) if isinstance(histories, Mapping) else None
    if not isinstance(values, list):
        raise LookupError(f"No optimized position is stored for element {symbol}")

    candidates = [
        (candidate, index, value)
        for index, value in enumerate(values)
        if (candidate := _portal_entry(value, device)) is not None
    ]
    if not candidates:
        raise LookupError(f"No valid XY_SCAN position is stored for element {symbol}")
    newest, _, selected_entry = max(
        candidates,
        key=lambda item: (item[0]["optimized_at_ms"], item[1]),
    )
    if selected_entry.get("stale", False) is not False:
        raise LookupError(
            f"The latest XY_SCAN position for element {symbol} is stale; "
            "recalculate and save the optimal position"
        )
    return newest
