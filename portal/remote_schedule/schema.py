"""Schema definitions and strict validation for remote schedule sequences."""

from __future__ import annotations

import json
import math
import re
from typing import Any

SCHEDULE_BLOCK_COLUMNS: list[str] = [
    "name",
    "type",
    "pump_channel",
    "flow_rate_ml_min",
    "multiple_valve_position",
    "individual_valves",
    "relative_x_mm",
    "relative_y_mm",
    "relative_z_mm",
    "spectrometer",
    "integration_time_ms",
    "scans_avg",
    "smooth",
    "xtiming",
    "repetitions",
    "duration_s",
    "dark_correction",
    "optimal_position_element",
    "chronogram_plan",
    "composition_metadata",
    "notes",
]

SCHEDULE_BLOCK_COLUMN_SET = frozenset(SCHEDULE_BLOCK_COLUMNS)

VALID_COMMAND_STATUSES = frozenset(
    {
        "queued",
        "claimed",
        "running",
        "waiting_prompt",
        "abort_requested",
        "completed",
        "aborted",
        "failed",
    }
)
TERMINAL_COMMAND_STATUSES = frozenset({"completed", "aborted", "failed"})
VALID_PROMPT_DECISIONS = frozenset({"confirm", "cancel"})

MAX_BLOCKS = 200
MAX_DEVICE_ID_LENGTH = 128
MAX_IDENTIFIER_LENGTH = 128
MAX_SEQUENCE_NAME_LENGTH = 160
MAX_INDIVIDUAL_VALVES_BYTES = 4096
MAX_STRUCTURED_FIELD_BYTES = 16384
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]+$")
_NON_FINITE_TOKENS = frozenset(
    {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}
)


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _parse_float_range(
    value: Any,
    field: str,
    *,
    min_value: float,
    max_value: float,
    block_index: int,
) -> float | None:
    if _is_empty(value):
        return None
    if isinstance(value, bool):
        raise ValueError(f"Block {block_index + 1}: '{field}' must be a number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Block {block_index + 1}: '{field}' must be a number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"Block {block_index + 1}: '{field}' must be a finite number")
    if parsed < min_value or parsed > max_value:
        raise ValueError(
            f"Block {block_index + 1}: '{field}' must be between {min_value} and {max_value}"
        )
    return parsed


def _parse_int_range(
    value: Any,
    field: str,
    *,
    min_value: int,
    max_value: int,
    block_index: int,
) -> int | None:
    if _is_empty(value):
        return None
    if isinstance(value, bool):
        raise ValueError(f"Block {block_index + 1}: '{field}' must be an integer")
    try:
        if isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                raise ValueError
            parsed = int(value)
        elif isinstance(value, str):
            as_float = float(value.strip())
            if not math.isfinite(as_float) or not as_float.is_integer():
                raise ValueError
            parsed = int(as_float)
        else:
            parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Block {block_index + 1}: '{field}' must be an integer") from exc
    if parsed < min_value or parsed > max_value:
        raise ValueError(
            f"Block {block_index + 1}: '{field}' must be between {min_value} and {max_value}"
        )
    return parsed


def _parse_optional_bool(value: Any, field: str, *, block_index: int) -> bool | None:
    if _is_empty(value):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True
        if norm in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"Block {block_index + 1}: '{field}' must be a boolean")


def _parse_optional_str(
    value: Any,
    field: str,
    *,
    max_len: int,
    block_index: int,
    default: str | None = None,
) -> str | None:
    if _is_empty(value):
        return default
    if isinstance(value, (dict, list)):
        raise ValueError(f"Block {block_index + 1}: '{field}' must be a string")
    text = str(value).strip()
    if "\x00" in text:
        raise ValueError(f"Block {block_index + 1}: '{field}' contains invalid control characters")
    if len(text) > max_len:
        raise ValueError(f"Block {block_index + 1}: '{field}' exceeds {max_len} characters")
    return text


