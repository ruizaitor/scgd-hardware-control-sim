"""Pure-numpy calibration chronogram integration, zone detection, and WLS regression."""

import json
import math

import numpy as np

from portal.measurements.elements import ELEMENT_INTEGRATION_RANGES_NM
from portal.position_scan.analysis import integrate_spectrum

__all__ = [
    "ELEMENT_INTEGRATION_RANGES_NM",
    "analyze_calibration_chronogram",
    "compute_chronogram",
    "detect_calibration_zones",
    "fit_wls_regression",
    "integrate_curve_window",
    "smooth_signal",
]

_CONCENTRATION_UNIT_TO_PPM = {
    "ppm": 1.0,
    "mg/l": 1.0,
    "mg/kg": 1.0,
    "ug/ml": 1.0,
    "µg/ml": 1.0,
    "μg/ml": 1.0,
    "ppb": 1e-3,
    "ug/l": 1e-3,
    "µg/l": 1e-3,
    "μg/l": 1e-3,
    "g/l": 1e3,
    "mg/ml": 1e3,
}


def _median_filter_1d(values, window=5):
    """Apply a 1D median filter with edge padding using pure numpy."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.size < 3:
        return arr.copy()
    win = max(3, int(window))
    if win % 2 == 0:
        win += 1
    half = win // 2
    padded = np.pad(arr, pad_width=half, mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(padded, win)
    return np.median(windows, axis=-1)


def smooth_signal(values, window=15, method="movmean"):
    """Smooth a 1D signal using centered moving average or degree-2 Savitzky-Golay."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.size < 3:
        return arr.copy()
    win = max(3, int(window))
    if win % 2 == 0:
        win += 1
    if win > arr.size:
        win = arr.size if arr.size % 2 == 1 else arr.size - 1
    if win < 3:
        return arr.copy()
    half = win // 2
    padded = np.pad(arr, pad_width=half, mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(padded, win)
    if method == "savgol":
        x = np.arange(-half, half + 1, dtype=np.float64)
        design = np.column_stack((np.ones_like(x), x, x * x))
        coeffs = np.linalg.pinv(design)[0]
        return windows @ coeffs
    if method != "movmean":
        raise ValueError(f"Unsupported smoothing method: {method}")
    return np.mean(windows, axis=-1)


def compute_chronogram(measurements, wavelength_min, wavelength_max, missing_frames=None, precomputed_areas=None):
    """Integrate spectra over [wavelength_min, wavelength_max] and fill time gaps.

    Interpolated points inserted into large time gaps are flagged with
    ``is_interpolated=True`` so they are excluded from plateau statistics.
    """
    if not measurements:
        return []
    ordered = sorted(
        measurements,
        key=lambda item: (int(item["timestamp"]), str(item.get("configuration_id", ""))),
    )
    t0 = int(ordered[0]["timestamp"])
    real_points = []
    for item in ordered:
        ts = int(item["timestamp"])
        # Keep linear_baseline=True; alternative sideband baselines are deferred
        # to future tuning post-processing.
        if precomputed_areas is None:
            auc = integrate_spectrum(
                item["spectrum"], wavelength_min, wavelength_max, linear_baseline=True
            )
        else:
            auc = precomputed_areas[(item["configuration_id"], ts)]
            if not math.isfinite(auc):
                raise ValueError("Invalid precomputed area")
        real_points.append(
            {
                "timestamp": ts,
                "time_s": (ts - t0) / 1000.0,
                "auc": float(auc),
                "configuration_id": item.get("configuration_id"),
                "frame_index": item.get("frame_index"),
                "segment_attempt": item.get("segment_attempt"),
                "is_interpolated": False,
            }
        )

    if len(real_points) < 2:
        return real_points

    times = np.array([pt["time_s"] for pt in real_points], dtype=np.float64)
    diffs = np.diff(times)
    pos_diffs = diffs[diffs > 0]
    if pos_diffs.size == 0:
        return real_points
    median_dt = float(np.median(pos_diffs))
    if median_dt <= 0:
        return real_points

    # Keep wall-clock timestamps for audit. The analysis clock excludes downtime
    # between explicitly recorded acquisition attempts.
    offset = 0.0
    for i in range(1, len(real_points)):
        if real_points[i]["segment_attempt"] != real_points[i - 1]["segment_attempt"]:
            offset += diffs[i - 1] - median_dt
        real_points[i]["time_s"] -= offset
    has_gap = bool(np.any(diffs > 1.5 * median_dt))
    if not has_gap and not missing_frames:
        return real_points

    expanded = []
    for idx, curr in enumerate(real_points):
        expanded.append(curr)
        if idx == len(real_points) - 1:
            continue
        nxt = real_points[idx + 1]
        dt = nxt["time_s"] - curr["time_s"]
        if dt > 1.5 * median_dt:
            steps = max(2, int(round(dt / median_dt)))
            for step in range(1, steps):
                frac = step / steps
                ts_interp = int(
                    round(curr["timestamp"] + frac * (nxt["timestamp"] - curr["timestamp"]))
                )
                expanded.append(
                    {
                        "timestamp": ts_interp,
                        "time_s": curr["time_s"] + frac * dt,
                        "auc": curr["auc"] + frac * (nxt["auc"] - curr["auc"]),
                        "configuration_id": None,
                        "is_interpolated": True,
                    }
                )
    return expanded


def _plateau_stats(points, start_idx, end_idx):
    """Extract core [0.35, 0.90] statistics from clean_auc on non-interpolated points."""
    segment = points[start_idx : end_idx + 1]
    t_start = float(segment[0]["time_s"])
    t_end = float(segment[-1]["time_s"])
    duration = t_end - t_start
    core_start = t_start + 0.35 * duration
    core_end = t_start + 0.90 * duration

    real_pts = [pt for pt in segment if not pt.get("is_interpolated", False)]
    core_pts = [pt for pt in real_pts if core_start - 1e-12 <= pt["time_s"] <= core_end + 1e-12]
    if len(core_pts) < 3:
        core_pts = real_pts
        core_start_out = float(core_pts[0]["time_s"]) if core_pts else t_start
        core_end_out = float(core_pts[-1]["time_s"]) if core_pts else t_end
    else:
        core_start_out = float(core_pts[0]["time_s"])
        core_end_out = float(core_pts[-1]["time_s"])

    if not core_pts:
        return {
            "start_time_s": t_start,
            "end_time_s": t_end,
            "core_start_s": core_start_out,
            "core_end_s": core_end_out,
            "mean": 0.0,
            "std": 0.0,
            "count": 0,
            "core_values": [],
        }

    vals = np.array([pt["clean_auc"] for pt in core_pts], dtype=np.float64)
    mean_val = float(np.mean(vals))
    std_val = float(np.std(vals, ddof=1)) if vals.size > 1 else 0.0
    return {
        "start_time_s": t_start,
        "end_time_s": t_end,
        "core_start_s": core_start_out,
        "core_end_s": core_end_out,
        "mean": mean_val,
        "std": std_val,
        "count": int(vals.size),
        "core_values": vals.tolist(),
    }


def _build_zone_dict(zone_index, zone_type, points, start_idx, end_idx):
    stats = _plateau_stats(points, start_idx, end_idx)
    cids = [
        points[i]["configuration_id"]
        for i in range(start_idx, end_idx + 1)
        if not points[i].get("is_interpolated", False) and points[i].get("configuration_id")
    ]
    dominant_cid = max(set(cids), key=cids.count) if cids else None
    return {
        "zone_index": zone_index,
        "type": zone_type,
        "start_idx": start_idx,
        "end_idx": end_idx,
        "start_time_s": stats["start_time_s"],
        "end_time_s": stats["end_time_s"],
        "core_start_s": stats["core_start_s"],
        "core_end_s": stats["core_end_s"],
        "mean": stats["mean"],
        "std": stats["std"],
        "count": stats["count"],
        "core_values": stats["core_values"],
        "configuration_id": dominant_cid,
        "level_index": None,
        "concentration": None,
    }


def _finalize_zones(raw_segments, points, min_points=2):
    """Filter tiny segments and build indexed zone dictionaries."""
    filtered = [(z_type, s, e) for z_type, s, e in raw_segments if e - s + 1 >= min_points]
    zones = []
    for idx, (z_type, s, e) in enumerate(filtered):
        zone = _build_zone_dict(idx, z_type, points, s, e)
        if zone["count"] > 0:
            zones.append(zone)
    for idx, zone in enumerate(zones):
        zone["zone_index"] = idx
    return zones


def _detect_primary_derivative(points):
    """Detect blank/sample plateaus via signed state machine on dS/dt."""
    n = len(points)
    if n < 5:
        return []
    times = np.array([pt["time_s"] for pt in points], dtype=np.float64)
    for i in range(1, n):
        if times[i] <= times[i - 1]:
            times[i] = times[i - 1] + 1e-6
    smooth_auc = np.array([pt["smooth_auc"] for pt in points], dtype=np.float64)
    ds_dt = np.gradient(smooth_auc, times)

    abs_d = np.abs(ds_dt)
    cutoff = np.percentile(abs_d, 60)
    lower_d = ds_dt[abs_d <= cutoff]
    if lower_d.size == 0:
        lower_d = ds_dt
    med_d = float(np.median(lower_d))
    mad_d = 1.4826 * float(np.median(np.abs(lower_d - med_d)))
    if mad_d > 0:
        thr = 4.5 * mad_d
    else:
        nonzero = abs_d[abs_d > 0]
        thr = 0.1 * float(np.median(nonzero)) if nonzero.size > 0 else 1e-9

    state = "BLANK"
    zone_start = 0
    raw_segments = []

    for i in range(n):
        d = float(ds_dt[i])
        if state == "BLANK":
            if d > thr:
                if i > zone_start:
                    raw_segments.append(("blank", zone_start, i - 1))
                state = "RISING"
        elif state == "RISING":
            if d < -thr:
                state = "FALLING"
            elif d <= thr:
                state = "SAMPLE"
                zone_start = i
        elif state == "SAMPLE":
            if d < -thr:
                if i > zone_start:
                    raw_segments.append(("sample", zone_start, i - 1))
                state = "FALLING"
            elif d > thr:
                if i > zone_start:
                    raw_segments.append(("sample", zone_start, i - 1))
                state = "RISING"
        elif state == "FALLING":
            if d > thr:
                state = "RISING"
            elif d >= -thr:
                state = "BLANK"
                zone_start = i

    if state in ("BLANK", "SAMPLE") and zone_start < n:
        raw_segments.append((state.lower(), zone_start, n - 1))

    return _finalize_zones(raw_segments, points, min_points=3)


def _normalize_configs(configurations):
    if not configurations:
        return {}
    if isinstance(configurations, dict):
        return configurations
    return {
        cfg["configuration_id"]: cfg
        for cfg in configurations
        if isinstance(cfg, dict) and cfg.get("configuration_id")
    }


def _parse_composition_ppm(comp, element):
    """Extract an element concentration in ppm from metadata.pattern_composition.

    Supports both plain numeric values (e.g. ``{"Cu": 20.0}``) and structured
    ``{"value": 1006, "unit": "mg/L"}`` entries written by the interface branch.
    """
    if not isinstance(comp, dict) or not element:
        return None
    raw = comp.get(element)
    if raw is None:
        target = str(element).strip().lower()
        for key, val in comp.items():
            if isinstance(key, str) and key.strip().lower() == target:
                raw = val
                break
    if raw is None:
        return None

    unit = None
    if isinstance(raw, dict):
        unit = raw.get("unit")
        raw = raw.get("value")

    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        num = float(raw)
    elif isinstance(raw, str):
        try:
            num = float(raw.strip().replace(",", "."))
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(num):
        return None

    factor = 1.0
    if isinstance(unit, str) and unit.strip():
        norm_unit = unit.strip().lower().replace(" ", "")
        factor = _CONCENTRATION_UNIT_TO_PPM.get(norm_unit, 1.0)
    return float(num * factor)


def _parse_chronogram_plan_field(raw_plan):
    """Return a non-empty list of chronogram stage dicts from list or JSON string."""
    if isinstance(raw_plan, list):
        return raw_plan if raw_plan else None
    if isinstance(raw_plan, str) and raw_plan.strip():
        try:
            parsed = json.loads(raw_plan)
        except ValueError:
            return None
        if isinstance(parsed, list) and parsed:
            return parsed
    return None


def _config_is_blank(cfg_data, element=None):
    if not isinstance(cfg_data, dict):
        return None
    meta = cfg_data.get("metadata") or {}
    role = meta.get("role")
    if isinstance(role, str):
        if role.lower() == "blank":
            return True
        if role.lower() == "sample":
            return False
    comp = meta.get("pattern_composition")
    if isinstance(comp, dict) and element is not None:
        val = _parse_composition_ppm(comp, element)
        if val is None or val <= 0:
            return True
        if val > 0:
            return False
    return None


def _parse_stage_flows(stage):
    """Parse {channel_id: flow_ml_min} from a chronogram_plan stage dict."""
    if not isinstance(stage, dict):
        return {}
    raw_ch = stage.get("pump_channel")
    raw_fl = stage.get("flow_rate_ml_min")
    if raw_ch in (None, "") or raw_fl in (None, ""):
        return {}
    channels = (
        [int(float(x)) for x in raw_ch]
        if isinstance(raw_ch, (list, tuple))
        else [int(float(x.strip())) for x in str(raw_ch).replace(";", ",").split(",") if x.strip()]
    )
    flows = (
        [float(x) for x in raw_fl]
        if isinstance(raw_fl, (list, tuple))
        else [float(x.strip()) for x in str(raw_fl).replace(";", ",").split(",") if x.strip()]
    )
    if len(channels) != len(flows):
        return {}
    return {ch: fl for ch, fl in zip(channels, flows, strict=True)}


def _parse_stage_duration(stage):
    """Parse finite positive duration_s from a chronogram_plan stage dict."""
    raw = stage.get("duration_s")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    return val if math.isfinite(val) and val > 0.0 else None


def _stage_has_valid_frames(stage):
    """Return True when a chronogram_plan stage specifies integer frames >= 1."""
    frames = stage.get("frames")
    return isinstance(frames, int) and not isinstance(frames, bool) and frames >= 1


def _stage_is_sample(stage, flows):
    """Classify a chronogram_plan stage as sample (True) or blank (False)."""
    mpv = stage.get("multiple_valve_position")
    if mpv is not None and not isinstance(mpv, bool):
        float_val = None
        if isinstance(mpv, (int, float)):
            float_val = float(mpv)
        elif isinstance(mpv, str) and mpv.strip():
            try:
                float_val = float(mpv.strip())
            except ValueError:
                float_val = None
        if float_val is not None and math.isfinite(float_val) and float_val.is_integer():
            mpv_int = int(float_val)
            if mpv_int == 2:
                return True
            if mpv_int == 1:
                return False

    role = stage.get("role")
    if isinstance(role, str):
        norm_role = role.strip().lower()
        if norm_role in {"pattern", "sample"}:
            return True
        if norm_role == "blank":
            return False

    return 4 in flows and flows.get(4, 0.0) > 0.0


def _detect_guided_chronogram_plan(points, cfg_map, element=None):
    """Segment plateaus using metadata.chronogram_plan (duration_s or frame_index)."""
    real_points = [
        (idx, pt) for idx, pt in enumerate(points) if not pt.get("is_interpolated", False)
    ]
    if not real_points:
        return []

    # Locate configuration(s) containing a valid chronogram_plan.
    plan_configs = [
        (cid, cfg)
        for cid, cfg in cfg_map.items()
        if _parse_chronogram_plan_field((cfg.get("metadata") or {}).get("chronogram_plan"))
        is not None
    ]
    if not plan_configs:
        return []

    # Use the chronogram_plan from the configuration matching the points (or first available).
    cid_counts = {}
    for _, pt in real_points:
        c = pt.get("configuration_id")
        if c:
            cid_counts[c] = cid_counts.get(c, 0) + 1
    primary_cid = max(cid_counts, key=cid_counts.get) if cid_counts else plan_configs[0][0]
    cfg = cfg_map.get(primary_cid) or plan_configs[0][1]
    meta = cfg.get("metadata") or {}
    plan = _parse_chronogram_plan_field(meta.get("chronogram_plan"))
    if not plan or any(not isinstance(s, dict) for s in plan):
        return []

    base_conc = _parse_composition_ppm(meta.get("pattern_composition"), element)

    durations = [_parse_stage_duration(s) for s in plan]
    has_frames = [_stage_has_valid_frames(s) for s in plan]
    use_duration = all(d is not None for d in durations) and not any(has_frames)
    use_frames = all(has_frames)
    if not use_duration and not use_frames:
        return []

    if use_frames:
        # Map each real point to a 1-based frame_index (explicit or sequential if no gaps).
        has_explicit_frames = all(
            isinstance(pt.get("frame_index"), int)
            and not isinstance(pt.get("frame_index"), bool)
            and pt["frame_index"] >= 1
            for _, pt in real_points
        )
        has_interpolated = any(pt.get("is_interpolated", False) for pt in points)
        if has_explicit_frames:
            point_frames = [(idx, pt, pt["frame_index"]) for idx, pt in real_points]
        elif not has_interpolated:
            point_frames = [
                (idx, pt, seq_idx) for seq_idx, (idx, pt) in enumerate(real_points, start=1)
            ]
        else:
            return []
        f_cursor = 1
        t_cursor = 0.0
    else:
        point_frames = []
        f_cursor = 1
        t_cursor = float(real_points[0][1]["time_s"])

    raw_segments = []
    stage_metadata = []
    for stage_idx, stage in enumerate(plan):
        if use_duration:
            dur = durations[stage_idx]
            t_start = t_cursor
            t_end = t_cursor + dur
            t_cursor = t_end
            if stage_idx < len(plan) - 1:
                matching = [
                    idx for idx, pt in real_points if t_start - 1e-9 <= pt["time_s"] < t_end - 1e-9
                ]
            else:
                matching = [idx for idx, pt in real_points if pt["time_s"] >= t_start - 1e-9]
        else:
            frames = stage["frames"]
            f_start = f_cursor
            f_end = f_cursor + frames - 1
            f_cursor = f_end + 1
            matching = [idx for idx, _pt, f_idx in point_frames if f_start <= f_idx <= f_end]

        if not matching:
            continue

        flows = _parse_stage_flows(stage)
        is_sample = _stage_is_sample(stage, flows)
        z_type = "sample" if is_sample else "blank"

        stage_conc = None
        stage_total_flow = None
        if is_sample:
            q_l1 = flows.get(1, 0.0)
            q_l4 = flows.get(4, 0.0)
            if (q_l1 + q_l4) > 0.0:
                stage_total_flow = float(q_l1 + q_l4)
                if base_conc is not None:
                    stage_conc = float(base_conc * (q_l4 / (q_l1 + q_l4)))

        raw_segments.append((z_type, matching[0], matching[-1]))
        stage_metadata.append((stage_conc, stage_total_flow))

    if not raw_segments:
        return []

    zones = _finalize_zones(raw_segments, points, min_points=1)
    # Match finalized zones back to their stage metadata (preserving order).
    if len(zones) == len(raw_segments):
        for zone, (conc, total_flow) in zip(zones, stage_metadata, strict=True):
            if zone["type"] == "sample":
                if conc is not None:
                    zone["concentration"] = conc
                if total_flow is not None:
                    zone["total_flow_ml_min"] = total_flow
    else:
        # If any short stage was dropped, align by point index overlap.
        for zone in zones:
            if zone["type"] != "sample":
                continue
            for (_zt, s, e), (conc, total_flow) in zip(raw_segments, stage_metadata, strict=True):
                if points[s]["time_s"] <= zone["start_time_s"] <= points[e]["time_s"]:
                    if conc is not None:
                        zone["concentration"] = conc
                    if total_flow is not None:
                        zone["total_flow_ml_min"] = total_flow
                    break
    return zones


def _detect_guided_config(points, configurations, element=None):
    """Segment plateaus using metadata.chronogram_plan or configuration_id blocks."""
    cfg_map = _normalize_configs(configurations)
    plan_zones = _detect_guided_chronogram_plan(points, cfg_map, element=element)
    if sum(1 for z in plan_zones if z["type"] == "sample") >= 1 and len(plan_zones) >= 2:
        return plan_zones

    blocks = []
    curr_cid = None
    start_idx = None
    last_real_idx = 0
    for idx, pt in enumerate(points):
        if pt.get("is_interpolated", False):
            continue
        cid = pt.get("configuration_id")
        if not cid:
            continue
        if cid != curr_cid:
            if curr_cid is not None:
                blocks.append((curr_cid, start_idx, last_real_idx))
            curr_cid = cid
            start_idx = idx
        last_real_idx = idx
    if curr_cid is not None:
        blocks.append((curr_cid, start_idx, last_real_idx))

    distinct_cids = {cid for cid, _, _ in blocks}
    if len(distinct_cids) < 2 or len(blocks) < 2:
        return []

    block_medians = []
    for _cid, s, e in blocks:
        vals = [
            points[i]["clean_auc"]
            for i in range(s, e + 1)
            if not points[i].get("is_interpolated", False)
        ]
        block_medians.append(float(np.median(vals)) if vals else 0.0)
    baseline_med = min(block_medians)

    raw_segments = []
    for (cid, s, e), med in zip(blocks, block_medians, strict=True):
        is_blank = _config_is_blank(cfg_map.get(cid), element=element)
        if is_blank is None:
            is_blank = med <= baseline_med + 1e-9
        z_type = "blank" if is_blank else "sample"
        raw_segments.append((z_type, s, e))

    return _finalize_zones(raw_segments, points, min_points=2)


def _detect_backup_grid(points):
    """Log/range-compressed adaptive hysteresis thresholding fallback."""
    n = len(points)
    if n < 5:
        return []
    clean = np.array([pt["clean_auc"] for pt in points], dtype=np.float64)
    p15 = float(np.percentile(clean, 15))
    compressed = np.log1p(np.maximum(0.0, clean - p15))
    med_all = float(np.median(compressed))
    low_half = compressed[compressed <= med_all]
    if low_half.size == 0:
        low_half = compressed
    med_low = float(np.median(low_half))
    mad_low = 1.4826 * float(np.median(np.abs(low_half - med_low)))
    if mad_low > 1e-9:
        thr_high = med_low + 4.0 * mad_low
        thr_low = med_low + 2.0 * mad_low
    else:
        span = float(np.max(compressed)) - med_low
        if span <= 1e-9:
            return []
        thr_high = med_low + 0.25 * span
        thr_low = med_low + 0.12 * span

    labels = []
    in_sample = False
    for val in compressed:
        if not in_sample and val >= thr_high:
            in_sample = True
        elif in_sample and val < thr_low:
            in_sample = False
        labels.append("sample" if in_sample else "blank")

    raw_segments = []
    curr_type = labels[0]
    start = 0
    for i in range(1, n):
        if labels[i] != curr_type:
            raw_segments.append((curr_type, start, i - 1))
            curr_type = labels[i]
            start = i
    raw_segments.append((curr_type, start, n - 1))

    return _finalize_zones(raw_segments, points, min_points=3)


def _optimal_split_bic(prefix_sum, prefix_sq, a, b, min_size=5, penalty=3.0):
    """Find best binary split in [a, b) minimizing SSE with BIC stopping."""
    n = b - a
    if n < 2 * min_size:
        return None
    total_s1 = prefix_sum[b] - prefix_sum[a]
    total_s2 = prefix_sq[b] - prefix_sq[a]
    sse_total = max(0.0, total_s2 - (total_s1 * total_s1) / n)

    ks = np.arange(a + min_size, b - min_size + 1)
    n1 = ks - a
    n2 = b - ks
    s1_left = prefix_sum[ks] - prefix_sum[a]
    s2_left = prefix_sq[ks] - prefix_sq[a]
    s1_right = prefix_sum[b] - prefix_sum[ks]
    s2_right = prefix_sq[b] - prefix_sq[ks]

    sse_left = np.maximum(0.0, s2_left - (s1_left * s1_left) / n1)
    sse_right = np.maximum(0.0, s2_right - (s1_right * s1_right) / n2)
    sse_split = sse_left + sse_right

    best_idx = int(np.argmin(sse_split))
    best_sse = float(sse_split[best_idx])
    best_k = int(ks[best_idx])

    sigma2_total = max(sse_total / n, 1e-12)
    sigma2_split = max(best_sse / n, 1e-12)
    delta_bic = n * math.log(sigma2_total) - n * math.log(sigma2_split) - penalty * math.log(n)
    if delta_bic > 0:
        return best_k
    return None


def _detect_backup_segmentation(points):
    """Pure-numpy recursive binary segmentation minimizing SSE with BIC stopping."""
    n = len(points)
    if n < 10:
        return []
    clean = np.array([pt["clean_auc"] for pt in points], dtype=np.float64)
    prefix_sum = np.concatenate(([0.0], np.cumsum(clean)))
    prefix_sq = np.concatenate(([0.0], np.cumsum(clean * clean)))

    min_size = max(3, min(5, n // 6))
    breakpoints = [0, n]
    stack = [(0, n, 0)]
    max_depth = 5
    while stack:
        a, b, depth = stack.pop()
        if depth >= max_depth:
            continue
        split_k = _optimal_split_bic(prefix_sum, prefix_sq, a, b, min_size=min_size)
        if split_k is not None:
            breakpoints.append(split_k)
            stack.append((a, split_k, depth + 1))
            stack.append((split_k, b, depth + 1))

    breakpoints = sorted(set(breakpoints))
    seg_medians = [
        float(np.median(clean[a:b])) for a, b in zip(breakpoints[:-1], breakpoints[1:], strict=True)
    ]
    if len(seg_medians) < 2:
        return []

    baseline = min(seg_medians)
    high = max(seg_medians)
    if high - baseline <= 1e-9:
        return []
    low_vals = clean[clean <= np.median(clean)]
    mad_low = 1.4826 * float(np.median(np.abs(low_vals - np.median(low_vals))))
    blank_cutoff = baseline + max(3.5 * mad_low, 0.1 * (high - baseline))

    merged = []
    for (a, b), med in zip(
        zip(breakpoints[:-1], breakpoints[1:], strict=True), seg_medians, strict=True
    ):
        z_type = "blank" if med <= blank_cutoff else "sample"
        if merged and merged[-1][0] == z_type:
            merged[-1] = (z_type, merged[-1][1], b - 1)
        else:
            merged.append((z_type, a, b - 1))

    return _finalize_zones(merged, points, min_points=2)


def detect_calibration_zones(points, configurations=None, detection_mode="auto", element=None):
    """Detect blank and sample plateaus using primary derivative and backup methods."""
    if detection_mode not in {"auto", "primary", "backup"}:
        raise ValueError("Invalid detection_mode")

    if detection_mode == "primary":
        return _detect_primary_derivative(points), "primary_derivative"

    if detection_mode == "backup":
        zones = _detect_backup_grid(points)
        if sum(1 for z in zones if z["type"] == "sample") >= 2:
            return zones, "backup_grid"
        seg_zones = _detect_backup_segmentation(points)
        if sum(1 for z in seg_zones if z["type"] == "sample") > sum(
            1 for z in zones if z["type"] == "sample"
        ):
            return seg_zones, "backup_segmentation"
        return zones, "backup_grid"

    # detection_mode == "auto"
    guided = _detect_guided_config(points, configurations, element=element)
    if sum(1 for z in guided if z["type"] == "sample") >= 2:
        return guided, "guided_config"

    primary = _detect_primary_derivative(points)
    if sum(1 for z in primary if z["type"] == "sample") >= 2:
        return primary, "primary_derivative"

    grid = _detect_backup_grid(points)
    if sum(1 for z in grid if z["type"] == "sample") >= 2:
        return grid, "backup_grid"

    seg = _detect_backup_segmentation(points)
    candidates = [
        ("primary_derivative", primary),
        ("backup_grid", grid),
        ("backup_segmentation", seg),
        ("guided_config", guided),
    ]
    best_method, best_zones = max(
        candidates, key=lambda item: sum(1 for z in item[1] if z["type"] == "sample")
    )
    return best_zones, best_method


def _extract_concentration(zone, cfg_map, element):
    if zone.get("concentration") is not None:
        return float(zone["concentration"])
    cid = zone.get("configuration_id")
    if not cid or cid not in cfg_map or not element:
        return None
    meta = cfg_map[cid].get("metadata") or {}
    return _parse_composition_ppm(meta.get("pattern_composition"), element)


def integrate_curve_window(times, values, t_start, t_end):
    """Integrate the piecewise-linear curve (times, values) over [t_start, t_end].

    Uses linear interpolation at exact window boundaries and the trapezoidal rule,
    so the resulting area depends only on the continuous smoothed curve and the
    window duration — invariant to the number of discrete spectra inside.
    """
    t_arr = np.asarray(times, dtype=np.float64)
    v_arr = np.asarray(values, dtype=np.float64)
    if t_arr.size < 2 or t_end <= t_start:
        return 0.0
    t_a = max(float(t_start), float(t_arr[0]))
    t_b = min(float(t_end), float(t_arr[-1]))
    if t_b <= t_a:
        return 0.0
    y_a = float(np.interp(t_a, t_arr, v_arr))
    y_b = float(np.interp(t_b, t_arr, v_arr))
    interior = (t_arr > t_a) & (t_arr < t_b)
    xs = np.concatenate(([t_a], t_arr[interior], [t_b]))
    ys = np.concatenate(([y_a], v_arr[interior], [y_b]))
    return float(np.sum((ys[:-1] + ys[1:]) * np.diff(xs) / 2))


def _normalize_excluded_zone_indices(raw_values):
    """Validate and sort a collection of non-negative sample zone indices."""
    if raw_values is None:
        return []
    if isinstance(raw_values, (str, bytes)) or not isinstance(raw_values, (list, tuple, set)):
        raise ValueError("excluded_zone_indices must be a list of non-negative integers")
    normalized = set()
    for val in raw_values:
        if isinstance(val, bool) or not isinstance(val, (int, np.integer)):
            raise ValueError("excluded_zone_indices must contain non-negative integers")
        idx = int(val)
        if idx < 0:
            raise ValueError("excluded_zone_indices must contain non-negative integers")
        normalized.add(idx)
    return sorted(normalized)


def _normalize_pulse_centers(raw_mapping):
    """Validate and sort a mapping of zone_index -> manual pulse center time (s)."""
    if raw_mapping is None or raw_mapping == {}:
        return {}
    if not isinstance(raw_mapping, dict):
        raise ValueError(
            "pulse_centers_s must map non-negative integer zone indices to finite times in seconds"
        )
    normalized = {}
    for raw_key, raw_val in raw_mapping.items():
        if isinstance(raw_key, bool):
            raise ValueError(
                "pulse_centers_s must map non-negative integer zone indices "
                "to finite times in seconds"
            )
        if isinstance(raw_key, (int, np.integer)):
            idx = int(raw_key)
        elif isinstance(raw_key, str):
            stripped = raw_key.strip()
            if not stripped.isdigit() or not stripped.isascii():
                raise ValueError(
                    "pulse_centers_s must map non-negative integer zone indices "
                    "to finite times in seconds"
                )
            idx = int(stripped)
        else:
            raise ValueError(
                "pulse_centers_s must map non-negative integer zone indices "
                "to finite times in seconds"
            )
        if idx < 0:
            raise ValueError(
                "pulse_centers_s must map non-negative integer zone indices "
                "to finite times in seconds"
            )
        if isinstance(raw_val, bool) or not isinstance(
            raw_val, (int, float, np.integer, np.floating)
        ):
            raise ValueError(
                "pulse_centers_s must map non-negative integer zone indices "
                "to finite times in seconds"
            )
        center_val = float(raw_val)
        if not math.isfinite(center_val):
            raise ValueError(
                "pulse_centers_s must map non-negative integer zone indices "
                "to finite times in seconds"
            )
        normalized[idx] = center_val
    return dict(sorted(normalized.items()))


def _normalize_pulse_feet(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("pulse_feet_s must map pulse indices to left and right times")
    result = {}
    for key, feet in raw.items():
        if isinstance(key, bool) or not str(key).isdigit() or not isinstance(feet, dict):
            raise ValueError("Invalid pulse feet")
        left, right = feet.get("left"), feet.get("right")
        if (
            isinstance(left, bool)
            or isinstance(right, bool)
            or not isinstance(left, (int, float))
            or not isinstance(right, (int, float))
            or not math.isfinite(left)
            or not math.isfinite(right)
            or left >= right
        ):
            raise ValueError("Pulse feet require finite left < right times")
        result[int(key)] = {"left": float(left), "right": float(right)}
    return result


def _apply_centered_pulse_windows(
    points,
    zones,
    window_duration_s=None,
    foot_threshold=0.10,
    excluded_zone_indices=None,
    pulse_centers_s=None,
    pulse_feet_s=None,
):
    """Use the median detected foot width unless an explicit common window is given."""
    excluded_set = set(_normalize_excluded_zone_indices(excluded_zone_indices))
    center_overrides = _normalize_pulse_centers(pulse_centers_s)
    feet_overrides = _normalize_pulse_feet(pulse_feet_s)
    sample_positions = [idx for idx, z in enumerate(zones) if z["type"] == "sample"]
    if not sample_positions or len(points) < 2:
        return None

    n = len(points)
    times = np.array([pt["time_s"] for pt in points], dtype=np.float64)
    t_min = float(times[0])
    t_max = float(times[-1])
    t_mono = times.copy()
    for i in range(1, n):
        if t_mono[i] <= t_mono[i - 1]:
            t_mono[i] = t_mono[i - 1] + 1e-6
    smooth = np.array([pt["smooth_auc"] for pt in points], dtype=np.float64)
    ds_dt = np.gradient(smooth, t_mono)

    widths = []
    all_widths = []
    prev_foot_right_idx = None
    for pos_idx, z_idx in enumerate(sample_positions):
        zone = zones[z_idx]
        z_start = int(zone["start_idx"])
        z_end = int(zone["end_idx"])

        prev_sample_end = zones[sample_positions[pos_idx - 1]]["end_idx"] if pos_idx > 0 else 0
        next_sample_start = (
            zones[sample_positions[pos_idx + 1]]["start_idx"]
            if pos_idx + 1 < len(sample_positions)
            else n - 1
        )

        # Allow searching slightly into adjacent blank regions for rising/falling feet
        # (and into the following blank for hydraulic lag), without crossing into
        # neighboring sample pulses or preceding pulses' already-detected right foot.
        if z_idx > 0 and zones[z_idx - 1]["type"] == "blank":
            prev_blank = zones[z_idx - 1]
            search_lo = max(
                int(prev_sample_end),
                (int(prev_blank["start_idx"]) + int(prev_blank["end_idx"])) // 2,
            )
        else:
            search_lo = z_start

        if prev_foot_right_idx is not None:
            search_lo = max(search_lo, prev_foot_right_idx)

        if z_idx + 1 < len(zones) and zones[z_idx + 1]["type"] == "blank":
            next_blank = zones[z_idx + 1]
            peak_hi = min(int(next_sample_start), int(next_blank["end_idx"]))
            search_hi = min(int(next_sample_start), int(next_blank["end_idx"]))
        else:
            peak_hi = z_end
            search_hi = z_end

        peak_lo = (
            max(z_start, prev_foot_right_idx)
            if (prev_foot_right_idx is not None and prev_foot_right_idx <= peak_hi)
            else z_start
        )
        search_lo = max(0, min(search_lo, peak_lo))
        peak_hi = max(peak_lo, min(peak_hi, n - 1))
        search_hi = max(peak_hi, min(search_hi, n - 1))

        peak_idx = peak_lo + int(np.argmax(smooth[peak_lo : peak_hi + 1]))

        # Left foot: walk backwards from steepest rising slope between the pre-pulse valley
        # and the peak until derivative drops below foot_threshold * max_rise.
        foot_left_idx = peak_lo
        if peak_idx > search_lo:
            valley_idx = search_lo + int(np.argmin(smooth[search_lo : peak_idx + 1]))
            if peak_idx > valley_idx:
                rise_seg = ds_dt[valley_idx : peak_idx + 1]
                rise_rel = int(np.argmax(rise_seg))
                max_rise = float(rise_seg[rise_rel])
                if max_rise > 0:
                    idx = valley_idx + rise_rel
                    thr = foot_threshold * max_rise
                    while idx > valley_idx and ds_dt[idx - 1] > thr:
                        idx -= 1
                    foot_left_idx = idx

        # Right foot: walk forwards from steepest falling slope between peak and
        # post-pulse valley until -derivative drops below foot_threshold * max_fall.
        # A delayed maximum without a falling foot is ambiguous. Preserve the
        # established fallback and flag it for manual review.
        delayed_peak = peak_idx > z_end + max(1, (z_end - z_start) // 4)
        foot_right_idx = z_end
        found_right_foot = False
        if search_hi > peak_idx:
            post_valley_idx = peak_idx + int(np.argmin(smooth[peak_idx : search_hi + 1]))
            if post_valley_idx > peak_idx:
                fall_seg = -ds_dt[peak_idx : post_valley_idx + 1]
                fall_rel = int(np.argmax(fall_seg))
                max_fall = float(fall_seg[fall_rel])
                if max_fall > 0:
                    idx = peak_idx + fall_rel
                    thr = foot_threshold * max_fall
                    while idx < post_valley_idx and -ds_dt[idx + 1] > thr:
                        idx += 1
                    foot_right_idx = idx
                    found_right_foot = True

        zone["foot_right_unresolved"] = bool(delayed_peak and not found_right_foot)

        prev_foot_right_idx = foot_right_idx

        foot_left_s = float(times[foot_left_idx])
        foot_right_s = float(times[foot_right_idx])
        if foot_right_s <= foot_left_s:
            foot_left_s = float(zone["start_time_s"])
            foot_right_s = float(zone["end_time_s"])

        auto_left_s, auto_right_s = foot_left_s, foot_right_s
        manual_feet = feet_overrides.get(int(zone["zone_index"]))
        if manual_feet:
            foot_left_s, foot_right_s = manual_feet["left"], manual_feet["right"]
            if foot_left_s < t_min or foot_right_s > t_max:
                raise ValueError("Pulse feet must lie within the chronogram")

        center_s = 0.5 * (foot_left_s + foot_right_s)
        zone["foot_left_s"] = foot_left_s
        zone["foot_right_s"] = foot_right_s
        zone["auto_foot_left_s"] = auto_left_s
        zone["auto_foot_right_s"] = auto_right_s
        zone["feet_overridden"] = bool(manual_feet)
        zone["auto_center_time_s"] = 0.5 * (auto_left_s + auto_right_s)
        z_key = int(zone["zone_index"])
        if z_key in center_overrides and not manual_feet:
            override_t = max(t_min, min(t_max, float(center_overrides[z_key])))
            zone["center_time_s"] = override_t
            zone["center_overridden"] = True
        else:
            zone["center_time_s"] = center_s
            zone["center_overridden"] = False

        if foot_right_s > foot_left_s:
            pulse_w = foot_right_s - foot_left_s
            all_widths.append(pulse_w)
            if zone["zone_index"] not in excluded_set:
                widths.append(pulse_w)

    if window_duration_s is not None:
        fixed_w = float(window_duration_s)
    elif widths:
        fixed_w = float(np.median(widths))
    elif all_widths:
        fixed_w = float(np.median(all_widths))
    else:
        return None

    if not math.isfinite(fixed_w) or fixed_w <= 0:
        return None

    total_span = t_max - t_min
    if total_span <= 0:
        return None
    fixed_w = min(fixed_w, total_span)

    for z_idx in sample_positions:
        zone = zones[z_idx]
        center_s = zone["center_time_s"]
        win_start = center_s - 0.5 * fixed_w
        win_end = center_s + 0.5 * fixed_w
        if win_start < t_min:
            win_start = t_min
            win_end = min(t_max, t_min + fixed_w)
        elif win_end > t_max:
            win_end = t_max
            win_start = max(t_min, t_max - fixed_w)

        area = integrate_curve_window(times, smooth, win_start, win_end)

        in_win = [
            pt
            for pt in points
            if not pt.get("is_interpolated", False)
            and win_start - 1e-12 <= pt["time_s"] <= win_end + 1e-12
        ]
        if len(in_win) >= 2:
            residuals = np.array(
                [pt["clean_auc"] - pt["smooth_auc"] for pt in in_win], dtype=np.float64
            )
            sigma_r = float(np.std(residuals, ddof=1))
            area_std = float(sigma_r * ((win_end - win_start) / math.sqrt(len(in_win))))
            pulse_span_s = float(in_win[-1]["time_s"] - in_win[0]["time_s"])
        else:
            area_std = 0.0
            pulse_span_s = 0.0

        zone["core_start_s"] = float(win_start)
        zone["core_end_s"] = float(win_end)
        zone["window_duration_s"] = float(win_end - win_start)
        zone["pulse_span_s"] = float(pulse_span_s)
        zone["area"] = float(area)
        zone["mean"] = float(area)
        zone["std"] = float(area_std)
        zone["count"] = len(in_win)
        zone["core_values"] = [float(pt["clean_auc"]) for pt in in_win]

    return float(fixed_w)


CALIBRATION_MAX_RSD_PCT = 20.0


def fit_wls_regression(
    zones,
    configurations=None,
    element=None,
    blank_std=None,
    excluded_zone_indices=None,
):
    """Group sample zones into levels and fit WLS directly on active sample responses."""
    excluded_set = set(_normalize_excluded_zone_indices(excluded_zone_indices))
    for z in zones:
        z["repetition_index"] = None
        z["excluded"] = False

    cfg_map = _normalize_configs(configurations)
    sample_zones = [
        z for z in zones if z["type"] == "sample" and (z.get("area") is not None or z["count"] > 0)
    ]
    if not sample_zones:
        return [], None

    explicit_concs = [_extract_concentration(z, cfg_map, element) for z in sample_zones]
    use_explicit = all(c is not None for c in explicit_concs) and len(set(explicit_concs)) >= 2

    grouped = {}
    if use_explicit:
        sorted_concs = sorted(set(explicit_concs))
        conc_to_level = {conc: idx + 1 for idx, conc in enumerate(sorted_concs)}
        for zone, conc in zip(sample_zones, explicit_concs, strict=True):
            lvl = conc_to_level[conc]
            zone["level_index"] = lvl
            zone["concentration"] = conc
            grouped.setdefault(lvl, {"concentration": conc, "zones": []})["zones"].append(zone)
    else:
        for idx, zone in enumerate(sample_zones):
            lvl = idx + 1
            conc = float(lvl)
            zone["level_index"] = lvl
            zone["concentration"] = conc
            grouped[lvl] = {"concentration": conc, "zones": [zone]}

    levels = []
    for lvl in sorted(grouped):
        lvl_zones = grouped[lvl]["zones"]
        for rep_idx, zone in enumerate(lvl_zones, start=1):
            zone["repetition_index"] = rep_idx
            zone["excluded"] = zone["zone_index"] in excluded_set

        active_zones = [z for z in lvl_zones if not z["excluded"]]
        if not active_zones:
            continue

        use_integrated = all(z.get("area") is not None for z in active_zones)
        if use_integrated:
            areas = np.array([float(z["area"]) for z in active_zones], dtype=np.float64)
            mean_val = float(np.mean(areas))
            if areas.size > 1:
                std_val = float(np.std(areas, ddof=1))
            else:
                std_val = float(active_zones[0].get("std", 0.0))
            count_val = int(sum(int(z.get("count", 0)) for z in active_zones))
        else:
            all_vals = []
            for z in active_zones:
                all_vals.extend(z.get("core_values", []))
            vals = np.array(all_vals, dtype=np.float64)
            mean_val = float(np.mean(vals))
            std_val = float(np.std(vals, ddof=1)) if vals.size > 1 else 0.0
            count_val = int(vals.size)

        rsd = (
            100.0 * std_val / abs(mean_val)
            if use_integrated and len(active_zones) >= 2 and abs(mean_val) > 1e-12
            else None
        )
        # A near-zero mean with nonzero dispersion is not a reliable level.
        rsd_exceeded = (
            use_integrated
            and len(active_zones) >= 2
            and (
                (rsd is not None and rsd > CALIBRATION_MAX_RSD_PCT)
                or (abs(mean_val) <= 1e-12 and std_val > 1e-12)
            )
        )
        levels.append(
            {
                "level_index": lvl,
                "concentration": grouped[lvl]["concentration"],
                "mean": mean_val,
                "std": std_val,
                "count": count_val,
                "pulse_count": len(active_zones),
                "total_pulse_count": len(lvl_zones),
                "rsd_pct": rsd,
                "excluded_rsd": rsd_exceeded,
                "weight": None if rsd_exceeded else 1.0,
            }
        )

    fitted_levels = [lvl for lvl in levels if not lvl["excluded_rsd"]]
    if len(fitted_levels) < 2:
        return levels, None

    means = np.array([lvl["mean"] for lvl in fitted_levels], dtype=np.float64)
    stds = np.array([lvl["std"] for lvl in fitted_levels], dtype=np.float64)
    concs = np.array([lvl["concentration"] for lvl in fitted_levels], dtype=np.float64)

    if np.all(stds <= 0):
        weights = np.ones_like(stds)
    else:
        max_mean = float(np.max(np.abs(means))) if means.size else 0.0
        floor = max(1e-12, (0.01 * max_mean) ** 2)
        weights = 1.0 / np.maximum(stds * stds, floor)

    for lvl, w in zip(fitted_levels, weights, strict=True):
        lvl["weight"] = float(w)

    w_sum = float(np.sum(weights))
    x_bar = float(np.sum(weights * concs) / w_sum)
    y_bar = float(np.sum(weights * means) / w_sum)
    dx = concs - x_bar
    dy = means - y_bar
    denom = float(np.sum(weights * dx * dx))
    if denom <= 0:
        return levels, None

    # Fit WLS directly on sample level AUCs vs concentrations (do NOT subtract blank).
    slope = float(np.sum(weights * dx * dy) / denom)
    intercept = float(y_bar - slope * x_bar)
    pred = slope * concs + intercept
    ss_res = float(np.sum(weights * (means - pred) ** 2))
    ss_tot = float(np.sum(weights * (means - y_bar) ** 2))
    r2 = float(1.0 - ss_res / ss_tot) if ss_tot > 0 else 1.0

    lod = None
    loq = None
    if slope > 0 and blank_std is not None and blank_std > 0:
        lod = float(3.0 * blank_std / slope)
        loq = float(10.0 * blank_std / slope)

    regression = {
        "method": "wls",
        "slope": slope,
        "intercept": intercept,
        "r2": r2,
        "lod": lod,
        "loq": loq,
    }
    return levels, regression


def _extract_total_flow(zone, cfg_map):
    """Return total liquid flow (mL/min) for a sample zone from plan or config."""
    existing = zone.get("total_flow_ml_min")
    if (
        isinstance(existing, (int, float))
        and not isinstance(existing, bool)
        and math.isfinite(existing)
        and existing > 0
    ):
        return float(existing)
    cid = zone.get("configuration_id")
    if not cid or cid not in cfg_map:
        return None
    raw_flow = cfg_map[cid].get("flow")
    if raw_flow in (None, ""):
        return None
    try:
        if isinstance(raw_flow, dict):
            norm = {}
            for k, v in raw_flow.items():
                if isinstance(v, bool):
                    continue
                fv = float(v)
                if math.isfinite(fv):
                    norm[str(k).strip()] = fv
            if norm.get("1", 0.0) > 0 and norm.get("3", 0.0) > 0 and norm.get("4", 0.0) > 0:
                return float(norm["1"] + norm["4"])
            vals = list(norm.values())
        elif isinstance(raw_flow, (list, tuple)):
            vals = [float(x) for x in raw_flow if not isinstance(x, bool)]
        elif isinstance(raw_flow, (int, float)) and not isinstance(raw_flow, bool):
            vals = [float(raw_flow)]
        else:
            vals = [
                float(x.strip()) for x in str(raw_flow).replace(";", ",").split(",") if x.strip()
            ]
    except (ValueError, TypeError):
        return None
    total = float(sum(v for v in vals if math.isfinite(v) and v > 0))
    return total if total > 0 else None


def analyze_calibration_chronogram(
    measurements,
    wavelength_min,
    wavelength_max,
    *,
    configurations=None,
    missing_frames=None,
    smoothing_window=15,
    detection_mode="auto",
    element=None,
    window_duration_s=None,
    excluded_zone_indices=None,
    pulse_centers_s=None,
    pulse_feet_s=None,
    precomputed_areas=None,
):
    """Run full chronogram computation, zone detection, fixed-window integration, and WLS."""
    excluded_indices = _normalize_excluded_zone_indices(excluded_zone_indices)
    center_overrides = _normalize_pulse_centers(pulse_centers_s)
    feet_overrides = _normalize_pulse_feet(pulse_feet_s)
    warnings = []
    if missing_frames:
        warnings.append(
            f"Run contains {len(missing_frames)} missing frame(s); "
            "interpolated points are excluded from plateau statistics."
        )

    kwargs = {"missing_frames": missing_frames}
    if precomputed_areas is not None:
        kwargs["precomputed_areas"] = precomputed_areas
    points = compute_chronogram(measurements, wavelength_min, wavelength_max, **kwargs)
    if not points:
        return {
            "method_used": "none",
            "window_duration_s": None,
            "total_flow_ml_min": None,
            "pulse_volume_ml": None,
            "excluded_zone_indices": [],
            "pulse_centers_s": {},
            "warnings": ["No measurements available for chronogram analysis."],
            "points": [],
            "zones": [],
            "blank": {"mean": None, "std": None, "count": 0},
            "levels": [],
            "regression": None,
        }

    raw_auc = [pt["auc"] for pt in points]
    clean_auc = _median_filter_1d(raw_auc, window=5)
    smooth_auc = smooth_signal(clean_auc, window=smoothing_window, method="movmean")
    for pt, clean_val, smooth_val in zip(points, clean_auc, smooth_auc, strict=True):
        pt["clean_auc"] = float(clean_val)
        pt["smooth_auc"] = float(smooth_val)
        pt["zone_type"] = None
        pt["level_index"] = None

    zones, method_used = detect_calibration_zones(
        points, configurations=configurations, detection_mode=detection_mode, element=element
    )

    window_used_s = _apply_centered_pulse_windows(
        points,
        zones,
        window_duration_s=window_duration_s,
        excluded_zone_indices=excluded_indices,
        pulse_centers_s=center_overrides,
        pulse_feet_s=feet_overrides,
    )
    windows = [z for z in zones if z["type"] == "sample" and z.get("area") is not None]
    for zone in windows:
        if zone.get("foot_right_unresolved"):
            warnings.append(
                f"Pulse {zone['zone_index']} has a delayed maximum without a resolved falling "
                "foot; the integration center is uncertain. Inspect it and adjust manually "
                "if needed."
            )
    for left, right in zip(windows, windows[1:], strict=False):
        if left["core_end_s"] > right["core_start_s"]:
            warnings.append(
                f"Integration windows for pulses {left['zone_index']} and {right['zone_index']} "
                "overlap; inspect the pulse centers and window duration before using the "
                "calibration."
            )
    active_center_overrides = {
        str(z["zone_index"]): float(z["center_time_s"])
        for z in zones
        if z["type"] == "sample" and z.get("center_overridden")
    }
    if active_center_overrides:
        warnings.append(
            f"Manual window center override applied to {len(active_center_overrides)} pulse(s)."
        )

    excluded_set = set(excluded_indices)
    cfg_map = _normalize_configs(configurations)
    sample_flows = []
    sample_volumes = []
    for zone in zones:
        if zone["type"] != "sample":
            continue
        flow_val = _extract_total_flow(zone, cfg_map)
        zone["total_flow_ml_min"] = flow_val
        span_s = zone.get("pulse_span_s")
        is_excluded = zone["zone_index"] in excluded_set
        if flow_val is not None and not is_excluded:
            sample_flows.append(flow_val)
        if flow_val is not None and span_s is not None and span_s > 0:
            vol_ml = float(flow_val * (span_s / 60.0))
            zone["pulse_volume_ml"] = vol_ml
            if not is_excluded:
                sample_volumes.append(vol_ml)
        else:
            zone["pulse_volume_ml"] = None

    total_flow_ml_min = float(np.median(sample_flows)) if sample_flows else None
    pulse_volume_ml = float(np.median(sample_volumes)) if sample_volumes else None

    sample_windows = [
        (z["core_start_s"], z["core_end_s"])
        for z in zones
        if z["type"] == "sample" and z.get("area") is not None
    ]
    blank_pts = []
    for zone in zones:
        if zone["type"] != "blank":
            continue
        for i in range(zone["start_idx"], zone["end_idx"] + 1):
            pt = points[i]
            if pt.get("is_interpolated", False):
                continue
            t_pt = pt["time_s"]
            if any(ws - 1e-12 <= t_pt <= we + 1e-12 for ws, we in sample_windows):
                continue
            blank_pts.append(pt)

    if blank_pts:
        blank_arr = np.array([pt["clean_auc"] for pt in blank_pts], dtype=np.float64)
        b_mean_pt = float(np.mean(blank_arr))
        b_std_pt = float(np.std(blank_arr, ddof=1)) if blank_arr.size > 1 else 0.0
        if window_used_s is not None and window_used_s > 0:
            real_times = np.array(
                [pt["time_s"] for pt in points if not pt.get("is_interpolated", False)],
                dtype=np.float64,
            )
            diffs = np.diff(real_times)
            pos_diffs = diffs[diffs > 0]
            median_dt = float(np.median(pos_diffs)) if pos_diffs.size > 0 else 1.0
            n_per_win = max(1.0, window_used_s / median_dt)
            b_mean_area = float(b_mean_pt * window_used_s)
            b_std_area = float(b_std_pt * (window_used_s / math.sqrt(n_per_win)))
            blank = {
                "mean": b_mean_area,
                "std": b_std_area,
                "mean_auc": b_mean_pt,
                "std_auc": b_std_pt,
                "count": int(blank_arr.size),
            }
        else:
            blank = {
                "mean": b_mean_pt,
                "std": b_std_pt,
                "count": int(blank_arr.size),
            }
    else:
        blank = {"mean": None, "std": None, "count": 0}
        warnings.append("No blank plateau detected; LOD/LOQ unavailable.")

    levels, regression = fit_wls_regression(
        zones,
        configurations=configurations,
        element=element,
        blank_std=blank["std"],
        excluded_zone_indices=excluded_indices,
    )
    active_excluded = sorted(
        z["zone_index"] for z in zones if z["type"] == "sample" and z.get("excluded")
    )
    if active_excluded:
        warnings.append(
            f"Excluded {len(active_excluded)} calibration sample repetition(s) from regression."
        )
    excluded_levels = [level for level in levels if level.get("excluded_rsd")]
    if excluded_levels:
        names = ", ".join(f"L{level['level_index']}" for level in excluded_levels)
        warnings.append(
            f"Calibration levels {names} excluded: repetition RSD exceeds "
            f"{CALIBRATION_MAX_RSD_PCT:g}% or mean is near zero."
        )
    if len([level for level in levels if not level.get("excluded_rsd")]) < 2:
        warnings.append("Fewer than 2 accepted concentration levels; regression omitted.")

    for zone in zones:
        for i in range(zone["start_idx"], zone["end_idx"] + 1):
            points[i]["zone_type"] = zone["type"]
            points[i]["level_index"] = zone["level_index"]

    public_zones = [
        {
            "zone_index": z["zone_index"],
            "type": z["type"],
            "start_time_s": z["start_time_s"],
            "end_time_s": z["end_time_s"],
            "foot_left_s": z.get("foot_left_s"),
            "foot_right_s": z.get("foot_right_s"),
            "auto_foot_left_s": z.get("auto_foot_left_s"),
            "auto_foot_right_s": z.get("auto_foot_right_s"),
            "feet_overridden": bool(z.get("feet_overridden", False)),
            "foot_right_unresolved": bool(z.get("foot_right_unresolved", False)),
            "auto_center_time_s": z.get("auto_center_time_s"),
            "center_time_s": z.get("center_time_s"),
            "center_overridden": bool(z.get("center_overridden", False)),
            "core_start_s": z["core_start_s"],
            "core_end_s": z["core_end_s"],
            "window_duration_s": z.get("window_duration_s"),
            "pulse_span_s": z.get("pulse_span_s"),
            "total_flow_ml_min": z.get("total_flow_ml_min"),
            "pulse_volume_ml": z.get("pulse_volume_ml"),
            "area": z.get("area"),
            "mean": z["mean"],
            "std": z["std"],
            "count": z["count"],
            "level_index": z["level_index"],
            "repetition_index": z.get("repetition_index"),
            "excluded": bool(z.get("excluded", False)),
            "concentration": z["concentration"],
        }
        for z in zones
    ]
    public_points = [
        {
            "timestamp": pt["timestamp"],
            "time_s": pt["time_s"],
            "auc": pt["auc"],
            "clean_auc": pt["clean_auc"],
            "smooth_auc": pt["smooth_auc"],
            "configuration_id": pt["configuration_id"],
            "zone_type": pt["zone_type"],
            "level_index": pt["level_index"],
            "is_interpolated": pt["is_interpolated"],
        }
        for pt in points
    ]

    return {
        "method_used": method_used,
        "window_duration_s": window_used_s,
        "total_flow_ml_min": total_flow_ml_min,
        "pulse_volume_ml": pulse_volume_ml,
        "excluded_zone_indices": active_excluded,
        "pulse_centers_s": active_center_overrides,
        "pulse_feet_s": {
            str(z["zone_index"]): {"left": z["foot_left_s"], "right": z["foot_right_s"]}
            for z in zones
            if z["type"] == "sample" and z.get("feet_overridden")
        },
        "warnings": warnings,
        "points": public_points,
        "zones": public_zones,
        "blank": blank,
        "levels": levels,
        "regression": regression,
    }
