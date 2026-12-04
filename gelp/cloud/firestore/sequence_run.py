"""A single, sortable execution identifier shared by Schedule and Sample Test."""

import re
import time
import uuid
from urllib.parse import quote, unquote


def _component(value):
    value = str(value).strip() if value is not None else ""
    if not value:
        raise ValueError("device and sequence names must not be empty")
    return quote(value, safe="")


def _timestamp(value):
    text = str(value)
    if not re.fullmatch(r"[1-9][0-9]{12}", text):
        raise ValueError("execution start must be a 13-digit epoch millisecond timestamp")
    return text


def create_sequence_run_id(device_id, sequence_name, started_at_ms=None):
    started_at_ms = time.time_ns() // 1_000_000 if started_at_ms is None else started_at_ms
    return "|".join((
        _component(device_id), _component(sequence_name),
        _timestamp(started_at_ms), uuid.uuid4().hex,
    ))


def parse_sequence_run_id(value):
    """Decode metadata for the portal; these fields are not stored separately."""
    if not isinstance(value, str) or len(value.split("|")) != 4:
        raise ValueError("invalid sequence_run_id")
    device, name, timestamp, suffix = value.split("|")
    if not re.fullmatch(r"[0-9a-f]{32}", suffix):
        raise ValueError("invalid sequence_run_id suffix")
    decoded_device, decoded_name = unquote(device), unquote(name)
    if _component(decoded_device) != device or _component(decoded_name) != name:
        raise ValueError("sequence_run_id components must use canonical URL encoding")
    return {
        "device_id": decoded_device,
        "sequence_name": decoded_name,
        "sequence_started_at": int(_timestamp(timestamp)),
    }


def sequence_run_bounds(device_id, sequence_name, start_ms, end_ms):
    """Return lexicographic bounds for a [start, end) Firestore range query."""
    start, end = _timestamp(start_ms), _timestamp(end_ms)
    if start >= end:
        raise ValueError("end must be later than start")
    prefix = f"{_component(device_id)}|{_component(sequence_name)}|"
    return prefix + start + "|", prefix + end + "|"
