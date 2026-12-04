"""Simulated spectrometer backend API for hardware-free measurement & live UI control."""

from datetime import datetime
from pathlib import Path
from typing import Optional
import csv
import json
import queue
import subprocess
import sys
import threading
import time

from .stellar_spectrometer import generate_synthetic_spectrum

_spec_dir = Path(__file__).parent
_project_root = Path(__file__).resolve().parents[3]
_spectra_dir = _project_root / "data" / "spectra"
_live_worker_path = _spec_dir / "sim_live_worker.py"

LIVE_FRAME_PREFIX = "GELP_SPECTROMETER_FRAME="
LIVE_STATUS_PREFIX = "GELP_SPECTROMETER_STATUS="
WAVELENGTH_BANDS = ["200-300", "300-400", "400-500", "500-600"]


def build_live_worker_command(
    wavelength: str,
    integration_time: int = 50,
    scans_avg: int = 1,
    smooth: int = 0,
    xtiming: int = 3,
    dark_correction: bool = False,
    rate_hz: float = 2.0,
    dark_directory: Optional[str] = None,
    dark_only: bool = False,
) -> list:
    """Build the persistent simulated live worker command shared by Sample and Schedule."""
    wavelength = str(wavelength)
    if wavelength not in WAVELENGTH_BANDS:
        raise ValueError(f"invalid spectrometer band: {wavelength}")
    if dark_only and dark_correction:
        raise ValueError("a dark reference must be captured without dark correction")

    numeric_parameters = {
        "integration time": (int(integration_time), 1, 10000),
        "scans average": (int(scans_avg), 1, 100),
        "smooth": (int(smooth), 0, 10),
        "xtiming": (int(xtiming), 1, 4),
    }
    for name, (value, minimum, maximum) in numeric_parameters.items():
        if not minimum <= value <= maximum:
            raise ValueError(
                f"spectrometer {name} must be between {minimum} and {maximum}"
            )

    if not _live_worker_path.exists():
        raise RuntimeError(f"spectrometer live worker not found: {_live_worker_path}")

    command = [
        sys.executable,
        str(_live_worker_path),
        "--wavelength",
        wavelength,
        "--integration-time",
        str(numeric_parameters["integration time"][0]),
        "--scans-avg",
        str(numeric_parameters["scans average"][0]),
        "--smooth",
        str(numeric_parameters["smooth"][0]),
        "--xtiming",
        str(numeric_parameters["xtiming"][0]),
        "--rate-hz",
        str(float(rate_hz)),
        "--dark-correction",
        "1" if dark_correction else "0",
    ]
    if dark_directory is not None:
        command.extend(["--dark-directory", str(dark_directory)])
    if dark_only:
        command.append("--dark-only")
    return command


