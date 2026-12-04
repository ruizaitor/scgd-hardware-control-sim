"""Simulated Firestore device configuration store (hardware & GCP-free demo)."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Mapping

from gelp.cloud._sim_store import get_sim_store, SimulatedFirestoreClient
from .sequence_run import parse_sequence_run_id

COLLECTION_NAME = "device_configuration"
CHANNEL_IDS = ("1", "2", "3", "4")
CONFIGURATION_FIELDS = (
    "device_id",
    "sequence_run_id",
    "position",
    "multiple_valve_position",
    "flow",
    "line",
    "integration_time_ms",
    "scans_avg",
    "smooth",
    "xtiming",
    "dark_correction",
    "spectrometer",
    "repetitions",
    "metadata",
)


def _number(value, field_name):
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be numeric") from exc


def _integer(value, field_name):
    number = _number(value, field_name)
    integer = int(number)
    if number != integer:
        raise ValueError(f"{field_name} must be an integer")
    return integer


def normalize_position(position: Mapping) -> dict:
    """Return an XYZ position rounded to three decimals."""
    if not isinstance(position, Mapping):
        raise ValueError("position must be a mapping with x, y and z")
    normalized = {}
    for axis in ("x", "y", "z"):
        value = position.get(axis, position.get(axis.upper()))
        if value is None:
            raise ValueError(f"position.{axis} is required")
        normalized[axis] = round(_number(value, f"position.{axis}"), 3)
    return normalized


def normalize_lines(line: Mapping) -> dict:
    """Return the active state of all four pump lines."""
    if not isinstance(line, Mapping):
        raise ValueError("line must be a mapping of pump channels")
    return {
        channel: bool(line.get(channel, line.get(int(channel), False)))
        for channel in CHANNEL_IDS
    }


def normalize_flows(flow: Mapping, line: Mapping) -> dict:
    """Return mL/min for all lines, forcing inactive lines to zero."""
    if not isinstance(flow, Mapping):
        raise ValueError("flow must be a mapping of pump channels")
    normalized_lines = normalize_lines(line)
    normalized = {}
    for channel in CHANNEL_IDS:
        value = flow.get(channel, flow.get(int(channel), 0.0))
        rate = _number(value, f"flow.{channel}")
        if rate < 0:
            raise ValueError(f"flow.{channel} cannot be negative")
        normalized[channel] = float(rate) if normalized_lines[channel] else 0.0
    return normalized


def normalize_multiple_valve_position(position):
    """Keep only a confirmed port number; unknown positions stay unknown."""
    if position is None:
        return None
    port = _integer(position, "multiple_valve_position")
    if not 1 <= port <= 6:
        raise ValueError("multiple_valve_position must be from 1 to 6")
    return port


def build_device_configuration(
    *,
    device_id,
    position,
    flow,
    line,
    integration_time,
    smooth,
    xtiming,
    wavelength,
    scans_avg=1,
    dark_correction=False,
    repetitions=1,
    timestamp_ms=None,
    multiple_valve_position=None,
    sequence_run_id=None,
    metadata=None,
) -> dict:
    """Build the canonical payload for one shared configuration."""
    device_id = str(device_id).strip()
    if not device_id:
        raise ValueError("device_id is required")
    if "/" in device_id:
        raise ValueError("device_id cannot contain '/' because it is used in the document ID")

    normalized_lines = normalize_lines(line)
    timestamp = (
        int(time.time_ns() // 1_000_000)
        if timestamp_ms is None
        else _integer(timestamp_ms, "timestamp")
    )
    normalized_repetitions = _integer(repetitions, "repetitions")
    if normalized_repetitions < 1:
        raise ValueError("repetitions must be at least 1")
    run_fields = {}
    if sequence_run_id is not None:
        if parse_sequence_run_id(sequence_run_id)["device_id"] != device_id:
            raise ValueError("sequence_run_id belongs to another device")
        run_fields["sequence_run_id"] = sequence_run_id
    normalized_metadata = {}
    if metadata not in (None, {}):
        if not isinstance(metadata, Mapping):
            raise ValueError("metadata must be a mapping")
        try:
            normalized_metadata = json.loads(
                json.dumps(metadata, allow_nan=False, sort_keys=True)
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("metadata must be JSON serializable") from exc
    return {
        **run_fields,
        "device_id": device_id,
        "timestamp": timestamp,
        "position": normalize_position(position),
        "multiple_valve_position": normalize_multiple_valve_position(multiple_valve_position),
        "flow": normalize_flows(flow, normalized_lines),
        "line": normalized_lines,
        "integration_time_ms": _integer(integration_time, "integration_time_ms"),
        "scans_avg": _integer(scans_avg, "scans_avg"),
        "smooth": _integer(smooth, "smooth"),
        "xtiming": _integer(xtiming, "xtiming"),
        "dark_correction": bool(dark_correction),
        "spectrometer": str(wavelength).strip(),
        "repetitions": normalized_repetitions,
        **({"metadata": normalized_metadata} if normalized_metadata else {}),
    }


def build_configuration_from_state(
    *,
    device_id,
    peripheral_state,
    integration_time,
    smooth,
    xtiming,
    wavelength,
    scans_avg=1,
    dark_correction=False,
    repetitions=1,
    active_pump_flows=None,
    multiple_valve_position=None,
    sequence_run_id=None,
    metadata=None,
) -> dict:
    """Build a configuration from the UI state or an explicit pump snapshot."""
    positioning = peripheral_state.get("positioning", {}).get("axes", {})
    if multiple_valve_position is None:
        mpv_state = peripheral_state.get("multiple_position_valve", {})
        if mpv_state.get("position_confirmed"):
            multiple_valve_position = mpv_state.get("last_position")

    if active_pump_flows is None:
        pump_channels = peripheral_state.get("peristaltic_pump", {}).get("channels", {})
        lines = {}
        flows = {}
        for channel in CHANNEL_IDS:
            channel_state = pump_channels.get(channel, pump_channels.get(int(channel), {}))
            running = bool(channel_state.get("running", False))
            lines[channel] = running
            flows[channel] = channel_state.get("flow", 0.0) if running else 0.0
    else:
        lines = {
            channel: channel in active_pump_flows or int(channel) in active_pump_flows
            for channel in CHANNEL_IDS
        }
        flows = {
            channel: active_pump_flows.get(channel, active_pump_flows.get(int(channel), 0.0))
            for channel in CHANNEL_IDS
        }

    return build_device_configuration(
        device_id=device_id,
        position={axis: positioning.get(axis.upper(), 0.0) for axis in ("x", "y", "z")},
        flow=flows,
        line=lines,
        integration_time=integration_time,
        scans_avg=scans_avg,
        smooth=smooth,
        xtiming=xtiming,
        dark_correction=dark_correction,
        wavelength=wavelength,
        repetitions=repetitions,
        multiple_valve_position=multiple_valve_position,
        sequence_run_id=sequence_run_id,
        metadata=metadata,
    )


def configuration_signature(configuration: Mapping) -> tuple:
    """Return a stable, timestamp-free signature suitable for local caching."""
    canonical = build_device_configuration(
        device_id=configuration.get("device_id"),
        sequence_run_id=configuration.get("sequence_run_id"),
        timestamp_ms=configuration.get("timestamp", 0),
        position=configuration.get("position"),
        multiple_valve_position=configuration.get("multiple_valve_position"),
        flow=configuration.get("flow"),
        line=configuration.get("line"),
        integration_time=configuration.get(
            "integration_time_ms", configuration.get("integration_time")
        ),
        scans_avg=configuration.get("scans_avg", 1),
        smooth=configuration.get("smooth"),
        xtiming=configuration.get("xtiming"),
        dark_correction=configuration.get("dark_correction", False),
        wavelength=configuration.get("spectrometer", configuration.get("wavelength")),
        repetitions=configuration.get("repetitions", 1),
        metadata=configuration.get("metadata"),
    )
    return (
        canonical["device_id"],
        canonical.get("sequence_run_id"),
        tuple(canonical["position"][axis] for axis in ("x", "y", "z")),
        canonical["multiple_valve_position"],
        tuple(canonical["flow"][channel] for channel in CHANNEL_IDS),
        tuple(canonical["line"][channel] for channel in CHANNEL_IDS),
        canonical["integration_time_ms"],
        canonical["scans_avg"],
        canonical["smooth"],
        canonical["xtiming"],
        canonical["dark_correction"],
        canonical["spectrometer"],
        canonical["repetitions"],
        json.dumps(canonical.get("metadata", {}), allow_nan=False, sort_keys=True),
    )


def _configuration_matches(stored: Mapping, requested: Mapping) -> bool:
    try:
        return configuration_signature(stored) == configuration_signature(requested)
    except (TypeError, ValueError):
        return False


def get_firestore_client(credentials_path=None):
    """Return a local simulated Firestore client."""
    return SimulatedFirestoreClient(get_sim_store())


def ensure_device_configuration(configuration: Mapping, client=None) -> tuple[str, bool]:
    """Return ``(document_id, created)`` in the local simulated Firestore store."""
    payload = build_device_configuration(
        device_id=configuration.get("device_id"),
        sequence_run_id=configuration.get("sequence_run_id"),
        timestamp_ms=configuration.get("timestamp"),
        position=configuration.get("position"),
        multiple_valve_position=configuration.get("multiple_valve_position"),
        flow=configuration.get("flow"),
        line=configuration.get("line"),
        integration_time=configuration.get(
            "integration_time_ms", configuration.get("integration_time")
        ),
        scans_avg=configuration.get("scans_avg", 1),
        smooth=configuration.get("smooth"),
        xtiming=configuration.get("xtiming"),
        dark_correction=configuration.get("dark_correction", False),
        wavelength=configuration.get("spectrometer", configuration.get("wavelength")),
        repetitions=configuration.get("repetitions", 1),
        metadata=configuration.get("metadata"),
    )
    firestore_client = client or get_firestore_client()
    collection = firestore_client.collection(COLLECTION_NAME)

    run_id = payload.get("sequence_run_id")
    query_field = "sequence_run_id" if run_id else "device_id"
    query_value = run_id or payload["device_id"]
    matches = []
    for snapshot in collection.where(query_field, "==", query_value).stream():
        stored = snapshot.to_dict() or {}
        if _configuration_matches(stored, payload):
            matches.append((int(stored.get("timestamp", 0)), snapshot.id))
    if matches:
        return min(matches)[1], False

    signature = json.dumps(configuration_signature(payload), ensure_ascii=True)
    digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]
    document_id = f"sim-cfg-{digest}"
    collection.document(document_id).set(payload)
    return document_id, True


def ensure_device_configuration_with_retry(
    configuration: Mapping,
    client=None,
    *,
    retry_delay_seconds=1.0,
    logger=None,
) -> tuple[str, bool]:
    """Simulate storing device configuration cleanly with retry fallback."""
    try:
        return ensure_device_configuration(configuration, client)
    except Exception as first_error:
        if logger is not None:
            logger(
                "-> Simulated Firestore device configuration attempt 1 failed; "
                f"retry queued: {first_error}"
            )
        if retry_delay_seconds > 0:
            time.sleep(min(0.05, float(retry_delay_seconds)))
        return ensure_device_configuration(configuration, client)
