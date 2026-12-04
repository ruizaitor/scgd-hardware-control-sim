"""Simulated GPIO controller for individual pinch valves (hardware-free demo)."""

import time

GPIO = None
RPI_AVAILABLE = False

VALVE_PINS = {
    1: 17,
    2: 18,
    3: 27,
    4: 22,
    5: 23,
}

STAGES = {
    "A": [0, 0, 0, 0, 0],
    "B": [0, 1, 1, 0, 0],
    "C": [0, 0, 1, 0, 0],
    "D": [1, 0, 0, 0, 1],
    "E": [1, 0, 0, 0, 1],
    "F": [1, 1, 1, 1, 1],
    "G": [1, 0, 1, 1, 1],
}

_SIM_VALVE_STATES = {valve: 0 for valve in VALVE_PINS}


def _emit(logger, msg: str):
    print(msg)
    if logger is not None:
        logger(msg)


def valve_setup():
    """Initialize simulated individual valve states."""
    for valve in VALVE_PINS:
        _SIM_VALVE_STATES[valve] = 0
    print("[SIM] valve_setup()")


def control_valve(valve: int, state: int, logger=None):
    if valve not in VALVE_PINS:
        _emit(logger, f"[VALVES] Invalid valve number: {valve}")
        return
    _SIM_VALVE_STATES[valve] = 1 if state else 0
    _emit(logger, f"[SIM] Valve {valve} {'opened' if state else 'closed'}")


def set_stage(stage):
    """Apply a named multi-valve stage configuration in simulation mode."""
    if stage in STAGES:
        for valve, state in enumerate(STAGES[stage], start=1):
            control_valve(valve, state)
        print(f"Stage {stage} applied (simulated).")
    else:
        print(f"Invalid stage: {stage}")


def control_multiple_valves(valve_states: dict, logger=None):
    _emit(logger, "[VALVES] Starting multiple valve operation (simulated)")
    for valve, state in valve_states.items():
        control_valve(int(valve), int(state), logger=logger)
    _emit(logger, "[VALVES] Multiple valve operation completed (simulated).")
    return True