class LiveSpectrometerSession:
    """Own one persistent simulated live worker and expose its frames as messages."""

    def __init__(self):
        self.process = None
        self.messages = queue.Queue()
        self._reader_threads = []
        self._measurement_started = False
        self._measurement_paused = False
        self._stdin_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._stop_requested = False
        self._pause_timeout = 20.0

    def start(self, **parameters):
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError("a live spectrometer session is already running")

        command = build_live_worker_command(**parameters)
        self._pause_timeout = max(
            20.0,
            2
            * int(parameters.get("integration_time", 50))
            * (int(parameters.get("scans_avg", 1)) + 1)
            / 1000.0
            + 15.0,
        )
        self.messages = queue.Queue()
        self.process = subprocess.Popen(
            command,
            cwd=str(_project_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._measurement_started = False
        self._measurement_paused = False
        self._stop_requested = False
        self._reader_threads = []
        for source, stream in (
            ("stdout", self.process.stdout),
            ("stderr", self.process.stderr),
        ):
            reader = threading.Thread(
                target=self._read_stream,
                args=(stream, source),
                daemon=True,
            )
            reader.start()
            self._reader_threads.append(reader)
        return self.process

    def _read_stream(self, stream, source):
        try:
            for line in iter(stream.readline, ""):
                self.messages.put((source, line.rstrip()))
        finally:
            self.messages.put(("closed", source))

    def next_message(self, timeout=0.2):
        try:
            return self.messages.get(timeout=timeout)
        except queue.Empty:
            return None

    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def begin_measurement(self, frame_limit=None):
        """Release a ready worker after the parent prerequisites are complete."""
        with self._stdin_lock:
            if self._measurement_started and not self._measurement_paused:
                return
            if not self.is_running() or self.process.stdin is None:
                raise RuntimeError("live spectrometer worker is not ready")
            command = "RESUME" if self._measurement_started else "START"
            if frame_limit is not None:
                frame_limit = int(frame_limit)
                if frame_limit < 1:
                    raise ValueError("frame_limit must be positive")
                command += f" {frame_limit}"
            command += "\n"
            self.process.stdin.write(command)
            self.process.stdin.flush()
            self._measurement_started = True
            self._measurement_paused = False

    def pause_measurement(self, timeout=None):
        """Pause acquisition and discard frames already in flight."""
        with self._stdin_lock:
            if not self._measurement_started or self._measurement_paused:
                return []
            if not self.is_running() or self.process.stdin is None:
                raise RuntimeError("live spectrometer worker is not running")
            self.process.stdin.write("PAUSE\n")
            self.process.stdin.flush()

        discarded = []
        deadline = time.monotonic() + (
            self._pause_timeout if timeout is None else timeout
        )
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            message = self.next_message(timeout=min(0.2, remaining))
            if message is None:
                if not self.is_running():
                    raise RuntimeError("live spectrometer worker stopped while pausing")
                continue
            discarded.append(message)
            source, line = message
            if source == "stdout" and line.startswith(LIVE_STATUS_PREFIX):
                status = json.loads(line[len(LIVE_STATUS_PREFIX) :])
                if not status.get("ok"):
                    raise RuntimeError(
                        status.get("error", "unable to pause live worker")
                    )
                if status.get("status") == "paused":
                    self._measurement_paused = True
                    return discarded
        raise TimeoutError("live spectrometer worker did not confirm pause")

    def request_stop(self):
        with self._stop_lock:
            if self.is_running() and not self._stop_requested:
                self._stop_requested = True
                try:
                    if self.process.stdin is not None:
                        self.process.stdin.write("STOP\n")
                        self.process.stdin.flush()
                except Exception:
                    self.process.terminate()

    def stop(self, timeout=3):
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            self.request_stop()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        for reader in self._reader_threads:
            reader.join(timeout=0.5)
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(process, name, None)
            if stream is not None:
                stream.close()
        self.process = None
        self._measurement_started = False
        self._measurement_paused = False
        self._stop_requested = False


def save_live_spectrum_frame(
    frame: dict,
    wavelength: str,
    output_directory: Optional[str] = None,
    repetition: int = 1,
) -> str:
    """Persist one live frame in the same two-column CSV shape as measure()."""
    wavelengths = frame.get("wavelength", [])
    intensities = frame.get("intensity", [])
    if not wavelengths or len(wavelengths) != len(intensities):
        raise ValueError("live spectrometer frame contains invalid spectrum data")

    destination = Path(output_directory or _spectra_dir).expanduser()
    destination.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = destination / f"{wavelength}_{timestamp}_r{int(repetition):03d}.csv"
    with path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow((0, 1))
        writer.writerows(zip(wavelengths, intensities))
    return str(path)


def save_dark_reference_frame(
    frame: dict,
    wavelength: str,
    integration_time: int,
    smooth: int,
    xtiming: int,
) -> str:
    """Persist a Schedule dark using the parameters required for matching."""
    wavelengths = frame.get("wavelength", [])
    intensities = frame.get("intensity", [])
    from .stellar_spectrometer import save_dark_reference

    path = save_dark_reference(
        wavelengths,
        intensities,
        {
            "wavelength": str(wavelength),
            "inttime": int(integration_time),
            "smooth": int(smooth),
            "xtiming": int(xtiming),
        },
    )
    return str(path)


class SpectrometerBackend:
    """Simulated spectrometer backend preserving the hardware UI contract."""

    def __init__(self, mode: int = 0):
        # Always operate in simulated mode in this hardware-free edition.
        self.mode = 0 if mode == 0 else 1
        self.spec_map_num = {band: idx for idx, band in enumerate(WAVELENGTH_BANDS)}
        self.initialized = True
        self.last_error = None
        self.data_dir = _spectra_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        print("[spec] Backend initialized (simulated hardware)")

    def measure(
        self,
        wavelength: str,
        integration_time: int = 50,
        scans_avg: int = 1,
        smooth: int = 0,
        xtiming: int = 3,
        output_directory: Optional[str] = None,
    ) -> Optional[str]:
        """Generate a synthetic spectrum CSV and return its path."""
        if wavelength not in WAVELENGTH_BANDS:
            print(f"[spec] Invalid wavelength band: {wavelength}")
            return None

        wavelengths, intensities = generate_synthetic_spectrum(
            wavelength,
            integration_time=integration_time,
            scans_avg=scans_avg,
            smooth=smooth,
        )
        destination = Path(output_directory or self.data_dir).expanduser()
        destination.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = destination / f"{wavelength}_{timestamp}.csv"
        with path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            writer.writerow((0, 1))
            writer.writerows(zip(wavelengths.tolist(), intensities.tolist()))
        print(f"[spec] Simulated measurement saved for {wavelength}: {path}")
        return str(path)

    def get_available_wavelengths(self) -> list:
        """Return list of available wavelength bands."""
        return WAVELENGTH_BANDS