def _validate_structured_json(
    value: Any,
    field: str,
    *,
    max_bytes: int,
    block_index: int,
) -> Any:
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError(
                f"Block {block_index + 1}: '{field}' contains invalid control characters"
            )
        if len(value.encode("utf-8")) > max_bytes:
            raise ValueError(f"Block {block_index + 1}: '{field}' exceeds {max_bytes} bytes")
        return value
    if not isinstance(value, (dict, list)):
        raise ValueError(f"Block {block_index + 1}: '{field}' must be an object, list, or string")
    try:
        serialized = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Block {block_index + 1}: '{field}' must contain valid finite JSON values"
        ) from exc
    if "\x00" in serialized:
        raise ValueError(f"Block {block_index + 1}: '{field}' contains invalid control characters")
    if len(serialized.encode("utf-8")) > max_bytes:
        raise ValueError(f"Block {block_index + 1}: '{field}' exceeds {max_bytes} bytes")
    return value


def validate_identifier(
    value: Any,
    field_name: str = "id",
    *,
    max_len: int = MAX_IDENTIFIER_LENGTH,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} is required")
    clean = value.strip()
    if not clean or clean != value:
        raise ValueError(f"{field_name} must be a non-empty string without surrounding whitespace")
    if len(clean) > max_len:
        raise ValueError(f"{field_name} exceeds {max_len} characters")
    if clean in {".", ".."} or ".." in clean or not _DEVICE_ID_RE.fullmatch(clean):
        raise ValueError(f"{field_name} contains unsupported characters")
    return clean


def validate_device_id(device_id: Any) -> str:
    return validate_identifier(device_id, "device_id", max_len=MAX_DEVICE_ID_LENGTH)


