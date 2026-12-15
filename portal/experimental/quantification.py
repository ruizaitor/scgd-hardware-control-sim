"""Pure-numpy sample chronogram quantification, dilution math, and QC metrics."""

from __future__ import annotations

import math

import numpy as np

from portal.calibrations.analysis import (
    _apply_centered_pulse_windows,
    _detect_backup_grid,
    _detect_backup_segmentation,
    _detect_guided_chronogram_plan,
    _detect_primary_derivative,
    _extract_total_flow,
    _median_filter_1d,
    _normalize_configs,
    _normalize_pulse_feet,
    _parse_chronogram_plan_field,
    _parse_stage_duration,
    _parse_stage_flows,
    _stage_has_valid_frames,
    _stage_is_sample,
    analyze_calibration_chronogram,
    compute_chronogram,
    smooth_signal,
)

__all__ = [
    "DEFAULT_VALIDATION_COMPOSITION",
    "analyze_sample_chronogram",
    "check_instrumental_compatibility",
    "enrich_wls_regression",
    "quantify_sample_against_calibration",
]

DEFAULT_VALIDATION_COMPOSITION: dict[str, float] = {
    "Cu": 216.0,
    "Mn": 216.0,
    "Cd": 218.0,
    "Li": 102.0,
    "Mg": 100.0,
}


