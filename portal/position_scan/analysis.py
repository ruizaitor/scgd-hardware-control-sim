"""Pure, matrix-based XY scan integration using numpy; no cloud or hardware access."""

import math
from collections import defaultdict

import numpy as np

POLICY_VERSION = "xy-snr-v2"
MAX_DISTANCE_MM = 0.05
SAMPLE_REPETITIONS = 4
BLANK_REPETITIONS = 10


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _position(configuration):
    nested = configuration.get("position")
    nested = nested if isinstance(nested, dict) else {}
    result = {}
    for axis in "xyz":
        value = next(
            (
                configuration[k]
                for k in (f"position_{axis}", f"{axis}_position", axis, axis.upper())
                if configuration.get(k) is not None
            ),
            nested.get(axis, nested.get(axis.upper())),
        )
        result[axis] = _number(value)
    return result


def classify_configuration(configuration=None, count=None):
    """Classify acquisition role by spectrum repetition count (sample=4, blank=10)."""
    if count is None:
        if isinstance(configuration, (int, float)) and not isinstance(configuration, bool):
            count = int(configuration)
        elif isinstance(configuration, dict):
            raw = configuration.get("measurement_count")
            if raw is None:
                raw = configuration.get("repetitions")
            num = _number(raw)
            count = int(num) if num is not None else None
    if count is None or count <= 0:
        return None, "No acquired spectra"
    if abs(count - SAMPLE_REPETITIONS) <= abs(count - BLANK_REPETITIONS):
        return "sample", None
    return "blank", None


def _expected_repetitions(role):
    return SAMPLE_REPETITIONS if role == "sample" else BLANK_REPETITIONS


def _review_side(entry):
    def review_spectrum(spectrum):
        if isinstance(spectrum, np.ndarray):
            return [
                {
                    "wavelength_nm": float(x) if math.isfinite(x) else None,
                    "intensity": float(y) if math.isfinite(y) else None,
                }
                for x, y in spectrum
            ]
        return spectrum

    return {
        "configuration_id": entry["configuration_id"],
        "role": entry["role"],
        "position": entry["position"],
        "measurement_count": entry["measurement_count"],
        "measurements": [
            {
                "measurement_id": m["measurement_id"],
                "timestamp": m.get("timestamp"),
                "spectrum": review_spectrum(m.get("spectrum", [])),
            }
            for m in entry["measurements"]
        ],
    }


def _prepare_slots(scan, excluded_configurations=()):
    skipped_configs = set(excluded_configurations or ())
    measurements = scan.get("measurements", [])
    by_config = defaultdict(list)
    for measurement in measurements:
        by_config[measurement.get("configuration_id")].append(measurement)

    valid_entries = []
    exclusions = []
    for config in scan.get("configurations", []):
        config_id = config["configuration_id"]
        if config_id in skipped_configs:
            exclusions.append(
                {"configuration_id": config_id, "reason": "Excluded after manual review"}
            )
            continue
        observed = by_config.get(config_id, [])
        if not observed:
            continue
        position = _position(config)
        if any(v is None for v in position.values()):
            exclusions.append(
                {
                    "configuration_id": config_id,
                    "reason": "Missing or nonfinite XYZ coordinates",
                }
            )
            continue
        count = len(observed)
        role, _ = classify_configuration(config, count)
        expected = _expected_repetitions(role)
        valid_entries.append(
            {
                "configuration_id": config_id,
                "role": role,
                "position": position,
                "measurement_count": count,
                "is_exact": count == expected,
                "measurements": observed,
            }
        )

    slots_by_plane = defaultdict(lambda: {"sample": [], "blank": []})
    for entry in valid_entries:
        role = entry["role"]
        pos = entry["position"]
        plane_slots = slots_by_plane[pos["z"]][role]
        matched_slot = None
        for slot in plane_slots:
            anchor = slot[0]["position"]
            dist = math.hypot(pos["x"] - anchor["x"], pos["y"] - anchor["y"])
            if dist <= MAX_DISTANCE_MM + 1e-12:
                matched_slot = slot
                break
        if matched_slot is None:
            plane_slots.append([entry])
        else:
            matched_slot.append(entry)

    resolved_by_plane = defaultdict(lambda: {"sample": [], "blank": []})
    review = []
    for z in sorted(slots_by_plane):
        for role in ("blank", "sample"):
            for slot in slots_by_plane[z][role]:
                if len(slot) > 1 and any(item["is_exact"] for item in slot):
                    exact_items = [item for item in slot if item["is_exact"]]
                    for item in slot:
                        if not item["is_exact"]:
                            exclusions.append(
                                {
                                    "configuration_id": item["configuration_id"],
                                    "reason": (
                                        "Discarded: another acquisition at this "
                                        "position has exact repetitions"
                                    ),
                                }
                            )
                    candidates = exact_items
                else:
                    candidates = list(slot)

                resolved_by_plane[z][role].append(candidates[0])
                for extra in candidates[1:]:
                    review.append(
                        {
                            "role": role,
                            "position": candidates[0]["position"],
                            "left": _review_side(candidates[0]),
                            "right": _review_side(extra),
                        }
                    )

    return resolved_by_plane, review, exclusions, measurements


