"""Simulated positioning system backend API for the hardware-free desktop demo.

Preserves the exact `PositioningBackend` interface used by `main.py` and
`gelp.workflows`:
- `auto_home()`: perform simulated homing sequence for X, Y, Z
- `move_relative(axis, delta_mm, feedrate)`: move axis by +/- mm within bounds
- `move_to(x, y, z, feedrate)`: absolute move to coordinates
- `read_confirmed_position()`: return simulated referenced XYZ coordinates
- `correct_confirmed_position(target, feedrate)`: verify/correct coordinates
- `restore_position(target)`: restore a recovery target safely
"""

from functools import wraps
import math
import threading
import time
from typing import Optional

DUET_IP_DEFAULT = "simulated-duet"
STATUS_REQUEST_TIMEOUT = 1.0
RECOVERY_MAX_X_SEGMENT_MM = 1.0
POSITION_MAX_ERROR_MM = 0.01
RECOVERY_MAX_POSITION_ERROR_MM = POSITION_MAX_ERROR_MM
MAX_POSITION_CORRECTIONS = 5
HOMING_SEQUENCE = (
    ("Z", ("G91", "G1 H1 Z-25 F600", "G1 H2 Z1 F800", "G1 H1 Z-25 F200", "G90")),
    ("X", ("G91", "G1 H1 X-45 F300", "G1 H2 X1 F300", "G1 H1 X-45 F60", "G90")),
    ("Y", ("G91", "G1 H1 Y-65 F350", "G1 H2 Y5 F350", "G1 H1 Y-65 F220", "G90")),
)


def _serialized(method):
    """Prevent commands from different UI pages sharing a backend from interleaving."""

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._command_lock:
            return method(self, *args, **kwargs)

    return wrapper


