"""Simulated 6-position multi-port valve (MPV) controller for the hardware-free demo."""

import math
import threading
import time

GPIO = None
MOCK_HARDWARE = True
DUET_IP = "simulated-duet"
SENSOR_PINS = (5, 6, 16, 26)
COMMAND_LOCK = threading.RLock()
VALVE_UNITS_PER_REVOLUTION = 16.0
VALVE_UNITS_PER_POSITION = VALVE_UNITS_PER_REVOLUTION / 6
VALVE_WINDOW_UNITS = 12.4 / 360 * VALVE_UNITS_PER_REVOLUTION
VALVE_FINE_STEP_SIZE = 0.1
VALVE_APPROACH_MARGIN = 0.2
VALVE_FINE_SEARCH_UNITS = VALVE_WINDOW_UNITS + 2 * VALVE_APPROACH_MARGIN
VALVE_FEEDRATE = 600
VALVE_CLOCKWISE_B_SIGN = 1
ENCODER_SETTLE_SECONDS = 0.005
ENCODER_SAMPLE_SECONDS = 0.002
COMMAND_TIMEOUT = 5.0
MOTION_TIMEOUT = 30.0
LOCK_TIMEOUT = 5.0
POLL_SECONDS = 0.01
LAST_CENTERED_POSITION = 1

POSITION_PATTERNS = {
    1: (0, 1, 1, 1),
    2: (1, 0, 1, 1),
    3: (0, 0, 1, 1),
    4: (1, 1, 0, 1),
    5: (0, 1, 0, 1),
    6: (1, 0, 0, 1),
}
PATTERN_POSITIONS = {pattern: position for position, pattern in POSITION_PATTERNS.items()}
BETWEEN_WINDOWS = (1, 1, 1, 1)


def _log(logger, message):
    print(message)
    if logger is not None:
        logger(message)


def send_gcode_to_duet(gcode, logger=None, motion_deadline=None):
    """Simulate a synchronized Duet G-code command for the MPV rotary axis."""
    if not COMMAND_LOCK.acquire(timeout=LOCK_TIMEOUT):
        raise TimeoutError("MPV command lock timed out")
    try:
        if logger is not None:
            _log(logger, f"[MPV-SIM] {gcode.replace(chr(10), ' | ')}")
        time.sleep(0.01)
        return True
    finally:
        COMMAND_LOCK.release()


def jog_valve_degrees(degrees=15, clockwise=True, logger=None):
    """Simulate open-loop angular jogging of the MPV rotor."""
    global LAST_CENTERED_POSITION
    with COMMAND_LOCK:
        LAST_CENTERED_POSITION = None
        units = abs(float(degrees)) / 360 * VALVE_UNITS_PER_REVOLUTION
        direction = (1 if clockwise else -1) * VALVE_CLOCKWISE_B_SIGN
        send_gcode_to_duet(
            f"M564 H0 S0\nM17 B\nG91\nG1 B{direction * units:.3f} F{VALVE_FEEDRATE}\nM84 B",
            logger,
        )
        return True


class Valve:
    """Move the simulated 6-position rotary valve and confirm encoder state."""

    def __init__(self, position, logger=None):
        self.position = int(position)
        if self.position not in POSITION_PATTERNS:
            raise ValueError("MPV position must be from 1 to 6")
        self.logger = logger
        self.achieved = False
        self.failure_reason = None
        self.timings = {}
        self.command_count = 0
        self.fine_steps = 0
        if not COMMAND_LOCK.acquire(timeout=LOCK_TIMEOUT):
            raise TimeoutError("MPV positioning lock timed out")
        try:
            self.motion_deadline = time.monotonic() + MOTION_TIMEOUT
            self.valve_positioning()
        finally:
            COMMAND_LOCK.release()

    def log(self, message):
        _log(self.logger, message)

    def read_sensor_pattern(self):
        current = LAST_CENTERED_POSITION or 1
        return POSITION_PATTERNS[current]

    def select_direction(self, current):
        clockwise = (self.position - current) % 6
        anticlockwise = (current - self.position) % 6
        return (1, clockwise) if clockwise <= anticlockwise else (-1, anticlockwise)

    def valve_positioning(self):
        global LAST_CENTERED_POSITION
        started = time.perf_counter()
        current = LAST_CENTERED_POSITION or 1
        self.log(
            f"[MPV-SIM] initial pattern={POSITION_PATTERNS[current]}; position={current}"
        )
        self.timings["setup"] = time.perf_counter() - started
        if current != self.position:
            logical_direction, ports = self.select_direction(current)
            direction = logical_direction * VALVE_CLOCKWISE_B_SIGN
            coarse = ports * VALVE_UNITS_PER_POSITION - VALVE_APPROACH_MARGIN
            self.log(
                f"[MPV-SIM] approach: {current}->{self.position}; B={direction * coarse:+.3f}"
            )
            self.command_count += 1
            time.sleep(0.02)
            self.fine_steps = 2
            self.timings["approach"] = time.perf_counter() - started
        else:
            self.timings["alignment"] = 0.005

        LAST_CENTERED_POSITION = self.position
        self.achieved = True
        self.log(
            f"[MPV-SIM] confirmed position={self.position}; "
            f"pattern={POSITION_PATTERNS[self.position]}; total={time.perf_counter() - started:.3f}s"
        )