def build_inventory(scan, excluded_configurations=()):
    resolved_by_plane, review, exclusions, measurements = _prepare_slots(
        scan, excluded_configurations
    )
    sample_positions = sum(len(v["sample"]) for v in resolved_by_plane.values())
    blank_positions = sum(len(v["blank"]) for v in resolved_by_plane.values())
    times = [m["timestamp"] for m in measurements if m.get("timestamp") is not None]
    return {
        "device_id": scan.get("device_id"),
        "sequence_run_id": scan.get("sequence_run_id"),
        "measurement_count": len(measurements),
        "sample_position_count": sample_positions,
        "blank_position_count": blank_positions,
        "first_acquisition": min(times) if times else None,
        "last_acquisition": max(times) if times else None,
        "review": review,
        "issues": exclusions,
        "warnings": [],
        "can_calculate": sample_positions > 0 and blank_positions > 0,
    }


def _integration_curve(spectrum, lower, upper):
    """Return the exact clipped curve used by integration."""
    lower, upper = _number(lower), _number(upper)
    if lower is None or upper is None or lower >= upper:
        raise ValueError("Invalid integration interval")
    if len(spectrum) == 0:
        raise ValueError("Insufficient wavelength coverage")

    if isinstance(spectrum, np.ndarray):
        arr = spectrum
        if arr.ndim != 2 or arr.shape[1] != 2 or not np.isfinite(arr).all():
            raise ValueError("Spectrum contains nonfinite or missing values")
    else:
        pts = [
            (_number(item.get("wavelength_nm")), _number(item.get("intensity")))
            for item in spectrum
        ]
        if any(x is None or y is None for x, y in pts):
            raise ValueError("Spectrum contains nonfinite or missing values")
        arr = np.asarray(pts, dtype=np.float64)
    xs = arr[:, 0]
    ys = arr[:, 1]
    order = np.argsort(xs, kind="mergesort")
    xs = xs[order]
    ys = ys[order]

    if xs.size < 2 or xs[0] > lower or xs[-1] < upper:
        raise ValueError("Insufficient wavelength coverage")
    if np.any(xs[:-1] == xs[1:]):
        raise ValueError("Duplicate wavelengths")

    endpoints = np.interp([lower, upper], xs, ys)
    start, end = float(endpoints[0]), float(endpoints[1])
    i0 = int(np.searchsorted(xs, lower, side="right"))
    i1 = int(np.searchsorted(xs, upper, side="left"))

    clipped_x = np.concatenate(([lower], xs[i0:i1], [upper]))
    clipped_y = np.concatenate(([start], ys[i0:i1], [end]))
    return clipped_x, clipped_y, start, end


