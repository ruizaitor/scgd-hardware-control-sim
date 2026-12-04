"""Simulated spectrometer utilities and dark-reference persistence (hardware-free demo)."""

from datetime import datetime
import os
import re
import tempfile
from pathlib import Path
from typing import Optional

import numpy as np

sn = None

LEGACY_DARK_FILENAME_PATTERN = re.compile(
    r"^(\d+)_(\d+)_(\d+)_(\d+)_(\d+-\d+)_(\d+)\.xlsx$"
)
CAPTURED_DARK_FILENAME_PATTERN = re.compile(
    r"^dark_(\d+-\d+)_(\d+)ms_smooth(\d+)_xtiming(\d+)\.xlsx$"
)
DARK_FILENAME_PATTERN = LEGACY_DARK_FILENAME_PATTERN

BAND_RANGES = {
    "200-300": (198.0, 304.0),
    "300-400": (298.0, 404.0),
    "400-500": (398.0, 504.0),
    "500-600": (498.0, 604.0),
}

# Synthetic Gaussian emission features (center_nm, amplitude_counts, sigma_nm)
_SYNTHETIC_LINES = {
    "200-300": (
        (214.44, 1850.0, 0.22),
        (228.80, 3400.0, 0.24),
        (279.55, 2900.0, 0.26),
        (285.21, 2400.0, 0.25),
    ),
    "300-400": (
        (309.27, 4100.0, 0.30),
        (324.75, 5800.0, 0.24),
        (327.40, 3950.0, 0.24),
        (357.69, 2600.0, 0.35),
        (388.34, 2100.0, 0.28),
    ),
    "400-500": (
        (403.08, 6200.0, 0.25),
        (404.14, 3100.0, 0.25),
        (422.67, 2750.0, 0.28),
        (460.73, 1950.0, 0.27),
        (486.13, 4400.0, 0.38),
    ),
    "500-600": (
        (518.36, 2800.0, 0.28),
        (546.07, 3200.0, 0.26),
        (588.99, 5100.0, 0.24),
        (589.59, 3600.0, 0.24),
    ),
}


def generate_synthetic_spectrum(
    wavelength_band: str,
    integration_time: int = 50,
    scans_avg: int = 1,
    smooth: int = 0,
    dark_values=None,
    seed: Optional[int] = None,
    num_points: int = 2048,
    dark_only: bool = False,
):
    """Generate realistic synthetic wavelengths and counts for one band."""
    if wavelength_band not in BAND_RANGES:
        raise ValueError(f"Invalid spectrometer range: {wavelength_band}")

    lo, hi = BAND_RANGES[wavelength_band]
    wavelengths = np.linspace(lo, hi, num_points)
    rng = np.random.default_rng(seed)

    int_ms = max(1, int(integration_time))
    scans = max(1, int(scans_avg))
    scale = min(4.0, (int_ms / 50.0) ** 0.55)

    dark_baseline = 180.0 + 0.03 * int_ms + 8.0 * np.sin((wavelengths - lo) / 25.0)
    noise_sigma = max(1.5, 4.5 / (scans ** 0.5))

    if dark_only:
        intensities = dark_baseline + rng.normal(0.0, noise_sigma, size=num_points)
    else:
        signal = np.zeros(num_points, dtype=float)
        jitter = float(rng.uniform(0.95, 1.05))
        for center, amp, width in _SYNTHETIC_LINES.get(wavelength_band, ()):
            signal += amp * scale * jitter * np.exp(
                -0.5 * ((wavelengths - center) / width) ** 2
            )
        continuum = 140.0 * scale * np.exp(-((wavelengths - (lo + hi) / 2.0) / 48.0) ** 2)
        intensities = (
            dark_baseline
            + continuum
            + signal
            + rng.normal(0.0, noise_sigma, size=num_points)
        )

    smooth_level = max(0, int(smooth))
    if smooth_level > 0:
        kernel_size = min(11, 2 * smooth_level + 1)
        kernel = np.ones(kernel_size, dtype=float) / kernel_size
        intensities = np.convolve(intensities, kernel, mode="same")

    if dark_values is not None:
        dark_arr = np.asarray(dark_values, dtype=float)
        if len(dark_arr) != len(intensities):
            raise ValueError("dark reference length does not match the spectrometer")
        intensities = intensities - dark_arr

    return np.round(wavelengths, 4), np.round(intensities, 3)


