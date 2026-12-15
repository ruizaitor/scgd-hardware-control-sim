"""Pure-numpy daily tunning analysis, repeatability (%RSD), and QC chart evaluation."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

from portal.position_scan.analysis import _integration_curve, integrate_spectrum

__all__ = [
    "DEFAULT_THRESHOLDS",
    "analyze_tuning_run",
    "compute_series_statistics",
    "evaluate_tuning_series",
    "validate_thresholds",
]

try:
    _LOCAL_TZ = ZoneInfo("Europe/Madrid")
except ZoneInfoNotFoundError:
    _LOCAL_TZ = UTC

DEFAULT_THRESHOLDS: dict[str, float] = {
    "drift_warn_pct": 15.0,
    "drift_fail_pct": 25.0,
    "drift_intraday_warn_pct": 10.0,
    "drift_intraday_fail_pct": 15.0,
    "drift_interday_warn_pct": 15.0,
    "drift_interday_fail_pct": 25.0,
    "rsd_warn_pct": 5.0,
    "rsd_fail_pct": 7.0,
}

_STATUS_RANK = {"pass": 0, "warning": 1, "fail": 2}


def _finite_float(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def validate_thresholds(raw_thresholds=None):
    """Merge user thresholds over defaults and validate positive warn <= fail pairs."""
    merged = dict(DEFAULT_THRESHOLDS)
    provided: set[str] = set()
    if raw_thresholds is not None:
        if not isinstance(raw_thresholds, dict):
            raise ValueError("thresholds must be a JSON object")
        for key in DEFAULT_THRESHOLDS:
            if key in raw_thresholds and raw_thresholds[key] not in (None, ""):
                val = _finite_float(raw_thresholds[key])
                if val is None or val <= 0:
                    raise ValueError(f"{key} must be a positive number")
                merged[key] = float(val)
                provided.add(key)

    if "drift_warn_pct" in provided:
        if "drift_interday_warn_pct" not in provided:
            merged["drift_interday_warn_pct"] = merged["drift_warn_pct"]
        if "drift_intraday_warn_pct" not in provided:
            merged["drift_intraday_warn_pct"] = merged["drift_warn_pct"]
    elif "drift_interday_warn_pct" in provided:
        merged["drift_warn_pct"] = merged["drift_interday_warn_pct"]

    if "drift_fail_pct" in provided:
        if "drift_interday_fail_pct" not in provided:
            merged["drift_interday_fail_pct"] = merged["drift_fail_pct"]
        if "drift_intraday_fail_pct" not in provided:
            merged["drift_intraday_fail_pct"] = merged["drift_fail_pct"]
    elif "drift_interday_fail_pct" in provided:
        merged["drift_fail_pct"] = merged["drift_interday_fail_pct"]

    for w_key, f_key in (
        ("drift_warn_pct", "drift_fail_pct"),
        ("drift_intraday_warn_pct", "drift_intraday_fail_pct"),
        ("drift_interday_warn_pct", "drift_interday_fail_pct"),
        ("rsd_warn_pct", "rsd_fail_pct"),
    ):
        if merged[w_key] > merged[f_key]:
            raise ValueError(f"{w_key} must not exceed {f_key}")
    return merged


def analyze_tuning_run(
    pattern_measurements,
    wavelength_min,
    wavelength_max,
    *,
    blank_measurements=None,
    run_meta=None,
):
    """Integrate 4 consecutive pattern spectra (and optional blank) for one tunning run."""
    lower, upper = sorted((float(wavelength_min), float(wavelength_max)))
    ordered_pat = sorted(
        pattern_measurements or [],
        key=lambda item: (int(item["timestamp"]), str(item.get("configuration_id", ""))),
    )

    replicates = []
    invalid_pattern_count = 0
    for item in ordered_pat:
        spectrum = item.get("spectrum")
        try:
            xs, ys, first, last = _integration_curve(spectrum, lower, upper)
            auc = integrate_spectrum(spectrum, lower, upper, linear_baseline=True)
        except (ValueError, TypeError, OverflowError):
            invalid_pattern_count += 1
            continue
        corrected = ys - (first + (last - first) * (xs - lower) / (upper - lower))
        peak_idx = int(np.argmax(corrected))
        peak_wl = float(xs[peak_idx])
        replicates.append(
            {
                "measurement_id": item.get("measurement_id"),
                "configuration_id": item.get("configuration_id"),
                "timestamp": int(item["timestamp"]),
                "auc": float(auc),
                "peak_wavelength_nm": peak_wl,
                "curve": [[float(wl), float(val)] for wl, val in zip(xs, corrected, strict=True)],
            }
        )

    n_rep = len(replicates)
    if n_rep > 0:
        aucs = np.array([rep["auc"] for rep in replicates], dtype=np.float64)
        peaks = np.array([rep["peak_wavelength_nm"] for rep in replicates], dtype=np.float64)
        mean_auc = float(np.mean(aucs))
        std_auc = float(np.std(aucs, ddof=1)) if n_rep > 1 else 0.0
        rsd_pct = (
            float((std_auc / abs(mean_auc)) * 100.0)
            if n_rep > 1 and abs(mean_auc) > 1e-12
            else None
        )
        peak_wavelength_nm = float(np.mean(peaks))
    else:
        mean_auc = None
        std_auc = None
        rsd_pct = None
        peak_wavelength_nm = None

    blank_aucs = []
    invalid_blank_count = 0
    for item in blank_measurements or []:
        try:
            b_auc = integrate_spectrum(item.get("spectrum"), lower, upper, linear_baseline=True)
        except (ValueError, TypeError, OverflowError):
            invalid_blank_count += 1
            continue
        blank_aucs.append(float(b_auc))

    has_blank = len(blank_aucs) > 0
    if has_blank and mean_auc is not None:
        b_arr = np.array(blank_aucs, dtype=np.float64)
        blank_mean = float(np.mean(b_arr))
        blank_std = float(np.std(b_arr, ddof=1)) if b_arr.size > 1 else 0.0
        net_signal = float(mean_auc - blank_mean)
        snr = float(mean_auc / blank_std) if blank_std > 0 else None
    elif has_blank:
        b_arr = np.array(blank_aucs, dtype=np.float64)
        blank_mean = float(np.mean(b_arr))
        blank_std = float(np.std(b_arr, ddof=1)) if b_arr.size > 1 else 0.0
        net_signal = None
        snr = None
    else:
        blank_mean = None
        blank_std = None
        net_signal = None
        snr = None

    result = dict(run_meta or {})
    result.update(
        {
            "n_replicates": n_rep,
            "invalid_pattern_count": invalid_pattern_count,
            "mean_auc": mean_auc,
            "std_auc": std_auc,
            "rsd_pct": rsd_pct,
            "peak_wavelength_nm": peak_wavelength_nm,
            "replicates": replicates,
            "has_blank": has_blank,
            "blank_count": len(blank_aucs),
            "invalid_blank_count": invalid_blank_count,
            "blank_mean": blank_mean,
            "blank_std": blank_std,
            "net_signal": net_signal,
            "snr": snr,
        }
    )
    return result


def _position_tuple(run):
    pos = run.get("position")
    if not isinstance(pos, dict):
        return None
    vals = [_finite_float(pos.get(k)) for k in ("x", "y", "z")]
    if all(v is None for v in vals):
        return None
    return vals


def _compare_run_instrument(run, ref):
    warnings = []
    comparable = True

    # A run can always serve as its own reference, even if old metadata is incomplete.
    if run is ref:
        return True, warnings

    if run.get("is_test_mode") != ref.get("is_test_mode"):
        comparable = False
        warnings.append("Calibration test and tuning runs are different measurement types")

    r_spec = str(run.get("spectrometer") or "").strip() or None
    ref_spec = str(ref.get("spectrometer") or "").strip() or None
    if not r_spec or not ref_spec:
        comparable = False
        warnings.append("Spectrometer metadata missing")
    elif r_spec != ref_spec:
        comparable = False
        warnings.append(f"Spectrometer changed ({ref_spec} -> {r_spec})")

    for key, label in (
        ("integration_time_ms", "Integration time"),
        ("scans_avg", "Scans average"),
        ("xtiming", "Xtiming"),
        ("smooth", "Smoothing"),
    ):
        current = _finite_float(run.get(key))
        reference = _finite_float(ref.get(key))
        if (
            current is None
            or reference is None
            or (key == "integration_time_ms" and (current <= 0 or reference <= 0))
        ):
            comparable = False
            warnings.append(f"{label} metadata missing or invalid")
        elif not math.isclose(current, reference, rel_tol=0, abs_tol=1e-6):
            comparable = False
            warnings.append(f"{label} changed ({reference:g} -> {current:g})")

    r_dark = run.get("dark_correction")
    ref_dark = ref.get("dark_correction")
    if not isinstance(r_dark, bool) or not isinstance(ref_dark, bool):
        comparable = False
        warnings.append("Dark correction metadata missing or invalid")
    elif r_dark != ref_dark:
        comparable = False
        warnings.append(f"Dark correction changed ({bool(ref_dark)} -> {bool(r_dark)})")

    r_pos = _position_tuple(run)
    ref_pos = _position_tuple(ref)
    if r_pos is None or ref_pos is None or any(v is None for v in r_pos + ref_pos):
        comparable = False
        warnings.append("XYZ position metadata missing or invalid")
    else:
        diffs = [
            abs(a - b)
            for a, b in zip(r_pos, ref_pos, strict=True)
            if a is not None and b is not None
        ]
        if diffs and max(diffs) > 0.05:
            comparable = False
            warnings.append("XYZ position shifted (> 0.05 mm)")

    return comparable, warnings


def _max_status(current, candidate):
    return candidate if _STATUS_RANK[candidate] > _STATUS_RANK[current] else current


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for the incomplete beta function."""
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    """Compute I_x(a, b) using symmetry and Lentz's continued fraction."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _f_survival(f_stat: float, df1: float, df2: float) -> float:
    """Return upper-tail p-value P(F_{df1, df2} >= f_stat)."""
    if f_stat <= 0.0:
        return 1.0
    x = df2 / (df2 + df1 * f_stat)
    return max(0.0, min(1.0, _regularized_incomplete_beta(x, 0.5 * df2, 0.5 * df1)))


def _run_day_key(run: dict) -> str | None:
    """Return YYYY-MM-DD local calendar day for a run, or None if unavailable."""
    ms = _finite_float(run.get("started_at_ms"))
    if ms is not None and ms > 0:
        return datetime.fromtimestamp(ms / 1000.0, UTC).astimezone(_LOCAL_TZ).date().isoformat()
    started_at = run.get("started_at")
    if isinstance(started_at, str) and started_at.strip():
        try:
            dt = datetime.fromisoformat(started_at.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(_LOCAL_TZ).date().isoformat()
    return None


def _run_replicate_std(run: dict, mean_auc: float) -> float:
    std_auc = _finite_float(run.get("std_auc"))
    if std_auc is not None and std_auc >= 0.0:
        return std_auc
    rsd_pct = _finite_float(run.get("rsd_pct"))
    if rsd_pct is not None and rsd_pct >= 0.0:
        return abs(mean_auc) * rsd_pct / 100.0
    return 0.0


def compute_series_statistics(
    comparable_runs,
    *,
    reference_mode: str = "first",
    ref_auc: float | None = None,
    thresholds: dict[str, float] | None = None,
):
    """Compute random-effects ANOVA for within-group and between-group variation."""
    thr = validate_thresholds(thresholds)
    runs_list = [
        dict(r)
        for r in (comparable_runs or [])
        if r and _finite_float(r.get("mean_auc")) is not None
    ]
    if not runs_list:
        return {
            "regime": None,
            "grouping": None,
            "n_runs": 0,
            "n_days": 0,
            "n_groups": 0,
            "n_total_replicates": 0,
            "typical_replicates": None,
            "grand_mean_auc": None,
            "df_within": 0,
            "df_between": None,
            "ms_within": None,
            "ms_between": None,
            "k0": None,
            "f_stat": None,
            "f_p_value": None,
            "rsd_within_pct": None,
            "rsd_between_pct": None,
            "stability_status": "insufficient_data",
            "stability_note": "No compatible runs available for ANOVA stability analysis.",
        }

    run_entries = []
    for r in runs_list:
        mean_auc = float(r["mean_auc"])
        k_r = max(1, int(r.get("n_replicates") or 1))
        std_r = _run_replicate_std(r, mean_auc)
        day_key = _run_day_key(r)
        run_entries.append((r, k_r, mean_auc, std_r, day_key))

    distinct_days = sorted({d for _, _, _, _, d in run_entries if d is not None})
    n_days = len(distinct_days) if distinct_days else 1
    regime = "interday" if len(distinct_days) >= 2 else "intraday"

    groups = []
    if len(distinct_days) >= 2:
        grouping = "day"
        grouped: dict[str, list[tuple[int, float, float]]] = {}
        for idx, (_, k_r, mean_auc, std_r, day_key) in enumerate(run_entries):
            g_key = day_key if day_key is not None else f"_unscheduled_{idx}"
            grouped.setdefault(g_key, []).append((k_r, mean_auc, std_r))
        for items in grouped.values():
            n_g = sum(k for k, _, _ in items)
            mean_g = sum(k * m for k, m, _ in items) / n_g
            ss_w_g = sum((k - 1) * (s**2) for k, _, s in items) + sum(
                k * ((m - mean_g) ** 2) for k, m, _ in items
            )
            groups.append((n_g, mean_g, ss_w_g))
    elif len(run_entries) >= 2:
        grouping = "run"
        for _, k_r, mean_auc, std_r, _ in run_entries:
            groups.append((k_r, mean_auc, (k_r - 1) * (std_r**2)))
    else:
        grouping = "single_run"
        _, k_r, mean_auc, std_r, _ = run_entries[0]
        groups.append((k_r, mean_auc, (k_r - 1) * (std_r**2)))

    n_groups = len(groups)
    n_total = sum(n_g for n_g, _, _ in groups)
    typical_replicates = float(np.mean([k_r for _, k_r, _, _, _ in run_entries]))
    grand_mean = sum(n_g * mean_g for n_g, mean_g, _ in groups) / n_total

    df_within = n_total - n_groups
    ss_within = sum(ss_w_g for _, _, ss_w_g in groups)
    ms_within = (ss_within / df_within) if df_within > 0 else None

    if n_groups >= 2:
        df_between = n_groups - 1
        ss_between = sum(n_g * ((mean_g - grand_mean) ** 2) for n_g, mean_g, _ in groups)
        ms_between = ss_between / df_between
        sum_ng_sq = sum(n_g**2 for n_g, _, _ in groups)
        k0 = (n_total - (sum_ng_sq / n_total)) / (n_groups - 1)
        sigma_w_sq = ms_within if ms_within is not None else 0.0
        sigma_b_sq = max(0.0, (ms_between - sigma_w_sq) / k0) if k0 > 0 else 0.0

        if ms_within is not None and ms_within > 1.0e-18:
            f_stat = ms_between / ms_within
            f_p_value = _f_survival(f_stat, float(df_between), float(df_within))
        elif ms_within is not None and ms_between <= 1.0e-18:
            f_stat = 1.0
            f_p_value = 1.0
        elif df_within > 0:
            f_stat = None
            f_p_value = 0.0
        else:
            f_stat = None
            f_p_value = None
    else:
        df_between = None
        ms_between = None
        k0 = None
        sigma_w_sq = ms_within
        sigma_b_sq = None
        f_stat = None
        f_p_value = None

    def _to_rsd_pct(var_val: float | None) -> float | None:
        if var_val is None or abs(grand_mean) <= 1.0e-12:
            return None
        return float((math.sqrt(max(0.0, var_val)) / abs(grand_mean)) * 100.0)

    rsd_within_pct = _to_rsd_pct(sigma_w_sq)
    rsd_between_pct = _to_rsd_pct(sigma_b_sq)

    if n_groups < 2 or rsd_between_pct is None:
        stability_status = "insufficient_data"
        stability_note = "Need at least 2 compatible runs to evaluate ANOVA stability."
    else:
        unstable_limit = (
            thr["drift_interday_fail_pct"]
            if regime == "interday"
            else thr["drift_intraday_fail_pct"]
        )
        if rsd_between_pct > unstable_limit:
            stability_status = "unstable"
            stability_note = (
                f"Between-group RSD ({rsd_between_pct:.2f}%) exceeds {unstable_limit:g}% limit."
            )
        elif (
            f_p_value is not None
            and f_p_value < 0.05
            and rsd_between_pct is not None
            and rsd_between_pct > thr["rsd_fail_pct"]
        ):
            stability_status = "drift"
            scope = "between-day" if grouping == "day" else "intra-day run-to-run"
            stability_note = (
                f"Differences between {scope} means meet review criteria "
                f"(RSD_b = {rsd_between_pct:.2f}%, p = {f_p_value:.4g})."
            )
        else:
            stability_status = "ok"
            stability_note = "Variance components are within stability criteria."

    return {
        "regime": regime,
        "grouping": grouping,
        "n_runs": len(run_entries),
        "n_days": n_days,
        "n_groups": n_groups,
        "n_total_replicates": n_total,
        "typical_replicates": typical_replicates,
        "grand_mean_auc": float(grand_mean),
        "df_within": df_within,
        "df_between": df_between,
        "ms_within": float(ms_within) if ms_within is not None else None,
        "ms_between": float(ms_between) if ms_between is not None else None,
        "k0": float(k0) if k0 is not None else None,
        "f_stat": float(f_stat) if f_stat is not None else None,
        "f_p_value": float(f_p_value) if f_p_value is not None else None,
        "rsd_within_pct": rsd_within_pct,
        "rsd_between_pct": rsd_between_pct,
        "stability_status": stability_status,
        "stability_note": stability_note,
    }


def _detect_monotonic_trend(evaluated_runs, drift_warn_pct):
    if len(evaluated_runs) < 3:
        return None
    means = [float(r["mean_auc"]) for r in evaluated_runs]
    diffs = [b - a for a, b in zip(means[:-1], means[1:], strict=True)]
    direction = None
    streak = 0
    for d in reversed(diffs):
        if d > 0 and direction in (None, "up"):
            direction = "up"
            streak += 1
        elif d < 0 and direction in (None, "down"):
            direction = "down"
            streak += 1
        else:
            break
    if streak < 2:
        return None
    point_count = streak + 1
    start_val = means[-point_count]
    end_val = means[-1]
    if abs(start_val) <= 1e-12:
        return None
    net_pct = ((end_val - start_val) / abs(start_val)) * 100.0
    if abs(net_pct) <= drift_warn_pct:
        return None
    verb = "increasing" if direction == "up" else "decreasing"
    return f"Progressive {verb} trend across last {point_count} runs ({net_pct:+.1f}% net change)."


def evaluate_tuning_series(
    runs,
    *,
    reference_mode="first",
    reference_run_id=None,
    thresholds=None,
):
    """Evaluate a chronological sequence of tunning runs against QC thresholds."""
    if reference_mode not in {"first", "fixed", "mean"}:
        raise ValueError("Invalid reference_mode")
    thr = validate_thresholds(thresholds)

    valid_runs = [
        dict(r) for r in (runs or []) if r and _finite_float(r.get("mean_auc")) is not None
    ]
    valid_runs.sort(
        key=lambda r: (int(r.get("started_at_ms") or 0), str(r.get("sequence_run_id") or ""))
    )

    if not valid_runs:
        return {
            "reference": None,
            "thresholds": thr,
            "runs": [],
            "statistics": None,
            "summary": {
                "total_runs": 0,
                "pass_count": 0,
                "warning_count": 0,
                "fail_count": 0,
                "latest_status": None,
                "trend_alert": None,
                "regime": None,
                "stability_status": None,
            },
        }

    if reference_mode == "first":
        ref_run = valid_runs[0]
        ref_auc = float(ref_run["mean_auc"])
        ref_wl = _finite_float(ref_run.get("peak_wavelength_nm"))
        ref_day = _run_day_key(ref_run)
        ref_info = {
            "mode": "first",
            "sequence_run_id": ref_run.get("sequence_run_id"),
            "started_at": ref_run.get("started_at"),
            "mean_auc": ref_auc,
            "peak_wavelength_nm": ref_wl,
        }
        ref_meta = ref_run
    elif reference_mode == "fixed":
        ref_run = next(
            (r for r in valid_runs if r.get("sequence_run_id") == reference_run_id),
            None,
        )
        if ref_run is None:
            raise ValueError("Selected reference_run_id was not found among evaluated runs")
        ref_auc = float(ref_run["mean_auc"])
        ref_wl = _finite_float(ref_run.get("peak_wavelength_nm"))
        ref_day = _run_day_key(ref_run)
        ref_info = {
            "mode": "fixed",
            "sequence_run_id": ref_run.get("sequence_run_id"),
            "started_at": ref_run.get("started_at"),
            "mean_auc": ref_auc,
            "peak_wavelength_nm": ref_wl,
        }
        ref_meta = ref_run
    else:
        ref_meta = valid_runs[0]
        ref_day = None
        compatible_runs = [r for r in valid_runs if _compare_run_instrument(r, ref_meta)[0]]
        aucs = [float(r["mean_auc"]) for r in compatible_runs]
        wls = [
            float(r["peak_wavelength_nm"])
            for r in compatible_runs
            if _finite_float(r.get("peak_wavelength_nm")) is not None
        ]
        ref_auc = float(np.mean(aucs))
        ref_wl = float(np.mean(wls)) if wls else None
        ref_info = {
            "mode": "mean",
            "sequence_run_id": None,
            "started_at": None,
            "mean_auc": ref_auc,
            "peak_wavelength_nm": ref_wl,
            "run_count": len(compatible_runs),
        }

    compat_results = [_compare_run_instrument(run, ref_meta) for run in valid_runs]
    comparable_runs = [
        run for run, (is_comp, _) in zip(valid_runs, compat_results, strict=True) if is_comp
    ]
    stats = compute_series_statistics(
        comparable_runs,
        reference_mode=reference_mode,
        ref_auc=ref_auc,
        thresholds=thr,
    )
    series_regime = stats["regime"] or "intraday"

    evaluated = []
    counts = {"pass": 0, "warning": 0, "fail": 0}

    for run, (comparable, compat_warnings) in zip(valid_runs, compat_results, strict=True):
        mean_auc = float(run["mean_auc"])
        rsd_pct = _finite_float(run.get("rsd_pct"))
        run_day = _run_day_key(run)

        if reference_mode == "mean":
            run_regime = series_regime
        elif run_day is not None and ref_day is not None:
            run_regime = "intraday" if run_day == ref_day else "interday"
        else:
            run_regime = series_regime

        applied_warn = (
            thr["drift_intraday_warn_pct"]
            if run_regime == "intraday"
            else thr["drift_interday_warn_pct"]
        )
        applied_fail = (
            thr["drift_intraday_fail_pct"]
            if run_regime == "intraday"
            else thr["drift_interday_fail_pct"]
        )

        if comparable and abs(ref_auc) > 1e-12:
            drift_pct = float(((mean_auc - ref_auc) / abs(ref_auc)) * 100.0)
            relative_pct = float((mean_auc / ref_auc) * 100.0)
        else:
            drift_pct = None
            relative_pct = None

        status = "pass"
        reasons = []

        if drift_pct is not None:
            abs_drift = abs(drift_pct)
            regime_label = "Intra-day" if run_regime == "intraday" else "Inter-day"
            if abs_drift > applied_fail:
                status = _max_status(status, "fail")
                reasons.append(
                    f"{regime_label} drift {drift_pct:+.2f}% exceeds ±{applied_fail:g}% fail limit"
                )
            elif abs_drift > applied_warn:
                status = _max_status(status, "warning")
                reasons.append(
                    f"{regime_label} drift {drift_pct:+.2f}% "
                    f"exceeds ±{applied_warn:g}% warning limit"
                )

        if rsd_pct is not None:
            if rsd_pct > thr["rsd_fail_pct"]:
                status = _max_status(status, "fail")
                reasons.append(f"RSD {rsd_pct:.2f}% exceeds {thr['rsd_fail_pct']:g}% fail limit")
            elif rsd_pct > thr["rsd_warn_pct"]:
                status = _max_status(status, "warning")
                reasons.append(f"RSD {rsd_pct:.2f}% exceeds {thr['rsd_warn_pct']:g}% warning limit")

        if int(run.get("n_replicates") or 0) < 4:
            status = _max_status(status, "warning")
            reasons.append(f"Expected 4 replicates, found {int(run.get('n_replicates') or 0)}")

        if not comparable:
            status = _max_status(status, "warning")
            reasons.extend(compat_warnings)

        counts[status] += 1
        out = dict(run)
        out.update(
            {
                "day_key": run_day,
                "drift_regime": run_regime,
                "drift_warn_pct": applied_warn,
                "drift_fail_pct": applied_fail,
                "drift_pct": drift_pct,
                "relative_pct": relative_pct,
                "comparable": comparable,
                "compatibility_warnings": compat_warnings,
                "qc_status": status,
                "qc_reasons": reasons,
            }
        )
        evaluated.append(out)

    trend_runs = []
    for run in evaluated:
        if run["comparable"]:
            trend_runs.append(run)
        else:
            trend_runs = []
    series_drift_warn = (
        thr["drift_intraday_warn_pct"]
        if series_regime == "intraday"
        else thr["drift_interday_warn_pct"]
    )
    trend_alert = _detect_monotonic_trend(trend_runs, series_drift_warn)

    return {
        "reference": ref_info,
        "thresholds": thr,
        "runs": evaluated,
        "statistics": stats,
        "summary": {
            "total_runs": len(evaluated),
            "pass_count": counts["pass"],
            "warning_count": counts["warning"],
            "fail_count": counts["fail"],
            "latest_status": evaluated[-1]["qc_status"],
            "trend_alert": trend_alert,
            "regime": stats["regime"],
            "stability_status": stats["stability_status"],
        },
    }