def integrate_spectrum(spectrum, lower, upper, linear_baseline=False):
    """Signed trapezoids with interpolated endpoints and no extrapolation (numpy)."""
    clipped_x, clipped_y, start, end = _integration_curve(spectrum, lower, upper)
    if linear_baseline:
        clipped_y = clipped_y - (start + (end - start) * (clipped_x - lower) / (upper - lower))

    area = float(np.sum((clipped_y[:-1] + clipped_y[1:]) * np.diff(clipped_x) * 0.5))
    if not math.isfinite(area):
        raise ValueError("Integrated area is nonfinite")
    return area


def build_area_review(scan, lower, upper, excluded_configurations=()):
    """Small, optional per-acquisition curves for quick visual inspection."""
    resolved, _, _, _ = _prepare_slots(scan, excluded_configurations)
    groups = []
    for z in sorted(resolved):
        for role in ("sample", "blank"):
            for entry in resolved[z][role]:
                series = []
                for measurement in entry["measurements"]:
                    item = {"measurement_id": measurement["measurement_id"]}
                    try:
                        x, y, start, end = _integration_curve(measurement["spectrum"], lower, upper)
                        if role == "sample":
                            y = y - (start + (end - start) * (x - lower) / (upper - lower))
                        area = float(np.sum((y[:-1] + y[1:]) * np.diff(x) * 0.5))
                        if not math.isfinite(area):
                            raise ValueError("Integrated area is nonfinite")
                        item.update(
                            {
                                "area": area,
                                "curve": [[float(a), float(b)] for a, b in zip(x, y, strict=True)],
                            }
                        )
                    except (ValueError, TypeError, OverflowError) as exc:
                        item["error"] = str(exc)
                    series.append(item)
                groups.append(
                    {
                        "configuration_id": entry["configuration_id"],
                        "role": role,
                        "position": entry["position"],
                        "series": series,
                    }
                )
    return {"groups": groups, "wavelength_min": lower, "wavelength_max": upper}


def _cluster_axis(values):
    """Group 1D coordinates within MAX_DISTANCE_MM into sorted matrix axis ticks."""
    if not values:
        return []
    ordered = sorted(float(v) for v in values)
    clusters = [[ordered[0]]]
    for value in ordered[1:]:
        if abs(value - clusters[-1][0]) <= MAX_DISTANCE_MM + 1e-12:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    return [float(np.mean(cluster)) for cluster in clusters]


def _axis_index(value, axis_values):
    diffs = [abs(float(value) - center) for center in axis_values]
    return int(np.argmin(diffs))


def _cell_coords(pos, x_axis, y_axis):
    return (_axis_index(pos["x"], x_axis), _axis_index(pos["y"], y_axis))