class Spectrometer:
    """Compatibility wrapper matching the hardware Spectrometer API in demo mode."""

    def __init__(self, inttime, scansavg, smooth, xtiming, spectrometer_freq, mode, df=None):
        self.inttime = inttime
        self.scansavg = scansavg
        self.smooth = smooth
        self.xtiming = xtiming
        self.spectrometer_freq = spectrometer_freq
        self.mode = 0
        self.spec_map_id = {
            "20112429": "500-600",
            "20112419": "400-500",
            "20112409": "300-400",
            "18091809": "200-300",
        }
        self.spec_map_num = {band: idx for idx, band in enumerate(BAND_RANGES)}
        self.dark = df
        self.last_saved_path = None
        if mode == 1:
            self.measurement()
        else:
            self.demo_mode()

    def measurement(self):
        import pandas as pd

        dark_vals = self.dark.iloc[:, 1] if self.dark is not None else None
        wavelengths, intensities = generate_synthetic_spectrum(
            self.spectrometer_freq,
            integration_time=self.inttime,
            scans_avg=self.scansavg,
            smooth=self.smooth,
            dark_values=dark_vals,
        )
        data_pd = pd.DataFrame({0: wavelengths, 1: intensities})
        data_dir = Path(__file__).resolve().parents[3] / "data" / "spectra"
        data_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        nombre = data_dir / f"{self.spectrometer_freq}_{timestamp}.csv"
        data_pd.to_csv(nombre, index=False)
        self.last_saved_path = nombre
        return str(nombre)

    def demo_mode(self):
        print(f"[spec] Simulated Spectrometer initialized for band {self.spectrometer_freq}")


def _parse_dark_filename(path):
    captured_match = CAPTURED_DARK_FILENAME_PATTERN.fullmatch(path.name)
    if captured_match:
        wavelength, inttime, smooth, xtiming = captured_match.groups()
        return {
            "path": path,
            "inttime": int(inttime),
            "scansavg": None,
            "smooth": int(smooth),
            "xtiming": int(xtiming),
            "wavelength": wavelength,
            "delFirstMeas": None,
            "captured": True,
        }

    legacy_match = LEGACY_DARK_FILENAME_PATTERN.fullmatch(path.name)
    if legacy_match:
        inttime, scansavg, smooth, xtiming, wavelength, del_first = legacy_match.groups()
        return {
            "path": path,
            "inttime": int(inttime),
            "scansavg": int(scansavg),
            "smooth": int(smooth),
            "xtiming": int(xtiming),
            "wavelength": wavelength,
            "delFirstMeas": int(del_first),
            "captured": False,
        }
    return None


def dark_reference_key(spec_det):
    """Return the parameters that must match before a dark can be applied."""
    wavelength = str(spec_det["wavelength"])
    if re.fullmatch(r"\d+-\d+", wavelength) is None:
        raise ValueError(f"Invalid spectrometer range: {wavelength}")
    return (
        wavelength,
        int(spec_det["inttime"]),
        int(spec_det["smooth"]),
        int(spec_det["xtiming"]),
    )


def dark_reference_path(spec_det, directory=None):
    """Return the canonical path for one Schedule-captured dark reference."""
    wavelength, inttime, smooth, xtiming = dark_reference_key(spec_det)
    base = Path(directory or (Path(__file__).resolve().parents[3] / "data" / "dark_references"))
    return base / f"dark_{wavelength}_{inttime}ms_smooth{smooth}_xtiming{xtiming}.xlsx"


def save_dark_reference(wavelengths, intensities, spec_det, directory=None):
    """Atomically create or replace the dark for the requested parameter key."""
    wavelengths = list(wavelengths)
    intensities = list(intensities)
    if not wavelengths or len(wavelengths) != len(intensities):
        raise ValueError("dark reference contains invalid spectrum data")

    from openpyxl import Workbook

    destination = dark_reference_path(spec_det, directory=directory)
    destination.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "dark"
    sheet.append((0, 1))
    for wavelength, intensity in zip(wavelengths, intensities):
        if hasattr(wavelength, "item"):
            wavelength = wavelength.item()
        if hasattr(intensity, "item"):
            intensity = intensity.item()
        sheet.append((wavelength, intensity))

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{destination.stem}-",
            suffix=".xlsx",
            dir=str(destination.parent),
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
        workbook.save(temporary_path)
        os.replace(str(temporary_path), str(destination))
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
    return destination


def _read_dark_frame(path):
    import pandas as pd

    return pd.read_excel(path)


def select_dark_reference(spec_det, directory=None):
    """Select the file matching range, integration, smooth and xTiming."""
    directory = Path(directory or (Path(__file__).resolve().parents[3] / "data" / "dark_references"))
    requested_key = dark_reference_key(spec_det)
    candidates = [
        parsed
        for path in directory.glob("*.xlsx")
        if (parsed := _parse_dark_filename(path)) is not None
        and (
            parsed["wavelength"],
            parsed["inttime"],
            parsed["smooth"],
            parsed["xtiming"],
        )
        == requested_key
    ]
    if not candidates:
        wavelength, inttime, smooth, xtiming = requested_key
        raise FileNotFoundError(
            "No compatible dark frame found for "
            f"spectrometer {wavelength}, integration {inttime} ms, "
            f"smooth {smooth}, xTiming {xtiming}"
        )

    best_match = min(
        candidates,
        key=lambda candidate: (
            0 if candidate["captured"] else 1,
            abs((candidate["scansavg"] or 0) - int(spec_det.get("scansavg", 1))),
            -candidate["path"].stat().st_mtime,
        ),
    )
    return best_match["path"]


def retrieve_dark(spec_det, directory=None):
    """Load a dark matching range, integration time, smooth and xTiming."""
    path = select_dark_reference(spec_det, directory)
    print(f"The best match is: {path}")
    return _read_dark_frame(path)