def validate_block(raw_block: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw_block, dict):
        raise ValueError(f"Block {index + 1} must be an object")

    unknown = [k for k in raw_block.keys() if k not in SCHEDULE_BLOCK_COLUMN_SET]
    if unknown:
        raise ValueError(f"Block {index + 1}: unsupported field(s): {', '.join(sorted(unknown))}")

    block: dict[str, Any] = {col: None for col in SCHEDULE_BLOCK_COLUMNS}
    block["name"] = _parse_optional_str(
        raw_block.get("name"), "name", max_len=120, block_index=index, default=f"Block {index + 1}"
    )
    block["type"] = _parse_optional_str(
        raw_block.get("type"), "type", max_len=64, block_index=index, default="measurement"
    )
    block["pump_channel"] = _parse_optional_str(
        raw_block.get("pump_channel"), "pump_channel", max_len=64, block_index=index
    )
    flow = raw_block.get("flow_rate_ml_min")
    if isinstance(flow, str) and "," in flow:
        rates = flow.split(",")
        channels = (block["pump_channel"] or "").split(",")
        if len(rates) != len(channels) or any(not rate.strip() for rate in rates):
            raise ValueError(f"Block {index + 1}: expected one flow rate per pump channel")
        for rate in rates:
            _parse_float_range(rate, "flow_rate_ml_min", min_value=0, max_value=50, block_index=index)
        block["flow_rate_ml_min"] = ",".join(rate.strip() for rate in rates)
    else:
        block["flow_rate_ml_min"] = _parse_float_range(
            flow, "flow_rate_ml_min", min_value=0, max_value=50, block_index=index
        )

    mpv = raw_block.get("multiple_valve_position")
    if not _is_empty(mpv):
        if isinstance(mpv, bool):
            raise ValueError(f"Block {index + 1}: 'multiple_valve_position' is invalid")
        try:
            mpv_int = _parse_int_range(
                mpv, "multiple_valve_position", min_value=0, max_value=24, block_index=index
            )
            block["multiple_valve_position"] = mpv_int
        except ValueError:
            if (
                isinstance(mpv, str)
                and mpv.strip().lower() not in _NON_FINITE_TOKENS
                and not mpv.strip().lstrip("+-").replace(".", "", 1).isdigit()
            ):
                block["multiple_valve_position"] = _parse_optional_str(
                    mpv, "multiple_valve_position", max_len=32, block_index=index
                )
            else:
                raise

    indiv = raw_block.get("individual_valves")
    if not _is_empty(indiv):
        block["individual_valves"] = _validate_structured_json(
            indiv,
            "individual_valves",
            max_bytes=MAX_INDIVIDUAL_VALVES_BYTES,
            block_index=index,
        )

    for axis in ("relative_x_mm", "relative_y_mm", "relative_z_mm"):
        block[axis] = _parse_float_range(
            raw_block.get(axis), axis, min_value=-500.0, max_value=500.0, block_index=index
        )

    block["spectrometer"] = _parse_optional_str(
        raw_block.get("spectrometer"), "spectrometer", max_len=64, block_index=index
    )
    block["integration_time_ms"] = _parse_float_range(
        raw_block.get("integration_time_ms"),
        "integration_time_ms",
        min_value=1.0,
        max_value=60000.0,
        block_index=index,
    )
    block["scans_avg"] = _parse_int_range(
        raw_block.get("scans_avg"), "scans_avg", min_value=1, max_value=1000, block_index=index
    )
    block["smooth"] = _parse_int_range(
        raw_block.get("smooth"), "smooth", min_value=0, max_value=100, block_index=index
    )
    block["xtiming"] = _parse_int_range(
        raw_block.get("xtiming"), "xtiming", min_value=0, max_value=100, block_index=index
    )
    block["repetitions"] = _parse_int_range(
        raw_block.get("repetitions"), "repetitions", min_value=1, max_value=1000, block_index=index
    )
    block["duration_s"] = _parse_float_range(
        raw_block.get("duration_s"),
        "duration_s",
        min_value=0.0,
        max_value=86400.0,
        block_index=index,
    )
    block["dark_correction"] = _parse_optional_bool(
        raw_block.get("dark_correction"), "dark_correction", block_index=index
    )
    block["optimal_position_element"] = _parse_optional_str(
        raw_block.get("optimal_position_element"),
        "optimal_position_element",
        max_len=64,
        block_index=index,
    )

    for structured_field in ("chronogram_plan", "composition_metadata"):
        raw_val = raw_block.get(structured_field)
        if not _is_empty(raw_val):
            block[structured_field] = _validate_structured_json(
                raw_val,
                structured_field,
                max_bytes=MAX_STRUCTURED_FIELD_BYTES,
                block_index=index,
            )

    block["notes"] = _parse_optional_str(
        raw_block.get("notes"), "notes", max_len=500, block_index=index
    )
    return block


def validate_sequence_payload(payload: Any) -> dict[str, Any]:
    """Validate and normalize a remote schedule launch payload."""
    if not isinstance(payload, dict):
        raise ValueError("Request payload must be a JSON object")

    device_id = validate_device_id(payload.get("device_id"))

    seq_name = payload.get("sequence_name")
    if not isinstance(seq_name, str) or not seq_name.strip():
        raise ValueError("sequence_name is required")
    clean_seq_name = seq_name.strip()
    if "\x00" in clean_seq_name:
        raise ValueError("sequence_name contains invalid control characters")
    if len(clean_seq_name) > MAX_SEQUENCE_NAME_LENGTH:
        raise ValueError(f"sequence_name exceeds {MAX_SEQUENCE_NAME_LENGTH} characters")

    raw_blocks = payload.get("blocks")
    if not isinstance(raw_blocks, list) or len(raw_blocks) == 0:
        raise ValueError("blocks must be a non-empty list")
    if len(raw_blocks) > MAX_BLOCKS:
        raise ValueError(f"blocks cannot exceed {MAX_BLOCKS} items")

    normalized_blocks = [validate_block(block, idx) for idx, block in enumerate(raw_blocks)]

    return {
        "device_id": device_id,
        "sequence_name": clean_seq_name,
        "blocks": normalized_blocks,
    }