def calculate_scan(
    scan,
    wavelength_min,
    wavelength_max,
    negative_area_warning_threshold=250,
    excluded_configurations=(),
    **_unused,
):
    lower, upper = _number(wavelength_min), _number(wavelength_max)
    threshold = _number(negative_area_warning_threshold)
    if lower is None or upper is None or lower >= upper or threshold is None or threshold < 0:
        raise ValueError("Invalid integration interval or warning threshold")

    resolved_by_plane, _, exclusions, measurements = _prepare_slots(scan, excluded_configurations)
    warnings = []
    points = []

    for z in sorted(resolved_by_plane):
        samples = resolved_by_plane[z]["sample"]
        blanks = resolved_by_plane[z]["blank"]
        if not samples and not blanks:
            continue

        bx_axis = _cluster_axis([b["position"]["x"] for b in blanks])
        by_axis = _cluster_axis([b["position"]["y"] for b in blanks])
        sx_axis = _cluster_axis([s["position"]["x"] for s in samples])
        sy_axis = _cluster_axis([s["position"]["y"] for s in samples])

        # Matrix indexing: X variation in dimension 0 (nx), Y variation in dimension 1 (ny).
        same_shape = (
            bx_axis and sx_axis and len(bx_axis) == len(sx_axis) and len(by_axis) == len(sy_axis)
        )
        if same_shape:
            nx, ny = len(bx_axis), len(by_axis)
            s_x_axis, s_y_axis = sx_axis, sy_axis
            b_x_axis, b_y_axis = bx_axis, by_axis
            grid_x_axis, grid_y_axis = bx_axis, by_axis
        else:
            all_x = [b["position"]["x"] for b in blanks] + [s["position"]["x"] for s in samples]
            all_y = [b["position"]["y"] for b in blanks] + [s["position"]["y"] for s in samples]
            grid_x_axis = _cluster_axis(all_x)
            grid_y_axis = _cluster_axis(all_y)
            nx, ny = len(grid_x_axis), len(grid_y_axis)
            s_x_axis = b_x_axis = grid_x_axis
            s_y_axis = b_y_axis = grid_y_axis

        max_s_rep = max((len(s["measurements"]) for s in samples), default=SAMPLE_REPETITIONS)
        max_b_rep = max((len(b["measurements"]) for b in blanks), default=BLANK_REPETITIONS)

        sample_matrix = np.full((nx, ny, max(1, max_s_rep)), np.nan, dtype=np.float64)
        blank_matrix = np.full((nx, ny, max(1, max_b_rep)), np.nan, dtype=np.float64)
        sample_cells = {}
        blank_cells = {}
        cell_warnings = defaultdict(list)

        for sample in samples:
            i, j = _cell_coords(sample["position"], s_x_axis, s_y_axis)
            sample_cells[(i, j)] = sample
            areas = []
            for m in sample["measurements"]:
                try:
                    area = integrate_spectrum(
                        m.get("spectrum", []), lower, upper, linear_baseline=True
                    )
                except (ValueError, TypeError, OverflowError) as exc:
                    exclusions.append(
                        {
                            "measurement_id": m["measurement_id"],
                            "configuration_id": sample["configuration_id"],
                            "reason": str(exc),
                        }
                    )
                    continue
                areas.append(area)
                if area < -threshold:
                    w = {
                        "code": "negative_area",
                        "message": "Review integration range or dark correction",
                        "measurement_id": m["measurement_id"],
                        "role": "sample",
                        "area": area,
                        "threshold": threshold,
                    }
                    cell_warnings[(i, j)].append(w)
                    warnings.append(w)
            if areas:
                sample_matrix[i, j, : len(areas)] = np.asarray(areas, dtype=np.float64)

        for blank in blanks:
            i, j = _cell_coords(blank["position"], b_x_axis, b_y_axis)
            blank_cells[(i, j)] = blank
            areas = []
            for m in blank["measurements"]:
                try:
                    area = integrate_spectrum(
                        m.get("spectrum", []), lower, upper, linear_baseline=False
                    )
                except (ValueError, TypeError, OverflowError) as exc:
                    exclusions.append(
                        {
                            "measurement_id": m["measurement_id"],
                            "configuration_id": blank["configuration_id"],
                            "reason": str(exc),
                        }
                    )
                    continue
                areas.append(area)
            if areas:
                blank_matrix[i, j, : len(areas)] = np.asarray(areas, dtype=np.float64)

        # Vectorized matrix SNR calculation via numpy
        sample_counts = np.sum(np.isfinite(sample_matrix), axis=2)
        blank_counts = np.sum(np.isfinite(blank_matrix), axis=2)
        with np.errstate(invalid="ignore", divide="ignore"):
            signal_matrix = np.where(sample_counts >= 1, np.nanmean(sample_matrix, axis=2), np.nan)
            noise_matrix = np.where(
                blank_counts >= 2, np.nanstd(blank_matrix, axis=2, ddof=1), np.nan
            )
            valid_snr = (
                (sample_counts >= 1)
                & (blank_counts >= 2)
                & np.isfinite(noise_matrix)
                & (noise_matrix > 0)
            )
            snr_matrix = np.where(valid_snr, signal_matrix / noise_matrix, np.nan)

        for i in range(nx):
            for j in range(ny):
                s_entry = sample_cells.get((i, j))
                b_entry = blank_cells.get((i, j))
                if s_entry is None and b_entry is None:
                    continue
                default_pos = {
                    "x": float(grid_x_axis[i]),
                    "y": float(grid_y_axis[j]),
                    "z": float(z),
                }
                blank_pos = b_entry["position"] if b_entry else default_pos
                sample_pos = s_entry["position"] if s_entry else blank_pos

                s_count = int(sample_counts[i, j])
                b_count = int(blank_counts[i, j])
                sig_val = float(signal_matrix[i, j]) if np.isfinite(signal_matrix[i, j]) else None
                noi_val = float(noise_matrix[i, j]) if np.isfinite(noise_matrix[i, j]) else None
                snr_val = float(snr_matrix[i, j]) if np.isfinite(snr_matrix[i, j]) else None

                reason = None
                if snr_val is None:
                    if s_entry is None or s_count < 1:
                        reason = "At least one valid sample spectrum is required"
                    elif b_entry is None or b_count < 2:
                        reason = "At least two valid blank spectra are required"
                    elif noi_val == 0:
                        reason = "Blank noise is zero"
                    else:
                        reason = "SNR is nonfinite"

                points.append(
                    {
                        "grid_index": {"x": i, "y": j},
                        "sample_position": sample_pos,
                        "blank_position": blank_pos,
                        "signal": sig_val,
                        "noise": noi_val,
                        "snr": snr_val,
                        "sample_count": s_count,
                        "blank_count": b_count,
                        "reason": reason,
                        "warnings": list(cell_warnings[(i, j)]),
                        "sample_configuration_id": (
                            s_entry["configuration_id"] if s_entry else None
                        ),
                        "blank_configuration_id": (
                            b_entry["configuration_id"] if b_entry else None
                        ),
                    }
                )

    computable = [p for p in points if p["snr"] is not None]
    best = max((p["snr"] for p in computable), default=None)
    formula = (
        "mean(signed sample areas above linear baseline) / "
        "sample standard deviation(blank areas above zero)"
    )
    return {
        "device_id": scan.get("device_id"),
        "sequence_run_id": scan.get("sequence_run_id"),
        "policy_version": POLICY_VERSION,
        "wavelength_min": lower,
        "wavelength_max": upper,
        "negative_area_warning_threshold": threshold,
        "formula": formula,
        "points": points,
        "warnings": warnings,
        "exclusions": exclusions,
        "best_positions": [p["blank_position"] for p in computable if p["snr"] == best],
        "best_snr": best,
        "measurement_count": len(measurements),
    }