def _finite_float(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _extract_position(config):
    if not isinstance(config, dict):
        return {"x": None, "y": None, "z": None}
    nested = config.get("position")
    if not isinstance(nested, dict):
        nested = {}
    pos = {}
    for axis in ("x", "y", "z"):
        val = None
        for key in (f"position_{axis}", f"{axis}_position", axis, axis.upper()):
            if key in config and config[key] not in (None, ""):
                val = config[key]
                break
        if val is None:
            for key in (axis, axis.upper()):
                if key in nested and nested[key] not in (None, ""):
                    val = nested[key]
                    break
        pos[axis] = _finite_float(val)
    return pos


def _primary_config(configs):
    cfg_map = _normalize_configs(configs)
    if not cfg_map:
        return None
    for cid in sorted(cfg_map):
        cfg = cfg_map[cid]
        meta = cfg.get("metadata") or {}
        if _parse_chronogram_plan_field(meta.get("chronogram_plan")) is not None:
            return cfg
    first_cid = sorted(cfg_map)[0]
    return cfg_map[first_cid]


def _extract_stage_flows(stage):
    """Extract blank/sample flows and dilution factor from a chronogram_plan stage."""
    flows = _parse_stage_flows(stage)
    if not flows:
        return None
    q_blank = float(flows.get(1, 0.0))
    # TODO(V2): When V2 is repaired and sample lines L2/L3 are enabled for sample
    # runs, inspect active L2/L3 line flow in addition to MPV=2 / L4.
    q_sample = float(flows.get(4, 0.0))
    total = q_blank + q_sample
    if total <= 0.0:
        return None
    return {
        "q_blank_ml_min": q_blank,
        "q_sample_ml_min": q_sample,
        "total_flow_ml_min": total,
        "dilution_factor": float(q_sample / total) if q_sample > 0.0 else 0.0,
    }


def _extract_config_flows(zone, cfg_map):
    cid = zone.get("configuration_id")
    if not cid or cid not in cfg_map:
        return None
    raw_flow = cfg_map[cid].get("flow")
    if isinstance(raw_flow, dict):
        norm = {}
        for k, v in raw_flow.items():
            fv = _finite_float(v)
            if fv is not None:
                norm[str(k).strip()] = fv
        q_blank = norm.get("1", 0.0)
        # TODO(V2): Check active L2/L3 sample line once V2 is repaired.
        q_sample = norm.get("4", 0.0)
        total = q_blank + q_sample
        if total > 0.0 and q_sample > 0.0:
            return {
                "q_blank_ml_min": float(q_blank),
                "q_sample_ml_min": float(q_sample),
                "total_flow_ml_min": float(total),
                "dilution_factor": float(q_sample / total),
            }
    total = _extract_total_flow(zone, cfg_map)
    if total is not None and total > 0.0:
        return {
            "q_blank_ml_min": None,
            "q_sample_ml_min": None,
            "total_flow_ml_min": float(total),
            "dilution_factor": None,
        }
    return None


def _attach_plan_flows_to_zones(points, zones, cfg_map):
    """Attach L1/L4 flows and dilution_factor from chronogram_plan or config."""
    real_points = [pt for pt in points if not pt.get("is_interpolated", False)]
    plan_cfg = _primary_config(cfg_map)
    plan = (
        _parse_chronogram_plan_field((plan_cfg.get("metadata") or {}).get("chronogram_plan"))
        if plan_cfg
        else None
    )

    stage_windows = []
    if plan and real_points and all(isinstance(s, dict) for s in plan):
        durations = [_parse_stage_duration(s) for s in plan]
        has_frames = [_stage_has_valid_frames(s) for s in plan]
        use_duration = all(d is not None for d in durations) and not any(has_frames)
        use_frames = all(has_frames)
        if use_duration:
            t_cursor = float(real_points[0]["time_s"])
            for idx, (stage, dur) in enumerate(zip(plan, durations, strict=True)):
                t_start = t_cursor
                t_end = t_cursor + dur
                t_cursor = t_end
                flows = _parse_stage_flows(stage)
                if _stage_is_sample(stage, flows):
                    stage_flows = _extract_stage_flows(stage)
                    if stage_flows is not None:
                        stage_windows.append((t_start, t_end, idx == len(plan) - 1, stage_flows))
        elif use_frames:
            has_explicit_frames = all(
                isinstance(pt.get("frame_index"), int)
                and not isinstance(pt.get("frame_index"), bool)
                and pt["frame_index"] >= 1
                for pt in real_points
            )
            has_interp = any(pt.get("is_interpolated", False) for pt in points)
            if has_explicit_frames or not has_interp:
                frame_times = {}
                for seq_idx, pt in enumerate(real_points, start=1):
                    f_idx = pt["frame_index"] if has_explicit_frames else seq_idx
                    frame_times[f_idx] = float(pt["time_s"])
                f_cursor = 1
                for stage in plan:
                    frames = stage["frames"]
                    f_start = f_cursor
                    f_end = f_cursor + frames - 1
                    f_cursor = f_end + 1
                    flows = _parse_stage_flows(stage)
                    if _stage_is_sample(stage, flows):
                        stage_flows = _extract_stage_flows(stage)
                        matched_times = [
                            frame_times[f] for f in range(f_start, f_end + 1) if f in frame_times
                        ]
                        if stage_flows is not None and matched_times:
                            stage_windows.append(
                                (min(matched_times), max(matched_times), False, stage_flows)
                            )

    for zone in zones:
        if zone.get("type") != "sample":
            continue
        assigned = None
        z_start = float(zone["start_time_s"])
        z_end = float(zone["end_time_s"])
        z_mid = 0.5 * (z_start + z_end)
        best_overlap = -1.0
        for t_start, t_end, is_last, st_flows in stage_windows:
            eff_end = max(t_end, z_end) if is_last else t_end
            overlap = min(z_end, eff_end) - max(z_start, t_start)
            if overlap >= -1e-9 and overlap > best_overlap:
                best_overlap = overlap
                assigned = st_flows
        if assigned is None and stage_windows:
            # Fallback to nearest stage midpoint when derivative detection shifted bounds.
            assigned = min(
                stage_windows,
                key=lambda item: abs(z_mid - 0.5 * (item[0] + item[1])),
            )[3]
        if assigned is None:
            assigned = _extract_config_flows(zone, cfg_map)
        if assigned is not None:
            zone["q_blank_ml_min"] = assigned["q_blank_ml_min"]
            zone["q_sample_ml_min"] = assigned["q_sample_ml_min"]
            zone["total_flow_ml_min"] = assigned["total_flow_ml_min"]
            zone["dilution_factor"] = assigned["dilution_factor"]
        else:
            zone.setdefault("q_blank_ml_min", None)
            zone.setdefault("q_sample_ml_min", None)
            zone.setdefault("total_flow_ml_min", zone.get("total_flow_ml_min"))
            zone.setdefault("dilution_factor", None)


def _detect_sample_zones(points, configurations=None, detection_mode="auto", element=None):
    """Detect blank/sample plateaus, accepting >= 1 sample pulse for guided plans."""
    if detection_mode not in {"auto", "primary", "backup"}:
        raise ValueError("Invalid detection_mode")

    if detection_mode == "primary":
        return _detect_primary_derivative(points), "primary_derivative"

    if detection_mode == "backup":
        zones = _detect_backup_grid(points)
        if sum(1 for z in zones if z["type"] == "sample") >= 1:
            return zones, "backup_grid"
        seg_zones = _detect_backup_segmentation(points)
        if sum(1 for z in seg_zones if z["type"] == "sample") > sum(
            1 for z in zones if z["type"] == "sample"
        ):
            return seg_zones, "backup_segmentation"
        return zones, "backup_grid"

    cfg_map = _normalize_configs(configurations)
    plan_zones = _detect_guided_chronogram_plan(points, cfg_map, element=element)
    if sum(1 for z in plan_zones if z["type"] == "sample") >= 1:
        return plan_zones, "guided_config"

    primary = _detect_primary_derivative(points)
    if sum(1 for z in primary if z["type"] == "sample") >= 1:
        return primary, "primary_derivative"

    grid = _detect_backup_grid(points)
    if sum(1 for z in grid if z["type"] == "sample") >= 1:
        return grid, "backup_grid"

    seg = _detect_backup_segmentation(points)
    candidates = [
        ("guided_config", plan_zones),
        ("primary_derivative", primary),
        ("backup_grid", grid),
        ("backup_segmentation", seg),
    ]
    best_method, best_zones = max(
        candidates, key=lambda item: sum(1 for z in item[1] if z["type"] == "sample")
    )
    return best_zones, best_method


def enrich_wls_regression(levels, regression):
    """Augment WLS regression with covariance, parameter errors, and chi2_red (r2_chi2.m)."""
    levels = [level for level in (levels or []) if not level.get("excluded_rsd")]
    if not regression or not levels or len(levels) < 2:
        return None
    concs = np.array([float(lvl["concentration"]) for lvl in levels], dtype=np.float64)
    means = np.array([float(lvl["mean"]) for lvl in levels], dtype=np.float64)
    weights = np.array([float(lvl.get("weight", 1.0)) for lvl in levels], dtype=np.float64)
    if np.any(weights <= 0) or not np.all(np.isfinite(weights)):
        weights = np.ones_like(concs)

    design = np.column_stack((concs, np.ones_like(concs)))
    xtwx = (design.T * weights) @ design
    if abs(float(np.linalg.det(xtwx))) <= 1e-18:
        raise ValueError("Calibration regression design matrix is singular")

    inv_xtwx = np.linalg.inv(xtwx)
    slope = float(regression["slope"])
    intercept = float(regression["intercept"])
    residuals = means - (slope * concs + intercept)
    dof = len(levels) - 2
    if dof > 0:
        chi2_red = float(np.sum(weights * (residuals**2)) / dof)
        cov_w = inv_xtwx * chi2_red
    else:
        chi2_red = None
        cov_w = inv_xtwx

    slope_err = float(math.sqrt(max(0.0, float(cov_w[0, 0]))))
    intercept_err = float(math.sqrt(max(0.0, float(cov_w[1, 1]))))
    cov_slope_intercept = float(cov_w[0, 1])

    enriched = dict(regression)
    enriched.update(
        {
            "slope_err": slope_err,
            "intercept_err": intercept_err,
            "cov_slope_intercept": cov_slope_intercept,
            "chi2_red": chi2_red,
            "dof": int(dof),
            "cal_min_conc": float(np.min(concs)),
            "cal_max_conc": float(np.max(concs)),
        }
    )
    return enriched


def _parse_manual_flows(manual_flows):
    if not isinstance(manual_flows, dict):
        return None
    q_blank = _finite_float(manual_flows.get("q_blank_ml_min"))
    q_sample = _finite_float(manual_flows.get("q_sample_ml_min"))
    if q_blank is None and q_sample is None:
        return None
    if q_blank is None or q_blank < 0:
        raise ValueError("manual_flows.q_blank_ml_min must be a non-negative number")
    if q_sample is None or q_sample <= 0:
        raise ValueError("manual_flows.q_sample_ml_min must be a positive number")
    total = q_blank + q_sample
    if total <= 0:
        raise ValueError("Total flow must be positive")
    return {
        "q_blank_ml_min": float(q_blank),
        "q_sample_ml_min": float(q_sample),
        "total_flow_ml_min": float(total),
        "dilution_factor": float(q_sample / total),
    }


def analyze_sample_chronogram(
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
    manual_flows=None,
    pulse_feet_s=None,
):
    """Integrate sample chronogram using a synchronized centered pulse window."""
    feet_overrides = _normalize_pulse_feet(pulse_feet_s)
    warnings = []
    if missing_frames:
        warnings.append(
            f"Sample run contains {len(missing_frames)} missing frame(s); "
            "interpolated points are excluded from statistics."
        )

    points = compute_chronogram(
        measurements, wavelength_min, wavelength_max, missing_frames=missing_frames
    )
    if not points:
        return {
            "method_used": "none",
            "window_duration_s": None,
            "natural_window_s": None,
            "total_flow_ml_min": None,
            "pulse_volume_ml": None,
            "warnings": ["No measurements available for sample chronogram analysis."],
            "points": [],
            "zones": [],
            "blank": {"mean": None, "std": None, "count": 0},
        }

    raw_auc = [pt["auc"] for pt in points]
    clean_auc = _median_filter_1d(raw_auc, window=5)
    smooth_auc = smooth_signal(clean_auc, window=smoothing_window, method="movmean")
    for pt, clean_val, smooth_val in zip(points, clean_auc, smooth_auc, strict=True):
        pt["clean_auc"] = float(clean_val)
        pt["smooth_auc"] = float(smooth_val)
        pt["zone_type"] = None
        pt["level_index"] = None

    zones, method_used = _detect_sample_zones(
        points, configurations=configurations, detection_mode=detection_mode, element=element
    )

    natural_probe = [dict(z) for z in zones]
    natural_window_s = _apply_centered_pulse_windows(
        points, natural_probe, window_duration_s=None, pulse_feet_s=feet_overrides
    )

    window_used_s = _apply_centered_pulse_windows(
        points, zones, window_duration_s=window_duration_s, pulse_feet_s=feet_overrides
    )

    cfg_map = _normalize_configs(configurations)
    _attach_plan_flows_to_zones(points, zones, cfg_map)

    parsed_manual = _parse_manual_flows(manual_flows)
    sample_flows = []
    sample_volumes = []
    for zone in zones:
        if zone["type"] != "sample":
            continue
        if parsed_manual is not None:
            zone["q_blank_ml_min"] = parsed_manual["q_blank_ml_min"]
            zone["q_sample_ml_min"] = parsed_manual["q_sample_ml_min"]
            zone["total_flow_ml_min"] = parsed_manual["total_flow_ml_min"]
            zone["dilution_factor"] = parsed_manual["dilution_factor"]
        flow_val = zone.get("total_flow_ml_min")
        span_s = zone.get("pulse_span_s")
        if flow_val is not None:
            sample_flows.append(flow_val)
        if flow_val is not None and span_s is not None and span_s > 0:
            vol_ml = float(flow_val * (span_s / 60.0))
            zone["pulse_volume_ml"] = vol_ml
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
            blank = {
                "mean": float(b_mean_pt * window_used_s),
                "std": float(b_std_pt * (window_used_s / math.sqrt(n_per_win))),
                "mean_auc": b_mean_pt,
                "std_auc": b_std_pt,
                "count": int(blank_arr.size),
            }
        else:
            blank = {"mean": b_mean_pt, "std": b_std_pt, "count": int(blank_arr.size)}
    else:
        blank = {"mean": None, "std": None, "count": 0}
        warnings.append("No blank plateau detected in sample chronogram.")

    for zone in zones:
        for i in range(zone["start_idx"], zone["end_idx"] + 1):
            points[i]["zone_type"] = zone["type"]

    public_zones = [
        {
            "zone_index": z["zone_index"],
            "type": z["type"],
            "start_time_s": z["start_time_s"],
            "end_time_s": z["end_time_s"],
            "foot_left_s": z.get("foot_left_s"),
            "foot_right_s": z.get("foot_right_s"),
            "feet_overridden": bool(z.get("feet_overridden")),
            "center_time_s": z.get("center_time_s"),
            "core_start_s": z["core_start_s"],
            "core_end_s": z["core_end_s"],
            "window_duration_s": z.get("window_duration_s"),
            "pulse_span_s": z.get("pulse_span_s"),
            "q_blank_ml_min": z.get("q_blank_ml_min"),
            "q_sample_ml_min": z.get("q_sample_ml_min"),
            "total_flow_ml_min": z.get("total_flow_ml_min"),
            "dilution_factor": z.get("dilution_factor"),
            "pulse_volume_ml": z.get("pulse_volume_ml"),
            "area": z.get("area"),
            "mean": z["mean"],
            "std": z["std"],
            "count": z["count"],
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
        "natural_window_s": natural_window_s,
        "pulse_feet_s": {
            str(z["zone_index"]): {"left": z["foot_left_s"], "right": z["foot_right_s"]}
            for z in zones
            if z["type"] == "sample" and z.get("feet_overridden")
        },
        "total_flow_ml_min": total_flow_ml_min,
        "pulse_volume_ml": pulse_volume_ml,
        "warnings": warnings,
        "points": public_points,
        "zones": public_zones,
        "blank": blank,
    }


def _fmt_pos(pos):
    if all(pos[k] is None for k in ("x", "y", "z")):
        return None
    return ", ".join(
        f"{k.upper()}={pos[k]:.3f}" if pos[k] is not None else f"{k.upper()}=—"
        for k in ("x", "y", "z")
    )


def check_instrumental_compatibility(
    cal_configs,
    sample_configs,
    *,
    cal_window_s=None,
    sample_natural_window_s=None,
    cal_total_flow=None,
    sample_total_flow=None,
):
    """Compare calibration and sample instrumental settings and pulse window parity."""
    cal_cfg = _primary_config(cal_configs) or {}
    smp_cfg = _primary_config(sample_configs) or {}

    checks = []
    warnings = []
    compatible = True

    cal_spec = str(cal_cfg.get("spectrometer") or "").strip() or None
    smp_spec = str(smp_cfg.get("spectrometer") or "").strip() or None
    if cal_spec and smp_spec and cal_spec != smp_spec:
        spec_status = "mismatch"
        spec_msg = f"Spectrometer mismatch: calibration '{cal_spec}' vs sample '{smp_spec}'."
        compatible = False
        warnings.append(spec_msg)
    elif not cal_spec or not smp_spec:
        spec_status = "warning"
        spec_msg = "Spectrometer metadata missing on one of the runs."
        warnings.append(spec_msg)
    else:
        spec_status = "ok"
        spec_msg = f"Both runs use spectrometer '{cal_spec}'."
    checks.append(
        {
            "key": "spectrometer",
            "label": "Spectrometer",
            "calibration_value": cal_spec,
            "sample_value": smp_spec,
            "status": spec_status,
            "message": spec_msg,
        }
    )

    cal_int = _finite_float(cal_cfg.get("integration_time_ms"))
    smp_int = _finite_float(smp_cfg.get("integration_time_ms"))
    if (
        cal_int is not None
        and smp_int is not None
        and not math.isclose(cal_int, smp_int, abs_tol=1e-6)
    ):
        int_status = "mismatch"
        int_msg = (
            f"Integration time mismatch: calibration {cal_int:g} ms vs sample {smp_int:g} ms. "
            "Quantification requires matching integration times."
        )
        compatible = False
        warnings.append(int_msg)
    elif cal_int is None or smp_int is None:
        int_status = "warning"
        int_msg = "Integration time metadata missing on one of the runs."
        warnings.append(int_msg)
    else:
        int_status = "ok"
        int_msg = f"Matching integration time ({cal_int:g} ms)."
    checks.append(
        {
            "key": "integration_time_ms",
            "label": "Integration time (ms)",
            "calibration_value": cal_int,
            "sample_value": smp_int,
            "status": int_status,
            "message": int_msg,
        }
    )

    cal_dark = cal_cfg.get("dark_correction")
    smp_dark = smp_cfg.get("dark_correction")
    if cal_dark is not None and smp_dark is not None and bool(cal_dark) != bool(smp_dark):
        dark_status = "warning"
        dark_msg = (
            f"Dark correction differs: calibration={bool(cal_dark)} vs sample={bool(smp_dark)}."
        )
        warnings.append(dark_msg)
    elif cal_dark is None or smp_dark is None:
        dark_status = "warning"
        dark_msg = "Dark correction metadata unavailable for one of the runs."
    else:
        dark_status = "ok"
        dark_msg = f"Dark correction {'enabled' if cal_dark else 'disabled'} on both runs."
    checks.append(
        {
            "key": "dark_correction",
            "label": "Dark correction",
            "calibration_value": cal_dark,
            "sample_value": smp_dark,
            "status": dark_status,
            "message": dark_msg,
        }
    )

    cal_pos = _extract_position(cal_cfg)
    smp_pos = _extract_position(smp_cfg)
    cal_pos_str = _fmt_pos(cal_pos)
    smp_pos_str = _fmt_pos(smp_pos)
    pos_diffs = [
        abs(cal_pos[k] - smp_pos[k])
        for k in ("x", "y", "z")
        if cal_pos[k] is not None and smp_pos[k] is not None
    ]
    if pos_diffs and max(pos_diffs) > 0.05:
        pos_status = "warning"
        pos_msg = f"Plasma observation XYZ position differs ({cal_pos_str} vs {smp_pos_str})."
        warnings.append(pos_msg)
    elif not cal_pos_str or not smp_pos_str:
        pos_status = "warning"
        pos_msg = "XYZ position metadata unavailable on one of the runs."
    else:
        pos_status = "ok"
        pos_msg = f"Matching XYZ position ({cal_pos_str})."
    checks.append(
        {
            "key": "position",
            "label": "Position XYZ (mm)",
            "calibration_value": cal_pos_str,
            "sample_value": smp_pos_str,
            "status": pos_status,
            "message": pos_msg,
        }
    )

    c_flow = _finite_float(cal_total_flow)
    s_flow = _finite_float(sample_total_flow)
    if c_flow is not None and s_flow is not None and abs(c_flow - s_flow) > 0.05:
        flow_status = "warning"
        flow_msg = (
            f"Total liquid flow differs: calibration {c_flow:.3f} vs sample {s_flow:.3f} mL/min."
        )
        warnings.append(flow_msg)
    elif c_flow is None or s_flow is None:
        flow_status = "warning"
        flow_msg = "Total flow could not be determined for one of the runs."
    else:
        flow_status = "ok"
        flow_msg = f"Matching total flow ({c_flow:.3f} mL/min)."
    checks.append(
        {
            "key": "total_flow_ml_min",
            "label": "Total flow (mL/min)",
            "calibration_value": c_flow,
            "sample_value": s_flow,
            "status": flow_status,
            "message": flow_msg,
        }
    )

    cw = _finite_float(cal_window_s)
    sw = _finite_float(sample_natural_window_s)
    if cw is not None and sw is not None and cw > 0:
        rel_diff = abs(sw - cw) / cw
        if rel_diff > 0.15:
            win_status = "warning"
            win_msg = (
                f"Natural sample pulse width ({sw:.1f} s) differs from calibration window "
                f"({cw:.1f} s) by {rel_diff * 100:.1f}%; both were integrated with {cw:.1f} s. "
                "Review the detected pulse feet."
            )
            warnings.append(win_msg)
        else:
            win_status = "ok"
            win_msg = f"Pulse widths match within tolerance (cal {cw:.1f} s, sample {sw:.1f} s)."
    else:
        win_status = "warning"
        win_msg = "Pulse window comparison unavailable."
    checks.append(
        {
            "key": "pulse_window_s",
            "label": "Pulse window (s)",
            "calibration_value": cw,
            "sample_value": sw,
            "status": win_status,
            "message": win_msg,
        }
    )

    return {"compatible": compatible, "checks": checks, "warnings": warnings}


def _range_status(c_pred, reg):
    lod = _finite_float(reg.get("lod"))
    loq = _finite_float(reg.get("loq"))
    c_min = _finite_float(reg.get("cal_min_conc"))
    c_max = _finite_float(reg.get("cal_max_conc"))
    below_lod = bool(lod is not None and c_pred < lod)
    below_loq = bool(loq is not None and c_pred < loq)
    if c_min is not None and c_pred < c_min:
        status = "extrapolated_low"
    elif c_max is not None and c_pred > c_max:
        status = "extrapolated_high"
    else:
        status = "within_range"
    return below_lod, below_loq, status


def _predict_single(area, area_std, reg):
    """Return concentration and model-only propagated standard uncertainty."""
    slope = float(reg["slope"])
    intercept = float(reg["intercept"])
    slope_err = float(reg["slope_err"])
    intercept_err = float(reg["intercept_err"])
    cov_si = float(reg["cov_slope_intercept"])

    c_plasma = float((area - intercept) / slope)
    var_term = intercept_err**2 + (slope_err * c_plasma) ** 2 + 2.0 * c_plasma * cov_si
    c_err = float((1.0 / abs(slope)) * math.sqrt(max(0.0, var_term)))
    return c_plasma, c_err


def _qc_metrics(c_plasma_pred, c_mother_pred, f_dil, known_mother_conc):
    known_mother = _finite_float(known_mother_conc)
    if known_mother is None or known_mother <= 0 or f_dil is None or f_dil <= 0:
        return {
            "c_plasma_theoretical": None,
            "c_mother_theoretical": None,
            "abs_error_plasma": None,
            "abs_error_mother": None,
            "rel_error_pct": None,
            "recovery_pct": None,
        }
    c_plasma_theo = float(known_mother * f_dil)
    abs_err_plasma = float(c_plasma_pred - c_plasma_theo)
    abs_err_mother = float(c_mother_pred - known_mother) if c_mother_pred is not None else None
    rel_err = float((abs_err_plasma / c_plasma_theo) * 100.0)
    recovery = float((c_plasma_pred / c_plasma_theo) * 100.0)
    return {
        "c_plasma_theoretical": c_plasma_theo,
        "c_mother_theoretical": float(known_mother),
        "abs_error_plasma": abs_err_plasma,
        "abs_error_mother": abs_err_mother,
        "rel_error_pct": rel_err,
        "recovery_pct": recovery,
    }


def quantify_sample_against_calibration(
    cal_measurements,
    sample_measurements,
    wavelength_min,
    wavelength_max,
    *,
    cal_configurations=None,
    sample_configurations=None,
    cal_missing_frames=None,
    sample_missing_frames=None,
    smoothing_window=15,
    detection_mode="auto",
    element=None,
    window_duration_s=None,
    known_mother_conc_mg_l=None,
    manual_flows=None,
    cal_excluded_zone_indices=None,
    cal_pulse_centers_s=None,
    cal_pulse_feet_s=None,
    sample_pulse_feet_s=None,
):
    """Calibrate with WLS, integrate sample under the same window, and compute QC metrics."""
    cal_analysis = analyze_calibration_chronogram(
        cal_measurements,
        wavelength_min,
        wavelength_max,
        configurations=cal_configurations,
        missing_frames=cal_missing_frames,
        smoothing_window=smoothing_window,
        detection_mode=detection_mode,
        element=element,
        window_duration_s=window_duration_s,
        excluded_zone_indices=cal_excluded_zone_indices,
        pulse_centers_s=cal_pulse_centers_s,
        pulse_feet_s=cal_pulse_feet_s,
    )
    enriched_reg = enrich_wls_regression(cal_analysis.get("levels"), cal_analysis.get("regression"))
    if enriched_reg is None:
        raise ValueError(
            "Selected calibration could not produce a valid WLS regression (need >= 2 levels)."
        )
    if float(enriched_reg["slope"]) <= 0:
        raise ValueError(
            f"Calibration WLS slope is non-positive ({enriched_reg['slope']:.4g}); "
            "cannot quantify sample."
        )
    cal_analysis["regression"] = enriched_reg

    locked_window_s = (
        window_duration_s if window_duration_s is not None else cal_analysis["window_duration_s"]
    )
    sample_analysis = analyze_sample_chronogram(
        sample_measurements,
        wavelength_min,
        wavelength_max,
        configurations=sample_configurations,
        missing_frames=sample_missing_frames,
        smoothing_window=smoothing_window,
        detection_mode=detection_mode,
        element=element,
        window_duration_s=locked_window_s,
        manual_flows=manual_flows,
        pulse_feet_s=sample_pulse_feet_s,
    )

    sample_zones = [
        z for z in sample_analysis["zones"] if z["type"] == "sample" and z.get("area") is not None
    ]
    if not sample_zones:
        raise ValueError("No sample pulses detected in the selected sample chronogram.")

    known_mother = _finite_float(known_mother_conc_mg_l)
    pulses = []
    groups_map = {}

    for pulse_idx, zone in enumerate(sample_zones, start=1):
        area = float(zone["area"])
        area_std = float(zone.get("std") or 0.0)
        f_dil = _finite_float(zone.get("dilution_factor"))
        q_blank = _finite_float(zone.get("q_blank_ml_min"))
        q_sample = _finite_float(zone.get("q_sample_ml_min"))
        q_total = _finite_float(zone.get("total_flow_ml_min"))

        c_plasma_pred, c_plasma_err = _predict_single(area, area_std, enriched_reg)
        if f_dil is not None and 0.0 < f_dil <= 1.0:
            c_mother_pred = float(c_plasma_pred / f_dil)
            c_mother_err = float(c_plasma_err / f_dil)
        else:
            c_mother_pred = None
            c_mother_err = None

        below_lod, below_loq, range_status = _range_status(c_plasma_pred, enriched_reg)
        qc = _qc_metrics(c_plasma_pred, c_mother_pred, f_dil, known_mother)

        pulse_entry = {
            "pulse_index": pulse_idx,
            "zone_index": zone["zone_index"],
            "start_time_s": zone["start_time_s"],
            "end_time_s": zone["end_time_s"],
            "foot_left_s": zone.get("foot_left_s"),
            "foot_right_s": zone.get("foot_right_s"),
            "feet_overridden": bool(zone.get("feet_overridden")),
            "core_start_s": zone["core_start_s"],
            "core_end_s": zone["core_end_s"],
            "window_duration_s": zone.get("window_duration_s"),
            "area": area,
            "area_std": area_std,
            "count": zone["count"],
            "q_blank_ml_min": q_blank,
            "q_sample_ml_min": q_sample,
            "total_flow_ml_min": q_total,
            "dilution_factor": f_dil,
            "c_plasma_pred": c_plasma_pred,
            "c_plasma_err": c_plasma_err,
            "c_mother_pred": c_mother_pred,
            "c_mother_err": c_mother_err,
            "below_lod": below_lod,
            "below_loq": below_loq,
            "range_status": range_status,
            **qc,
        }
        pulses.append(pulse_entry)
        zone["predicted_plasma_conc"] = c_plasma_pred
        zone["predicted_mother_conc"] = c_mother_pred

        key = (
            round(q_blank, 4) if q_blank is not None else None,
            round(q_sample, 4) if q_sample is not None else None,
        )
        groups_map.setdefault(key, []).append(pulse_entry)

    groups = []
    for group_idx, (_key, g_pulses) in enumerate(groups_map.items(), start=1):
        areas = np.array([p["area"] for p in g_pulses], dtype=np.float64)
        mean_area = float(np.mean(areas))
        if areas.size > 1:
            std_area = float(np.std(areas, ddof=1))
        else:
            std_area = float(g_pulses[0]["area_std"])

        c_plasma_vals = np.array([p["c_plasma_pred"] for p in g_pulses], dtype=np.float64)
        c_plasma_pred, c_plasma_err = _predict_single(mean_area, std_area, enriched_reg)
        c_plasma_sd_pulses = (
            float(np.std(c_plasma_vals, ddof=1)) if c_plasma_vals.size > 1 else None
        )
        if c_plasma_sd_pulses is not None and abs(c_plasma_pred) > 1e-12:
            rsd_pct = float((c_plasma_sd_pulses / abs(c_plasma_pred)) * 100.0)
        else:
            rsd_pct = None

        f_dil = g_pulses[0]["dilution_factor"]
        if f_dil is not None and 0.0 < f_dil <= 1.0:
            c_mother_pred = float(c_plasma_pred / f_dil)
            c_mother_err = float(c_plasma_err / f_dil)
        else:
            c_mother_pred = None
            c_mother_err = None

        below_lod, below_loq, range_status = _range_status(c_plasma_pred, enriched_reg)
        qc = _qc_metrics(c_plasma_pred, c_mother_pred, f_dil, known_mother)

        groups.append(
            {
                "group_index": group_idx,
                "pulse_count": len(g_pulses),
                "q_blank_ml_min": g_pulses[0]["q_blank_ml_min"],
                "q_sample_ml_min": g_pulses[0]["q_sample_ml_min"],
                "total_flow_ml_min": g_pulses[0]["total_flow_ml_min"],
                "dilution_factor": f_dil,
                "mean_area": mean_area,
                "std_area": std_area,
                "c_plasma_pred": c_plasma_pred,
                "c_plasma_err": c_plasma_err,
                "c_plasma_sd_pulses": c_plasma_sd_pulses,
                "rsd_pct": rsd_pct,
                "c_mother_pred": c_mother_pred,
                "c_mother_err": c_mother_err,
                "below_lod": below_lod,
                "below_loq": below_loq,
                "range_status": range_status,
                **qc,
            }
        )

    mother_preds = [p["c_mother_pred"] for p in pulses if p["c_mother_pred"] is not None]
    mother_errs = [p["c_mother_err"] for p in pulses if p["c_mother_err"] is not None]
    mean_mother = float(np.mean(mother_preds)) if mother_preds else None
    sd_mother = float(np.std(mother_preds, ddof=1)) if len(mother_preds) > 1 else None
    if len(mother_preds) == 1 and mother_errs:
        overall_mother_err = float(mother_errs[0])
    else:
        overall_mother_err = None

    if known_mother is not None and known_mother > 0 and mean_mother is not None:
        overall_abs_err = float(mean_mother - known_mother)
        overall_rel_err = float((overall_abs_err / known_mother) * 100.0)
        pulse_rel_errs = [abs(p["rel_error_pct"]) for p in pulses if p["rel_error_pct"] is not None]
        overall_mean_abs_rel = float(np.mean(pulse_rel_errs)) if pulse_rel_errs else None
        overall_recovery = float((mean_mother / known_mother) * 100.0)
    else:
        overall_abs_err = None
        overall_rel_err = None
        overall_mean_abs_rel = None
        overall_recovery = None

    overall = {
        "pulse_count": len(pulses),
        "group_count": len(groups),
        "c_mother_theoretical": float(known_mother) if known_mother and known_mother > 0 else None,
        "mean_c_mother_pred": mean_mother,
        "sd_c_mother_pulses": sd_mother,
        "c_mother_err": overall_mother_err,
        "abs_error_mother": overall_abs_err,
        "rel_error_pct": overall_rel_err,
        "mean_abs_rel_error_pct": overall_mean_abs_rel,
        "recovery_pct": overall_recovery,
    }

    return {
        "calibration_analysis": cal_analysis,
        "sample_analysis": sample_analysis,
        "pulses": pulses,
        "groups": groups,
        "overall": overall,
    }
