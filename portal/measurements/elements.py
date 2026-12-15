"""Structured spectral line catalog shared across portal workspaces."""

from __future__ import annotations

SPECTRAL_LINES: dict[str, dict[str, dict[str, object]]] = {
    "Cu": {
        "Cu_324.75": {
            "element": "Cu",
            "label": "Cu 324.75 nm",
            "nominal_nm": 324.754,
            "wavelength_min": 324.548,
            "wavelength_max": 324.923,
            "primary": True,
        },
        "Cu_327.40": {
            "element": "Cu",
            "label": "Cu 327.40 nm",
            "nominal_nm": 327.396,
            "wavelength_min": 327.280,
            "wavelength_max": 327.602,
            "primary": False,
        },
    },
    "Mn": {
        "Mn_403.08": {
            "element": "Mn",
            "label": "Mn 403.08 nm",
            "nominal_nm": 403.076,
            "wavelength_min": 402.963,
            "wavelength_max": 403.736,
            "primary": True,
        },
        "Mn_403.08_primary": {
            "element": "Mn",
            "label": "Mn 403.08 nm (principal)",
            "nominal_nm": 403.076,
            "wavelength_min": 402.963,
            "wavelength_max": 403.239,
            "primary": False,
        },
        "Mn_403_secondary": {
            "element": "Mn",
            "label": "Mn 403 nm (secondary emissions)",
            "nominal_nm": 403.4,
            "wavelength_min": 403.239,
            "wavelength_max": 403.736,
            "primary": False,
        },
    },
}

ALL_SPECTRAL_LINES: dict[str, dict[str, object]] = {
    line_id: line for lines in SPECTRAL_LINES.values() for line_id, line in lines.items()
}


def _primary_line(lines: dict[str, dict[str, object]]) -> tuple[str, dict[str, object]]:
    for line_id, line in lines.items():
        if line.get("primary"):
            return line_id, line
    return next(iter(lines.items()))


ELEMENT_INTEGRATION_RANGES_NM: dict[str, dict[str, float]] = {
    element: {
        "wavelength_min": float(line["wavelength_min"]),
        "wavelength_max": float(line["wavelength_max"]),
    }
    for element, lines in SPECTRAL_LINES.items()
    for _, line in [_primary_line(lines)]
}


def resolve_spectral_line(key: object) -> tuple[str, dict[str, object]]:
    """Resolve either a line ID (e.g. ``Cu_327.40``) or an element symbol (e.g. ``Cu``)."""
    if not isinstance(key, str):
        raise KeyError(key)
    if key in ALL_SPECTRAL_LINES:
        return key, ALL_SPECTRAL_LINES[key]
    if key in SPECTRAL_LINES:
        return _primary_line(SPECTRAL_LINES[key])
    raise KeyError(key)