def combine_general_snr(results):
    """Maximise the weakest absolute SNR at each shared measured position."""
    if not results:
        raise ValueError("At least one element is required")
    cells = {}
    for element, result in results.items():
        for point in result.get("points", []):
            pos = point.get("blank_position") or point.get("sample_position")
            grid = point.get("grid_index") or {}
            if not pos or grid.get("x") is None or grid.get("y") is None:
                raise ValueError("Cannot match element results without a position and grid index")
            key = (
                pos["z"],
                grid["x"],
                grid["y"],
                point.get("sample_configuration_id"),
                point.get("blank_configuration_id"),
            )
            cell = cells.setdefault(key, {})
            if element in cell:
                raise ValueError("Duplicate spatial cell in element results")
            cell[element] = point

    points = []
    for by_element in cells.values():
        exemplar = next(iter(by_element.values()))
        values = {}
        warnings = []
        missing = []
        for element in results:
            item = by_element.get(element)
            value = item.get("snr") if item else None
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                values[element] = None
                reason = item.get("reason") or "SNR unavailable" if item else "position unavailable"
                missing.append(f"{element}: {reason}")
            else:
                values[element] = float(value)
            if item:
                warnings.extend(
                    {**warning, "element": element} for warning in item.get("warnings", [])
                )
        score = min(values.values()) if not missing else None
        point = {
            **exemplar,
            "signal": None,
            "noise": None,
            "snr": score,
            "snr_by_element": values,
            "reason": "; ".join(missing) or None,
            "limiting_elements": [
                name for name, value in values.items() if score is not None and value == score
            ],
            "warnings": warnings,
        }
        points.append(point)
    valid = [p for p in points if p["snr"] is not None]
    best = max((p["snr"] for p in valid), default=None)
    return {
        "points": points,
        "best_snr": best,
        "best_positions": [p["blank_position"] for p in valid if p["snr"] == best],
        "warnings": [w for p in points for w in p["warnings"]],
        "exclusions_by_element": {
            name: result.get("exclusions", []) for name, result in results.items()
        },
        "formula": "max(position) of min(element SNR)",
        "elements": list(results),
        "policy_version": "xy-snr-general-v1",
    }