class PositioningBackend:
    """In-memory XYZ stage simulator matching the Duet backend contract."""

    def __init__(self, duet_ip: str = DUET_IP_DEFAULT):
        self.duet_ip = duet_ip
        self.simulate = True
        self.requests = None
        self.homed = False
        self.verbose = False
        self.last_position_correction_count = 0
        self.last_position_correction_diagnostics = []
        self.last_position_diagnostics = {}
        self._sim_position = {"X": 0.0, "Y": 0.0, "Z": 0.0}
        self._command_lock = threading.RLock()
        self._stop_requested = threading.Event()
        print(f"[pos] simulated backend active (duet={self.duet_ip})")

    def _stop_is_requested(self) -> bool:
        event = getattr(self, "_stop_requested", None)
        return bool(event and event.is_set())

    def _query_machine_status(self):
        return "idle"

    def _read_axes_homed(self) -> bool:
        return bool(self.homed)

    def _query_axes_homed(self) -> bool:
        return bool(self.homed)

    def _ensure_homed_for_move(self) -> None:
        if not self.homed:
            self.auto_home()

    def _wait_for_homed(self, timeout: float = 120.0) -> bool:
        return not self._stop_is_requested()

    def _wait_for_idle(self, timeout: float = 30.0) -> bool:
        return not self._stop_is_requested()

    def _send(
        self,
        gcode: str,
        expect: bool = False,
        require_homed: bool = False,
        wait_timeout: float = 30.0,
        allow_when_stopped: bool = False,
    ) -> bool:
        if self._stop_is_requested() and not allow_when_stopped:
            return False
        if self.verbose:
            print(f"[pos] -> {gcode} (simulate=True)")
        time.sleep(0.01)
        return True

    def clear_stop_request(self):
        if self._stop_requested.is_set():
            self._stop_requested.clear()

    def request_stop(self):
        self._stop_requested.set()
        self.homed = False

    def disable_motors_async(self):
        """Request immediate stop and disable simulated motors."""
        self.request_stop()

        def disable_worker():
            self._send("M18", allow_when_stopped=True)
            self.homed = False
            print("[pos] Motors disabled (simulated)")

        thread = threading.Thread(target=disable_worker, daemon=True)
        thread.start()
        return thread

    @_serialized
    def correct_confirmed_position(self, target, feedrate=600.0):
        from gelp.workflows.schedule_recovery import checked_position

        target = checked_position(target)
        if not math.isfinite(float(feedrate)) or float(feedrate) <= 0:
            raise ValueError("Positioning feedrate must be finite and positive")
        if self._stop_is_requested():
            raise RuntimeError("Position correction cancelled")
        self._sim_position = dict(target)
        self.last_position_correction_count = 0
        self.last_position_correction_diagnostics = [
            {
                "corrections_sent": 0,
                "readback": dict(self._sim_position),
                "error_mm": {axis: 0.0 for axis in target},
                "axis_diagnostics": dict(self.last_position_diagnostics),
            }
        ]
        return dict(self._sim_position)

    def read_confirmed_position(self):
        if self._stop_is_requested():
            raise RuntimeError("Live referenced XYZ cannot be verified while stopped")
        if not self.homed:
            self.auto_home()
        self.last_position_diagnostics = {
            axis: {"userPosition": value, "simulated": True}
            for axis, value in self._sim_position.items()
        }
        return dict(self._sim_position)

    @_serialized
    def restore_position(self, target):
        from gelp.workflows.schedule_recovery import checked_position

        if self._stop_is_requested():
            raise RuntimeError("Position recovery cancelled")
        target = checked_position(target)
        if not self.homed:
            self.auto_home()
        self._send(
            f"G90\nG1 X{target['X']:.3f} Y{target['Y']:.3f} Z{target['Z']:.3f} F600",
            expect=True,
        )
        self._sim_position = dict(target)
        return dict(self._sim_position)

    @_serialized
    def auto_home(self):
        if self._stop_is_requested():
            raise RuntimeError("Positioning operation cancelled")
        for axis, commands in HOMING_SEQUENCE:
            for command in commands:
                if not self._send(command):
                    raise RuntimeError(f"Unable to home {axis}; command failed: {command}")
        self._sim_position = {"X": 0.0, "Y": 0.0, "Z": 0.0}
        self.homed = True
        time.sleep(0.03)
        print("[pos] Homing complete (simulated)")
        return dict(self._sim_position)

    @_serialized
    def disable_motors(self):
        self.request_stop()
        self._send("M18", allow_when_stopped=True)
        self.homed = False
        print("[pos] Motors disabled (simulated)")

    def save_move_relative(self, axis: str, delta_mm: float, feedrate: float = 600.0):
        return self.move_relative(axis, delta_mm, feedrate)

    @_serialized
    def move_relative(self, axis: str, delta_mm: float, feedrate: float = 600.0):
        from gelp.workflows.schedule_recovery import checked_position

        axis = axis.upper()
        if axis not in ("X", "Y", "Z"):
            raise ValueError("axis must be 'X', 'Y' or 'Z'")
        if (
            not math.isfinite(float(delta_mm))
            or not math.isfinite(float(feedrate))
            or float(feedrate) <= 0
        ):
            raise ValueError("Movement and feedrate must be finite; feedrate must be positive")
        self._ensure_homed_for_move()
        target = dict(self._sim_position)
        target[axis] += float(delta_mm)
        target = checked_position(target)
        self._send(f"G91\nG1 {axis}{float(delta_mm):.3f} F{feedrate}\nG90", expect=True)
        self._sim_position = target
        return dict(self._sim_position)

    @_serialized
    def move_to(
        self,
        x: Optional[float],
        y: Optional[float],
        z: Optional[float],
        feedrate: float = 600.0,
    ):
        from gelp.workflows.schedule_recovery import checked_position

        if x is None and y is None and z is None:
            return None
        if not math.isfinite(float(feedrate)) or float(feedrate) <= 0:
            raise ValueError("Positioning feedrate must be finite and positive")
        self._ensure_homed_for_move()
        target = dict(self._sim_position)
        for axis, value in zip("XYZ", (x, y, z)):
            if value is not None:
                target[axis] = float(value)
        target = checked_position(target)
        parts = [f"{a}{target[a]:.3f}" for a, v in zip("XYZ", (x, y, z)) if v is not None]
        self._send(f"G90\nG1 {' '.join(parts)} F{feedrate}", expect=True)
        self._sim_position = target
        return dict(self._sim_position)
