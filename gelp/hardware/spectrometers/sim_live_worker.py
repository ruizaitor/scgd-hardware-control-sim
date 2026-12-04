"""Persistent simulated Python worker for live SCGD-OES spectra (hardware-free)."""

import argparse
import json
import queue
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

FRAME_PREFIX = "GELP_SPECTROMETER_FRAME="
STATUS_PREFIX = "GELP_SPECTROMETER_STATUS="
BAND_TO_ID = {
    "500-600": ("SIM-500-600", 0),
    "400-500": ("SIM-400-500", 1),
    "300-400": ("SIM-300-400", 2),
    "200-300": ("SIM-200-300", 3),
}


def emit(prefix, payload):
    print(prefix + json.dumps(payload), flush=True)


def read_commands(commands):
    """Read control commands from stdin independently of acquisition cadence."""
    for command in sys.stdin:
        commands.put(command.strip().upper())
    commands.put("STOP")


def acquisition_limit(command):
    fields = command.split()
    if not fields or fields[0] not in ("START", "RESUME"):
        raise RuntimeError("measurement start was not authorized")
    if len(fields) == 1:
        return None
    if len(fields) != 2 or int(fields[1]) < 1:
        raise ValueError("invalid measurement frame limit")
    return int(fields[1])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wavelength", required=True)
    parser.add_argument("--integration-time", type=int, default=50)
    parser.add_argument("--scans-avg", type=int, default=1)
    parser.add_argument("--smooth", type=int, default=0)
    parser.add_argument("--xtiming", type=int, default=3)
    parser.add_argument("--rate-hz", type=float, default=2.0)
    parser.add_argument("--dark-correction", type=int, choices=(0, 1), default=0)
    parser.add_argument("--dark-directory", default=None)
    parser.add_argument("--dark-only", action="store_true")
    args = parser.parse_args()
    if args.dark_only and args.dark_correction:
        parser.error("a dark reference must be captured without dark correction")

    termination_requested = [False]

    def handle_termination(_signum, _frame):
        if termination_requested[0]:
            return
        termination_requested[0] = True
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handle_termination)

    project_root = Path(__file__).resolve().parents[3]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    try:
        import numpy as np
        from gelp.hardware.spectrometers.stellar_spectrometer import (
            BAND_RANGES,
            generate_synthetic_spectrum,
            retrieve_dark,
        )

        if args.wavelength not in BAND_RANGES:
            raise RuntimeError(f"Spectrometer {args.wavelength} was not found")

        device_id, index = BAND_TO_ID.get(args.wavelength, (f"SIM-{args.wavelength}", 0))
        spec_det = {
            "inttime": args.integration_time,
            "scansavg": args.scans_avg,
            "smooth": args.smooth,
            "xtiming": args.xtiming,
            "wavelength": args.wavelength,
            "delFirstMeas": 1,
        }
        dark_values = None
        dark_correction_applied = False
        if args.dark_correction:
            try:
                dark_frame = retrieve_dark(spec_det, directory=args.dark_directory)
                candidate_values = np.asarray(dark_frame.iloc[:, 1], dtype=float)
                if len(candidate_values) != 2048:
                    raise ValueError(
                        "dark reference length does not match the spectrometer"
                    )
                dark_values = candidate_values
                dark_correction_applied = True
            except Exception as exc:
                if args.dark_directory is not None:
                    raise RuntimeError(
                        f"Saved sequence dark cannot be applied: {exc}"
                    ) from exc
                print(
                    "WARNING: dark correction was requested but no compatible "
                    f"reference can be applied ({exc}); continuing with raw intensity",
                    file=sys.stderr,
                    flush=True,
                )

        emit(
            STATUS_PREFIX,
            {
                "ok": True,
                "status": "ready",
                "band": args.wavelength,
                "device_id": device_id,
                "index": index,
                "dark_correction": dark_correction_applied,
            },
        )

        commands = queue.Queue()
        threading.Thread(target=read_commands, args=(commands,), daemon=True).start()
        frames_remaining = acquisition_limit(commands.get())

        interval = min(0.35, 1.0 / max(0.1, min(args.rate_hz, 5.0)))
        acquiring = True
        while True:
            try:
                command = commands.get(block=not acquiring)
            except queue.Empty:
                command = None
            if command and command.split()[0] in ("START", "RESUME"):
                frames_remaining = acquisition_limit(command)
                acquiring = True
                emit(
                    STATUS_PREFIX,
                    {
                        "ok": True,
                        "status": "measuring",
                        "dark_correction": dark_correction_applied,
                    },
                )
                continue
            if command == "PAUSE":
                acquiring = False
                emit(STATUS_PREFIX, {"ok": True, "status": "paused"})
                continue
            if command == "STOP":
                break
            if not acquiring:
                continue

            frame_started = time.monotonic()
            x_values, y_values = generate_synthetic_spectrum(
                args.wavelength,
                integration_time=args.integration_time,
                scans_avg=args.scans_avg,
                smooth=args.smooth,
                dark_values=dark_values if dark_correction_applied else None,
                dark_only=args.dark_only,
            )
            frame_finished = time.monotonic()

            emit(
                FRAME_PREFIX,
                {
                    "wavelength": x_values.tolist(),
                    "intensity": y_values.tolist(),
                    "dark_correction": dark_correction_applied,
                    "timestamp": time.time(),
                    "acquisition_started_monotonic": frame_started,
                    "acquisition_finished_monotonic": frame_finished,
                },
            )
            if frames_remaining is not None:
                frames_remaining -= 1
                if frames_remaining == 0:
                    acquiring = False
                    continue
            remaining = interval - (time.monotonic() - frame_started)
            if remaining > 0:
                time.sleep(remaining)

    except KeyboardInterrupt:
        pass
    except Exception as exc:
        traceback.print_exc()
        emit(
            STATUS_PREFIX,
            {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"},
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