def _fmt_mm(value):
    rounded = round(float(value), 4)
    if rounded == 0:
        return "0"
    return f"{rounded:g}"


def build_fine_xy_scan_blocks(
    center_x,
    center_y,
    center_z,
    *,
    step_mm=0.25,
    grid_size=5,
    spectrometer="300-400",
    integration_time_ms=2500,
    scans_avg=4,
    smooth=0,
    xtiming=3,
):
    """Build a complete NxN serpentine fine XY_SCAN sequence at fixed optimal Z (Geometry C).

    Default Geometry C: 5x5 grid (25 points), step 0.25 mm (±0.50 mm around center),
    serpentine pattern acquisition (MPV=2, 4 reps) followed by exact reverse
    serpentine blank acquisition (MPV=1, 10 reps) to compensate temporal drift.
    """
    cx, cy, cz = _number(center_x), _number(center_y), _number(center_z)
    step = _number(step_mm)
    if cx is None or cy is None or cz is None:
        raise ValueError("Finite center coordinates (x, y, z) are required")
    if step is None or step <= 0 or step > 5.0:
        raise ValueError("step_mm must be between 0 and 5.0 mm")
    size = int(grid_size)
    if size < 3 or size > 9 or size % 2 == 0:
        raise ValueError("grid_size must be an odd integer between 3 and 9")

    half_span = (size // 2) * step
    start_x = max(0.0, round(cx - half_span, 4))
    start_y = max(0.0, round(cy - half_span, 4))
    fixed_z = max(0.0, round(cz, 4))

    xs = [round(start_x + i * step, 4) for i in range(size)]
    ys = [round(start_y + j * step, 4) for j in range(size)]

    # Serpentine (boustrophedon) trajectory across Y rows to minimize backlash.
    path = []
    for row_idx, y_val in enumerate(ys):
        row_xs = xs if row_idx % 2 == 0 else list(reversed(xs))
        for x_val in row_xs:
            path.append((x_val, y_val, fixed_z))

    def _move_block(dx, dy, dz, note):
        block = {
            "name": "Move to XYZ point",
            "type": "positioning",
            "repetitions": "1",
            "notes": note,
        }
        if abs(dx) > 1e-9:
            block["relative_x_mm"] = _fmt_mm(dx)
        if abs(dy) > 1e-9:
            block["relative_y_mm"] = _fmt_mm(dy)
        if abs(dz) > 1e-9:
            block["relative_z_mm"] = _fmt_mm(dz)
        return block

    spec_common = {
        "spectrometer": str(spectrometer),
        "integration_time_ms": str(int(integration_time_ms)),
        "scans_avg": str(int(scans_avg)),
        "smooth": str(int(smooth)),
        "xtiming": str(int(xtiming)),
    }
    frame_s = int(integration_time_ms) * int(scans_avg) / 1000.0
    pattern_duration = str(max(10, round(frame_s * 4)))
    blank_duration = str(max(10, round(frame_s * 10)))

    blocks = [
        {
            "name": "XY prime pattern",
            "type": "pump",
            "pump_channel": "1,3,4",
            "flow_rate_ml_min": "3.94,0.06,0.06",
            "multiple_valve_position": "2",
            "individual_valves": "2:0,3:1",
            "repetitions": "1",
            "duration_s": "180",
            "notes": "Prime pattern route with operating flows",
        },
        {
            "name": "Home XYZ axes",
            "type": "home",
            "repetitions": "1",
            "notes": (
                f"Home XYZ to (0, 0, 0) before moving to 5x5 fine grid start at "
                f"Z={_fmt_mm(fixed_z)} mm"
            ),
        },
        _move_block(
            path[0][0],
            path[0][1],
            path[0][2],
            f"Relative move from (0, 0, 0) to 5x5 fine grid start at Z={_fmt_mm(fixed_z)} mm",
        ),
        {
            "name": "Dark reference",
            "type": "measurement",
            **spec_common,
            "repetitions": "1",
            "duration_s": "10",
            "dark_correction": "0",
            "notes": "Capture raw dark/reference spectrum",
        },
    ]

    # Forward serpentine: pattern measurements (MPV=2, 4 reps)
    for idx, (px, py, pz) in enumerate(path):
        if idx > 0:
            prev_x, prev_y, prev_z = path[idx - 1]
            blocks.append(
                _move_block(
                    px - prev_x,
                    py - prev_y,
                    pz - prev_z,
                    f"Fine XY pattern move to ({_fmt_mm(px)}, {_fmt_mm(py)}, {_fmt_mm(pz)}) mm",
                )
            )
        blocks.append(
            {
                "name": "XY pattern measurement",
                "type": "measurement",
                "pump_channel": "1,3,4",
                "flow_rate_ml_min": "3.94,0.06,0.06",
                "multiple_valve_position": "2",
                "individual_valves": "2:0,3:1",
                **spec_common,
                "repetitions": "4",
                "duration_s": pattern_duration,
                "dark_correction": "1",
                "notes": f"Fine pattern at ({_fmt_mm(px)}, {_fmt_mm(py)}, {_fmt_mm(pz)}) mm",
            }
        )

    # Blank wash transition at last pattern position
    blocks.extend(
        [
            {
                "name": "XY prepare blank wash",
                "type": "pump",
                "pump_channel": "3,1,4",
                "flow_rate_ml_min": "4,3.94,0.06",
                "individual_valves": "2:0,3:1",
                "repetitions": "1",
                "duration_s": "0",
                "notes": "Increase L3 while MPV remains at pattern; retain L1 and L4",
            },
            {
                "name": "XY blank wash",
                "type": "pump",
                "pump_channel": "3,1",
                "flow_rate_ml_min": "4,1",
                "multiple_valve_position": "1",
                "individual_valves": "2:0,3:1",
                "repetitions": "1",
                "duration_s": "30",
                "notes": "Select blank; reduce L1, stop L4, then wash",
            },
        ]
    )

    # Exact reverse serpentine: blank measurements (MPV=1, 10 reps)
    rev_path = list(reversed(path))
    for idx, (px, py, pz) in enumerate(rev_path):
        if idx > 0:
            prev_x, prev_y, prev_z = rev_path[idx - 1]
            blocks.append(
                _move_block(
                    px - prev_x,
                    py - prev_y,
                    pz - prev_z,
                    f"Fine XY blank move to ({_fmt_mm(px)}, {_fmt_mm(py)}, {_fmt_mm(pz)}) mm",
                )
            )
        blocks.append(
            {
                "name": "XY blank measurement",
                "type": "measurement",
                "pump_channel": "3,1",
                "flow_rate_ml_min": "0.06,3.94",
                "multiple_valve_position": "1",
                "individual_valves": "2:0,3:1",
                **spec_common,
                "repetitions": "10",
                "duration_s": blank_duration,
                "dark_correction": "1",
                "notes": f"Fine blank at ({_fmt_mm(px)}, {_fmt_mm(py)}, {_fmt_mm(pz)}) mm",
            }
        )

    return blocks, {
        "grid_size": size,
        "points_count": len(path),
        "step_mm": step,
        "z_mm": fixed_z,
        "x_range_mm": [xs[0], xs[-1]],
        "y_range_mm": [ys[0], ys[-1]],
        "estimated_duration_min": round(
            sum(float(b.get("duration_s") or 0) for b in blocks) / 60.0, 1
        ),
    }
