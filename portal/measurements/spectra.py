"""Spectrum points and signed areas for the device timeseries."""

import numpy as np


def _spectrum_points(value):
    if value is None:
        return []
    if hasattr(value, "get") or (
        hasattr(value, "__getitem__") and not isinstance(value, (list, tuple))
    ):
        try:
            wls = value["wavelengths"]
            ints = value["intensities"]
            return [
                {"wavelength_nm": float(w), "intensity": float(i)}
                for w, i in zip(wls or (), ints or (), strict=False)
            ]
        except (KeyError, TypeError, IndexError):
            pass
    points = []
    for point in value or []:
        item = dict(point) if hasattr(point, "items") else point
        points.append(
            {
                "wavelength_nm": float(item["wavelength_nm"]),
                "intensity": float(item["intensity"]),
            }
        )
    return points


def extract_spectrum_band(row, w_min, w_max):
    """Extract a 2-column float64 NumPy array for [w_min, w_max] plus nearest edge neighbors.

    Accepts either a nested BigQuery v2 row (``wavelengths`` + ``intensities`` arrays)
    or a legacy row carrying ``spectrum`` (list of ``{wavelength_nm, intensity}`` dicts).
    """
    has_nested = False
    try:
        wls = row["wavelengths"]
        ints = row["intensities"]
        has_nested = wls is not None and ints is not None
    except (KeyError, TypeError, IndexError):
        wls, ints = None, None

    if has_nested:
        if not wls or len(wls) != len(ints):
            raise LookupError("A registered acquisition contains no spectral points")
        xs = np.asarray(wls, dtype=np.float64)
        ys = np.asarray(ints, dtype=np.float64)
        if xs.size > 1 and np.any(xs[1:] < xs[:-1]):
            order = np.argsort(xs, kind="mergesort")
            xs, ys = xs[order], ys[order]
        lo = int(np.searchsorted(xs, w_min, side="left"))
        hi = int(np.searchsorted(xs, w_max, side="right"))
        start = max(0, lo - 1) if lo > 0 and (lo >= xs.size or xs[lo] > w_min) else lo
        end = min(xs.size, hi + 1) if hi < xs.size and (hi == 0 or xs[hi - 1] < w_max) else hi
        if start >= end:
            raise LookupError("A registered acquisition contains no spectral points")
        return np.column_stack((xs[start:end], ys[start:end]))

    pts = row["spectrum"] or []
    if not pts:
        raise LookupError("A registered acquisition contains no spectral points")
    spectrum = np.empty((len(pts), 2), dtype=np.float64)
    for idx, pt in enumerate(pts):
        wl = pt.get("wavelength_nm")
        intensity = pt.get("intensity")
        spectrum[idx, 0] = np.nan if wl is None else wl
        spectrum[idx, 1] = np.nan if intensity is None else intensity
    return spectrum


def _area_under_curve(points, wavelength_min, wavelength_max):
    """Sum signed trapezoids relative to the line joining both limits."""
    ordered = sorted(
        ((float(point["wavelength_nm"]), float(point["intensity"])) for point in points or []),
        key=lambda item: item[0],
    )
    if len(ordered) < 2 or wavelength_min == wavelength_max:
        return 0.0

    lower, upper = sorted((wavelength_min, wavelength_max))

    def intensity_at(wavelength):
        if wavelength <= ordered[0][0]:
            return ordered[0][1]
        if wavelength >= ordered[-1][0]:
            return ordered[-1][1]
        for (previous_wavelength, previous_intensity), (next_wavelength, next_intensity) in zip(
            ordered, ordered[1:], strict=False
        ):
            if previous_wavelength <= wavelength <= next_wavelength:
                ratio = (wavelength - previous_wavelength) / max(
                    1e-12, next_wavelength - previous_wavelength
                )
                return previous_intensity + ratio * (next_intensity - previous_intensity)
        return ordered[-1][1]

    lower_intensity = intensity_at(lower)
    upper_intensity = intensity_at(upper)

    integration_points = [(lower, lower_intensity)]
    integration_points.extend(
        (wavelength, intensity) for wavelength, intensity in ordered if lower < wavelength < upper
    )
    integration_points.append((upper, upper_intensity))

    def baseline_at(wavelength):
        ratio = (wavelength - lower) / max(1e-12, upper - lower)
        return lower_intensity + ratio * (upper_intensity - lower_intensity)

    area = 0.0
    for (left_wavelength, left_intensity), (right_wavelength, right_intensity) in zip(
        integration_points, integration_points[1:], strict=False
    ):
        left_difference = left_intensity - baseline_at(left_wavelength)
        right_difference = right_intensity - baseline_at(right_wavelength)
        area += ((left_difference + right_difference) * 0.5) * (right_wavelength - left_wavelength)
    return area
