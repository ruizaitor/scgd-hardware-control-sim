# main.py
import math
import os
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from gelp.hardware.valves.individual_valve_controller import (
    VALVE_PINS,
    control_multiple_valves,
    valve_setup,
)

# Optional: nicer PNG resizing if Pillow is installed
try:
    from PIL import Image, ImageTk  # pip install pillow
    PIL_AVAILABLE = True
except Exception:
    PIL_AVAILABLE = False

import json
import platform
from copy import deepcopy

from gelp.cloud.firestore.sequence_run import (
    create_sequence_run_id,
    parse_sequence_run_id,
)
from gelp.hardware.positioning.duet_backend import POSITION_MAX_ERROR_MM

# UI style helpers
from gelp.ui.styles import (
    ACCENT_BLUE,
    BASE_FONT,
    BORDER,
    SURFACE,
    TITLE_FONT,
    WINDOW_BG,
    apply_style,
    entry_config,
    label_config,
    spinbox_config,
    style_button,
    style_logs,
)
from gelp.workflows.schedule_recovery import ScheduleRecovery, checked_position

# Config file (simple JSON)
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
SCHEDULE_BLOCKS_PATH = os.path.join(os.path.dirname(__file__), "schedule_blocks.xlsx")
SCHEDULE_SEQUENCES_PATH = os.path.join(os.path.dirname(__file__), "schedule_sequences.xlsx")
SCHEDULE_RECOVERY_DIR = os.path.join(os.path.dirname(__file__), ".schedule_runs")
DEFAULT_CONFIG = {
    "Peristaltic_Pump": {
        "port": "SIMULATED_PORT",
        "channels": {
            str(channel): {
                "tube_id": {1: 229, 2: 185, 3: 185}.get(channel, 317),
                "back_angle": 0,
                "direction": 0,
                "mode": 1,
                "flow_unit": 1,
            }
            for channel in range(1, 5)
        },
        "line_assignation": {
            "1": "Blank", "2": "Blank", "3": "Sample", "4": "Pattern"
        },
        "compositions": {
            "Blank": {
                "HNO_3": {"value": 1, "unit": "% v/v"}
            },
            "Pattern": {
                "Mn": {"value": 1014, "unit": "mg/L"},
                "Cd": {"value": 1010, "unit": "mg/L"},
                "Cu": {"value": 1006, "unit": "mg/L"},
                "Li": {"value": 26, "unit": "mg/L"},
                "Mg": {"value": 20, "unit": "mg/L"},
                "HNO_3": {"value": 1, "unit": "% v/v"},
            },
        },
    }
}
PUMP_CHANNEL_COUNT = 4
DEFAULT_MANUAL_PUMP_FLOWS = {1: 3.0, 2: 1.5, 3: 1.5, 4: 5.0}
PUMP_MODE_FLOW_RATE = 1
PUMP_FLOW_UNIT_ML_MIN = 1
SCHEDULE_USB_RECONNECT_TIMEOUT = 45.0
SCHEDULE_USB_RECONNECT_INTERVAL = 1.0
SCHEDULE_LIVE_HANDOFF_TIMEOUT = 15.0


def _default_manual_pump_flow(channel_id):
    return DEFAULT_MANUAL_PUMP_FLOWS.get(int(channel_id), 5.0)


def _is_spectrometer_usb_disconnect(error) -> bool:
    text = str(error).lower()
    return any(
        marker in text
        for marker in (
            "usb.core.usberror",
            "errno 19",
            "no such device",
            "no devices found",
        )
    )


SCHEDULE_BLOCK_COLUMNS = [
    "name",
    "type",
    "pump_channel",
    "flow_rate_ml_min",
    "multiple_valve_position",
    "individual_valves",
    "relative_x_mm",
    "relative_y_mm",
    "relative_z_mm",
    "spectrometer",
    "integration_time_ms",
    "scans_avg",
    "smooth",
    "xtiming",
    "repetitions",
    "duration_s",
    "dark_correction",
    "optimal_position_element",
    "chronogram_plan",
    "composition_metadata",
    "notes",
]
SCHEDULE_OPTIONAL_COLUMNS = {
    "individual_valves", "optimal_position_element", "chronogram_plan",
    "composition_metadata",
}
SCHEDULE_SEQUENCE_COLUMNS = ["sequence_name", "step_order", *SCHEDULE_BLOCK_COLUMNS]


def _apply_ui_scaling(root: tk.Tk):
    """Normalize Tk scaling across Python/Tk builds. Override with GELP_UI_SCALE."""
    scale_env = os.environ.get("GELP_UI_SCALE")
    try:
        if scale_env:
            root.tk.call("tk", "scaling", float(scale_env))
        else:
            root.tk.call("tk", "scaling", 1.1)
    except Exception:
        pass


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return dict(DEFAULT_CONFIG)
    except Exception:
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> bool:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        return True
    except Exception as e:
        print(f"Error saving config: {e}")
        return False


def get_pump_channel_config(cfg: dict, channel_id: int) -> dict:
    """Return validated per-channel settings, including legacy config migration."""
    pump_cfg = cfg.get("Peristaltic_Pump", {})
    channel_cfg = pump_cfg.get("channels", {}).get(str(channel_id), {})

    default_tube_id = DEFAULT_CONFIG["Peristaltic_Pump"]["channels"].get(
        str(channel_id), {"tube_id": 317}
    )["tube_id"]
    legacy_tube_mm = pump_cfg.get("tube_id", default_tube_id / 100)
    try:
        legacy_tube_id = round(float(legacy_tube_mm) * 100)
    except (TypeError, ValueError):
        legacy_tube_id = default_tube_id

    def _bounded_int(value, default, minimum, maximum):
        try:
            return max(minimum, min(maximum, int(value)))
        except (TypeError, ValueError):
            return default

    return {
        "tube_id": _bounded_int(channel_cfg.get("tube_id", legacy_tube_id), default_tube_id, 13, 317),
        "back_angle": _bounded_int(channel_cfg.get("back_angle", 0), 0, 0, 999),
        "direction": _bounded_int(channel_cfg.get("direction", 0), 0, 0, 1),
        "mode": PUMP_MODE_FLOW_RATE,
        "flow_unit": PUMP_FLOW_UNIT_ML_MIN,
    }


def get_line_assignation(cfg: dict) -> dict:
    """Return the current channel-to-role mapping, migrating the legacy shape."""
    defaults = dict(DEFAULT_CONFIG["Peristaltic_Pump"]["line_assignation"])
    stored = cfg.get("Peristaltic_Pump", {}).get("line_assignation", {})
    if not isinstance(stored, dict):
        return defaults
    roles = {"Blank", "Sample", "Pattern"}
    if all(str(key) in {"1", "2", "3", "4"} for key in stored):
        for channel in defaults:
            role = str(stored.get(channel, defaults[channel])).strip().title()
            if role in roles:
                defaults[channel] = role
        return defaults
    # Legacy files stored role -> channel and could not represent two blanks.
    for role, channel in stored.items():
        normalized_role = str(role).strip().title()
        if normalized_role not in roles:
            continue
        try:
            channel = str(int(channel))
        except (TypeError, ValueError):
            continue
        if channel in defaults:
            defaults[channel] = normalized_role
    return defaults


def get_line_compositions(cfg: dict) -> dict:
    """Return validated UI compositions without exposing other pump settings."""
    defaults = deepcopy(DEFAULT_CONFIG["Peristaltic_Pump"]["compositions"])
    stored = cfg.get("Peristaltic_Pump", {}).get("compositions", {})
    if not isinstance(stored, dict):
        return defaults
    result = {}
    for role in ("Blank", "Pattern"):
        raw = stored.get(role, defaults[role])
        if not isinstance(raw, dict):
            raw = defaults[role]
        normalized = {}
        for component, details in raw.items():
            name = str(component).strip()
            if not name or not isinstance(details, dict):
                continue
            try:
                value = float(details.get("value"))
            except (TypeError, ValueError):
                continue
            unit = str(details.get("unit") or "").strip()
            if value < 0 or not unit:
                continue
            normalized[name] = {
                "value": int(value) if value.is_integer() else value,
                "unit": unit,
            }
        result[role] = normalized or deepcopy(defaults[role])
    return result


def get_pattern_composition_metadata(cfg: dict) -> dict:
    """Return only pattern composition for Firestore measurement metadata."""
    return deepcopy(get_line_compositions(cfg)["Pattern"])


def build_chronogram_metadata(block: dict, plan: list, cfg: dict) -> dict:
    """Build cloud metadata without leaking experimental line assignments."""
    metadata = {
        "measurement_type": "chronogram",
        "chronogram_plan": deepcopy(plan),
    }
    if str(block.get("composition_metadata") or "").strip() == "Pattern":
        metadata["pattern_composition"] = get_pattern_composition_metadata(cfg)
    return metadata


def _clean_schedule_value(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return value


def _format_schedule_value(value):
    if value in ("", None):
        return "-"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _parse_pump_targets(block: dict):
    """Return the ordered {channel_id: flow_ml_min} requested by a block."""
    channel_value = block.get("pump_channel")
    flow_value = block.get("flow_rate_ml_min")
    if channel_value in ("", None) and flow_value in ("", None):
        return None
    if channel_value in ("", None) or flow_value in ("", None):
        raise ValueError("pump_channel and flow_rate_ml_min must be provided together")

    def _items(value):
        return [item.strip() for item in str(value).replace(";", ",").split(",") if item.strip()]

    channels = _items(channel_value)
    flows = _items(flow_value)
    if len(channels) != len(flows):
        raise ValueError("pump_channel and flow_rate_ml_min must contain the same number of values")

    targets = {}
    for channel_text, flow_text in zip(channels, flows):
        try:
            channel_number = float(channel_text)
            channel_id = int(channel_number)
            flow = float(flow_text)
        except (TypeError, ValueError):
            raise ValueError("invalid pump channel or flow rate")
        if channel_number != channel_id or not 1 <= channel_id <= PUMP_CHANNEL_COUNT:
            raise ValueError(f"pump channel must be an integer from 1 to {PUMP_CHANNEL_COUNT}")
        if channel_id in targets:
            raise ValueError(f"pump channel {channel_id} is duplicated")
        if not 0.02 <= flow <= 48:
            raise ValueError("pump flow must be between 0.02 and 48 mL/min")
        targets[channel_id] = flow
    return targets


def _parse_individual_valves(value):
    """Parse ``1:1,3:0`` into the valve states explicitly requested."""
    if value in ("", None):
        return {}

    valve_states = {}
    for item in str(value).replace(";", ",").split(","):
        try:
            valve_text, state_text = item.strip().split(":")
            valve, state = int(valve_text), int(state_text)
        except (TypeError, ValueError):
            raise ValueError("individual_valves must use valve:state pairs, e.g. 1:1,3:0")
        if valve not in VALVE_PINS:
            raise ValueError(f"individual valve must be one of {sorted(VALVE_PINS)}")
        if state not in (0, 1):
            raise ValueError("individual valve state must be 0 or 1")
        if valve in valve_states:
            raise ValueError(f"individual valve {valve} is duplicated")
        valve_states[valve] = state
    return valve_states


def _parse_chronogram_plan(value):
    """Parse historical frame plans and continuous, time-based plans."""
    if value in ("", None):
        raise ValueError("chronogram_plan is required")
    try:
        plan = json.loads(value) if isinstance(value, str) else deepcopy(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("chronogram_plan must be valid JSON") from exc
    if not isinstance(plan, list) or not plan:
        raise ValueError("chronogram_plan must be a non-empty list")
    normalized = []
    route_positions = {}
    timed = isinstance(plan[0], dict) and "duration_s" in plan[0]
    for index, stage in enumerate(plan, start=1):
        if not isinstance(stage, dict):
            raise ValueError(f"chronogram stage {index} must be an object")
        if timed:
            try:
                duration = float(stage["duration_s"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"chronogram stage {index} requires duration_s") from exc
            if not math.isfinite(duration) or duration <= 0 or "frames" in stage:
                raise ValueError(f"chronogram stage {index} has invalid duration_s")
            targets = _parse_pump_targets(stage)
            valves = _parse_individual_valves(stage.get("individual_valves"))
            try:
                position = int(stage.get("multiple_valve_position"))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"chronogram stage {index} requires MPV position") from exc
            if not targets or set(targets) != {1, 3, 4} or valves != {3: 1} or position not in (1, 2):
                raise ValueError(f"chronogram stage {index} requires L1, L3, L4, V3 open and MPV 1 or 2")
            from gelp.hardware.pumps.labmate4_controller import is_flow_rate_valid
            for channel, flow in targets.items():
                if not is_flow_rate_valid(round(flow * 1000), PUMP_FLOW_UNIT_ML_MIN):
                    raise ValueError(
                        f"chronogram stage {index} L{channel} flow {flow:g} mL/min "
                        "is outside the pump driver's allowed range (0.032-48 mL/min)"
                    )
            item = deepcopy(stage)
            item.update(duration_s=duration, multiple_valve_position=position)
            normalized.append(item)
            continue
        if "duration_s" in stage:
            raise ValueError("chronogram cannot mix frame and timed stages")
        try:
            frames = int(stage.get("frames"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"chronogram stage {index} frames must be an integer") from exc
        if frames < 1:
            raise ValueError(f"chronogram stage {index} frames must be positive")
        targets = _parse_pump_targets(stage)
        if not targets:
            raise ValueError(f"chronogram stage {index} requires pump targets")
        valves = _parse_individual_valves(stage.get("individual_valves"))
        if set(valves) != {3}:
            raise ValueError(
                f"chronogram stage {index} must explicitly define V3 only"
            )
        try:
            mpv_position = int(stage.get("multiple_valve_position"))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"chronogram stage {index} requires MPV position 1 or 2"
            ) from exc
        channels = set(targets)
        if channels == {1, 3}:
            expected_v3 = 1
        elif channels == {1, 4}:
            expected_v3 = 0
        else:
            raise ValueError(
                f"chronogram stage {index} must use L1 with either L3 or L4"
            )
        if mpv_position not in (1, 2) or valves[3] != expected_v3:
            raise ValueError(
                f"chronogram stage {index} route requires a supported MPV "
                f"position and V3={expected_v3}"
            )
        route_key = tuple(sorted(channels))
        if not route_positions:
            route_positions[route_key] = mpv_position
            paired_key = (1, 3) if route_key == (1, 4) else (1, 4)
            route_positions[paired_key] = 3 - mpv_position
        elif route_positions.get(route_key) != mpv_position:
            raise ValueError(
                f"chronogram stage {index} uses an inconsistent MPV position"
            )
        normalized.append({
            "frames": frames,
            "pump_channel": ",".join(str(channel) for channel in targets),
            "flow_rate_ml_min": ",".join(
                format(flow, ".12g") for flow in targets.values()
            ),
            "multiple_valve_position": mpv_position,
            "individual_valves": ",".join(
                f"{valve}:{state}" for valve, state in valves.items()
            ),
        })
    return normalized


def get_mpv_state(peripheral_state: dict) -> dict:
    """Return the single MPV state shared by Manual and Schedule Testing."""
    mpv_state = peripheral_state.setdefault(
        "multiple_position_valve",
        {
            "last_position": None,
            "position_confirmed": False,
            "busy": False,
        },
    )
    mpv_state.setdefault("last_position", None)
    mpv_state.setdefault("position_confirmed", False)
    mpv_state.setdefault("busy", False)
    return mpv_state


def jog_mpv_open_loop(degrees, clockwise, logger=None) -> bool:
    """Run the open-loop MPV movement used by both control pages."""
    direction_name = "clockwise" if clockwise else "counter-clockwise"
    if logger is not None:
        logger(
            f"-> Jogging MPV {degrees:g} degrees {direction_name} "
            "(open loop)"
        )

    from gelp.hardware.valves.mpv_controller import jog_valve_degrees

    def valve_log(message):
        if logger is not None:
            logger(f"-> MPV: {message}")

    success = jog_valve_degrees(
        degrees,
        clockwise=clockwise,
        logger=valve_log,
    )
    if logger is not None:
        if success:
            logger("-> MPV jog completed")
        else:
            logger("-> MPV jog command failed; check Duet connection")
    return bool(success)


def move_mpv_to_position(position, logger=None) -> bool:
    """Move to and confirm an exact MPV position using all encoder channels."""
    from gelp.hardware.valves.mpv_controller import Valve

    try:
        target = int(position)
    except (TypeError, ValueError):
        raise ValueError("MPV position must be from 1 to 6")
    if not 1 <= target <= 6:
        raise ValueError("MPV position must be from 1 to 6")

    if logger is not None:
        logger(f"-> MPV: moving to exact position {target} (encoder confirmed)")
    started_at = time.perf_counter()
    outcome = "error"
    try:
        valve = Valve(target, logger=logger)
        if not valve.achieved:
            outcome = "not confirmed"
            if logger is not None:
                reason = valve.failure_reason or "encoder position not confirmed"
                logger(f"-> MPV: position {target} not confirmed: {reason}")
            return False
        outcome = "confirmed"
        if logger is not None:
            logger(f"-> MPV: exact position {target} confirmed")
        return True
    finally:
        # End-to-end driver call, including setup, search and cleanup. This
        # is not a measurement of rotor motion alone or proof of centering.
        elapsed = time.perf_counter() - started_at
        message = (
            f"-> MPV timing: target={target}; total={elapsed:.3f} s; "
            f"result={outcome} (setup + search + cleanup)"
        )
        if logger is not None:
            logger(message)
        else:
            print(message)


def select_mpv_position(mpv_state: dict, target, logger=None) -> bool:
    """Select an exact position and update shared state only after confirmation."""
    try:
        target_position = int(target)
    except (TypeError, ValueError):
        raise ValueError("MPV position must be from 1 to 6")
    if not 1 <= target_position <= 6:
        raise ValueError("MPV position must be from 1 to 6")

    if not move_mpv_to_position(target_position, logger=logger):
        mpv_state["position_confirmed"] = False
        return False

    mpv_state["last_position"] = target_position
    mpv_state["position_confirmed"] = True
    return True


def run_mpv_with_failure_stop(app, operation, logger=None, cancel_requested=None):
    """Keep peripherals running on success; stop pumps after unconfirmed motion."""
    started = time.perf_counter()

    def emit(message):
        if logger is not None:
            logger(message)

    try:
        if cancel_requested is not None and cancel_requested():
            raise RuntimeError("sequence cancelled before MPV movement")
        if not operation():
            raise RuntimeError("MPV position/movement not confirmed")
        if cancel_requested is not None and cancel_requested():
            raise RuntimeError("sequence cancelled during MPV movement")
        return True
    except Exception as exc:
        emit(f"-> SAFETY: {exc}; stopping pump lines")
        from types import SimpleNamespace

        from gelp.hardware.pumps import labmate4_controller as pump_mod

        active = app.active_pump_channels
        failed = []
        with pump_mod.pump_command_lock:
            for channel_id in range(1, PUMP_CHANNEL_COUNT + 1):
                channel = active.get(channel_id, SimpleNamespace(chan_id=channel_id))
                try:
                    stopped = pump_mod.pump_chan_stop(channel)
                except Exception as stop_error:
                    stopped = False
                    emit(f"-> MPV pump stop error: channel={channel_id}; {stop_error}")
                if stopped:
                    active.pop(channel_id, None)
                else:
                    failed.append(channel_id)
        state = app.peripheral_state.setdefault("peristaltic_pump", {}).setdefault("channels", {})
        for channel_id in range(1, PUMP_CHANNEL_COUNT + 1):
            channel_state = state.setdefault(str(channel_id), {})
            channel_state["running"] = channel_id in failed
            channel_state["stop_unconfirmed"] = channel_id in failed
        notify = getattr(app, "notify_peripheral_state_changed", None)
        if callable(notify):
            app.after(0, notify)
        if failed:
            emit(f"-> SAFETY: unable to confirm stopped pump lines {failed}")
        return False
    finally:
        emit(
            f"-> MPV operation timing: total={time.perf_counter() - started:.3f}s; "
            "routine_pump_pause=False"
        )


def move_mpv_with_failure_stop(app, mpv_state, target, logger=None, cancel_requested=None):
    mpv_state["position_confirmed"] = False
    success = run_mpv_with_failure_stop(
        app, lambda: select_mpv_position(mpv_state, target, logger=logger), logger,
        cancel_requested=cancel_requested,
    )
    if not success:
        mpv_state["position_confirmed"] = False
    return success


def _play_operator_alert(dialog):
    """Play one short native notification without adding an audio dependency."""
    try:
        dialog.bell()
    except (AttributeError, tk.TclError):
        # Headless sessions and some display servers do not expose a bell.
        pass


def confirm_operator_action(owner, message, logger=None, timeout=60.0):
    """Show a modal OK gate from worker threads and wait until it is confirmed."""
    import threading

    finished = threading.Event()
    result = {"confirmed": False, "error": None}
    started = time.monotonic()
    deadline = started + timeout
    if logger is not None:
        logger(f"-> Waiting for operator confirmation (timeout {timeout:g}s): {message}")

    def show_prompt():
        dialog = None
        try:
            if finished.is_set() or time.monotonic() >= deadline:
                return
            window_owner = owner.winfo_toplevel()
            dialog = tk.Toplevel(window_owner)
            dialog.title("Confirmation required")
            dialog.configure(bg=SURFACE)
            dialog.resizable(False, False)
            dialog.transient(window_owner)

            content = tk.Frame(dialog, bg=SURFACE, padx=28, pady=24)
            content.pack(fill="both", expand=True)
            tk.Label(
                content,
                text=message,
                bg=SURFACE,
                fg="#222222",
                font=("Segoe UI", 12, "bold"),
                wraplength=420,
                justify="center",
            ).pack(padx=12, pady=(0, 20))

            def confirm():
                result["confirmed"] = True
                dialog.destroy()

            button = tk.Button(
                content,
                text="Okay",
                command=confirm,
                bg="#f4c542",
                activebackground="#d9ad26",
                fg="#222222",
                activeforeground="#222222",
                relief="flat",
                borderwidth=0,
                padx=18,
                pady=9,
                font=(*BASE_FONT, "bold"),
            )
            button.pack()
            dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
            dialog.bind("<Escape>", lambda _event: dialog.destroy())

            def check_cancelled():
                cancelled = getattr(owner, "sequence_running", True) is False
                if cancelled or time.monotonic() >= deadline:
                    result["error"] = (
                        "sequence cancelled" if cancelled else
                        f"operator confirmation timed out after {timeout:g}s"
                    )
                    dialog.destroy()
                else:
                    dialog.after(100, check_cancelled)

            dialog.after(100, check_cancelled)
            dialog.update_idletasks()
            x = window_owner.winfo_rootx() + max(
                0, (window_owner.winfo_width() - dialog.winfo_reqwidth()) // 2
            )
            y = window_owner.winfo_rooty() + max(
                0, (window_owner.winfo_height() - dialog.winfo_reqheight()) // 2
            )
            dialog.geometry(f"+{x}+{y}")
            dialog.grab_set()
            button.focus_set()
            _play_operator_alert(dialog)
            window_owner.wait_window(dialog)
        except Exception as exc:
            result["error"] = exc
            if dialog is not None:
                try:
                    dialog.destroy()
                except Exception:
                    pass
        finally:
            finished.set()

    if threading.current_thread() is threading.main_thread():
        show_prompt()
    else:
        try:
            owner.after(0, show_prompt)
        except Exception as exc:
            result["error"] = exc
            finished.set()
        if not finished.wait(timeout=timeout + 1):
            result["error"] = "operator confirmation UI did not respond before timeout"
            finished.set()

    if result["error"] is not None and logger is not None:
        logger(f"-> Confirmation dialog error: {result['error']}")
    elif result["confirmed"] and logger is not None:
        logger(f"-> Operator confirmation received after {time.monotonic() - started:.1f}s")
    return result["confirmed"]


def move_mpv_with_operator_confirmations(app, operation, logger=None, manual=False):
    """Compatibility wrapper: MPV movement no longer requires operator gates."""
    if getattr(app, "sequence_running", True) is False:
        return False
    return bool(operation())


def _schedule_block_summary(block: dict) -> str:
    parts = []
    if block.get("pump_channel"):
        parts.append(
            f"Pump Ch {block.get('pump_channel')} @ "
            f"{_format_schedule_value(block.get('flow_rate_ml_min'))} mL/min"
        )
    if block.get("multiple_valve_position"):
        parts.append(f"Valve {block.get('multiple_valve_position')}")
    if block.get("individual_valves"):
        parts.append(f"Individual valves {block.get('individual_valves')}")
    relative_parts = []
    for axis, column in (("X", "relative_x_mm"), ("Y", "relative_y_mm"), ("Z", "relative_z_mm")):
        if block.get(column) not in ("", None):
            relative_parts.append(f"{axis}{_format_schedule_value(block.get(column))}")
    if relative_parts:
        parts.append("Move " + " ".join(relative_parts) + " mm")
    if block.get("spectrometer"):
        parts.append(
            f"Spec {block.get('spectrometer')} "
            f"{_format_schedule_value(block.get('integration_time_ms'))} ms"
        )
    if block.get("repetitions"):
        parts.append(f"x{_format_schedule_value(block.get('repetitions'))}")
    if block.get("duration_s"):
        parts.append(f"{_format_schedule_value(block.get('duration_s'))} s")
    return " | ".join(parts) if parts else str(block.get("type", "block"))


def _validate_schedule_block(block: dict, row_number: int) -> None:
    try:
        _parse_pump_targets(block)
    except ValueError as exc:
        raise ValueError(f"Row {row_number}: {exc}")

    try:
        _parse_individual_valves(block.get("individual_valves"))
    except ValueError as exc:
        raise ValueError(f"Row {row_number}: {exc}")

    valve_position = block.get("multiple_valve_position")
    if valve_position not in ("", None):
        try:
            value = int(valve_position)
        except (TypeError, ValueError):
            raise ValueError(f"Row {row_number} has invalid multiple_valve_position")
        if value < 1 or value > 6:
            raise ValueError(f"Row {row_number} multiple_valve_position must be 1-6")

    for column in ("relative_x_mm", "relative_y_mm", "relative_z_mm"):
        value = block.get(column)
        if value in ("", None):
            continue
        try:
            float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Row {row_number} has invalid {column}")

    block_type = str(block.get("type") or "").strip().lower()
    if block_type == "optimal_position":
        if not str(block.get("optimal_position_element") or "").strip():
            raise ValueError(f"Row {row_number} optimal_position_element is required")
    if block_type == "chronogram":
        try:
            plan = _parse_chronogram_plan(block.get("chronogram_plan"))
        except ValueError as exc:
            raise ValueError(f"Row {row_number}: {exc}") from exc
        expected = sum(stage["frames"] for stage in plan) if "frames" in plan[0] else None
        try:
            repetitions = int(block.get("repetitions"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Row {row_number} chronogram repetitions must be an integer") from exc
        if expected is not None and repetitions != expected:
            raise ValueError(
                f"Row {row_number} chronogram repetitions must equal plan total {expected}"
            )
        composition_metadata = str(
            block.get("composition_metadata") or ""
        ).strip()
        if composition_metadata not in ("", "Pattern"):
            raise ValueError(
                f"Row {row_number} composition_metadata must be blank or Pattern"
            )


def load_schedule_blocks_from_excel(path: str) -> list:
    try:
        from openpyxl import load_workbook
    except Exception as exc:
        raise RuntimeError(f"openpyxl is required to load Excel schedules: {exc}")

    workbook = load_workbook(path, data_only=True)
    sheet = workbook.active
    rows = list(sheet.iter_rows(values_only=True))
    if not rows:
        return []

    headers = [str(cell).strip() if cell is not None else "" for cell in rows[0]]
    normalized = [header.lower() for header in headers]
    missing = [
        column for column in SCHEDULE_BLOCK_COLUMNS
        if column not in normalized and column not in SCHEDULE_OPTIONAL_COLUMNS
    ]
    if missing:
        raise ValueError(f"Missing required column(s): {', '.join(missing)}")

    blocks = []
    for row_number, row in enumerate(rows[1:], start=2):
        values = {
            normalized[index]: _clean_schedule_value(value)
            for index, value in enumerate(row)
            if index < len(normalized) and normalized[index]
        }
        if not any(values.values()):
            continue
        name = values.get("name", "")
        if not name:
            raise ValueError(f"Row {row_number} is missing a block name")
        block = {column: values.get(column, "") for column in SCHEDULE_BLOCK_COLUMNS}
        block["name"] = str(block["name"])
        block["type"] = str(block.get("type") or "custom")
        if (
            block["type"].strip().lower() == "measurement"
            and block.get("dark_correction") in ("", None)
        ):
            block["dark_correction"] = 0
        _validate_schedule_block(block, row_number)
        block["_source_row"] = row_number
        blocks.append(block)
    return blocks


def load_schedule_sequences_from_excel(path: str) -> dict:
    try:
        from openpyxl import load_workbook
    except Exception as exc:
        raise RuntimeError(f"openpyxl is required to load Excel schedules: {exc}")

    workbook = load_workbook(path, data_only=True)
    sheet = workbook.active
    rows = list(sheet.iter_rows(values_only=True))
    if not rows:
        return {}

    headers = [str(cell).strip() if cell is not None else "" for cell in rows[0]]
    normalized = [header.lower() for header in headers]
    missing = [
        column for column in SCHEDULE_SEQUENCE_COLUMNS
        if column not in normalized and column not in SCHEDULE_OPTIONAL_COLUMNS
    ]
    if missing:
        raise ValueError(f"Missing required column(s): {', '.join(missing)}")

    sequences = {}
    for row_number, row in enumerate(rows[1:], start=2):
        values = {
            normalized[index]: _clean_schedule_value(value)
            for index, value in enumerate(row)
            if index < len(normalized) and normalized[index]
        }
        if not any(values.values()):
            continue

        sequence_name = values.get("sequence_name", "")
        block_name = values.get("name", "")
        if not sequence_name:
            raise ValueError(f"Row {row_number} is missing a sequence_name")
        if not block_name:
            raise ValueError(f"Row {row_number} is missing a block name")

        try:
            step_order = int(values.get("step_order"))
        except (TypeError, ValueError):
            raise ValueError(f"Row {row_number} has an invalid step_order")

        block = {column: values.get(column, "") for column in SCHEDULE_BLOCK_COLUMNS}
        block["name"] = str(block["name"])
        block["type"] = str(block.get("type") or "custom")
        if (
            block["type"].strip().lower() == "measurement"
            and block.get("dark_correction") in ("", None)
        ):
            block["dark_correction"] = 0
        _validate_schedule_block(block, row_number)
        block["_source_row"] = row_number
        block["_step_order"] = step_order
        sequences.setdefault(str(sequence_name), []).append(block)

    for sequence_name, blocks in sequences.items():
        blocks.sort(key=lambda block: block.get("_step_order", 0))
        for block in blocks:
            block.pop("_source_row", None)
            block.pop("_step_order", None)
    return sequences


def save_schedule_sequences_to_excel(path: str, sequences: dict) -> None:
    try:
        from openpyxl import Workbook
    except Exception as exc:
        raise RuntimeError(f"openpyxl is required to save Excel schedules: {exc}")

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "sequences"
    sheet.append(SCHEDULE_SEQUENCE_COLUMNS)

    for sequence_name in sorted(sequences):
        blocks = sequences.get(sequence_name, [])
        for step_order, block in enumerate(blocks, start=1):
            row = [sequence_name, step_order]
            row.extend(block.get(column, "") for column in SCHEDULE_BLOCK_COLUMNS)
            sheet.append(row)

    widths = {
        "A": 24,
        "B": 12,
        "C": 24,
        "D": 16,
        "E": 14,
        "F": 18,
        "G": 12,
        "H": 20,
        "I": 12,
        "J": 24,
        "K": 16,
        "L": 20,
        "M": 12,
        "N": 10,
        "O": 10,
        "P": 12,
        "Q": 12,
        "R": 15,
        "S": 15,
        "T": 48,
    }
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width

    workbook.save(path)


APP_BG = SURFACE
BORDER_COLOR = "black"
ACTIVE_TAB_BG = "#cfcfcf"   # grey highlight
INACTIVE_TAB_BG = "white"

SIDEBAR_WIDTH = 156
TOPBAR_HEIGHT = 76


class TabButton(tk.Button):
    def __init__(self, master, text, command, **kwargs):
        super().__init__(master, text=text, command=command, anchor="center", **kwargs)
        # apply ghost style and ensure font/padding is consistent
        style_button(self, "ghost")

    def set_active(self, active: bool):
        # visually indicate active tab using blue accent color
        if active:
            self.configure(bg=ACCENT_BLUE, fg="white")
        else:
            style_button(self, "ghost")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        _apply_ui_scaling(self)
        # Apply app-wide style
        apply_style(self)

        # Important: call valve setup after style applied (no change to ordering otherwise)
        valve_setup()
        # Try to request a maximized/fullscreen window state; some platforms (e.g., older X11 on Raspberry Pi)
        # do not support the 'zoomed' state — try several fallbacks and retry after the window is mapped.
        def _maximize_once():
            """Attempt several ways to maximize / fullscreen the window. Return True if one succeeded."""
            try:
                # Prefer fullscreen on ARM-based / Raspberry Pi systems
                if platform.system() == "Linux" and ("arm" in platform.machine().lower() or "rasp" in platform.platform().lower()):
                    try:
                        self.attributes("-fullscreen", True)
                        return True
                    except Exception:
                        pass
                # Windows and many Linux WMs
                self.state("zoomed")
                return True
            except Exception:
                pass

            try:
                self.wm_attributes("-zoomed", True)
                print("Window maximized via wm_attributes('-zoomed', True)")
                return True
            except Exception:
                pass

            try:
                self.attributes("-zoomed", True)
                print("Window maximized via attributes('-zoomed', True)")
                return True
            except Exception:
                pass

            try:
                self.attributes("-fullscreen", True)
                print("Window maximized via attributes('-fullscreen', True)")
                return True
            except Exception:
                pass

            return False

        # Try immediately, and also schedule a delayed retry since some window managers
        # only honor fullscreen after the window has been mapped.
        _maximize_once()
        try:
            self.after(300, _maximize_once)
        except Exception:
            # Ignore if scheduling fails for some reason
            pass

        self.title("SCGD-OES Control UI (Demo · Simulated Hardware & Cloud)")
        self.configure(bg=WINDOW_BG)

        # If you want a fixed size like the mock, uncomment:
        # self.geometry("1100x650")
        # self.minsize(900, 550)

        self._logo_img = None  # keep a reference

        self.active_tab = None
        self.tabs = {}  # name -> button
        self.pages = {}  # name -> persistent page frame
        self.peripheral_state = self._create_default_peripheral_state()
        self.active_pump_channels = {}
        self._manual_refresh_job = None
        self.peripheral_state_revision = 0
        self.positioning_backend = None
        self._reconciliation_lock = threading.Lock()
        self._reconciliation_thread = None
        self._reconciliation_control_lock = threading.Lock()
        self._reconciliation_wake = threading.Event()
        self._reconciliation_stop = threading.Event()
        from gelp.workflows.schedule_progress import ScheduleProgress
        self.schedule_progress = ScheduleProgress()

        self._build_layout()
        self._init_positioning_backend()
        self._build_tabs()
        self.select_tab("Settings")
        self.after(0, self._schedule_reconcile_pending)

    def _schedule_reconcile_pending(self):
        """Run one coalesced worker; retry pending work with bounded backoff."""
        with self._reconciliation_control_lock:
            if self._reconciliation_stop.is_set():
                return
            self._reconciliation_wake.set()
            if self._reconciliation_thread is not None:
                return

            def worker():
                from pathlib import Path

                from gelp.cloud.bigquery.sequence_reconciliation import reconcile
                from gelp.ui.components import resolve_device_identity

                def log(message):
                    try:
                        self.after(0, lambda: self.log(message))
                    except Exception:
                        pass

                retry_delay = 30
                partial_watches = {}
                while not self._reconciliation_stop.is_set():
                    self._reconciliation_wake.clear()
                    retry_needed = False
                    with self._reconciliation_lock:
                        if getattr(self.pages.get('Schedule\nTesting'), 'sequence_running', False):
                            retry_needed = True
                        else:
                            try:
                                device_id = resolve_device_identity()[0]
                                for path in Path(SCHEDULE_RECOVERY_DIR).glob('*.json'):
                                    if self._reconciliation_stop.is_set():
                                        break
                                    try:
                                        recovery = ScheduleRecovery.load(path, verify_darks=False)
                                        data = recovery.data
                                        identity = parse_sequence_run_id(data['sequence_run_id'])
                                        if (identity['device_id'] == device_id and
                                                identity['sequence_name'] == 'CALIBRATION_CHRONOGRAM'):
                                            from gelp.cloud.bigquery.partial_calibration import (
                                                interrupted_attempt,
                                                process,
                                            )
                                            if interrupted_attempt(data):
                                                if process(recovery, logger=log, watches=partial_watches,
                                                           wake=self._reconciliation_wake):
                                                    retry_needed = True
                                                continue
                                        if (identity['device_id'] != device_id
                                                or identity['sequence_name'] not in {'XY_SCAN', 'TUNNING', 'CALIBRATION_CHRONOGRAM'}
                                                or (data.get('status') != 'completed' and not (
                                                    identity['sequence_name'] == 'CALIBRATION_CHRONOGRAM'
                                                    and data.get('next_index') == len(data.get('blocks', []))
                                                    and data.get('status') in {'failed', 'running'}))
                                                or data.get('cloud_reconciliation', {}).get('status') != 'pending'):
                                            continue
                                        data['cloud_reconciliation']['message'] = 'BigQuery verification in progress.'
                                        recovery.save()
                                        log(f"-> {identity['sequence_name']} verification started: {path.name}")
                                        run_id = data['sequence_run_id']
                                        reconcile(recovery, logger=log,
                                                  progress=lambda done, total: self.schedule_progress.verification(run_id, done, total))
                                        state = recovery.data.get('cloud_reconciliation', {})
                                        if state.get('status') == 'pending':
                                            retry_needed = True
                                            log(f"-> {identity['sequence_name']} registration pending: {state.get('message', '')}")
                                            self.schedule_progress.waiting(run_id, 'Cloud verification pending — retrying')
                                        elif state.get('status') == 'verified':
                                            self.schedule_progress.finish(run_id, 'verified')
                                    except Exception as exc:
                                        retry_needed = True
                                        log(f'-> Analysis recovery verification failed for {path.name}: {exc}')
                            except Exception as exc:
                                retry_needed = True
                                log(f'-> Analysis registration retry failed: {exc}')
                    if self._reconciliation_stop.is_set():
                        break
                    # A new request wakes the wait immediately. With no pending
                    # scans there is no polling; failure retries max every 5 min.
                    woke = self._reconciliation_wake.wait(retry_delay if retry_needed else None)
                    if woke or not retry_needed:
                        retry_delay = 30
                    else:
                        retry_delay = min(retry_delay * 2, 300)
                for watch in partial_watches.values():
                    watch.unsubscribe()
                with self._reconciliation_control_lock:
                    self._reconciliation_thread = None

            self._reconciliation_thread = threading.Thread(target=worker, daemon=True)
            self._reconciliation_thread.start()

    def destroy(self):
        self._reconciliation_stop.set()
        self._reconciliation_wake.set()
        super().destroy()

    def _init_positioning_backend(self):
        try:
            from gelp.hardware.positioning.duet_backend import PositioningBackend

            self.positioning_backend = PositioningBackend()
        except Exception as exc:
            self.log(f"-> Positioning backend unavailable: {exc}")

    def _create_default_peripheral_state(self):
        spectrometer_defaults = {
            "integration_time": 50,
            "scans_avg": 1,
            "smooth": 0,
            "xtiming": 3,
        }
        bands = ("200-300", "300-400", "400-500", "500-600")
        return {
            "single_valves": {str(i): 0 for i in range(1, 6)},
            "multiple_position_valve": {
                "last_position": None,
                "position_confirmed": False,
                "busy": False,
            },
            "peristaltic_pump": {
                "channels": {
                    str(i): {
                        "running": False,
                        "flow": _default_manual_pump_flow(i),
                    }
                    for i in range(1, PUMP_CHANNEL_COUNT + 1)
                }
            },
            "positioning": {
                "axes": {axis: 0.0 for axis in ("X", "Y", "Z")}
            },
            "spectrometer": {
                "params": {
                    band: dict(spectrometer_defaults)
                    for band in bands
                },
                "live": {
                    "band": "500-600",
                    **spectrometer_defaults,
                    "dark_correction": False,
                    "running": False,
                    "status": "Stopped",
                },
            },
        }

    def _build_layout(self):
        # Outer border frame to mimic the big rectangle border
        self.outer = tk.Frame(self, bg=APP_BG, highlightbackground=BORDER_COLOR, highlightthickness=1)
        self.outer.pack(fill="both", expand=True, padx=5, pady=5)

        # Grid: logo/sidebar on the left, full-height page content on the right,
        # and a fixed logs panel at the bottom.
        self.outer.grid_rowconfigure(0, weight=0)
        self.outer.grid_rowconfigure(1, weight=1)
        self.outer.grid_rowconfigure(2, weight=0)  # logs fixed height
        self.outer.grid_columnconfigure(0, weight=0)
        self.outer.grid_columnconfigure(1, weight=1)

        # --- Top-left: Logo cell ---
        self.logo_cell = tk.Frame(
            self.outer, bg=APP_BG,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
            width=SIDEBAR_WIDTH, height=TOPBAR_HEIGHT
        )
        self.logo_cell.grid(row=0, column=0, sticky="nsew")
        self.logo_cell.grid_propagate(False)

        self._load_logo()

        # --- Left sidebar under logo ---
        self.sidebar = tk.Frame(
            self.outer, bg=APP_BG,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
            width=SIDEBAR_WIDTH
        )
        self.sidebar.grid(row=1, column=0, rowspan=2, sticky="nsew")
        self.sidebar.grid_propagate(False)

        # IMPORTANT: allow centering horizontally
        self.sidebar.grid_columnconfigure(0, weight=1)

        # Sidebar internal layout
        self.sidebar.grid_rowconfigure(0, weight=0)   # group label
        self.sidebar.grid_rowconfigure(1, weight=0)   # tabs area
        self.sidebar.grid_rowconfigure(2, weight=1)   # spacer
        self.sidebar.grid_rowconfigure(3, weight=0)   # bottom tab

        self.group_label = tk.Label(
            self.sidebar,
            text="Control Modes",
            **label_config("underline")
        )
        self.group_label.grid(row=0, column=0, sticky="n", pady=(10, 8))

        # Tabs container
        self.tabs_frame = tk.Frame(self.sidebar, bg=APP_BG)
        self.tabs_frame.grid(row=1, column=0, sticky="ew", padx=10)
        self.tabs_frame.grid_columnconfigure(0, weight=1)

        # Spacer
        self.spacer = tk.Frame(self.sidebar, bg=APP_BG)
        self.spacer.grid(row=2, column=0, sticky="nsew")

        # Bottom tab container (Settings at bottom like the mock)
        self.bottom_tabs_frame = tk.Frame(self.sidebar, bg=APP_BG)
        self.bottom_tabs_frame.grid(row=3, column=0, sticky="ew", padx=10, pady=10)
        self.bottom_tabs_frame.grid_columnconfigure(0, weight=1)

        # --- Right content (uses the former banner space as well) ---
        self.content = tk.Frame(
            self.outer, bg=APP_BG,
            highlightbackground=BORDER_COLOR, highlightthickness=1
        )
        self.content.grid(row=0, column=1, rowspan=2, sticky="nsew")
        self.content.grid_rowconfigure(0, weight=1)
        self.content.grid_columnconfigure(0, weight=1)

        # --- Logs panel ---

        self.logs = tk.Frame(
            self.outer, bg=APP_BG,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
            height=260
        )
        self.logs.grid(row=2, column=1, sticky="nsew")
        self.logs.grid_propagate(False)
        self.outer.bind("<Configure>", self._size_logs)

        self.logs.grid_rowconfigure(2, weight=1)
        self.logs.grid_columnconfigure(0, weight=1)

        tk.Label(self.logs, text="Logs", bg=APP_BG, font=TITLE_FONT).grid(
            row=0, column=0, sticky="w", padx=10, pady=(6, 2)
        )

        progress = tk.Frame(self.logs, bg=APP_BG)
        progress.grid(row=1, column=0, columnspan=2, sticky='ew', padx=10, pady=(0, 4))
        progress.grid_columnconfigure(0, weight=1)
        self.progress_text = tk.StringVar(value='No sequence running')
        tk.Label(progress, textvariable=self.progress_text, bg=APP_BG, anchor='w').grid(row=0, column=0, columnspan=2, sticky='ew')
        self.progress_canvas = tk.Canvas(progress, height=12, bg='#d8e0d8', highlightthickness=0)
        self.progress_canvas.grid(row=1, column=0, sticky='ew')
        self.progress_percent = tk.StringVar(value='0%')
        tk.Label(progress, textvariable=self.progress_percent, bg=APP_BG, width=5, anchor='w').grid(row=1, column=1, padx=(5, 0))
        self._render_schedule_progress()

        # text area + scrollbar
        self.log_text = tk.Text(self.logs, height=12, wrap="word")
        self.log_text.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))

        log_scroll = tk.Scrollbar(self.logs, command=self.log_text.yview)
        log_scroll.grid(row=2, column=1, sticky="ns", pady=(0, 10))
        self.log_text.configure(yscrollcommand=log_scroll.set)

        # Apply a cleaner logs visual style
        style_logs(self.log_text)

        # start read-only
        self.log_text.configure(state="disabled")


        # This will hold the currently shown page frame
        self.page_container = tk.Frame(self.content, bg=APP_BG)
        self.page_container.grid(row=0, column=0, sticky="nsew")
        self.page_container.grid_rowconfigure(0, weight=1)
        self.page_container.grid_columnconfigure(0, weight=1)

    def _size_logs(self, event):
        height = max(220, min(420, event.height // 3))
        if int(self.logs.cget("height")) != height:
            self.logs.configure(height=height)

    def _render_schedule_progress(self):
        state = self.schedule_progress.snapshot()
        percent = min(100.0, max(0.0, state.get('percent', 0.0)))
        remaining = state.get('remaining_s')
        suffix = f' · ~{int(remaining // 60)}m {int(remaining % 60):02d}s remaining' if remaining is not None and state.get('phase') == 'sequence' else ''
        self.progress_text.set(state.get('text', '') + suffix)
        self.progress_percent.set(f'{percent:.0f}%')
        self.progress_canvas.delete('all')
        self.progress_canvas.create_rectangle(0, 0, self.progress_canvas.winfo_width() * percent / 100, 12, fill='#2eae54', outline='')
        self.after(250, self._render_schedule_progress)

    def _load_logo(self):
        badge = tk.Frame(self.logo_cell, bg="#101a30", highlightbackground="#2563eb", highlightthickness=2)
        badge.pack(fill="both", expand=True, padx=4, pady=4)
        tk.Label(badge, text="SCGD-OES UI", bg="#101a30", fg="white",
                 font=("Segoe UI", 11, "bold")).pack(pady=(6, 0))
        tk.Label(badge, text="SIMULATED DEMO", bg="#101a30", fg="#a8d1ff",
                 font=("Segoe UI", 12, "bold")).pack(pady=(0, 4))

    def _build_tabs(self):
        # Define your tabs/pages here
        tab_defs_top = [
            ("Manual", ManualPage),
            ("Sample Test", SampleTestPage),
            ("Schedule\nTesting", ScheduleTestingPage),
        ]
        tab_defs_bottom = [
            ("Settings", SettingsPage),
        ]

        # Create top tabs
        for i, (name, page_cls) in enumerate(tab_defs_top):
            btn = TabButton(self.tabs_frame, text=name, command=lambda n=name: self.select_tab(n))
            btn.grid(row=i, column=0, sticky="ew", pady=2)
            self.tabs[name] = (btn, page_cls)

        # Create bottom tab(s)
        for i, (name, page_cls) in enumerate(tab_defs_bottom):
            btn = TabButton(self.bottom_tabs_frame, text=name, command=lambda n=name: self.select_tab(n))
            btn.grid(row=i, column=0, sticky="ew", pady=2)
            self.tabs[name] = (btn, page_cls)

    def select_tab(self, name: str):
        # Update active styles
        self.active_tab = name
        for tab_name, (btn, _) in self.tabs.items():
            btn.set_active(tab_name == name)

        # Keep pages alive between tab changes. This preserves active workers
        # such as the live spectrometer plot instead of destroying/restarting them.
        for page in self.pages.values():
            page.grid_remove()

        if name not in self.pages:
            _, page_cls = self.tabs[name]
            self.pages[name] = page_cls(self.page_container)

        page = self.pages[name]
        page.grid(row=0, column=0, sticky="nsew")
        on_show = getattr(page, "on_show", None)
        if callable(on_show):
            on_show()

    def notify_peripheral_state_changed(self):
        """Debounce Manual refreshes while state remains immediately current."""
        try:
            self.after(0, self._queue_manual_refresh)
        except (RuntimeError, tk.TclError):
            pass

    def _queue_manual_refresh(self):
        self.peripheral_state_revision += 1
        if self._manual_refresh_job is not None:
            try:
                self.after_cancel(self._manual_refresh_job)
            except tk.TclError:
                pass
        self._manual_refresh_job = self.after(500, self._refresh_manual_page)

    def _refresh_manual_page(self):
        self._manual_refresh_job = None
        page = self.pages.get("Manual")
        refresh = getattr(page, "sync_from_shared_state", None)
        if callable(refresh):
            refresh()

    def log(self, message: str):
        """Append a line to the logs panel."""
        line = message.rstrip()
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

        try:
            log_dir = os.path.join(os.path.dirname(__file__), "docs", "logs")
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(log_dir, f"gelp_{time.strftime('%Y-%m-%d')}.log")
            new_file = not os.path.exists(log_path)
            with open(log_path, "a", encoding="utf-8") as log_file:
                log_file.write(line + "\n")
            if new_file:
                log_files = sorted(
                    name for name in os.listdir(log_dir)
                    if name.startswith("gelp_") and name.endswith(".log")
                )
                for old_file in log_files[:-7]:
                    os.remove(os.path.join(log_dir, old_file))
        except OSError as exc:
            print(f"Unable to write UI log file: {exc}")


class ScrollableFrame(tk.Frame):
    """Scrollable content that remains reachable on narrow windows."""
    def __init__(self, master, bg="white", *, fill_height=False):
        super().__init__(master, bg=bg)
        self.fill_height = fill_height

        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0)
        self.vsb = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.hsb = tk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vsb.set, xscrollcommand=self.hsb.set)

        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vsb.grid(row=0, column=1, sticky="ns")

        self.content = tk.Frame(self.canvas, bg=bg)
        self.window_id = self.canvas.create_window((0, 0), window=self.content, anchor="nw")

        self.content.bind("<Configure>", self._on_frame_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        # Multiple pages can own a ScrollableFrame. Keep all handlers and let
        # only the frame below the pointer consume each wheel event.
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.canvas.bind_all("<Button-4>", self._on_mousewheel_linux, add="+")
        self.canvas.bind_all("<Button-5>", self._on_mousewheel_linux, add="+")

    def _on_frame_configure(self, _event):
        self._resize_content()

    def _on_canvas_configure(self, _event):
        self._resize_content()

    def _resize_content(self):
        width = max(self.canvas.winfo_width(), self.content.winfo_reqwidth())
        if width > self.canvas.winfo_width():
            self.hsb.grid(row=1, column=0, sticky="ew")
        else:
            self.hsb.grid_remove()
        if int(float(self.canvas.itemcget(self.window_id, "width") or 0)) != width:
            self.canvas.itemconfig(self.window_id, width=width)
        if self.fill_height:
            height = max(self.canvas.winfo_height(), self.content.winfo_reqheight())
            self.canvas.itemconfigure(self.window_id, height=height)
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _owns_pointer_event(self, event):
        try:
            widget = self.winfo_containing(event.x_root, event.y_root)
        except (AttributeError, tk.TclError):
            return False
        while widget is not None:
            if widget is self:
                return True
            widget = getattr(widget, "master", None)
        return False

    def _on_mousewheel(self, event):
        if not self._owns_pointer_event(event):
            return None
        # Windows: event.delta = 120/-120. macOS: smaller deltas.
        delta = -1 if event.delta > 0 else 1
        self.canvas.yview_scroll(delta, "units")
        return "break"

    def _on_mousewheel_linux(self, event):
        if not self._owns_pointer_event(event):
            return None
        if event.num == 4:
            self.canvas.yview_scroll(-1, "units")
        elif event.num == 5:
            self.canvas.yview_scroll(1, "units")
        return "break"

class BasePage(tk.Frame):
    def __init__(self, master):
        super().__init__(master, bg=APP_BG)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        # The active tab is already highlighted in the sidebar, so page content
        # starts immediately without repeating the title.
        self.body = tk.Frame(self, bg=APP_BG)
        self.body.grid(row=0, column=0, sticky="nsew", padx=7, pady=7)

    def _notify_peripheral_state_changed(self):
        notifier = getattr(
            self.winfo_toplevel(), "notify_peripheral_state_changed", None
        )
        if callable(notifier):
            notifier()


def bind_positioning_card_to_state(pos_card, axis_state):
    """Keep a PositioningSystemCard synchronized with shared app X/Y/Z state."""
    axis_state.setdefault("X", 0.0)
    axis_state.setdefault("Y", 0.0)
    axis_state.setdefault("Z", 0.0)

    def sync_from_state():
        for axis in ("X", "Y", "Z"):
            try:
                saved_value = float(axis_state.get(axis, 0.0))
                if abs(float(pos_card.pos_vars[axis].get()) - saved_value) > 1e-6:
                    pos_card.pos_vars[axis].set(saved_value)
                if abs(float(pos_card.abs_entries[axis].get()) - saved_value) > 1e-6:
                    pos_card.abs_entries[axis].set(saved_value)
            except (tk.TclError, ValueError):
                pass

    sync_from_state()

    for axis in ("X", "Y", "Z"):
        def remember_axis(axis_name=axis):
            try:
                value = float(pos_card.pos_vars[axis_name].get())
                if abs(float(axis_state.get(axis_name, 0.0)) - value) <= 1e-6:
                    return
                axis_state[axis_name] = value
                notifier = getattr(
                    pos_card.frame.winfo_toplevel(),
                    "notify_peripheral_state_changed",
                    None,
                )
                if callable(notifier):
                    notifier()
            except (tk.TclError, ValueError):
                pass

        pos_card.pos_vars[axis].trace_add(
            "write",
            lambda *_args, cb=remember_axis: cb(),
        )

    pos_card.sync_from_state = sync_from_state


class ManualPage(BasePage):
    def __init__(self, master):
        super().__init__(master)
        app = self.winfo_toplevel()
        state = getattr(app, "peripheral_state", {})

        # Scrollable area inside the page body
        sc = ScrollableFrame(self.body, bg=APP_BG)
        sc.pack(fill="both", expand=True)

        # Left aligned content container (matches your mock)
        container = tk.Frame(sc.content, bg=APP_BG)
        container.pack(anchor="nw", fill="x")

        # ---------- Styles ----------
        def make_send_button(parent, text="Send Command"):
            btn = tk.Button(parent, text=text)
            style_button(btn, "primary")
            return btn

        def set_button_stop(btn):
            btn.configure(text="Stop")
            style_button(btn, "danger")

        def set_button_start(btn):
            btn.configure(text="Start")
            style_button(btn, "primary")

        # ---------- Section 1: Individual Valves ----------
        # Styled card consistent with other components
        sec1 = tk.Frame(container, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=10, pady=10)
        sec1.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        tk.Label(sec1, text="Individual Valves (mark to open)", **label_config("title")).pack(anchor="nw", padx=10, pady=(0, 6))

        single_valve_state = state.setdefault(
            "single_valves",
            {str(i): 0 for i in range(1, 6)},
        )
        self.valve_vars = [
            tk.IntVar(value=int(single_valve_state.get(str(i), 0)))
            for i in range(1, 6)
        ]

        def remember_single_valve(index):
            single_valve_state[str(index + 1)] = 1 if self.valve_vars[index].get() else 0

        for idx, var in enumerate(self.valve_vars):
            var.trace_add("write", lambda *_args, i=idx: remember_single_valve(i))

        # Row with checkboxes 1..5
        cb_row = tk.Frame(sec1, bg=APP_BG)
        cb_row.pack(side="left", padx=(0, 8))

        for i in range(5):
            cell = tk.Frame(cb_row, bg=APP_BG)
            cell.pack(side="left", padx=4)

            tk.Label(cell, text=str(i + 1), bg=APP_BG).pack()
            tk.Checkbutton(cell, variable=self.valve_vars[i], bg=APP_BG).pack()

        send1 = make_send_button(sec1)
        send1.pack(side="left", padx=6)

        def on_send_individual():
            valve_states = {i + 1: (1 if v.get() else 0) for i, v in enumerate(self.valve_vars)}
            single_valve_state.update({str(k): v for k, v in valve_states.items()})

            app.log("-> Sending individual valve commands")
            control_multiple_valves(valve_states, logger=app.log)
            self._notify_peripheral_state_changed()
            app.log("-> Individual valves operation completed.")




        send1.configure(command=on_send_individual)

        # ---------- Section 2: Multiple Position Valve ----------
        sec2 = tk.Frame(container, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=10, pady=10)
        sec2.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        tk.Label(sec2, text="Multiple Position Valve (select exact position)", **label_config("title")).pack(anchor="nw", padx=10, pady=(0, 6))

        mpv_state = get_mpv_state(state)

        mpv_row = tk.Frame(sec2, bg=APP_BG)
        mpv_row.pack(side="left", padx=(0, 8))

        tk.Label(mpv_row, text="Position", bg=APP_BG).pack(side="left", padx=(0, 8))
        position_buttons = {}
        for position in (1, 2):
            button = make_send_button(mpv_row, text=str(position))
            button.pack(side="left", padx=(0, 4))
            position_buttons[position] = button
        jog15 = make_send_button(sec2, text="15 deg CW")
        jog15.pack(side="left", padx=(0, 4))
        jog15_ccw = make_send_button(sec2, text="15 deg CCW")
        jog15_ccw.pack(side="left", padx=(0, 4))

        def update_mpv_group_buttons():
            selected_position = (
                mpv_state.get("last_position")
                if mpv_state.get("position_confirmed")
                else None
            )
            try:
                for position, button in position_buttons.items():
                    button.configure(
                        relief="sunken" if selected_position == position else "raised"
                    )
            except tk.TclError:
                pass

        self._sync_mpv_ui = update_mpv_group_buttons

        def set_mpv_buttons(state_value):
            try:
                for button in position_buttons.values():
                    if button.winfo_exists():
                        button.configure(state=state_value)
                if jog15.winfo_exists():
                    jog15.configure(state=state_value)
                if jog15_ccw.winfo_exists():
                    jog15_ccw.configure(state=state_value)
            except tk.TclError:
                pass

        update_mpv_group_buttons()
        if mpv_state.get("busy"):
            set_mpv_buttons("disabled")

        def run_mpv_background(operation, success_callback=None):
            if mpv_state.get("busy"):
                return
            mpv_state["busy"] = True

            import threading

            def worker():
                try:
                    app.after(0, lambda: set_mpv_buttons("disabled"))
                    success = operation()
                    if success and callable(success_callback):
                        app.after(0, success_callback)
                except Exception as e:
                    app.after(0, lambda err=e: app.log(f"-> MPV jog error: {err}"))
                finally:
                    mpv_state["busy"] = False
                    app.after(0, lambda: set_mpv_buttons("normal"))
                    app.after(0, update_mpv_group_buttons)

            t = threading.Thread(target=worker, daemon=True)
            t.start()

        def ui_mpv_log(message):
            app.after(0, lambda msg=message: app.log(msg))

        def move_mpv_open_loop(degrees, clockwise):
            # A manual jog invalidates the last encoder-confirmed position.
            mpv_state["position_confirmed"] = False
            run_mpv_background(
                lambda: run_mpv_with_failure_stop(
                    app,
                    lambda: jog_mpv_open_loop(degrees, clockwise=clockwise, logger=ui_mpv_log),
                    ui_mpv_log,
                )
            )

        def on_select_mpv_position(target_position):
            def update_success():
                update_mpv_group_buttons()
                self._notify_peripheral_state_changed()

            run_mpv_background(
                lambda: move_mpv_with_failure_stop(
                    app,
                    mpv_state,
                    target_position,
                    logger=ui_mpv_log,
                ),
                success_callback=update_success,
            )

        for position, button in position_buttons.items():
            button.configure(command=lambda p=position: on_select_mpv_position(p))
        jog15.configure(command=lambda: move_mpv_open_loop(15, clockwise=True))
        jog15_ccw.configure(command=lambda: move_mpv_open_loop(15, clockwise=False))

        # ---------- Section 3: Peristaltic Pump (componentized) ----------
        from gelp.ui.components import PeristalticPumpCard

        pump_card = PeristalticPumpCard(container)
        pump_card.frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 8))

        # Expose vars on the page like before for existing handlers
        self.pump_flow = pump_card.pump_flow_vars
        self.pump_running = pump_card.pump_running
        self.pump_buttons = pump_card.pump_buttons
        pump_state = state.setdefault(
            "peristaltic_pump",
            {
                "channels": {
                    str(i): {"running": False, "flow": _default_manual_pump_flow(i)}
                    for i in range(1, PUMP_CHANNEL_COUNT + 1)
                }
            },
        )
        pump_channels_state = pump_state.setdefault("channels", {})
        def apply_pump_ui(channel_index, running):
            try:
                self.pump_running[channel_index].set(bool(running))
                if self.pump_buttons[channel_index].winfo_exists():
                    if running:
                        set_button_stop(self.pump_buttons[channel_index])
                    else:
                        set_button_start(self.pump_buttons[channel_index])
            except tk.TclError:
                pass

        self._apply_pump_ui = apply_pump_ui

        for i in range(len(self.pump_buttons)):
            channel_key = str(i + 1)
            channel_state = pump_channels_state.setdefault(
                channel_key,
                {"running": False, "flow": _default_manual_pump_flow(i + 1)},
            )
            self.pump_flow[i].set(
                float(channel_state.get("flow", _default_manual_pump_flow(i + 1)))
            )
            self.pump_running[i].set(bool(channel_state.get("running", False)))
            if self.pump_running[i].get():
                set_button_stop(self.pump_buttons[i])
            else:
                set_button_start(self.pump_buttons[i])

            def remember_pump_flow(idx=i, ch_state=channel_state):
                try:
                    ch_state["flow"] = float(self.pump_flow[idx].get())
                except (tk.TclError, ValueError):
                    pass

            self.pump_flow[i].trace_add(
                "write",
                lambda *_args, cb=remember_pump_flow: cb(),
            )

        # Attach toggle behavior (keeps logic in page, but UI is componentized)
        for i in range(len(self.pump_buttons)):
            def make_toggle(channel_index: int):
                def toggle():
                    is_running = self.pump_running[channel_index].get()
                    chan_id = channel_index + 1
                    channel_state = pump_channels_state.setdefault(
                        str(chan_id),
                        {"running": False, "flow": _default_manual_pump_flow(chan_id)},
                    )

                    if not is_running:
                        # start
                        self.pump_running[channel_index].set(True)
                        channel_state["running"] = True
                        channel_state["flow"] = float(self.pump_flow[channel_index].get())
                        self._notify_peripheral_state_changed()
                        set_button_stop(self.pump_buttons[channel_index])

                        app.log(f"-> Starting pump channel {chan_id} (background)")

                        import threading

                        def worker_start():
                            try:
                                from gelp.hardware.pumps import (
                                    labmate4_controller as pump_mod,
                                )
                            except Exception as e:
                                app.log(f"-> Peristaltic driver import error: {e}")
                                channel_state["running"] = False
                                self._notify_peripheral_state_changed()
                                app.after(0, lambda idx=channel_index: apply_pump_ui(idx, False))
                                return

                            try:
                                # Load the saved mechanical configuration for this channel.
                                cfg = load_config()
                                channel_cfg = get_pump_channel_config(cfg, chan_id)

                                # Flow rate: UI value * 1000 per spec
                                ui_val = self.pump_flow[channel_index].get()
                                channel_state["flow"] = float(ui_val)
                                flow_raw = int(float(ui_val) * 1000)

                                chan_init = pump_mod.chanInitFlowRateMode(
                                    chan_id=chan_id,
                                    speed_direction=channel_cfg["direction"],
                                    prime_speed=1,
                                    tubing_id=channel_cfg["tube_id"],
                                    back_angle=channel_cfg["back_angle"],
                                    flow_rate=flow_raw,
                                    flow_rate_unit=channel_cfg["flow_unit"],
                                )

                                app.log(
                                    f"-> pump: setting channel {chan_id} "
                                    f"tube_id={channel_cfg['tube_id']} "
                                    f"back_angle={channel_cfg['back_angle']} "
                                    f"direction={channel_cfg['direction']} "
                                    f"mode=flow-rate unit=mL/min flow_raw={flow_raw}"
                                )

                                if pump_mod.pump_chan_configure_and_start(chan_init):
                                    app.log(f"-> pump: channel {chan_id} initialized and started")
                                    app.active_pump_channels[chan_id] = chan_init
                                    channel_state["running"] = True
                                    # ensure UI stays in running state
                                    app.after(0, lambda idx=channel_index: apply_pump_ui(idx, True))
                                else:
                                    app.log(f"-> pump: unable to configure channel {chan_id}, skipping init")
                                    channel_state["running"] = False
                                    self._notify_peripheral_state_changed()
                                    # revert UI running state if we couldn't initialize
                                    app.after(0, lambda idx=channel_index: apply_pump_ui(idx, False))

                            except Exception as e:
                                channel_state["running"] = False
                                self._notify_peripheral_state_changed()
                                app.log(f"-> Peristaltic pump error: {e}")
                                app.after(0, lambda idx=channel_index: apply_pump_ui(idx, False))
                            finally:
                                # Keep the running flag as True - the physical pump is considered running after init
                                pass

                        t = threading.Thread(target=worker_start, daemon=True)
                        t.start()

                    else:
                        # stop
                        self.pump_running[channel_index].set(False)
                        channel_state["running"] = False
                        self._notify_peripheral_state_changed()
                        set_button_start(self.pump_buttons[channel_index])

                        app.log(f"-> Stopping pump channel {chan_id}")

                        import threading

                        def worker_stop():
                            try:
                                from gelp.hardware.pumps import (
                                    labmate4_controller as pump_mod,
                                )
                            except Exception as e:
                                app.log(f"-> Peristaltic driver import error: {e}")
                                return

                            try:
                                stop_dummy = pump_mod.chanInitFlowRateMode(chan_id=chan_id, speed_direction=1, prime_speed=1, tubing_id=0, back_angle=0, flow_rate=0, flow_rate_unit=1)
                                if pump_mod.pump_chan_stop(stop_dummy):
                                    app.active_pump_channels.pop(chan_id, None)
                                    app.log(f"-> pump: channel {chan_id} stopped")
                            except Exception as e:
                                app.log(f"-> Peristaltic pump stop error: {e}")

                        t2 = threading.Thread(target=worker_stop, daemon=True)
                        t2.start()

                return toggle

            self.pump_buttons[i].configure(command=make_toggle(i))

        # ---------- Positioning System (componentized) ----------
        from gelp.ui.components import PositioningSystemCard

        self.pos_card = PositioningSystemCard(
            container,
            backend=getattr(app, "positioning_backend", None),
        )
        self.pos_card.frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        positioning_state = state.setdefault(
            "positioning",
            {"axes": {axis: 0.0 for axis in ("X", "Y", "Z")}},
        )
        axis_state = positioning_state.setdefault(
            "axes",
            {axis: 0.0 for axis in ("X", "Y", "Z")},
        )
        bind_positioning_card_to_state(self.pos_card, axis_state)


        # ---------- Spectrometers (componentized) ----------
        from gelp.ui.components import SpectrometerCard

        self.spec_card = SpectrometerCard(
            container,
            state=state.setdefault("spectrometer", {}),
        )
        self.spec_card.frame.grid(row=4, column=0, columnspan=2, sticky="ew")

        def place_valves(event):
            side_by_side = event.width >= sec1.winfo_reqwidth() + sec2.winfo_reqwidth() + 8
            container.columnconfigure(0, weight=1)
            container.columnconfigure(1, weight=int(side_by_side))
            sec1.grid_configure(padx=(0, 8 if side_by_side else 0))
            sec2.grid_configure(row=int(not side_by_side), column=int(side_by_side))

        sc.canvas.bind("<Configure>", place_valves, add="+")

    def sync_from_shared_state(self):
        app = self.winfo_toplevel()
        state = getattr(app, "peripheral_state", {})

        valve_state = state.get("single_valves", {})
        for index, variable in enumerate(self.valve_vars, start=1):
            variable.set(int(bool(valve_state.get(str(index), 0))))

        self._sync_mpv_ui()

        pump_channels = state.get("peristaltic_pump", {}).get("channels", {})
        for index in range(len(self.pump_buttons)):
            channel_state = pump_channels.get(str(index + 1), {})
            try:
                self.pump_flow[index].set(
                    float(channel_state.get("flow", _default_manual_pump_flow(index + 1)))
                )
            except (tk.TclError, TypeError, ValueError):
                pass
            self._apply_pump_ui(index, channel_state.get("running", False))

        sync_positioning = getattr(getattr(self, "pos_card", None), "sync_from_state", None)
        if callable(sync_positioning):
            sync_positioning()

        sync_spectrometer = getattr(
            getattr(self, "spec_card", None), "sync_from_state", None
        )
        if callable(sync_spectrometer):
            sync_spectrometer()

    def on_show(self):
        self.sync_from_shared_state()


class SampleTestPage(BasePage):
    def __init__(self, master):
        super().__init__(master)
        from gelp.ui.components import LiveSpectrometerPanel

        app = self.winfo_toplevel()
        state = getattr(app, "peripheral_state", {})

        positioning_state = state.setdefault(
            "positioning",
            {"axes": {axis: 0.0 for axis in ("X", "Y", "Z")}},
        )
        axis_state = positioning_state.setdefault(
            "axes",
            {axis: 0.0 for axis in ("X", "Y", "Z")},
        )

        spec_state = state.setdefault("spectrometer", {})
        self.sample_scroll = ScrollableFrame(self.body, bg=APP_BG, fill_height=True)
        self.sample_scroll.pack(fill="both", expand=True)
        self.live_spectrometer = LiveSpectrometerPanel(
            self.sample_scroll.content,
            state=spec_state.setdefault("live", {}),
            positioning_state=axis_state,
            positioning_backend=getattr(app, "positioning_backend", None),
        )
        self.live_spectrometer.pack(fill="both", expand=True)

    def on_show(self):
        panel = getattr(self, "live_spectrometer", None)
        sync_positioning = getattr(panel, "sync_positioning_from_state", None)
        if callable(sync_positioning):
            sync_positioning()
        sync_live = getattr(panel, "sync_live_from_state", None)
        if callable(sync_live):
            sync_live()


class ScheduleTestingPage(BasePage):
    def __init__(self, master):
        super().__init__(master)
        page_body = self.body
        self.schedule_scroll = ScrollableFrame(page_body, bg=APP_BG)
        self.schedule_scroll.pack(fill="both", expand=True)
        upper_body = tk.Frame(self.schedule_scroll.content, bg=APP_BG)
        upper_body.pack(fill="x")
        upper_body.grid_propagate(False)
        self.body = upper_body

        self.available_blocks = []
        self.sequence_blocks = []
        self._block_clipboard = []
        self._loaded_sequence_name = ""
        self.saved_sequences = {}
        self.selected_sequence_name = tk.StringVar(value="")
        self.new_sequence_name = tk.StringVar(value="")
        self.sequence_running = False
        app = self.winfo_toplevel()
        self._active_pump_channels = getattr(app, "active_pump_channels", None)
        if self._active_pump_channels is None:
            self._active_pump_channels = {}
            app.active_pump_channels = self._active_pump_channels
        self.positioning_backend = getattr(
            self.winfo_toplevel(), "positioning_backend", None
        )
        self._active_spectrometer_session = None
        self._active_spectrometer_parameters = None
        self._schedule_ingestion_context = None
        self._sequence_thread = None
        self._schedule_recovery = None
        self._reconciliation_lock = getattr(app, '_reconciliation_lock', threading.Lock())
        self._resume_position = None
        self._resume_index = 0
        self._schedule_dark_references = {}
        self._schedule_discharge_confirmed_before_measurement = False
        self._schedule_initial_route_prepared = False
        self._schedule_plot_pending = None
        self._schedule_plot_job_pending = False
        self.drag_source = None
        self.drag_index = None

        self.body.grid_rowconfigure(1, weight=1)
        self.body.grid_columnconfigure(0, weight=1)
        self.body.grid_columnconfigure(1, weight=1)

        toolbar = tk.Frame(self.body, bg=APP_BG)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        toolbar.grid_columnconfigure(2, weight=1)

        load_btn = tk.Button(toolbar, text="Load Blocks Excel", command=self.load_excel)
        style_button(load_btn, "primary")
        load_btn.grid(row=0, column=0, sticky="w")

        load_sequences_btn = tk.Button(
            toolbar,
            text="Load Sequences Excel",
            command=self.load_sequences_excel,
        )
        style_button(load_sequences_btn, "ghost")
        load_sequences_btn.grid(row=0, column=1, sticky="w", padx=(8, 0))

        self.sequence_combo = ttk.Combobox(
            toolbar,
            textvariable=self.selected_sequence_name,
            values=[],
            state="readonly",
            width=24,
        )
        self.sequence_combo.grid(row=0, column=2, sticky="ew", padx=(8, 0))

        use_sequence_btn = tk.Button(
            toolbar,
            text="Use Sequence",
            command=self.use_selected_saved_sequence,
        )
        style_button(use_sequence_btn, "primary")
        use_sequence_btn.grid(row=0, column=3, sticky="w", padx=(8, 0))

        self.file_label = tk.Label(
            toolbar,
            text="",
            **label_config(),
        )
        self.file_label.grid(row=1, column=2, columnspan=2, sticky="w", padx=(8, 0), pady=(4, 0))
        self.file_label.configure(width=26, anchor="w")

        modify_btn = tk.Button(
            toolbar,
            text="Modify Sequence",
            command=self.modify_selected_saved_sequence,
        )
        style_button(modify_btn, "primary")
        modify_btn.grid(row=1, column=0, sticky="w", pady=(4, 0))

        clear_btn = tk.Button(toolbar, text="Clear Sequence", command=self.clear_sequence)
        style_button(clear_btn, "ghost")
        clear_btn.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(4, 0))

        library_card = tk.Frame(
            self.body,
            bg=APP_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=12,
            pady=12,
        )
        library_card.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        library_card.grid_rowconfigure(2, weight=1)
        library_card.grid_columnconfigure(0, weight=1)

        sequence_card = tk.Frame(
            self.body,
            bg=APP_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=12,
            pady=12,
        )
        sequence_card.grid(row=1, column=1, sticky="nsew", padx=(8, 0))
        sequence_card.grid_rowconfigure(3, weight=1)
        sequence_card.grid_columnconfigure(0, weight=1)

        tk.Label(library_card, text="Building Blocks", **label_config("title")).grid(
            row=0, column=0, sticky="w"
        )
        tk.Label(sequence_card, text="Sequence", **label_config("title")).grid(
            row=0, column=0, sticky="w"
        )

        tk.Label(
            library_card,
            text="Double-click or drag a block into the sequence.",
            wraplength=260, justify="left",
            **label_config(),
        ).grid(row=1, column=0, sticky="w", pady=(4, 8))
        tk.Label(
            sequence_card,
            text="Ctrl/Shift + click to select. Ctrl+C to copy, Ctrl+V to paste.",
            wraplength=280, justify="left",
            **label_config(),
        ).grid(row=1, column=0, sticky="w", pady=(4, 8))

        name_row = tk.Frame(sequence_card, bg=APP_BG)
        name_row.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        name_row.grid_columnconfigure(1, weight=1)
        tk.Label(name_row, text="New sequence name:", **label_config()).grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        sequence_name_entry = tk.Entry(
            name_row,
            textvariable=self.new_sequence_name,
            **entry_config(),
        )
        sequence_name_entry.grid(row=0, column=1, sticky="ew")

        self.library_list = tk.Listbox(
            library_card,
            height=7,
            width=22,
            activestyle="none",
            exportselection=False,
            bg="white",
            fg="#222222",
            selectbackground=ACCENT_BLUE,
            selectforeground="white",
        )
        self.library_list.grid(row=2, column=0, sticky="nsew")
        library_scroll = tk.Scrollbar(library_card, command=self.library_list.yview)
        library_scroll.grid(row=2, column=1, sticky="ns")
        self.library_list.configure(yscrollcommand=library_scroll.set)

        self.sequence_list = tk.Listbox(
            sequence_card,
            height=7,
            width=22,
            selectmode=tk.EXTENDED,
            activestyle="none",
            exportselection=False,
            bg="white",
            fg="#222222",
            selectbackground=ACCENT_BLUE,
            selectforeground="white",
        )
        self.sequence_list.grid(row=3, column=0, sticky="nsew")
        sequence_scroll = tk.Scrollbar(sequence_card, command=self.sequence_list.yview)
        sequence_scroll.grid(row=3, column=1, sticky="ns")
        self.sequence_list.configure(yscrollcommand=sequence_scroll.set)

        library_buttons = tk.Frame(library_card, bg=APP_BG)
        library_buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        add_btn = tk.Button(library_buttons, text="Add Selected", command=self.add_selected_block)
        style_button(add_btn, "primary")
        add_btn.pack(side="left")

        sequence_buttons = tk.Frame(sequence_card, bg=APP_BG)
        sequence_buttons.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        for column in range(3):
            sequence_buttons.grid_columnconfigure(column, weight=1)
        for index, (text, command, variant) in enumerate((
            ("Move Up", self.move_sequence_up, "ghost"),
            ("Move Down", self.move_sequence_down, "ghost"),
            ("Remove", self.remove_selected_sequence_block, "danger"),
            ("Save Sequence", self.save_sequence, "primary"),
            ("Start Sequence", self.start_sequence, "primary"),
            ("Stop Sequence", self.stop_sequence, "danger"),
            ("Resume Sequence", self.resume_sequence, "primary"),
        )):
            btn = tk.Button(sequence_buttons, text=text, command=command)
            style_button(btn, variant)
            btn.grid(
                row=index // 3,
                column=index % 3,
                sticky="ew",
                padx=(0, 8),
                pady=(0, 6) if index < 3 else 0,
            )

        details = tk.Frame(self.body, bg=APP_BG)
        details.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        details.grid_columnconfigure(0, weight=1)

        tk.Label(details, text="Selected Block Details", **label_config("title")).grid(
            row=0, column=0, sticky="w"
        )
        self.details_text = tk.Text(
            details,
            height=3,
            width=1,
            wrap="word",
            bg="white",
            fg="#222222",
            relief="solid",
            bd=1,
        )
        self.details_text.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.details_text.configure(state="disabled")

        def resize_sequence_editor(_event=None):
            # Keep list controls reachable and leave room for the chart to start below.
            minimum_width = max(
                toolbar.winfo_reqwidth(),
                library_card.winfo_reqwidth() + sequence_card.winfo_reqwidth() + 16,
                details.winfo_reqwidth(),
            )
            minimum_height = (
                toolbar.winfo_reqheight()
                + max(library_card.winfo_reqheight(), sequence_card.winfo_reqheight())
                + details.winfo_reqheight()
                + 20  # Toolbar and details grid padding.
            )
            upper_body.configure(
                width=minimum_width,
                height=max(minimum_height, self.schedule_scroll.canvas.winfo_height() - 150),
            )

        self.schedule_scroll.canvas.bind(
            "<Configure>", resize_sequence_editor, add="+"
        )
        self.after_idle(resize_sequence_editor)

        spectrum_card = tk.Frame(self.schedule_scroll.content, bg=APP_BG)
        spectrum_card.pack(fill="x", pady=(10, 12))
        spectrum_card.grid_columnconfigure(0, weight=1)
        spectrum_card.grid_rowconfigure(1, weight=1)
        spectrum_header = tk.Frame(spectrum_card, bg=APP_BG)
        spectrum_header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        spectrum_header.grid_columnconfigure(1, weight=1)
        tk.Label(
            spectrum_header,
            text="Schedule Spectrum",
            **label_config("title"),
        ).grid(row=0, column=0, sticky="w")
        self.schedule_spectrum_status = tk.StringVar(
            value="Waiting for a scheduled measurement"
        )
        tk.Label(
            spectrum_header,
            textvariable=self.schedule_spectrum_status,
            **label_config(),
        ).grid(row=0, column=1, sticky="e")

        from gelp.ui.components import LiveSpectrometerPanel

        self.schedule_spectrum = LiveSpectrometerPanel(
            spectrum_card,
            state={},
            plot_only=True,
        )
        self.schedule_spectrum.grid(row=1, column=0, sticky="nsew")

        self.library_list.bind("<Double-Button-1>", lambda _event: self.add_selected_block())
        self.library_list.bind("<<ListboxSelect>>", self.show_library_details)
        self.sequence_list.bind("<<ListboxSelect>>", self.show_sequence_details)
        self.sequence_list.bind("<<Copy>>", self.copy_sequence_blocks)
        self.sequence_list.bind("<<Paste>>", self.paste_sequence_blocks)
        self.library_list.bind("<ButtonPress-1>", self._start_library_drag)
        self.library_list.bind("<ButtonRelease-1>", self._finish_page_drag)
        self.sequence_list.bind("<ButtonPress-1>", self._start_sequence_drag)
        self.sequence_list.bind("<ButtonRelease-1>", self._finish_sequence_drag)
        self.body.bind("<ButtonRelease-1>", self._finish_page_drag)

        self.load_default_excel()
        self.load_default_sequences_excel()
        if self.saved_sequences.get("CALIBRATION_CHRONOGRAM"):
            self.selected_sequence_name.set("CALIBRATION_CHRONOGRAM")
            self.use_selected_saved_sequence()
            self.new_sequence_name.set("CALIBRATION_CHRONOGRAM")
        else:
            self.load_saved_sequence()

    def load_default_excel(self):
        if os.path.exists(SCHEDULE_BLOCKS_PATH):
            try:
                self.available_blocks = load_schedule_blocks_from_excel(SCHEDULE_BLOCKS_PATH)
                self.file_label.configure(text=os.path.basename(SCHEDULE_BLOCKS_PATH))
                self.refresh_library()
                self._log(f"-> Loaded {len(self.available_blocks)} schedule blocks")
            except Exception as exc:
                self._log(f"-> Schedule block load error: {exc}")

    def load_default_sequences_excel(self):
        if os.path.exists(SCHEDULE_SEQUENCES_PATH):
            try:
                self.saved_sequences = load_schedule_sequences_from_excel(SCHEDULE_SEQUENCES_PATH)
                self.refresh_saved_sequences()
                self._log(f"-> Loaded {len(self.saved_sequences)} saved schedule sequences")
            except Exception as exc:
                self._log(f"-> Saved sequence load error: {exc}")

    def load_excel(self):
        path = filedialog.askopenfilename(
            title="Load schedule blocks",
            initialdir=os.path.dirname(__file__),
            filetypes=(("Excel files", "*.xlsx"), ("All files", "*.*")),
        )
        if not path:
            return
        try:
            self.available_blocks = load_schedule_blocks_from_excel(path)
        except Exception as exc:
            messagebox.showerror("Schedule blocks", str(exc))
            self._log(f"-> Schedule block load error: {exc}")
            return
        self.file_label.configure(text=os.path.basename(path))
        self.refresh_library()
        self.show_details(None)
        self._log(f"-> Loaded {len(self.available_blocks)} schedule blocks from {path}")

    def load_sequences_excel(self):
        path = filedialog.askopenfilename(
            title="Load saved schedule sequences",
            initialdir=os.path.dirname(__file__),
            filetypes=(("Excel files", "*.xlsx"), ("All files", "*.*")),
        )
        if not path:
            return
        try:
            self.saved_sequences = load_schedule_sequences_from_excel(path)
        except Exception as exc:
            messagebox.showerror("Saved schedule sequences", str(exc))
            self._log(f"-> Saved sequence load error: {exc}")
            return
        self.refresh_saved_sequences()
        self.file_label.configure(text=os.path.basename(path))
        self._log(f"-> Loaded {len(self.saved_sequences)} saved sequences from {path}")

    def refresh_saved_sequences(self):
        names = sorted(self.saved_sequences)
        self.sequence_combo.configure(values=names)
        if names and not self.selected_sequence_name.get():
            self.selected_sequence_name.set(names[0])
        elif not names:
            self.selected_sequence_name.set("")

    def use_selected_saved_sequence(self):
        name = self.selected_sequence_name.get()
        if not name or name not in self.saved_sequences:
            return
        self.sequence_blocks = [dict(block) for block in self.saved_sequences[name]]
        self._loaded_sequence_name = name
        self.refresh_sequence(0 if self.sequence_blocks else None)
        self.show_details(self.sequence_blocks[0] if self.sequence_blocks else None)
        self.new_sequence_name.set("")
        self._log(f"-> Loaded saved sequence '{name}' with {len(self.sequence_blocks)} blocks")

    def modify_selected_saved_sequence(self):
        name = self.selected_sequence_name.get()
        if not name or name not in self.saved_sequences:
            return
        self.sequence_blocks = [dict(block) for block in self.saved_sequences[name]]
        self._loaded_sequence_name = name
        self.refresh_sequence(0 if self.sequence_blocks else None)
        self.show_details(self.sequence_blocks[0] if self.sequence_blocks else None)
        self.new_sequence_name.set(name)
        self._log(
            f"-> Loaded saved sequence '{name}' for modification "
            f"with {len(self.sequence_blocks)} blocks"
        )

    def refresh_library(self):
        self.library_list.delete(0, "end")
        for block in self.available_blocks:
            self.library_list.insert(
                "end",
                f"{block.get('name', 'Unnamed')}  -  {_schedule_block_summary(block)}",
            )

    def refresh_sequence(self, selected_index=None):
        self.sequence_list.delete(0, "end")
        for index, block in enumerate(self.sequence_blocks, start=1):
            self.sequence_list.insert(
                "end",
                f"{index}. {block.get('name', 'Unnamed')}  -  {_schedule_block_summary(block)}",
            )
        if selected_index is not None and self.sequence_blocks:
            selected_index = max(0, min(selected_index, len(self.sequence_blocks) - 1))
            self.sequence_list.selection_clear(0, "end")
            self.sequence_list.selection_set(selected_index)
            self.sequence_list.activate(selected_index)

    def add_selected_block(self):
        selection = self.library_list.curselection()
        if not selection:
            return
        self.add_block_to_sequence(selection[0])

    def add_block_to_sequence(self, index):
        if index < 0 or index >= len(self.available_blocks):
            return
        block = dict(self.available_blocks[index])
        block.pop("_source_row", None)
        self.sequence_blocks.append(block)
        self.refresh_sequence(len(self.sequence_blocks) - 1)
        self.show_details(block)

    def selected_sequence_index(self):
        selection = self.sequence_list.curselection()
        if not selection:
            return None
        return selection[0]

    def _select_sequence_indices(self, indices):
        self.sequence_list.selection_clear(0, "end")
        for index in indices:
            self.sequence_list.selection_set(index)
        if indices:
            self.sequence_list.activate(indices[-1])
            self.sequence_list.see(indices[-1])
            self.show_details(self.sequence_blocks[indices[-1]])

    def copy_sequence_blocks(self, _event=None):
        selection = self.sequence_list.curselection()
        if selection:
            self._block_clipboard = [deepcopy(self.sequence_blocks[i]) for i in selection]
        return "break"

    def paste_sequence_blocks(self, _event=None):
        if self.sequence_running or not self._block_clipboard:
            return "break"
        selection = self.sequence_list.curselection()
        insertion = selection[-1] + 1 if selection else len(self.sequence_blocks)
        blocks = deepcopy(self._block_clipboard)
        self.sequence_blocks[insertion:insertion] = blocks
        self.refresh_sequence()
        self._select_sequence_indices(list(range(insertion, insertion + len(blocks))))
        return "break"

    def move_sequence_up(self):
        indices = list(self.sequence_list.curselection())
        if self.sequence_running or not indices or indices[0] == 0:
            return
        for index in indices:
            self.sequence_blocks[index - 1], self.sequence_blocks[index] = (
                self.sequence_blocks[index], self.sequence_blocks[index - 1],
            )
        self.refresh_sequence()
        self._select_sequence_indices([i - 1 for i in indices])

    def move_sequence_down(self):
        indices = list(self.sequence_list.curselection())
        if self.sequence_running or not indices or indices[-1] == len(self.sequence_blocks) - 1:
            return
        for index in reversed(indices):
            self.sequence_blocks[index + 1], self.sequence_blocks[index] = (
                self.sequence_blocks[index], self.sequence_blocks[index + 1],
            )
        self.refresh_sequence()
        self._select_sequence_indices([i + 1 for i in indices])

    def remove_selected_sequence_block(self):
        indices = list(self.sequence_list.curselection())
        if self.sequence_running or not indices:
            return
        for index in reversed(indices):
            self.sequence_blocks.pop(index)
        if not self.sequence_blocks:
            self._loaded_sequence_name = ""
        next_index = min(indices[0], len(self.sequence_blocks) - 1) if self.sequence_blocks else None
        self.refresh_sequence(next_index)
        if next_index is None:
            self.show_details(None)

    def clear_sequence(self):
        self.sequence_blocks.clear()
        self._loaded_sequence_name = ""
        self.refresh_sequence()
        self.show_details(None)

    def save_sequence(self):
        sequence_name = self.new_sequence_name.get().strip()
        if not sequence_name:
            messagebox.showerror("Save sequence", "Enter a sequence name before saving.")
            return
        if not self.sequence_blocks:
            messagebox.showerror("Save sequence", "Add at least one block before saving.")
            return
        if (
            sequence_name in self.saved_sequences
            and sequence_name != self._loaded_sequence_name
        ):
            messagebox.showerror(
                "Save sequence",
                "A sequence with this name already exists. Enter a new name.",
            )
            return

        self.saved_sequences[sequence_name] = [
            {
                column: block.get(column, "")
                for column in SCHEDULE_BLOCK_COLUMNS
            }
            for block in self.sequence_blocks
        ]
        try:
            save_schedule_sequences_to_excel(SCHEDULE_SEQUENCES_PATH, self.saved_sequences)
        except Exception as exc:
            messagebox.showerror("Save sequence", str(exc))
            self._log(f"-> Error saving sequence Excel: {exc}")
            return

        cfg = load_config()
        cfg.setdefault("Schedule_Testing", {})
        cfg["Schedule_Testing"]["name"] = sequence_name
        cfg["Schedule_Testing"]["sequence"] = self.sequence_blocks
        ok = save_config(cfg)
        self.refresh_saved_sequences()
        self.selected_sequence_name.set(sequence_name)
        self._loaded_sequence_name = sequence_name
        self.new_sequence_name.set("")
        if ok:
            self._log(
                f"-> Saved sequence '{sequence_name}' with "
                f"{len(self.sequence_blocks)} blocks to schedule_sequences.xlsx"
            )
        else:
            self._log("-> Sequence saved to Excel, but config.json was not updated")

    def load_saved_sequence(self):
        cfg = load_config()
        name = cfg.get("Schedule_Testing", {}).get("name", "")
        self._loaded_sequence_name = name
        if name:
            self.selected_sequence_name.set(name)
            self.new_sequence_name.set("")
        saved = cfg.get("Schedule_Testing", {}).get("sequence", [])
        if isinstance(saved, list):
            self.sequence_blocks = [dict(item) for item in saved if isinstance(item, dict)]
            self.refresh_sequence()

    def resume_sequence(self):
        if self.sequence_running or getattr(self, '_resume_validation_active', False):
            return
        path = filedialog.askopenfilename(
            title="Resume interrupted sequence",
            initialdir=SCHEDULE_RECOVERY_DIR,
            filetypes=[("Sequence recovery", "*.json")],
        )
        if not path:
            return
        try:
            recovery = ScheduleRecovery.load(path)
            data = recovery.data
            from gelp.workflows.calibration_continuation import (
                interrupted_calibration,
                remaining_stages,
            )
            if interrupted_calibration(data):
                if data["status"] == "running":
                    if messagebox.askokcancel("Interrupted calibration",
                            "Confirm this acquisition has stopped before requesting spectral recovery.",
                            parent=self.winfo_toplevel()):
                        with self._reconciliation_lock:
                            current = ScheduleRecovery.load(path)
                            if current.data != data:
                                raise ValueError("Recovery changed. Reopen Resume Sequence.")
                            current.finish("stopped")
                        self.winfo_toplevel()._schedule_reconcile_pending()
                    return
                decision = data.get("partial_calibration") or {}
                if (decision.get("automatic_retry_exhausted")
                        and decision.get("status") in {"awaiting_result", "verification_pending"}):
                    if messagebox.askyesno(
                        "Calibration recovery",
                        "Automatic recovery checks have stopped without a validated result. "
                        "Check this recovery attempt again and try to restore its Firestore listener?\n\n"
                        "No pumps, axes, or measurements will be started.",
                        parent=self.winfo_toplevel(),
                    ):
                        self._log("-> Calibration recovery: manual check requested for the same recovery attempt")
                        self.winfo_toplevel()._schedule_reconcile_pending()
                    return
                first, stages = remaining_stages(data)
                if not stages:
                    messagebox.showinfo("Calibration recovery",
                        "The final pattern was followed by blank. No pattern remains to measure.",
                        parent=self.winfo_toplevel())
                    return
                if messagebox.askokcancel(
                    "Calibration recovery",
                    f"Pattern {first // 2} was followed by blank. "
                    f"Wash for {stages[1]['duration_s']} s with discharge off and capture a new dark. "
                    f"Start measuring pattern {first // 2 + 1} (stage {first + 1}) "
                    f"and continue through stage {first + len(stages)}?",
                    parent=self.winfo_toplevel(),
                ):
                    self.start_sequence(recovery=recovery, resume_index=data["next_index"])
                return
            completed = data["status"] == "completed"
            if completed:
                from gelp.workflows.cloud_resume import suggested_resume_step
                proposed = suggested_resume_step(data)
                latest_step = proposed
            else:
                if data["next_index"] >= len(data["blocks"]):
                    raise ValueError("This run has already finished; start a new sequence.")
                proposed = data["next_index"]
                latest_step = proposed
            # Repeat the immediately preceding priming block after shutdown.
            if not completed and proposed > 0 and data["blocks"][proposed - 1].get("type") == "pump":
                if recovery.position_at(proposed - 1) == recovery.position_at(proposed):
                    proposed -= 1
            step = proposed + 1 if completed else simpledialog.askinteger(
                "Resume sequence", "First block to repeat (original numbering):",
                initialvalue=proposed + 1, minvalue=1,
                maxvalue=latest_step + 1, parent=self.winfo_toplevel(),
            )
            if step is None:
                return
            position = recovery.position_at(step - 1)
            route = self._completed_resume_route(recovery, step - 1)
            name = parse_sequence_run_id(data["sequence_run_id"])["sequence_name"]
            saved = sum(info.get("spectra_saved", 0) for key, info in data["steps"].items()
                        if int(key) >= step - 1)
            note = data.get("recovery_note", "")
            if not messagebox.askokcancel(
                "Resume sequence",
                f"{name}: bloque {step}/{len(data['blocks'])}, "
                f"{data['blocks'][step - 1].get('name', '')}\n"
                f"Destino XYZ: {position['X']:g}, {position['Y']:g}, {position['Z']:g} mm.\n"
                "The axes will be re-homed if needed, and XYZ will be verified.\n"
                "This recovery's saved blocks and dark references will be used.\n"
                + ("Cloud recovery found unavailable local spectra; the execution will "
                   "be hidden from analysis until it is verified again.\n" if completed else "")
                + (f"Restore route: pumps {route['pumps']}, MPV {route['mpv']}, "
                   f"valves {route['valves']}; stabilize {route['stabilization']['duration_s']:g} s "
                   f"(pump block {route['stabilization']['source_step'] + 1}).\n" if route else "")
                + f"{saved} spectra are recorded in the blocks that will be repeated. "
                "Existing data will be retained; it will not be deleted or deduplicated.\n"
                f"{note}\n\nID: {data['sequence_run_id']}",
                parent=self.winfo_toplevel(),
            ):
                return
            self.start_sequence(recovery=recovery, resume_index=step - 1)
        except Exception as exc:
            messagebox.showerror("Unable to resume", str(exc))

    @staticmethod
    def _completed_resume_route(recovery, resume_index):
        """Build a deterministic route for replay; never operate hardware here."""
        data = recovery.data
        if not (data.get('status') == 'completed' or data.get('cloud_resume_plan')):
            return None
        if resume_index == 0:
            return None  # Replay the original initial commands and pump duration.
        from gelp.workflows.cloud_resume import route_plan
        mentioned = set()
        for block in data['blocks']:
            mentioned.update(_parse_individual_valves(block.get('individual_valves')))
        plan = route_plan(data, resume_index, parse_pump_targets=_parse_pump_targets,
                          parse_valves=_parse_individual_valves, required_valves=mentioned)
        if plan['missing']:
            raise ValueError('Cannot reconstruct the recovery route: ' + ', '.join(plan['missing']))
        return plan

    def _recovery_position(self):
        if not getattr(self.positioning_backend, "homed", False):
            return None
        state = self._shared_peripheral_state() or {}
        try:
            return checked_position(state.get("positioning", {}).get("axes"))
        except (ValueError, TypeError, KeyError):
            return None

    def _restore_schedule_position(self):
        if not confirm_operator_action(
            self,
            "Turn off the plasma discharge and check that the axes' travel path is clear. "
            "Press Okay to restore XYZ before resuming.", logger=self._log,
        ) or not self.sequence_running:
            raise RuntimeError("Recovery cancelled before positioning")
        self._schedule_discharge_confirmed_before_measurement = False
        # Invalidate a possibly cached MPV position left by the interrupted run.
        state = self._shared_peripheral_state()
        if state is not None:
            get_mpv_state(state)["position_confirmed"] = False
        if not self._stop_active_pump_channels():
            raise RuntimeError("Pump shutdown could not be confirmed before recovering XYZ")
        if not self.sequence_running:
            return
        self._move_to_recovery_xyz()

    def _move_to_recovery_xyz(self):
        state = self._shared_peripheral_state()
        backend = self._ensure_positioning_backend()
        if backend is None:
            raise RuntimeError("Positioning backend unavailable for recovery")
        self._log(f"-> Recovery: restoring referenced XYZ {self._resume_position}")
        position = backend.restore_position(self._resume_position)
        if not self.sequence_running:
            return
        position = checked_position(position)
        if any(abs(position[a] - self._resume_position[a]) > POSITION_MAX_ERROR_MM + 1e-12 for a in position):
            raise RuntimeError("Recovery XYZ was not confirmed")
        if state is None:
            raise RuntimeError("Shared XYZ state unavailable")
        state.setdefault("positioning", {}).setdefault("axes", {}).update(position)
        self._notify_peripheral_state_changed()
        self._log(f"-> Recovery: Duet confirmed XYZ {position}; continuing sequence")

    def _restore_completed_route(self):
        plan = getattr(self, '_resume_route_plan', None)
        if plan is None or not self.sequence_running:
            return
        block = {
            'multiple_valve_position': plan['mpv'],
            'individual_valves': ','.join(f'{valve}:{state}' for valve, state in plan['valves'].items()),
            'pump_channel': ','.join(str(channel) for channel in plan['pumps']),
            'flow_rate_ml_min': ','.join(str(flow) for flow in plan['pumps'].values()),
            'duration_s': plan['stabilization']['duration_s'],
        }
        if not self._apply_individual_valves(block):
            raise RuntimeError('Recovery individual valve route was not confirmed')
        if not self.sequence_running:
            return
        if plan['pumps']:
            if not self._transition_pump_channels(block):
                raise RuntimeError('Recovery pump or MPV route was not confirmed')
        elif not self._execute_valve_block(block):
            raise RuntimeError('Recovery MPV route was not confirmed')
        if self.sequence_running:
            self._log(f"-> Recovery: stabilizing restored route for {block['duration_s']:g} s")
            self._execute_pump_block(block)

    def start_sequence(self, recovery=None, resume_index=0, _validated=None):
        # Network reads/writes must not freeze Tk or its Stop control.
        if recovery is not None and _validated is None:
            if self.sequence_running or getattr(self, '_resume_validation_active', False):
                return
            cancel = threading.Event()
            self._resume_validation_cancel = cancel
            self._resume_validation_active = True
            self._log('-> Checking cloud recovery before resuming sequence')
            lock = getattr(self, '_reconciliation_lock', None)
            if lock is None:
                lock = self._reconciliation_lock = threading.Lock()

            def worker():
                from gelp.cloud.firestore.analysis_registry import invalidate_for_resume
                from gelp.ui.components import resolve_device_identity
                from gelp.workflows.cloud_resume import (
                    make_resume_plan,
                    preserved_dark_steps,
                    recheck_recovery,
                    revalidate_resume_plan,
                )
                result = None
                error = None
                try:
                    with lock:
                        if cancel.is_set():
                            return
                        current = ScheduleRecovery.load(recovery.path)
                        recheck_recovery(recovery, current, resume_index)
                        from gelp.workflows.calibration_continuation import (
                            interrupted_calibration,
                            remaining_stages,
                        )
                        if interrupted_calibration(current.data):
                            if (current.data.get("partial_calibration") != recovery.data.get("partial_calibration")
                                    or resume_index != current.data["next_index"]):
                                raise ValueError("Spectral recovery decision changed. Reopen Resume Sequence.")
                            remaining_stages(current.data)
                        identity = parse_sequence_run_id(current.data['sequence_run_id'])
                        if identity['device_id'] != resolve_device_identity()[0]:
                            raise ValueError('This recovery belongs to another device')
                        current.position_at(resume_index)
                        route = self._completed_resume_route(current, resume_index)
                        if current.data.get('status') == 'completed':
                            current.data['cloud_resume_plan'] = make_resume_plan(current.data)
                            verified = set(current.data['cloud_resume_plan']['verified_steps'])
                        elif current.data.get('cloud_resume_plan') is not None:
                            verified = revalidate_resume_plan(current)
                        else:
                            verified = set()
                        if current.data.get('cloud_resume_plan') is not None:
                            verified.update(preserved_dark_steps(current, resume_index,
                                                                 self._is_dark_reference_block))
                        if cancel.is_set():
                            return
                        if identity['sequence_name'] in {'XY_SCAN', 'CALIBRATION_CHRONOGRAM'}:
                            invalidate_for_resume(current.data['sequence_run_id'])
                        if cancel.is_set():
                            return
                        if current.data.get('cloud_resume_plan') is not None:
                            current.save()
                        result = (current, deepcopy(current.data), verified, route)
                except Exception as exc:
                    error = exc
                finally:
                    def finish():
                        self._resume_validation_active = False
                        if cancel.is_set():
                            self._log('-> Resume cancelled before hardware start')
                        elif error is not None:
                            messagebox.showerror('Unable to resume', str(error))
                        elif result is not None:
                            try:
                                self.start_sequence(recovery=result[0], resume_index=resume_index,
                                                    _validated=result[1:])
                            except Exception as exc:
                                messagebox.showerror('Unable to resume', str(exc))
                    try:
                        self.after(0, finish)
                    except Exception:
                        self._resume_validation_active = False
            threading.Thread(target=worker, daemon=True).start()
            return
        if getattr(self, '_resume_validation_active', False):
            return
        lock = getattr(self, '_reconciliation_lock', None)
        if lock is None:
            return self._start_sequence_locked(recovery=recovery, resume_index=resume_index, validated=_validated)
        if not lock.acquire(blocking=False):
            self._log('-> Sequence start deferred while cloud recovery verification is running')
            return
        try:
            return self._start_sequence_locked(recovery=recovery, resume_index=resume_index, validated=_validated)
        finally:
            lock.release()

    def _release_spectrometer_reservation(self):
        state = self._shared_peripheral_state()
        if state is not None:
            state.setdefault("spectrometer", {}).setdefault("live", {})["schedule_reserved"] = False
        try:
            self.after(0, self._notify_peripheral_state_changed)
        except Exception:
            pass

    def _prepare_live_handoff(self, recovery, resume_index, validated):
        """Reserve on Tk, then wait asynchronously for the owned Live process."""
        if getattr(self, "_live_handoff_pending", None) is not None:
            return False
        app = self.winfo_toplevel()
        state = getattr(app, "peripheral_state", {}).setdefault("spectrometer", {}).setdefault("live", {})
        if state.get("manual_measurement_pending"):
            self._log("-> Schedule start blocked: a Manual spectrometer measurement is still running")
            return False
        state["schedule_reserved"] = True
        self._notify_peripheral_state_changed()
        pages = getattr(app, "pages", {})
        panel = getattr(pages.get("Sample Test"), "live_spectrometer", None) if isinstance(pages, dict) else None
        session = getattr(panel, "live_session", None)
        process = (getattr(session, "process", None) or getattr(panel, "process", None)
                   or getattr(self, "_unconfirmed_live_process", None))
        running = bool(getattr(panel, "running", False))
        process_running = process is not None and process.poll() is None
        if not running and not process_running and not state.get("running"):
            return True
        if panel is None or (running and not getattr(panel, "demo_mode", False) and session is None):
            self._log("-> Schedule start blocked: Live spectrometer owner cannot be confirmed")
            if process_running:
                self._unconfirmed_live_process = process
            else:
                self._release_spectrometer_reservation()
            messagebox.showerror("Spectrometer unavailable", "The Live spectrometer owner could not be confirmed. Stop Live and try again.")
            return False

        token = object()
        self._live_handoff_pending = token
        self._live_handoff_process = process
        deadline = time.monotonic() + SCHEDULE_LIVE_HANDOFF_TIMEOUT
        backup_started = False
        self._log("-> Schedule: stopping Live and waiting for the spectrometer worker to exit")

        def start_backup():
            nonlocal backup_started, deadline
            backup_started = True
            deadline = time.monotonic() + SCHEDULE_LIVE_HANDOFF_TIMEOUT
            self._log("-> Live shutdown was not confirmed; trying backup stop")
            try:
                if process is not None and process.poll() is None:
                    # This is the exact in-app worker retained at handoff, not
                    # an independently discovered or unrelated process.
                    process.kill()
                elif process is None and getattr(panel, "demo_mode", False):
                    panel.stop()
                else:
                    self._log("-> Backup stop: waiting for Live cleanup confirmation")
            except Exception as exc:
                self._log(f"-> Backup Live stop command failed: {exc}")

        try:
            if (running and not getattr(panel, "_dark_capture_in_progress", False)
                    and (process is None or getattr(self, "_unconfirmed_live_process", None) is not process)):
                panel.stop()
            elif not running and process_running and session is not None:
                session.request_stop()
                threading.Thread(target=session.stop, daemon=True).start()
        except Exception as exc:
            self._log(f"-> Schedule could not stop Live: {exc}")
            start_backup()

        def poll():
            if getattr(self, "_live_handoff_pending", None) is not token:
                return
            alive = process is not None and process.poll() is None
            panel_running = bool(getattr(panel, "running", False))
            if not alive and not panel_running and not state.get("running"):
                self._live_handoff_pending = None
                self._unconfirmed_live_process = None
                self._log("-> Live stopped; spectrometer reserved for Schedule")
                self.start_sequence(recovery=recovery, resume_index=resume_index, _validated=validated)
            elif time.monotonic() >= deadline:
                if not backup_started:
                    start_backup()
                    self.after(100, poll)
                else:
                    self._live_handoff_pending = None
                    self._unconfirmed_live_process = process if alive else None
                    self._log("-> Schedule start blocked: Live shutdown was not confirmed after both attempts")
                    messagebox.showerror("Spectrometer unavailable", "Live did not stop after two attempts. Schedule was not started.")
            else:
                self.after(100, poll)

        self.after(100, poll)
        return False

    def _start_sequence_locked(self, recovery=None, resume_index=0, validated=None):
        if self.sequence_running or (recovery is None and not self.sequence_blocks):
            return
        previous_thread = getattr(self, "_sequence_thread", None)
        if previous_thread is not None and previous_thread.is_alive():
            self._log("-> Sequence start deferred: the previous execution is still finishing")
            return
        shutdown_thread = getattr(self, "_shutdown_thread", None)
        if shutdown_thread is not None and shutdown_thread.is_alive():
            self._log("-> Sequence start deferred: peripheral shutdown is still finishing")
            return
        if recovery is None and not self._loaded_sequence_name:
            messagebox.showerror("Start sequence", "Save the sequence with a name before starting.")
            return
        backend = self.positioning_backend
        clear_stop = getattr(backend, "clear_stop_request", None)
        if callable(clear_stop) and clear_stop() is False:
            self._log("-> Sequence start deferred: positioning is still stopping")
            return
        self._verified_measurement_steps = set()
        self._resume_route_plan = None
        if recovery is not None:
            if validated is None:
                raise ValueError('Resume was not validated; retry from Resume Sequence')
            checked_data, verified, route = validated
            current = ScheduleRecovery.load(recovery.path)
            if current.data != checked_data:
                raise ValueError('Recovery changed after cloud validation; retry Resume Sequence')
            recovery = current
            self._verified_measurement_steps = set(verified)
            self._resume_route_plan = route
            self._resume_position = recovery.position_at(resume_index)
        else:
            self._resume_position = None
        if not self._prepare_live_handoff(recovery, resume_index, validated):
            return
        self._resume_index = resume_index if recovery is not None else 0
        # Only darks captured during this run count as the current Schedule
        # references. The files remain in data/dark_references for later runs.
        self._schedule_dark_references = {}
        self._schedule_discharge_confirmed_before_measurement = False
        if not self._begin_schedule_ingestion(
            recovery.data["sequence_run_id"] if recovery is not None else None
        ):
            self._release_spectrometer_reservation()
            return
        self._set_schedule_spectrum_status(
            "Sequence running — waiting for a scheduled measurement"
        )
        self._running_sequence_blocks = deepcopy(
            recovery.data["blocks"] if recovery is not None else self.sequence_blocks
        )
        try:
            if recovery is not None and recovery.data.get('cloud_resume_plan') is not None:
                # Checkpoint the replay start even if its first block is a
                # previously verified dark or measurement that will be skipped.
                recovery.data.update(next_index=resume_index, position=self._resume_position,
                                     status='running')
                recovery.save()
            self._schedule_recovery = recovery or ScheduleRecovery.create(
                SCHEDULE_RECOVERY_DIR,
                self._schedule_ingestion_context["sequence_run_id"],
                self._running_sequence_blocks, self._recovery_position(),
            )
            self._background_uploads = None
        except Exception as exc:
            self._schedule_ingestion_context = None
            self._log(f"-> Cannot save sequence recovery: {exc}")
            self._release_spectrometer_reservation()
            return
        self._sequence_failed = False
        self._progress_tracker = getattr(self.winfo_toplevel(), 'schedule_progress', None)
        if self._progress_tracker is not None:
            run_id = self._schedule_ingestion_context['sequence_run_id']
            self._progress_tracker.start(run_id, parse_sequence_run_id(run_id)['sequence_name'],
                                         self._running_sequence_blocks, self._resume_index)
            if recovery is not None:
                count = 0
                for index in self._verified_measurement_steps:
                    step = recovery.data.get('steps', {}).get(str(index), {})
                    count += sum(1 for item in step.get('cloud_spectra', [])
                                 if item.get('attempt') == step.get('attempts'))
                self._progress_tracker.seed_verified(run_id, count)
        self.sequence_running = True
        import threading

        self._sequence_thread = threading.Thread(target=self._run_sequence, daemon=True)
        try:
            self._sequence_thread.start()
        except Exception:
            self.sequence_running = False
            self._release_spectrometer_reservation()
            raise

    def stop_sequence(self, completed=False):
        if getattr(self, "_live_handoff_pending", None) is not None and not self.sequence_running:
            self._live_handoff_pending = None
            process = getattr(self, "_live_handoff_process", None)
            if process is not None and process.poll() is None:
                self._unconfirmed_live_process = process
            else:
                self._release_spectrometer_reservation()
            self._log("-> Schedule start cancelled while waiting for Live to stop")
            return True
        if not completed and getattr(self, '_resume_validation_active', False):
            self._resume_validation_cancel.set()
            self._log('-> Resume validation cancellation requested')
        self.sequence_running = False
        if completed:
            self._log("-> Sequence complete; shutting down peripherals")
        else:
            self._log("-> Stop requested; cancelling the current step")
        # Immediately disable peripherals when Stop is requested
        live_session = self._active_spectrometer_session
        if live_session is not None:
            try:
                live_session.request_stop()
                self._log("-> Schedule live spectrometer: stop requested")
            except Exception as exc:
                self._log(f"-> Spectrometer stop request error: {exc}")
        self._positioning_shutdown_thread = None
        self._positioning_shutdown_ok = True
        try:
            backend = self._ensure_positioning_backend()
            if backend is None:
                self._positioning_shutdown_ok = False
                self._log("-> Positioning shutdown not confirmed: backend unavailable")
            else:
                request_stop = getattr(backend, "request_stop", None)
                if callable(request_stop):
                    request_stop()
                disable_async = getattr(backend, "disable_motors_async", None)
                if callable(disable_async):
                    self._positioning_shutdown_thread = disable_async()
                    self._log("-> Positioning: motor shutdown requested (stop)")
                else:
                    backend.disable_motors()
                    self._log("-> Positioning: motors disabled (stop)")
        except Exception as exc:
            self._positioning_shutdown_ok = False
            self._log(f"-> Error disabling positioning on stop: {exc}")

        if not self._confirm_discharge_before_pump_stop():
            self._log("-> Shutdown paused: discharge-off confirmation was not received")
            return False

        import threading

        shutdown_thread = getattr(self, "_shutdown_thread", None)
        if shutdown_thread is not None and shutdown_thread.is_alive():
            return False
        # Tk must continue servicing callbacks while pump serial/MPV locks are
        # released by the sequence worker. Never wait for those locks in Tk.
        self._shutdown_succeeded = False
        self._shutdown_thread = threading.Thread(
            target=self._complete_peripheral_shutdown, daemon=True
        )
        self._shutdown_thread.start()
        return True

    def _complete_peripheral_shutdown(self):
        self._shutdown_succeeded = False
        timed_runner = getattr(self, "_timed_chronogram_runner", None)
        if timed_runner is not None:
            timed_runner.stop()
        pumps_stopped = self._stop_active_pump_channels()
        if pumps_stopped is False:
            self._log("-> Pump stop not confirmed; retrying shutdown once")
            pumps_stopped = self._stop_active_pump_channels()

        try:
            # Turn off all individual valves when the sequence is stopped.
            valve_states = {valve: 0 for valve in VALVE_PINS}
            try:
                if control_multiple_valves(valve_states, logger=self._log) is False:
                    raise RuntimeError("individual valve shutdown was not confirmed")
            except Exception:
                self._log("-> Valve shutdown failed; retrying once")
                if control_multiple_valves(valve_states, logger=self._log) is False:
                    raise RuntimeError("individual valve shutdown was not confirmed")
            peripheral_state = self._shared_peripheral_state()
            if peripheral_state is not None:
                shared_valves = peripheral_state.setdefault("single_valves", {})
                shared_valves.update({str(valve): 0 for valve in VALVE_PINS})
                self._notify_peripheral_state_changed()
            self._log("-> Individual valves: all off (stop)")
            self._shutdown_succeeded = pumps_stopped is not False
        except Exception as exc:
            self._log(f"-> Error turning off individual valves on stop: {exc}")

    def _confirm_discharge_before_pump_stop(self):
        """Wait for an operator confirmation before stopping the pump."""
        import threading

        finished = threading.Event()
        result = {"confirmed": False, "error": None}

        def show_prompt():
            dialog = None
            try:
                owner = self.winfo_toplevel()
                dialog = tk.Toplevel(owner)
                dialog.title("Finish Sequence")
                dialog.configure(bg=SURFACE)
                dialog.resizable(False, False)
                dialog.transient(owner)

                content = tk.Frame(dialog, bg=SURFACE, padx=28, pady=24)
                content.pack(fill="both", expand=True)
                tk.Label(
                    content,
                    text="Put discharge off to finish sequence",
                    bg=SURFACE,
                    fg="#222222",
                    font=("Segoe UI", 12, "bold"),
                    wraplength=380,
                    justify="center",
                ).pack(padx=12, pady=(0, 20))

                def confirm():
                    result["confirmed"] = True
                    dialog.destroy()

                finish_button = tk.Button(
                    content,
                    text="Finish",
                    command=confirm,
                    bg="#f4c542",
                    activebackground="#d9ad26",
                    fg="#222222",
                    activeforeground="#222222",
                    relief="flat",
                    borderwidth=0,
                    padx=18,
                    pady=9,
                    font=(*BASE_FONT, "bold"),
                )
                finish_button.pack()

                # This is a safety gate: only the yellow Finish button can
                # authorize the remaining shutdown steps.
                dialog.protocol("WM_DELETE_WINDOW", lambda: None)
                dialog.bind("<Escape>", lambda _event: "break")

                dialog.update_idletasks()
                x = owner.winfo_rootx() + max(
                    0, (owner.winfo_width() - dialog.winfo_reqwidth()) // 2
                )
                y = owner.winfo_rooty() + max(
                    0, (owner.winfo_height() - dialog.winfo_reqheight()) // 2
                )
                dialog.geometry(f"+{x}+{y}")
                dialog.grab_set()
                finish_button.focus_set()
                _play_operator_alert(dialog)
                owner.wait_window(dialog)
            except Exception as exc:
                result["error"] = exc
                if dialog is not None:
                    try:
                        dialog.destroy()
                    except Exception:
                        pass
            finally:
                finished.set()

        if threading.current_thread() is threading.main_thread():
            show_prompt()
        else:
            try:
                self.after(0, show_prompt)
            except Exception as exc:
                result["error"] = exc
                finished.set()
            finished.wait()

        if result["error"] is not None:
            self._log(f"-> Discharge confirmation dialog error: {result['error']}")
        elif result["confirmed"]:
            self._log("-> Discharge off confirmed; continuing shutdown")
        return result["confirmed"]

    def _run_sequence(self):
        ingestion_status = "stopped"
        self._deferred_calibration_measurements = None
        shutdown_pending = []
        shutdown_completed = False
        try:
            context = getattr(self, '_schedule_ingestion_context', None) or {}
            recovery = getattr(self, '_schedule_recovery', None)
            if recovery is not None and context.get('sequence_run_id') and parse_sequence_run_id(context['sequence_run_id'])['sequence_name'] in {'XY_SCAN', 'TUNNING'}:
                from gelp.workflows.background_upload import BackgroundUploads
                tracker = getattr(self, '_progress_tracker', None)
                run_id = context['sequence_run_id']
                self._background_uploads = BackgroundUploads(
                    recovery.path, self._log,
                    on_uploaded=(lambda count: tracker.upload(run_id, count)) if tracker else None)
            blocks = self._running_sequence_blocks
            total = len(blocks)
            recovery = getattr(self, "_schedule_recovery", None)
            from gelp.workflows.calibration_continuation import interrupted_calibration
            if getattr(self, "_resume_position", None) is not None:
                if recovery and interrupted_calibration(recovery.data):
                    self._prepare_partial_segment(recovery, blocks)
                else:
                    self._restore_schedule_position()
                    self._restore_completed_route()
            prime_boundary = self._initial_prime_boundary(blocks)
            prime_deadline = None
            resume_index = getattr(self, "_resume_index", 0)
            if (prime_boundary and 0 < resume_index <= prime_boundary
                    and not getattr(self, "_resume_route_plan", None)):
                # Shutdown interrupted the flow. Restore the prime without
                # repeating a relative positioning move already recorded.
                self._execute_block(dict(blocks[0], duration_s=0), 1)
                prime_deadline = time.monotonic() + float(blocks[0]["duration_s"])
                tracker = getattr(self, "_progress_tracker", None)
                if tracker:
                    tracker.start_overlap(context.get("sequence_run_id"), prime_boundary, float(blocks[0]["duration_s"]), resume_index)
            self._log(f"-> Starting sequence with {total} blocks")
            for index, block in enumerate(blocks, start=1):
                if index - 1 < getattr(self, "_resume_index", 0):
                    continue
                if not self.sequence_running:
                    break
                if prime_deadline is not None and index - 1 == prime_boundary:
                    if time.monotonic() < prime_deadline:
                        self._progress_waiting("Waiting for the initial prime or wash to finish")
                    while self.sequence_running:
                        remaining = prime_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(remaining, 0.2))
                    if not self.sequence_running:
                        break
                self._recovery_step_index = index - 1
                self._progress_step(block, 0)
                self._defer_final_calibration_upload = (
                    index == total and self._is_calibration_chronogram(block)
                )
                skip_measurement = (index - 1 in getattr(self, "_verified_measurement_steps", set())
                                    and str(block.get("type") or "").strip().lower() == "measurement")
                if recovery is not None and not skip_measurement:
                    recovery.begin_step(index - 1, self._recovery_position())

                repetitions = block.get("repetitions") or 1
                try:
                    repetitions = max(1, int(repetitions))
                except (TypeError, ValueError):
                    repetitions = 1

                self._log(
                    f"-> Step {index}/{total}: "
                    f"{block.get('name', 'Unnamed')} - {_schedule_block_summary(block)}"
                )
                if index == 1 and prime_boundary:
                    self._execute_block(dict(block, duration_s=0), repetitions)
                    prime_deadline = time.monotonic() + float(block["duration_s"])
                    tracker = getattr(self, "_progress_tracker", None)
                    if tracker:
                        tracker.start_overlap(context.get("sequence_run_id"), prime_boundary, float(block["duration_s"]))
                elif skip_measurement:
                    self._execute_block(block, repetitions, skip_measurement=True)
                else:
                    self._execute_block(block, repetitions)
                if self.sequence_running and recovery is not None:
                    if skip_measurement:
                        recovery.advance_past_verified_step(index - 1, self._recovery_position())
                    else:
                        recovery.finish_step(index - 1, self._recovery_position())
                if self.sequence_running:
                    self._progress_step(block, 1)

            if self.sequence_running:
                progress = getattr(self, '_progress_tracker', None)
                if progress is not None:
                    progress.waiting(context.get('sequence_run_id'), 'Waiting for discharge-off confirmation')
                if (recovery is not None and getattr(self, '_background_uploads', None) is not None
                        and context.get('sequence_run_id')
                        and parse_sequence_run_id(context['sequence_run_id'])['sequence_name'] == 'XY_SCAN'):
                    try:
                        from gelp.cloud.bigquery.sequence_reconciliation import (
                            preverify_xy_scan,
                            register_preverification,
                        )
                        snapshot = deepcopy(recovery.data)
                        uploader = self._background_uploads
                        token = register_preverification(snapshot['sequence_run_id'])
                        tracker = getattr(self, '_progress_tracker', None)
                        progress_generation = tracker.generation if tracker else None

                        def verify_before_shutdown():
                            self._log('-> XY_SCAN cloud verification waiting for queued uploads')
                            uploader.queue.join()
                            report = (lambda done, total: tracker.verification_if_generation(snapshot['sequence_run_id'], progress_generation, done, total)) if tracker else None
                            preverify_xy_scan(snapshot, token=token, logger=self._log, progress=report)

                        threading.Thread(target=verify_before_shutdown, daemon=True).start()
                    except Exception as exc:
                        self._log(f'-> XY_SCAN early cloud verification could not start: {exc}')
                if recovery is not None and self._deferred_calibration_measurements:
                    recovery.data['peripheral_shutdown_retry'] = {
                        'status': 'pending', 'peripherals': ['shutdown_in_progress'],
                        'message': 'Inspect equipment and retry shutdown after discharge-off confirmation.',
                    }
                    recovery.data['cloud_reconciliation'] = {
                        'status': 'pending', 'affected_steps': [],
                        'message': 'Waiting for complete BigQuery verification.',
                    }
                    recovery.save()
                if self.stop_sequence(completed=True):
                    self._shutdown_thread.join()
                    positioning_shutdown = getattr(self, "_positioning_shutdown_thread", None)
                    if positioning_shutdown is not None:
                        positioning_shutdown.join()
                        if getattr(positioning_shutdown, 'succeeded', True) is False:
                            self._log("-> Positioning shutdown failed; retrying once")
                            backend = self._ensure_positioning_backend()
                            positioning_shutdown = backend.disable_motors_async()
                            if positioning_shutdown is not None:
                                positioning_shutdown.join()
                    if (not getattr(self, '_positioning_shutdown_ok', True)
                            or (positioning_shutdown is not None
                                and getattr(positioning_shutdown, 'succeeded', True) is False)):
                        shutdown_pending.append('positioning')
                    spectrometer_stopped = self._close_schedule_spectrometer()
                    if spectrometer_stopped:
                        self._release_spectrometer_reservation()
                    else:
                        shutdown_pending.append('spectrometer')
                    if not self._shutdown_succeeded:
                        shutdown_pending.append('pumps_or_valves')
                    shutdown_completed = not shutdown_pending
                    if shutdown_completed:
                        self.after(0, self._show_sequence_success)
                    progress = getattr(self, '_progress_tracker', None)
                    if progress is not None and context.get('sequence_run_id') and shutdown_completed:
                        progress.cloud(context['sequence_run_id'])
                    pending = self._deferred_calibration_measurements
                    if pending:
                        self._log("-> Uploading final calibration spectra after peripheral shutdown")
                        uploaded = self._upload_schedule_measurements(
                            pending, active=True, status="active"
                        )
                        if not uploaded:
                            self._log("-> Schedule ingestion failed; local CSV files were preserved")
                    else:
                        uploaded = True
                    if not shutdown_pending and uploaded:
                        ingestion_status = "completed"
                        if getattr(self, '_background_uploads', None) is None:
                            self._log("-> Sequence finished")
                        else:
                            self._log("-> Acquisition and peripheral shutdown complete; finishing uploads")
                    else:
                        ingestion_status = "failed"
                        self._log("-> Sequence did not finish successfully")
                else:
                    shutdown_pending.append('discharge_confirmation_or_shutdown')
                    ingestion_status = "failed"
            else:
                self._log("-> Sequence stopped")
        except Exception as exc:
            self._abort_sequence(f"Unexpected sequence error: {exc}")
        finally:
            self.sequence_running = False
            self._defer_final_calibration_upload = False
            background = getattr(self, '_background_uploads', None)
            background_ok = True
            if background is not None:
                self._log('-> Waiting for background BigQuery uploads to finish')
                background_ok = background.finish()
                self._background_uploads = None
                try:
                    from gelp.workflows.background_upload import merge_upload_journals
                    merge_upload_journals(self._schedule_recovery)
                except Exception as exc:
                    background_ok = False
                    self._log(f'-> Background upload journal could not be merged: {exc}')
                if not background_ok:
                    self._log('-> Background uploads incomplete; local spectra retained for cloud reconciliation')
            if getattr(self, "_sequence_failed", False):
                ingestion_status = "failed"
            progress = getattr(self, '_progress_tracker', None)
            if progress is not None and context.get('sequence_run_id') and ingestion_status != 'completed':
                progress.finish(context['sequence_run_id'], 'Failed' if ingestion_status == 'failed' else 'Stopped')
            recovery = getattr(self, "_schedule_recovery", None)
            if recovery is not None:
                try:
                    identity = parse_sequence_run_id(recovery.data['sequence_run_id'])
                    if shutdown_pending:
                        recovery.data['peripheral_shutdown_retry'] = {
                            'status': 'pending', 'peripherals': shutdown_pending,
                            'message': 'Inspect equipment and retry shutdown after discharge-off confirmation.',
                        }
                    elif shutdown_completed and recovery.data.get('peripheral_shutdown_retry', {}).get('status') == 'pending':
                        recovery.data['peripheral_shutdown_retry']['status'] = 'completed'
                    if ((ingestion_status == 'completed' and identity['sequence_name'] in {'XY_SCAN', 'TUNNING', 'CALIBRATION_CHRONOGRAM'})
                            or (identity['sequence_name'] == 'CALIBRATION_CHRONOGRAM'
                                and recovery.data.get('next_index') == len(recovery.data.get('blocks', [])))):
                        recovery.data['cloud_reconciliation'] = {
                            'status': 'pending', 'affected_steps': [],
                            'message': 'Waiting for complete BigQuery verification.',
                        }
                    recovery.finish(ingestion_status)
                except Exception as exc:
                    self._log(f"-> Recovery status could not be saved: {exc}")
            try:
                self._finish_schedule_ingestion(ingestion_status)
                if ingestion_status == 'completed' and not background_ok:
                    self._set_schedule_spectrum_status('Sequence completed — cloud upload pending')
                    if progress is not None:
                        progress.waiting(context.get('sequence_run_id'), 'Cloud upload pending — retrying verification')
                if ingestion_status == 'completed' and background_ok:
                    if background is not None:
                        self._log('-> Sequence finished')
                    if progress is not None and not progress.requires_verification:
                        if progress.upload_failed:
                            progress.waiting(context.get('sequence_run_id'), 'Cloud upload failed — local spectra retained')
                        else:
                            progress.finish(context.get('sequence_run_id'), 'complete')
            finally:
                if (getattr(self, '_reconciliation_lock', None) is not None
                        and recovery is not None
                        and (recovery.data.get('cloud_reconciliation', {}).get('status') == 'pending'
                             or (context.get('sequence_run_id') and ingestion_status in {'failed', 'stopped'}
                                 and parse_sequence_run_id(context['sequence_run_id'])['sequence_name'] == 'CALIBRATION_CHRONOGRAM'))):
                    app = self.winfo_toplevel()
                    app._schedule_reconcile_pending()

    def _progress_step(self, block, fraction, detail=''):
        progress = getattr(self, '_progress_tracker', None)
        context = getattr(self, '_schedule_ingestion_context', None) or {}
        if progress is not None and context.get('sequence_run_id'):
            progress.step(context['sequence_run_id'], getattr(self, '_recovery_step_index', 0),
                          block.get('name', 'Unnamed'), fraction, detail)

    def _progress_waiting(self, text):
        progress = getattr(self, '_progress_tracker', None)
        context = getattr(self, '_schedule_ingestion_context', None) or {}
        if progress is not None and context.get('sequence_run_id'):
            progress.waiting(context['sequence_run_id'], text)

    def _show_sequence_success(self):
        owner = self.winfo_toplevel()
        dialog = tk.Toplevel(owner)
        dialog.title("Sequence complete")
        dialog.transient(owner)
        dialog.resizable(False, False)
        tk.Label(
            dialog,
            text=(
                "Sequence acquisition finished.\n"
                "Peripherals stopped; spectrometer available.\n"
                "Cloud processing may continue."
            ),
            padx=28,
            pady=24,
        ).pack()
        dialog.after(3000, dialog.destroy)

    # ------------------------------------------------------------------
    # Hardware dispatch: maps a schedule block to the same backend calls
    # used by the Manual page.
    # ------------------------------------------------------------------

    def _shared_peripheral_state(self):
        try:
            state = getattr(self.winfo_toplevel(), "peripheral_state", None)
        except Exception:
            return None
        return state if isinstance(state, dict) else None

    def _sync_shared_pump_state(self):
        state = self._shared_peripheral_state()
        if state is None:
            return
        channels = state.setdefault("peristaltic_pump", {}).setdefault(
            "channels", {}
        )
        for channel_id in range(1, PUMP_CHANNEL_COUNT + 1):
            channel_state = channels.setdefault(
                str(channel_id), {"running": False, "flow": 5.0}
            )
            active = self._active_pump_channels.get(channel_id)
            channel_state["running"] = (
                active is not None or bool(channel_state.get("stop_unconfirmed"))
            )
            if active is not None:
                channel_state["flow"] = active.flow_rate / 1000.0
        self._notify_peripheral_state_changed()

    def _execute_block(self, block, repetitions, *, skip_measurement=False):
        block_type = str(block.get("type") or "").strip().lower()
        plasma_measurement = self._is_plasma_measurement(block)
        if plasma_measurement and not getattr(
            self, "_schedule_initial_route_prepared", False
        ):
            if self._is_calibration_chronogram(block):
                # Calibration must keep the MPV change until after the operator
                # confirms ignition; only L1 is started before that prompt.
                self._schedule_initial_route_prepared = True
            elif not self._prepare_initial_measurement_route():
                self._abort_sequence("Initial MPV position was not confirmed")
                return

        if self._is_calibration_chronogram(block):
            if not self._prepare_calibration_line_one(block):
                self._abort_sequence(
                    "Calibration L1 could not be started before discharge confirmation"
                )
                return

        if block_type == "optimal_position":
            if not self._execute_optimal_position_block(block):
                self._abort_sequence("Optimal measurement position was not available or confirmed")
            return

        if block_type == "chronogram":
            if plasma_measurement and not getattr(
                self, "_schedule_discharge_confirmed_before_measurement", False
            ):
                self._progress_waiting('Waiting for discharge-on confirmation')
                if not confirm_operator_action(
                    self,
                    "Turn on the plasma discharge before measuring, then press Okay to continue.",
                    logger=self._log,
                ):
                    self._abort_sequence("Discharge confirmation cancelled or timed out")
                    return
                self._schedule_discharge_confirmed_before_measurement = True
                self._progress_waiting('Preparing spectrometer and simulated cloud configuration')
            if not self._execute_chronogram_block(block, repetitions):
                if self.sequence_running:
                    self._abort_sequence("Chronogram acquisition failed")
            return

        # Individual valve open/close applies regardless of the block's main
        # type (a pump/measurement/positioning step can also toggle valves).
        if self._apply_individual_valves(block) is False:
            self._abort_sequence("Individual valve route was not applied")
            return
        if not self.sequence_running:
            return

        if block_type == "pump_stop":
            self._execute_pump_stop_block()
            return

        has_pump_order = any(
            block.get(column) not in ("", None)
            for column in ("pump_channel", "flow_rate_ml_min")
        )
        valve_position = block.get("multiple_valve_position")
        if has_pump_order:
            if not self._transition_pump_channels(block):
                self._abort_sequence("Pump/MPV order failed or timed out")
                return
        elif valve_position not in ("", None) and not self._execute_valve_block(block):
            self._abort_sequence("MPV position was not confirmed within the permitted time")
            return

        if block_type == "pump":
            self._execute_pump_block(block)
        elif block_type == "valve":
            pass
        elif block_type == "positioning":
            self._execute_positioning_block(block)
        elif block_type == "measurement":
            if skip_measurement:
                self._log("-> Measurement already verified in BigQuery; acquisition skipped")
                return
            if plasma_measurement and not getattr(
                self, "_schedule_discharge_confirmed_before_measurement", False
            ):
                self._progress_waiting('Waiting for discharge-on confirmation')
                if not confirm_operator_action(
                    self,
                    "Turn on the plasma discharge before measuring, then press Okay to continue.",
                    logger=self._log,
                ):
                    self._log("-> Measurement blocked: discharge confirmation not received")
                    self._abort_sequence("Discharge confirmation cancelled or timed out")
                    return
                self._schedule_discharge_confirmed_before_measurement = True
                self._progress_waiting('Preparing spectrometer and simulated cloud configuration')
            if not self._execute_measurement_block(block, repetitions):
                if self.sequence_running:
                    self._abort_sequence("Spectrometer measurement or pause failed")
        elif (
            not has_pump_order
            and valve_position in ("", None)
            and block.get("individual_valves") in ("", None)
        ):
            self._log(f"-> No hardware action defined for block type '{block_type or 'unknown'}'")

    @staticmethod
    def _is_plasma_measurement(block):
        if str(block.get("type") or "").strip().lower() not in {
            "measurement", "chronogram",
        }:
            return False
        value = block.get("dark_correction")
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def _is_calibration_chronogram(self, block):
        if str(block.get("type") or "").strip().lower() != "chronogram":
            return False
        context = getattr(self, "_schedule_ingestion_context", None) or {}
        run_id = context.get("sequence_run_id")
        if run_id:
            try:
                sequence_name = parse_sequence_run_id(run_id)["sequence_name"]
            except (TypeError, ValueError):
                return False
        else:
            sequence_name = getattr(self, "_loaded_sequence_name", "")
        return sequence_name == "CALIBRATION_CHRONOGRAM"

    def _validate_measurement_mpv(self, block, is_chronogram, peripheral_state):
        """Validate block routes; chronograms confirm MPV stage by stage."""
        if is_chronogram:
            return
        expected_mpv = block.get("multiple_valve_position")
        if expected_mpv in ("", None):
            return
        mpv_state = get_mpv_state(peripheral_state)
        if (
            not mpv_state.get("position_confirmed")
            or mpv_state.get("last_position") != int(expected_mpv)
        ):
            raise RuntimeError(
                "confirmed MPV position does not match the measurement block"
            )

    def _prepare_calibration_line_one(self, block):
        """Have only L1 flowing before asking the operator to ignite plasma."""
        try:
            plan = _parse_chronogram_plan(block.get("chronogram_plan"))
            targets = _parse_pump_targets(plan[0])
            if 1 not in targets or 4 not in targets:
                raise ValueError("the first calibration stage must use L1 and L4")
            if set(self._active_pump_channels) - {1}:
                raise RuntimeError(
                    "another pump channel is already active before calibration ignition"
                )

            from gelp.hardware.pumps import labmate4_controller as pump_mod

            desired = self._chronogram_channel(1, targets[1])
            current = self._active_pump_channels.get(1)
            if current is None:
                if not pump_mod.pump_chan_configure_and_start(desired):
                    raise RuntimeError("could not start L1")
                self._active_pump_channels[1] = desired
            else:
                static_fields = (
                    "mode", "rate_direction", "tubing_id", "back_angle", "flow_rate_unit"
                )
                if any(
                    getattr(current, field) != getattr(desired, field)
                    for field in static_fields
                ):
                    raise RuntimeError("active L1 configuration differs from calibration")
                if current.flow_rate != desired.flow_rate:
                    if not pump_mod.pump_chan_update_flow(desired):
                        raise RuntimeError("could not set the calibration L1 flow")
                    current.flow_rate = desired.flow_rate

            start_register = pump_mod.register_dic["1"]["start"]
            if pump_mod.read_register(start_register) != 1:
                raise RuntimeError("L1 start state was not confirmed by the pump controller")
            self._sync_shared_pump_state()
            self._log(
                f"-> Calibration pre-ignition route: L1 running at "
                f"{targets[1]:g} mL/min; waiting for discharge confirmation"
            )
            return True
        except Exception as exc:
            self._log(f"-> Calibration pre-ignition L1 setup failed: {exc}")
            return False

    def _prepare_initial_measurement_route(self):
        """Select the first non-blank measurement route before plasma ignition.

        Blank blocks deliberately have no MPV position. A blank-only sequence
        therefore preserves the currently confirmed valve position.
        """
        if getattr(self, "_schedule_initial_route_prepared", False):
            return True
        blocks = getattr(self, "_running_sequence_blocks", ())
        start = max(0, int(getattr(self, "_resume_index", 0) or 0))
        target = None
        for candidate in blocks[start:]:
            if not self._is_plasma_measurement(candidate):
                continue
            position = candidate.get("multiple_valve_position")
            if position not in ("", None):
                target = position
                break
        if target is None:
            self._log("-> Initial MPV route: blank-only sequence; preserving current position")
            self._schedule_initial_route_prepared = True
            return True
        self._log(f"-> Initial MPV route: selecting position {target} before plasma ignition")
        if not self._execute_valve_block({"multiple_valve_position": target}):
            return False
        self._schedule_initial_route_prepared = True
        return True

    def _apply_individual_valves(self, block):
        individual_valves = block.get("individual_valves")
        if individual_valves in ("", None):
            return True
        try:
            valve_map = _parse_individual_valves(individual_valves)
        except ValueError as exc:
            self._log(f"-> Individual valves skipped: {exc}")
            return False
        if not valve_map:
            return True
        if 4 in valve_map:
            self._log("-> Individual valve route rejected: V4 is no longer installed")
            return False
        if (2 in valve_map) != (3 in valve_map):
            self._log(
                "-> Individual valve route rejected: Schedule must define V2 and V3 together"
            )
            return False
        try:
            self._log(f"-> Individual valves: {individual_valves}")
            if control_multiple_valves(valve_map, logger=self._log) is False:
                raise RuntimeError("valve controller did not confirm the requested states")
            peripheral_state = self._shared_peripheral_state()
            if peripheral_state is not None:
                shared_valves = peripheral_state.setdefault("single_valves", {})
                shared_valves.update(
                    {str(valve): state for valve, state in valve_map.items()}
                )
                self._notify_peripheral_state_changed()
            return True
        except Exception as exc:
            self._log(f"-> Individual valve error: {exc}")
            return False


    def _abort_sequence(self, reason):
        """Wait for discharge-off confirmation before stopping any peripheral."""
        self._sequence_failed = True
        self._log(
            f"-> SEQUENCE ERROR: {reason}; waiting for discharge-off confirmation "
            "before stopping peripherals"
        )
        discharge_off = confirm_operator_action(
            self,
            "Turn off the plasma discharge before stopping peripherals, then press Okay to continue.",
            logger=self._log,
        )
        self.sequence_running = False
        if not discharge_off:
            self._log(
                "-> Abort shutdown paused: discharge-off confirmation was not received; "
                "peripherals were not stopped"
            )
            try:
                self.after(
                    0,
                    lambda: messagebox.showerror(
                        "Sequence error",
                        f"{reason}\n\nPeripherals were not stopped because discharge-off "
                        "was not confirmed.",
                    ),
                )
            except (AttributeError, tk.TclError):
                pass
            return

        session = getattr(self, "_active_spectrometer_session", None)
        if session is not None:
            try:
                session.request_stop()
            except Exception as exc:
                self._log(f"-> Spectrometer abort error: {exc}")
            try:
                session.stop()
                self._log("-> Schedule live spectrometer: stopped after abort confirmation")
            except Exception as exc:
                self._log(f"-> Spectrometer abort stop error: {exc}")
            if self._active_spectrometer_session is session:
                self._active_spectrometer_session = None
                self._active_spectrometer_parameters = None
        peripheral_state = self._shared_peripheral_state()
        if peripheral_state is not None:
            spectrometer_state = peripheral_state.setdefault("spectrometer", {}).setdefault(
                "live", {}
            )
            spectrometer_state["running"] = False
            spectrometer_state["acquiring"] = False
            spectrometer_state["status"] = "Stopped"
            self._notify_peripheral_state_changed()
        shutdown_failures = []
        try:
            backend = self._ensure_positioning_backend()
            if backend is None:
                raise RuntimeError("positioning backend is unavailable")
            request_stop = getattr(backend, "request_stop", None)
            if callable(request_stop):
                request_stop()
            disable_motors = getattr(backend, "disable_motors", None)
            if not callable(disable_motors):
                raise RuntimeError("positioning backend cannot disable its motors")
            disable_motors()
            self._log("-> Positioning: M18 disable command acknowledged after abort")
        except Exception as exc:
            message = f"positioning motor shutdown failed: {exc}"
            shutdown_failures.append(message)
            self._log(f"-> SAFETY: {message}")
        if not self._stop_active_pump_channels():
            shutdown_failures.append("one or more pump stops were not confirmed")
        try:
            message = reason
            if shutdown_failures:
                message += "\n\nSAFETY SHUTDOWN INCOMPLETE:\n" + "\n".join(
                    shutdown_failures
                )
            self.after(0, lambda: messagebox.showerror("Sequence stopped", message))
        except (AttributeError, tk.TclError):
            pass

    def _stop_active_pump_channels(self):
        """Address every physical line even after a UI restart lost local state."""
        from types import SimpleNamespace

        failed = []
        for channel_id in range(1, PUMP_CHANNEL_COUNT + 1):
            chan_init = self._active_pump_channels.get(
                channel_id, SimpleNamespace(chan_id=channel_id)
            )
            if self._stop_pump_channel(chan_init):
                self._active_pump_channels.pop(channel_id, None)
            else:
                failed.append(channel_id)
        self._sync_shared_pump_state()
        state = self._shared_peripheral_state()
        if state is not None:
            channels = state.setdefault("peristaltic_pump", {}).setdefault("channels", {})
            for channel_id in range(1, PUMP_CHANNEL_COUNT + 1):
                channel = channels.setdefault(str(channel_id), {})
                channel["stop_unconfirmed"] = channel_id in failed
                channel["running"] = channel_id in failed
            self._notify_peripheral_state_changed()
        if failed:
            self._log(f"-> SAFETY: pump stop NOT confirmed on channels {failed}")
        return not failed

    def _execute_pump_stop_block(self):
        """Stop running channels for a scheduled dark reference."""
        if not confirm_operator_action(
            self,
            "Turn off the plasma discharge before stopping the pump, then press Okay to continue.",
            logger=self._log,
        ):
            self._log("-> Pump stop blocked: discharge-off confirmation not received")
            self.sequence_running = False
            return
        self._schedule_discharge_confirmed_before_measurement = False
        if not self._stop_active_pump_channels():
            self._abort_sequence("Pump stop could not be confirmed on every line")

    def _transition_pump_channels(self, block):
        """Reconcile one pump order without interrupting channels that remain active."""
        try:
            targets = _parse_pump_targets(block)
            from gelp.hardware.pumps import labmate4_controller as pump_mod
        except Exception as exc:
            self._log(f"-> Peristaltic pump order error: {exc}")
            return False

        try:
            cfg = load_config()
            requested = {}
            for channel_id, flow in targets.items():
                channel_cfg = get_pump_channel_config(cfg, channel_id)
                requested[channel_id] = pump_mod.chanInitFlowRateMode(
                    chan_id=channel_id,
                    speed_direction=channel_cfg["direction"],
                    prime_speed=1,
                    tubing_id=channel_cfg["tube_id"],
                    back_angle=channel_cfg["back_angle"],
                    flow_rate=int(flow * 1000),
                    flow_rate_unit=channel_cfg["flow_unit"],
                )

            active = self._active_pump_channels
            obsolete_ids = set(active) - set(requested)
            started_ids = []
            updated_flows = []

            def same_static_config(current, desired):
                fields = ("mode", "rate_direction", "tubing_id", "back_angle", "flow_rate_unit")
                return all(getattr(current, field) == getattr(desired, field) for field in fields)

            try:
                # Select the hydraulic route before changing flow. Schedule
                # MPV moves do not require a plasma-off dialog: the initial
                # route is selected before ignition, and supported sequences
                # do not mix sample and standard routes.
                if block.get("multiple_valve_position") not in ("", None):
                    if not self._execute_valve_block(block):
                        raise RuntimeError("multiposition valve did not reach the requested position")
                if getattr(self, "sequence_running", True) is False:
                    raise RuntimeError("sequence cancelled during MPV movement")

                with pump_mod.pump_command_lock:
                    # Start new channels first; leave retained and obsolete channels running.
                    for channel_id, desired in requested.items():
                        current = active.get(channel_id)
                        if current is None:
                            self._log(
                                f"-> pump: starting new channel {channel_id} @ "
                                f"{desired.flow_rate / 1000:g} mL/min"
                            )
                            if not pump_mod.pump_chan_configure_and_start(desired):
                                raise RuntimeError(f"unable to start channel {channel_id}")
                            active[channel_id] = desired
                            started_ids.append(channel_id)
                        elif not same_static_config(current, desired):
                            raise RuntimeError(
                                f"channel {channel_id} mechanical configuration changed while running"
                            )
                        elif current.flow_rate != desired.flow_rate:
                            old_flow = current.flow_rate
                            self._log(
                                f"-> pump: updating channel {channel_id} flow "
                                f"{old_flow / 1000:g} -> {desired.flow_rate / 1000:g} mL/min"
                            )
                            if not pump_mod.pump_chan_update_flow(desired):
                                raise RuntimeError(f"unable to update channel {channel_id} flow")
                            current.flow_rate = desired.flow_rate
                            updated_flows.append((current, old_flow))
                        else:
                            self._log(
                                f"-> pump: channel {channel_id} already active @ "
                                f"{current.flow_rate / 1000:g} mL/min; unchanged"
                            )
                    # Channels omitted from this pump order are stopped last.
                    for channel_id in obsolete_ids:
                        channel = active.get(channel_id)
                        if channel is not None and not self._stop_pump_channel(channel):
                            raise RuntimeError(f"unable to stop previous channel {channel_id}")
                        active.pop(channel_id, None)
            except Exception:
                with pump_mod.pump_command_lock:
                    for current, old_flow in reversed(updated_flows):
                        if current.chan_id not in active:
                            continue
                        new_flow = current.flow_rate
                        current.flow_rate = old_flow
                        if not pump_mod.pump_chan_update_flow(current):
                            current.flow_rate = new_flow
                    for channel_id in reversed(started_ids):
                        channel = active.get(channel_id)
                        if channel is not None and self._stop_pump_channel(channel):
                            active.pop(channel_id, None)
                raise

            self._sync_shared_pump_state()
            return True
        except Exception as exc:
            self._sync_shared_pump_state()
            self._log(f"-> Peristaltic pump transition error: {exc}")
            return False

    def _stop_pump_channel(self, chan_init):
        if chan_init is None:
            return True
        try:
            from gelp.hardware.pumps import labmate4_controller as pump_mod
            stopped = pump_mod.pump_chan_stop(chan_init)
            if stopped:
                self._log(f"-> pump: channel {chan_init.chan_id} stopped")
            return stopped
        except Exception as exc:
            self._log(f"-> Peristaltic pump stop error: {exc}")
            return False

    def _initial_prime_boundary(self, blocks):
        """First block that must wait for the full initial prime or wash."""
        if not blocks or blocks[0].get("type") != "pump":
            return None
        name = str(blocks[0].get("name") or "").casefold().split()
        if not ({"prime", "wash"} & set(name)):
            return None
        try:
            duration = float(blocks[0].get("duration_s"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(duration) or duration <= 0:
            return None
        for index, block in enumerate(blocks[1:], 1):
            setup = block.get("type") in {"positioning", "optimal_position"} or (
                block.get("type") == "measurement" and self._is_dark_reference_block(block)
                and not self._is_plasma_measurement(block))
            if not setup or any(block.get(key) not in ("", None) for key in
                                ("pump_channel", "flow_rate_ml_min", "multiple_valve_position",
                                 "individual_valves")):
                return index if index > 1 else None
        return None

    def _execute_pump_block(self, block):
        duration = block.get("duration_s")
        try:
            duration = float(duration) if duration not in ("", None) else 0.0
        except (TypeError, ValueError):
            duration = 0.0

        if duration > 0:
            waited = 0.0
            step = 0.2
            while waited < duration and self.sequence_running:
                time.sleep(step)
                waited += step
                self._progress_step(block, min(1.0, waited / duration))
        # The pump channel is intentionally NOT stopped here; it remains running
        # until a different channel is requested or Stop Sequence is pressed.

    def _execute_valve_block(self, block):
        position = block.get("multiple_valve_position")
        if position in ("", None):
            self._log("-> Valve step skipped: missing multiple_valve_position")
            return False

        app = self.winfo_toplevel()
        peripheral_state = getattr(app, "peripheral_state", None)
        if not isinstance(peripheral_state, dict):
            self._log("-> MPV error: shared peripheral state is unavailable")
            return False
        mpv_state = get_mpv_state(peripheral_state)
        if mpv_state.get("busy"):
            self._log("-> MPV error: valve is already executing another command")
            return False
        try:
            target_position = int(position)
        except (TypeError, ValueError):
            self._log(f"-> MPV error: invalid target position '{position}'")
            return False

        if (
            mpv_state.get("position_confirmed")
            and mpv_state.get("last_position") == target_position
        ):
            self._log(
                f"-> MPV: already confirmed at position {target_position}; "
                "no movement required"
            )
            return True

        mpv_state["busy"] = True
        try:
            return move_mpv_with_failure_stop(
                app, mpv_state, target_position, logger=self._log,
                cancel_requested=lambda: getattr(self, "sequence_running", True) is False,
            )
        except Exception as exc:
            self._log(f"-> MPV error: {exc}")
            return False
        finally:
            mpv_state["busy"] = False
            self._notify_peripheral_state_changed()

    def _ensure_positioning_backend(self):
        if self.positioning_backend is None:
            self._log("-> Positioning backend unavailable")
        return self.positioning_backend

    def _execute_positioning_block(self, block):
        moves = []
        for axis, column in (("X", "relative_x_mm"), ("Y", "relative_y_mm"), ("Z", "relative_z_mm")):
            value = block.get(column)
            if value in ("", None):
                continue
            try:
                delta = float(value)
                if abs(delta) > 1e-6:
                    moves.append((axis, delta))
            except (TypeError, ValueError):
                self._log(f"-> Positioning step skipped invalid {column}: {value}")

        if not moves:
            self._log("-> Positioning step skipped: no non-zero relative movement provided")
            return

        backend = self._ensure_positioning_backend()
        if backend is None:
            return

        app = self.winfo_toplevel()
        pos_state = app.peripheral_state.setdefault("positioning", {}).setdefault("axes", {})

        # Confirm homing before resetting the tracked positions.
        if not getattr(backend, "homed", False):
            self._log("-> Positioning: backend not homed; starting auto-home")
            try:
                backend.auto_home()
            except Exception as exc:
                self._log(f"-> Positioning auto-home error: {exc}")
                self.sequence_running = False
                return
            for ax in ("X", "Y", "Z"):
                pos_state[ax] = 0.0
            self._notify_peripheral_state_changed()
            self._log("-> Positioning: auto-home confirmed; all axes reset to 0.0 mm")

        # Physical limits of travel (min, max in mm) based on system specifications.
        # The negative limit switches (fin de carrera) are at 0.0.
        limits = {
            "X": (0.0, 14.0),
            "Y": (0.0, 37.0),
            "Z": (0.0, 18.0),
        }

        for axis, delta in moves:
            if not self.sequence_running:
                break
            try:
                if not getattr(backend, "simulate", True):
                    pos_state.update(checked_position(backend.read_confirmed_position()))
                current_val = float(pos_state.setdefault(axis, 0.0))
                
                if axis in limits:
                    min_lim, max_lim = limits[axis]
                    target_val = current_val + delta
                    
                    if target_val < min_lim:
                        old_delta = delta
                        delta = min_lim - current_val
                        self._log(
                            f"-> Warning: {axis} axis negative move clamped from {old_delta} to {delta} mm "
                            f"to prevent hitting the limit switch (current position: {current_val} mm, minimum: {min_lim} mm)"
                        )
                    elif target_val > max_lim:
                        old_delta = delta
                        delta = max_lim - current_val
                        self._log(
                            f"-> Warning: {axis} axis positive move clamped from {old_delta} to {delta} mm "
                            f"to prevent exceeding travel limits (current position: {current_val} mm, maximum: {max_lim} mm)"
                        )
                
                if abs(delta) > 1e-6:
                    requested_position = current_val + delta
                    actual = backend.move_relative(axis, delta)
                    if isinstance(actual, dict):
                        pos_state.update(checked_position(actual))
                    else:
                        pos_state[axis] = current_val + delta
                    self._notify_peripheral_state_changed()
                    readback_position = pos_state[axis]
                    readback_source = (
                        "Duet" if not getattr(backend, "simulate", True)
                        else "simulation"
                    )
                    correction_count = getattr(backend, "last_position_correction_count", 0)
                    correction_history = getattr(
                        backend, "last_position_correction_diagnostics", []
                    )
                    self._log(
                        f"-> Positioning confirmed: target {axis}={requested_position:.6f} mm; "
                        f"{readback_source}={readback_position:.6f} mm; "
                        f"error={readback_position - requested_position:+.6f} mm; "
                        f"relative_move={delta:g} mm; corrections={correction_count}"
                        + (f"; correction_history={correction_history}" if correction_count else "")
                    )
                else:
                    self._log(f"-> Positioning: axis {axis} move skipped (already at limit/clamped to 0.0 mm change)")
            except Exception as exc:
                self._log(f"-> Positioning error on axis {axis}: {exc}")
                self.sequence_running = False

    def _execute_optimal_position_block(self, block):
        element = str(block.get("optimal_position_element") or "").strip()
        if not element:
            self._log("-> Optimal position error: element is missing")
            return False
        try:
            from gelp.cloud.firestore.optimal_positions import (
                get_latest_optimal_position,
            )
            from gelp.ui.components import resolve_device_identity

            device_id, _ = resolve_device_identity()
            entry = get_latest_optimal_position(device_id, element)
            target = checked_position({
                axis: entry["position"][axis.lower()] for axis in ("X", "Y", "Z")
            })
            backend = self._ensure_positioning_backend()
            if backend is None:
                raise RuntimeError("positioning backend is unavailable")
            if not getattr(backend, "homed", False):
                self._log("-> Optimal position: homing XYZ before absolute movement")
                backend.auto_home()
            actual = backend.move_to(target["X"], target["Y"], target["Z"])
            if not getattr(backend, "simulate", True):
                actual = checked_position(actual or backend.read_confirmed_position())
                if any(
                    abs(actual[axis] - target[axis]) > POSITION_MAX_ERROR_MM + 1e-12
                    for axis in target
                ):
                    raise RuntimeError(
                        f"Duet position does not match optimal {element} target"
                    )
            else:
                actual = target
            state = self._shared_peripheral_state()
            if state is not None:
                state.setdefault("positioning", {}).setdefault("axes", {}).update(actual)
                self._notify_peripheral_state_changed()
            self._log(
                f"-> Optimal position {element}: X={actual['X']:.3f}, "
                f"Y={actual['Y']:.3f}, Z={actual['Z']:.3f} mm "
                f"(optimized_at_ms={entry['optimized_at_ms']})"
            )
            return True
        except Exception as exc:
            self._log(f"-> Optimal position {element or '?'} error: {exc}")
            return False

    def _chronogram_channel(self, channel_id, flow):
        from gelp.hardware.pumps import labmate4_controller as pump_mod

        cfg = get_pump_channel_config(load_config(), channel_id)
        return pump_mod.chanInitFlowRateMode(
            chan_id=channel_id,
            speed_direction=cfg["direction"],
            prime_speed=1,
            tubing_id=cfg["tube_id"],
            back_angle=cfg["back_angle"],
            flow_rate=round(float(flow) * 1000),
            flow_rate_unit=cfg["flow_unit"],
        )

    def _chronogram_valve(self, valve, state):
        if control_multiple_valves({int(valve): int(state)}, logger=self._log) is not True:
            raise RuntimeError(f"chronogram valve V{valve} command failed")
        shared = self._shared_peripheral_state()
        if shared is not None:
            shared.setdefault("single_valves", {})[str(valve)] = int(state)
            self._notify_peripheral_state_changed()

    def _chronogram_mpv(self, position):
        if not self._execute_valve_block({"multiple_valve_position": int(position)}):
            raise RuntimeError(f"chronogram MPV position {position} was not confirmed")

    def _prepare_partial_segment(self, recovery, blocks):
        from gelp.workflows.calibration_continuation import remaining_stages
        first, stages = remaining_stages(recovery.data)
        index = recovery.data["next_index"]
        block = blocks[index]
        dark_index = next(i for i in reversed(range(index)) if self._is_dark_reference_block(blocks[i]))
        wash = stages[1]
        if not confirm_operator_action(self, "Turn off the plasma discharge and check the axes travel path before the recovery wash and dark.",
                                       logger=self._log):
            raise RuntimeError("Recovery discharge-off confirmation cancelled")
        if not self.sequence_running or not self._stop_active_pump_channels():
            raise RuntimeError("Initial recovery pump stop unconfirmed")
        state = self._shared_peripheral_state()
        if state is not None:
            get_mpv_state(state)["position_confirmed"] = False
        self._apply_chronogram_stage(None, wash, block=block)
        deadline = time.monotonic() + wash["duration_s"]
        self._move_to_recovery_xyz()
        if not self.sequence_running:
            raise RuntimeError("Recovery positioning interrupted")
        recovery.archive_dark_before_segment(index)
        self._recovery_step_index = dark_index
        self._execute_block(blocks[dark_index], int(blocks[dark_index]["repetitions"]))
        if not self.sequence_running:
            raise RuntimeError("Recovery dark interrupted")
        while self.sequence_running and time.monotonic() < deadline:
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        if not self.sequence_running or not self._stop_active_pump_channels():
            raise RuntimeError("Recovery wash interrupted or pump stop unconfirmed")
        block.update({key: stages[0][key] for key in
                      ("pump_channel", "flow_rate_ml_min", "multiple_valve_position", "individual_valves")})
        block.update(chronogram_plan=stages, original_stage_offset=first)
        step = recovery.data["steps"][str(index)]
        recovery.data.setdefault("segment_starts", {})[str(step["attempts"] + 1)] = {
            "first": first, "analysis_from": first,
            "source_request_id": recovery.data["partial_calibration"]["request_id"],
        }
        recovery.save()

    def _apply_chronogram_stage(self, previous, stage, block=None):
        """Exchange L3/L4 routes while keeping L1 active whenever possible."""
        from gelp.hardware.pumps import labmate4_controller as pump_mod

        targets = _parse_pump_targets(stage)
        valves = _parse_individual_valves(stage.get("individual_valves"))
        mpv_position = int(stage["multiple_valve_position"])
        if "duration_s" in stage and previous is not None:
            if set(self._active_pump_channels) != {1, 3, 4}:
                raise RuntimeError("continuous chronogram requires L1, L3 and L4 active")
            for channel_id in (1, 4, 3):
                active = self._active_pump_channels[channel_id]
                desired = self._chronogram_channel(channel_id, targets[channel_id])
                static_fields = ("mode", "rate_direction", "tubing_id", "back_angle", "flow_rate_unit")
                if any(getattr(active, field) != getattr(desired, field) for field in static_fields):
                    raise RuntimeError(f"active L{channel_id} mechanical configuration differs")
                if active.flow_rate != desired.flow_rate:
                    if not pump_mod.pump_chan_update_flow(desired):
                        raise RuntimeError(f"chronogram could not update L{channel_id} flow")
                    active.flow_rate = desired.flow_rate
                    self._sync_shared_pump_state()
            self._chronogram_mpv(mpv_position)
            return
        if previous is None:
            self._chronogram_mpv(mpv_position)
            self._chronogram_valve(3, valves[3])
            for channel_id, flow in targets.items():
                desired = self._chronogram_channel(channel_id, flow)
                current_active = self._active_pump_channels.get(channel_id)
                if current_active is not None:
                    static_fields = (
                        "mode", "rate_direction", "tubing_id", "back_angle", "flow_rate_unit"
                    )
                    if any(
                        getattr(current_active, field) != getattr(desired, field)
                        for field in static_fields
                    ) or current_active.flow_rate != desired.flow_rate:
                        raise RuntimeError(
                            f"active L{channel_id} does not match the initial chronogram stage"
                        )
                    continue
                if not pump_mod.pump_chan_configure_and_start(desired):
                    raise RuntimeError(f"chronogram could not start L{channel_id}")
                self._active_pump_channels[channel_id] = desired
                if (
                    block is not None
                    and ("duration_s" in stage or self._is_calibration_chronogram(block))
                    and pump_mod.read_register(
                        pump_mod.register_dic[str(channel_id)]["start"]
                    ) != 1
                ):
                    raise RuntimeError(
                        f"calibration L{channel_id} start state was not confirmed"
                    )
            self._sync_shared_pump_state()
            self._log("-> Chronogram hydraulic route started after Live acquisition")
            return

        current = _parse_pump_targets(previous)
        outgoing = list(set(current) - set(targets))
        incoming = list(set(targets) - set(current))
        if len(outgoing) != 1 or len(incoming) != 1 or 1 not in current or 1 not in targets:
            raise RuntimeError("chronogram transition must exchange exactly L3 and L4")
        outgoing = outgoing[0]
        incoming = incoming[0]
        if {outgoing, incoming} != {3, 4}:
            raise RuntimeError("chronogram transition must exchange exactly L3 and L4")
        active = self._active_pump_channels.get(outgoing)
        if active is None or not self._stop_pump_channel(active):
            raise RuntimeError(f"chronogram could not stop L{outgoing}")
        self._active_pump_channels.pop(outgoing, None)
        self._sync_shared_pump_state()
        if outgoing == 3:
            self._chronogram_valve(3, 0)
        self._chronogram_mpv(mpv_position)
        if incoming == 3:
            self._chronogram_valve(3, 1)
        desired = self._chronogram_channel(incoming, targets[incoming])
        if not pump_mod.pump_chan_configure_and_start(desired):
            raise RuntimeError(f"chronogram could not start L{incoming}")
        self._active_pump_channels[incoming] = desired
        active_l1 = self._active_pump_channels.get(1)
        if active_l1 is None:
            raise RuntimeError("chronogram L1 is not active during route transition")
        if abs(active_l1.flow_rate / 1000.0 - targets[1]) > 0.000001:
            line_1 = self._chronogram_channel(1, targets[1])
            static_fields = (
                "mode", "rate_direction", "tubing_id", "back_angle", "flow_rate_unit"
            )
            if any(
                getattr(active_l1, field) != getattr(line_1, field)
                for field in static_fields
            ):
                raise RuntimeError(
                    "active L1 mechanical configuration differs from calibration"
                )
            if not pump_mod.pump_chan_update_flow(line_1):
                raise RuntimeError("chronogram could not update L1 flow")
            active_l1.flow_rate = line_1.flow_rate
        self._sync_shared_pump_state()
        self._log(
            f"-> Chronogram route exchange complete: L{outgoing} stopped, "
            f"MPV={mpv_position}, V3={valves[3]}, L{incoming} started, "
            f"L1={targets[1]:g} mL/min"
        )

    def _execute_chronogram_block(self, block, repetitions):
        try:
            plan = _parse_chronogram_plan(block.get("chronogram_plan"))
        except ValueError as exc:
            self._log(f"-> Chronogram plan error: {exc}")
            return False
        if "frames" in plan[0] and sum(stage["frames"] for stage in plan) != repetitions:
            self._log("-> Chronogram plan error: frame total does not match repetitions")
            return False
        self._active_chronogram_plan = plan
        self._chronogram_stage_index = -1
        try:
            return self._execute_measurement_block(block, repetitions)
        finally:
            self._active_chronogram_plan = None
            self._chronogram_stage_index = -1

    def _begin_schedule_ingestion(self, sequence_run_id=None):
        try:
            from gelp.cloud.bigquery.measurements import (
                DATASET_ID,
                TABLE_ID,
            )
            from gelp.ui.components import resolve_device_identity

            device_id, _raspberry_pi_id = resolve_device_identity()
            if sequence_run_id is not None:
                if parse_sequence_run_id(sequence_run_id)["device_id"] != device_id:
                    raise ValueError("Recovery belongs to another device")
            self._schedule_ingestion_context = {
                "device_id": device_id,
                "sequence_run_id": sequence_run_id or create_sequence_run_id(device_id, self._loaded_sequence_name),
                "device_configuration_ready": False,
                # Dark/reference spectra belong to the scheduled session but
                # must not make the device appear LIVE in the portal.  The
                # state changes on the first non-dark spectrum instead.
                "live_started": False,
            }
            self._log("-> Schedule BigQuery measurement context started")
            self._log(f"-> BigQuery target: {DATASET_ID}.{TABLE_ID}")
            self._log(f"-> Sequence run: {self._schedule_ingestion_context['sequence_run_id']}")
            return True
        except Exception as exc:
            self._schedule_ingestion_context = None
            self._log(f"-> Schedule ingestion initialization error: {exc}")
            return False

    def _upload_schedule_measurements(self, measurements, active=True, status="active"):
        context = getattr(self, "_schedule_ingestion_context", None)
        if measurements and not (
            context and context.get("device_configuration_ready")
        ):
            self._log(
                "-> Schedule ingestion skipped: Firestore device configuration "
                "has not been persisted"
            )
            return False
        if context is None:
            self._log("-> Schedule ingestion skipped: cloud session is unavailable")
            return False
        from gelp.cloud.bigquery.measurements import write_measurements
        from gelp.cloud.bigquery.row_attempts import mark_rejected, mark_submitted

        recovery = getattr(self, '_schedule_recovery', None)
        before_insert = rejected_rows = responded_rows = None
        if recovery is not None:
            attempts = recovery.data.setdefault('cloud_repair_attempts', {})
            # A previous send may have succeeded despite a timeout. Do not send
            # any of that capture again until reconciliation has inspected it.
            measurements = [m for m in measurements
                            if m.get('measurement_id') not in attempts]
            if not measurements:
                return False

            def before_insert(row_ids):
                mark_submitted(attempts, row_ids)
                recovery.save()

            def rejected_rows(row_ids):
                mark_rejected(attempts, row_ids)
                recovery.save()

            try:
                is_calibration = parse_sequence_run_id(context.get('sequence_run_id'))['sequence_name'] == 'CALIBRATION_CHRONOGRAM'
            except ValueError:
                is_calibration = False
            if is_calibration:
                confirmed = recovery.data.setdefault('cloud_confirmed_attempts', {})
                def responded_rows(row_ids):
                    mark_submitted(confirmed, row_ids)
                    recovery.save()

        options = {'logger': self._log}
        if before_insert is not None:
            options.update(before_insert=before_insert, rejected_rows=rejected_rows)
        if responded_rows is not None:
            options['responded_rows'] = responded_rows
        uploaded = write_measurements(
            measurements,
            context.get("device_configuration_id"), **options
        )
        tracker = getattr(self, '_progress_tracker', None)
        if uploaded and measurements and tracker is not None:
            tracker.upload(context.get('sequence_run_id'), len(measurements))
        elif not uploaded and measurements and tracker is not None:
            tracker.failed_upload(context.get('sequence_run_id'))
        return uploaded

    @staticmethod
    def _is_dark_reference_block(block):
        """Identify a scheduled dark/reference acquisition by its role/name."""
        explicit_role = str(block.get("measurement_role") or "").strip().casefold()
        if explicit_role:
            return explicit_role in {
                "dark",
                "dark-reference",
                "dark_reference",
                "referencia-oscura",
                "referencia_oscura",
            }

        block_name = str(block.get("name") or "").casefold()
        return any(token in block_name for token in ("dark", "oscura", "oscuro"))

    def _schedule_cloud_live_started(self):
        context = getattr(self, "_schedule_ingestion_context", None)
        return bool(context and context.get("live_started"))

    def _start_schedule_cloud_live(self, measurements):
        """Publish the first non-dark spectra and transition the device LIVE."""
        context = getattr(self, "_schedule_ingestion_context", None)
        if context is None or not measurements:
            return False
        if context.get("live_started"):
            return True
        background = getattr(self, '_background_uploads', None)
        if background is not None:
            self._log('-> BigQuery (simulated): queueing the first spectrum')
            background.submit(measurements, context.get('device_configuration_id'))
            context['live_started'] = True
            self._log('-> First spectrum queued for background BigQuery upload')
            return True
        self._log('-> BigQuery (simulated): uploading the first spectrum')
        if not self._upload_schedule_measurements(
            measurements,
            active=True,
            status="active",
        ):
            return False
        context["live_started"] = True
        self._log(
            "-> Schedule cloud live started with the first non-dark spectrum"
        )
        return True

    def _close_schedule_spectrometer(self):
        session = getattr(self, "_active_spectrometer_session", None)
        stopped = True
        if session is not None:
            try:
                session.stop()
                self._log("-> Schedule live spectrometer: closed at sequence end")
            except Exception as exc:
                stopped = False
                self._log(f"-> Schedule live spectrometer close error: {exc}")
            finally:
                if stopped:
                    self._active_spectrometer_session = None
                    self._active_spectrometer_parameters = None
                peripheral_state = self._shared_peripheral_state()
                if peripheral_state is not None:
                    live_state = peripheral_state.setdefault("spectrometer", {}).setdefault(
                        "live", {}
                    )
                    live_state["running"] = not stopped
                    live_state["acquiring"] = not stopped
                    live_state["status"] = "Stopped" if stopped else "Stop unconfirmed"
                    self._notify_peripheral_state_changed()
        return stopped

    def _finish_schedule_ingestion(self, status):
        if self._close_schedule_spectrometer():
            self._release_spectrometer_reservation()

        status_text = {
            "completed": "Sequence completed — showing last spectrum",
            "failed": "Sequence failed — showing last spectrum",
            "stopped": "Sequence stopped — showing last spectrum",
        }.get(status, f"Sequence {status} — showing last spectrum")
        self._set_schedule_spectrum_status(status_text)

        if getattr(self, "_schedule_ingestion_context", None) is None:
            return
        try:
            self._upload_schedule_measurements(
                [],
                active=False,
                status=status,
            )
        finally:
            self._schedule_ingestion_context = None

    def _spectrometer_output_directory(self):
        cfg = load_config()
        return cfg.get("Spectrometer", {}).get("output_directory") or None

    def _queue_schedule_spectrum_plot(self, frame, dark_correction, status):
        """Coalesce worker frames and draw only the latest one on Tk's thread."""
        viewer = getattr(self, "schedule_spectrum", None)
        if viewer is None:
            return
        self._schedule_plot_pending = (frame, bool(dark_correction), status)
        if getattr(self, "_schedule_plot_job_pending", False):
            return
        self._schedule_plot_job_pending = True

        def render_latest():
            self._schedule_plot_job_pending = False
            pending = self._schedule_plot_pending
            self._schedule_plot_pending = None
            if pending is None:
                return
            current_frame, corrected, current_status = pending
            try:
                viewer.display_frame(current_frame, dark_correction=corrected)
                status_variable = getattr(self, "schedule_spectrum_status", None)
                if status_variable is not None:
                    status_variable.set(current_status)
            except Exception as exc:
                self._log(f"-> Schedule spectrum plot error: {exc}")

        try:
            self.after(0, render_latest)
        except Exception as exc:
            self._schedule_plot_job_pending = False
            self._schedule_plot_pending = None
            self._log(f"-> Schedule spectrum plot error: {exc}")

    def _set_schedule_spectrum_status(self, status):
        status_variable = getattr(self, "schedule_spectrum_status", None)
        if status_variable is None:
            return
        try:
            self.after(0, status_variable.set, status)
        except Exception as exc:
            self._log(f"-> Schedule spectrum status error: {exc}")

    def _execute_measurement_block(self, block, repetitions):
        wavelength = block.get("spectrometer")
        if wavelength in ("", None):
            self._log("-> Measurement step skipped: missing spectrometer band")
            return False

        def _num(value, default):
            try:
                return float(value) if value not in ("", None) else default
            except (TypeError, ValueError):
                return default

        def _boolean(value, default=False):
            if value in ("", None):
                return default
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in ("0", "false", "no", "off"):
                    return False
                if normalized in ("1", "true", "yes", "on"):
                    return True
            return bool(value)

        integration_time = int(_num(block.get("integration_time_ms"), 50))
        scans_avg = int(_num(block.get("scans_avg"), 1))
        smooth = int(_num(block.get("smooth"), 0))
        xtiming = int(_num(block.get("xtiming"), 3))
        requested_dark_correction = _boolean(
            block.get("dark_correction"), False
        )
        is_dark_reference = self._is_dark_reference_block(block)
        duration = max(0.0, _num(block.get("duration_s"), 0.0))
        output_directory = self._spectrometer_output_directory()
        chronogram_plan = getattr(self, "_active_chronogram_plan", None)
        is_chronogram = bool(chronogram_plan)
        timed_chronogram = bool(is_chronogram and "duration_s" in chronogram_plan[0])
        timed_runner = None
        chronogram_boundaries = []
        if is_chronogram and not timed_chronogram:
            total = 0
            for stage in chronogram_plan:
                total += stage["frames"]
                chronogram_boundaries.append(total)

        dark_reference_key = (
            str(wavelength),
            integration_time,
            smooth,
            xtiming,
        )
        dark_correction = requested_dark_correction
        schedule_darks = getattr(self, "_schedule_dark_references", {})
        if is_dark_reference:
            if requested_dark_correction:
                self._log(
                    "-> Warning: a Dark reference block must be captured raw; "
                    "dark correction was forced to 0"
                )
            dark_correction = False
        elif requested_dark_correction and schedule_darks:
            if dark_reference_key not in schedule_darks:
                available = ", ".join(
                    f"{band}, {inttime} ms, smooth {dark_smooth}, xTiming {dark_xtiming}"
                    for band, inttime, dark_smooth, dark_xtiming in schedule_darks
                )
                self._log(
                    "-> Warning: dark correction skipped because the measurement "
                    f"parameters ({wavelength}, {integration_time} ms, smooth {smooth}, "
                    f"xTiming {xtiming}) do not match the Schedule dark reference(s): "
                    f"{available}. Continuing with raw intensity"
                )
                dark_correction = False

        try:
            from gelp.cloud.bigquery.measurements import frame_to_measurement
            from gelp.cloud.firestore.device_configuration import (
                build_configuration_from_state,
                ensure_device_configuration_with_retry,
            )
            from gelp.hardware.spectrometers.backend import (
                LIVE_FRAME_PREFIX,
                LIVE_STATUS_PREFIX,
                LiveSpectrometerSession,
                save_dark_reference_frame,
                save_live_spectrum_frame,
            )
        except Exception as exc:
            self._log(f"-> Spectrometer live pipeline import error: {exc}")
            return False

        app = self.winfo_toplevel()
        peripheral_state = getattr(app, "peripheral_state", {})
        live_state = peripheral_state.setdefault("spectrometer", {}).setdefault(
            "live", {}
        )
        session_parameters = {
            "wavelength": str(wavelength),
            "integration_time": integration_time,
            "scans_avg": scans_avg,
            "smooth": smooth,
            "xtiming": xtiming,
            "rate_hz": 2,
            "dark_correction": dark_correction,
            "dark_only": is_dark_reference,
        }
        recovery = getattr(self, "_schedule_recovery", None)
        dark_settings = {
            "wavelength": str(wavelength), "inttime": integration_time,
            "scansavg": scans_avg, "smooth": smooth, "xtiming": xtiming,
        }
        if recovery is not None and dark_correction:
            try:
                if recovery.data.get('cloud_resume_plan') is not None:
                    from gelp.hardware.spectrometers.stellar_spectrometer import (
                        dark_reference_path,
                    )
                    original = dark_reference_path(dark_settings, recovery.dark_directory)
                    if original.name not in recovery.data.get('darks', {}):
                        raise ValueError('Original sequence dark reference is unavailable')
                recovery.preserve_dark(dark_settings)
                session_parameters["dark_directory"] = str(recovery.dark_directory.resolve())
            except Exception as exc:
                self._log(f"-> Sequence dark could not be preserved or verified: {exc}")
                return False
        session = getattr(self, "_active_spectrometer_session", None)
        reusable_session = bool(
            session is not None
            and session.is_running()
            and getattr(self, "_active_spectrometer_parameters", None)
            == session_parameters
        )
        if live_state.get("running") and session is None:
            self._log("-> Measurement error: spectrometer live session is already running")
            return False

        if session is not None and not reusable_session:
            self._log("-> Schedule live spectrometer: configuration changed; restarting")
            try:
                session.stop()
            except Exception as exc:
                self._log(f"-> Schedule live spectrometer restart error: {exc}")
                return False
            self._active_spectrometer_session = None
            self._active_spectrometer_parameters = None
            session = None

        live_state.update(
            {
                "band": str(wavelength),
                "integration_time": integration_time,
                "scans_avg": scans_avg,
                "smooth": smooth,
                "xtiming": xtiming,
                "dark_correction": dark_correction,
                "running": True,
                "acquiring": True,
                "status": "Schedule live starting",
            }
        )
        self._notify_peripheral_state_changed()

        if session is None:
            session = LiveSpectrometerSession()
            self._active_spectrometer_session = session
            self._active_spectrometer_parameters = dict(session_parameters)
        started_at = time.monotonic()
        last_progress = started_at
        measurement_timeout = max(
            20.0,
            2 * integration_time * (max(1, scans_avg) + 1) / 1000.0 + 15.0,
        )
        completed = 0
        timed_stage_counts = [0] * len(chronogram_plan) if timed_chronogram else []
        configuration_recorded = False
        configuration_ready = False
        cloud_measurements = []
        latest_dark_frame = None
        ready = reusable_session
        correction_applied = (
            bool(getattr(session, "dark_correction_applied", dark_correction))
            if reusable_session
            else dark_correction
        )
        correction_text = "on" if dark_correction else "off"
        self._log(
            f"-> Schedule live spectrometer {wavelength}: start "
            f"(integration={integration_time} ms, scans={scans_avg}, "
            f"smooth={smooth}, xtiming={xtiming}, "
            f"dark correction={correction_text}, repetitions={repetitions}, "
            f"minimum duration={duration:g} s)"
        )

        acquisition_success = False
        ingestion_context = getattr(self, "_schedule_ingestion_context", None)
        if ingestion_context is not None:
            ingestion_context["device_configuration_ready"] = False
            ingestion_context.pop("device_configuration_id", None)

        def persist_measurement_configuration():
            nonlocal configuration_recorded, configuration_ready, timed_runner, last_progress
            if configuration_recorded:
                return configuration_ready
            configuration_recorded = True
            try:
                context = getattr(self, "_schedule_ingestion_context", None) or {}
                device_id = context.get("device_id")
                if not device_id:
                    from gelp.ui.components import resolve_device_identity

                    device_id, _ = resolve_device_identity()
                active_flows = {
                    channel_id: channel.flow_rate / 1000.0
                    for channel_id, channel in self._active_pump_channels.items()
                }
                expected_flows = (
                    _parse_pump_targets(chronogram_plan[0])
                    if is_chronogram else _parse_pump_targets(block)
                )
                if not is_chronogram and expected_flows is not None and (
                    set(active_flows) != set(expected_flows)
                    or any(
                        abs(active_flows[channel] - flow) > 0.000001
                        for channel, flow in expected_flows.items()
                    )
                ):
                    raise RuntimeError(
                        "active pump channels do not match the measurement block"
                    )
                self._validate_measurement_mpv(
                    block, is_chronogram, peripheral_state
                )
                measurement_metadata = None
                if is_chronogram:
                    measurement_metadata = build_chronogram_metadata(
                        block, (_parse_chronogram_plan(recovery.data["blocks"][self._recovery_step_index]["chronogram_plan"])
                                if "original_stage_offset" in block else chronogram_plan), load_config()
                    )
                configuration = build_configuration_from_state(
                    device_id=device_id,
                    sequence_run_id=context.get("sequence_run_id"),
                    peripheral_state=peripheral_state,
                    active_pump_flows=(expected_flows if is_chronogram else active_flows),
                    integration_time=integration_time,
                    scans_avg=scans_avg,
                    smooth=smooth,
                    xtiming=xtiming,
                    dark_correction=dark_correction,
                    wavelength=str(wavelength),
                    repetitions=repetitions,
                    multiple_valve_position=(
                        block.get("multiple_valve_position")
                        if is_chronogram else None
                    ),
                    metadata=measurement_metadata,
                )
                self._log("-> Firestore (simulated): checking device configuration")
                document_id, created = ensure_device_configuration_with_retry(
                    configuration,
                    logger=self._log,
                )
                if timed_chronogram:
                    from gelp.workflows.timed_chronogram import TimedChronogram

                    def apply_timed_stage(previous, stage):
                        self._apply_chronogram_stage(previous, stage, block=block)
                        self._chronogram_stage_index += 1
                        self._log(
                            f"-> Chronogram stage {self._chronogram_stage_index + 1}/"
                            f"{len(chronogram_plan)}: {stage.get('role', 'measurement')}, "
                            f"MPV={stage['multiple_valve_position']}, "
                            f"duration={stage['duration_s']:g} s"
                        )

                    timed_runner = TimedChronogram(
                        chronogram_plan,
                        apply_timed_stage,
                        lambda: self.sequence_running,
                    )
                    self._timed_chronogram_runner = timed_runner
                    timed_runner.start()
                    while self.sequence_running and not timed_runner.windows and not timed_runner.finished.wait(0.05):
                        pass
                    if timed_runner.error:
                        raise RuntimeError(f"Chronogram setup failed: {timed_runner.error}")
                    if not timed_runner.windows:
                        raise RuntimeError("Chronogram setup interrupted")
                    session.begin_measurement()
                    last_progress = time.monotonic()
                else:
                    session.begin_measurement(frame_limit=repetitions)
                if is_chronogram and not timed_chronogram and self._chronogram_stage_index < 0:
                    self._apply_chronogram_stage(
                        None, chronogram_plan[0], block=block
                    )
                    self._chronogram_stage_index = 0
                configuration_ready = True
                live_state["device_configuration_id"] = document_id
                if ingestion_context is not None:
                    ingestion_context["device_configuration_ready"] = True
                    ingestion_context["device_configuration_id"] = document_id
                action = "created" if created else "reused"
                self._log(
                    f"-> Firestore device configuration {action}: {document_id}"
                )
            except Exception as exc:
                self._log(
                    "-> Measurement configuration could not be verified or saved; "
                    f"BigQuery ingestion remains blocked: {exc}"
                )
            return configuration_ready

        worker_errors = []

        def wait_for_retry(delay):
            deadline = time.monotonic() + max(0.0, delay)
            while self.sequence_running and time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
            return self.sequence_running

        def reconnect_usb(failure):
            nonlocal session, ready, correction_applied, last_progress

            if timed_chronogram:
                raise RuntimeError("Spectrometer disconnected during timed chronogram; restart the block")

            reconnect_deadline = time.monotonic() + SCHEDULE_USB_RECONNECT_TIMEOUT
            self._log(
                "-> Schedule spectrometer USB disconnected; keeping peripherals active "
                f"while reconnecting for up to {SCHEDULE_USB_RECONNECT_TIMEOUT:g}s: "
                f"{failure}"
            )
            live_state["running"] = True
            live_state["acquiring"] = False
            live_state["status"] = "Reconnecting spectrometer USB"
            self._set_schedule_spectrum_status(
                f"{wavelength} nm — reconnecting spectrometer USB"
            )
            self._notify_peripheral_state_changed()

            failed_session = session
            try:
                failed_session.stop()
            except Exception as exc:
                self._log(f"-> Schedule USB reconnect cleanup error: {exc}")
            if self._active_spectrometer_session is failed_session:
                self._active_spectrometer_session = None
                self._active_spectrometer_parameters = None

            attempt = 0
            last_error = str(failure)
            ready = False
            while self.sequence_running and time.monotonic() < reconnect_deadline:
                attempt += 1
                remaining_time = max(0.0, reconnect_deadline - time.monotonic())
                self._log(
                    f"-> Schedule USB reconnect attempt {attempt} "
                    f"({remaining_time:.1f}s remaining)"
                )
                candidate = LiveSpectrometerSession()
                session = candidate
                self._active_spectrometer_session = candidate
                self._active_spectrometer_parameters = dict(session_parameters)
                candidate_errors = []
                candidate_ready = False
                try:
                    candidate.start(**session_parameters)
                    while self.sequence_running and time.monotonic() < reconnect_deadline:
                        message = candidate.next_message(timeout=0.2)
                        if message is None:
                            if not candidate.is_running():
                                details = "\n".join(candidate_errors[-12:])
                                raise RuntimeError(
                                    details or "reconnected worker stopped before becoming ready"
                                )
                            continue

                        source, line = message
                        if source == "stderr" and line:
                            candidate_errors.append(line)
                            self._log(f"-> Schedule live spectrometer: {line}")
                            continue
                        if source != "stdout" or not line.startswith(LIVE_STATUS_PREFIX):
                            continue

                        status = json.loads(line[len(LIVE_STATUS_PREFIX):])
                        if not status.get("ok"):
                            raise RuntimeError(
                                status.get("error", "reconnected worker was not ready")
                            )

                        correction_applied = bool(
                            status.get("dark_correction", dark_correction)
                        )
                        candidate.dark_correction_applied = correction_applied
                        remaining_frames = max(1, repetitions - completed)
                        if configuration_ready:
                            candidate.begin_measurement(frame_limit=remaining_frames)
                        elif not persist_measurement_configuration():
                            raise RuntimeError(
                                "measurement restart blocked because Firestore "
                                "configuration could not be persisted"
                            )
                        last_progress = time.monotonic()
                        ready = True
                        candidate_ready = True
                        worker_errors.clear()
                        live_state["running"] = True
                        live_state["acquiring"] = True
                        live_state["status"] = "Schedule live reconnected"
                        live_state["dark_correction"] = correction_applied
                        self._notify_peripheral_state_changed()
                        self._log(
                            "-> Schedule spectrometer USB reconnected; resuming with "
                            f"{remaining_frames} spectrum(s) remaining"
                        )
                        return True
                except Exception as exc:
                    last_error = str(exc)
                    self._log(
                        f"-> Schedule USB reconnect attempt {attempt} failed: {exc}"
                    )
                finally:
                    if not candidate_ready or session is not candidate:
                        try:
                            candidate.stop()
                        except Exception:
                            pass
                        if self._active_spectrometer_session is candidate:
                            self._active_spectrometer_session = None
                            self._active_spectrometer_parameters = None

                remaining_time = reconnect_deadline - time.monotonic()
                if remaining_time > 0 and not wait_for_retry(
                    min(SCHEDULE_USB_RECONNECT_INTERVAL, remaining_time)
                ):
                    break

            if not self.sequence_running:
                self._log("-> Schedule USB reconnect cancelled by Stop Sequence")
                return False
            raise TimeoutError(
                "spectrometer USB reconnection timed out after "
                f"{SCHEDULE_USB_RECONNECT_TIMEOUT:g}s; last error: {last_error}"
            )

        try:
            if reusable_session:
                self._log(
                    f"-> Schedule live spectrometer {wavelength}: resuming paused session"
                )
                if not persist_measurement_configuration():
                    raise RuntimeError(
                        "measurement start blocked because Firestore "
                        "configuration could not be persisted"
                    )
            else:
                session.start(**session_parameters)

            while self.sequence_running and (timed_chronogram or completed < repetitions
                                             or time.monotonic() - started_at < duration):
                if timed_runner is not None and timed_runner.finished.is_set():
                    if timed_runner.error:
                        raise RuntimeError(f"Timed chronogram failed: {timed_runner.error}")
                message = session.next_message(timeout=0.2)
                if message is None:
                    if timed_runner is not None and timed_runner.finished.is_set():
                        break
                    if not session.is_running():
                        failure = "\n".join(worker_errors[-12:]) or (
                            "live worker stopped before completing the measurement block"
                        )
                        if _is_spectrometer_usb_disconnect(failure):
                            if reconnect_usb(failure):
                                continue
                            break
                        raise RuntimeError(failure)
                    if (timed_chronogram or completed < repetitions) and time.monotonic() - last_progress > measurement_timeout:
                        raise TimeoutError(
                            "live worker produced no spectrum within the expected time"
                        )
                    continue

                source, line = message
                if source == "stderr" and line:
                    worker_errors.append(line)
                    self._log(f"-> Schedule live spectrometer: {line}")
                    continue
                if source != "stdout":
                    continue

                if line.startswith(LIVE_STATUS_PREFIX):
                    status = json.loads(line[len(LIVE_STATUS_PREFIX):])
                    if not status.get("ok"):
                        failure = status.get("error", "unknown live worker error")
                        if _is_spectrometer_usb_disconnect(failure):
                            if reconnect_usb(failure):
                                continue
                            break
                        raise RuntimeError(failure)
                    if not ready:
                        ready = True
                        correction_applied = bool(
                            status.get("dark_correction", dark_correction)
                        )
                        session.dark_correction_applied = correction_applied
                        if dark_correction and not correction_applied:
                            self._log(
                                "-> Warning: no compatible dark reference was found; "
                                "this measurement block will continue with raw intensity"
                            )
                        live_state["status"] = "Schedule live"
                        live_state["dark_correction"] = correction_applied
                        last_progress = time.monotonic()
                        if not persist_measurement_configuration():
                            raise RuntimeError(
                                "measurement start blocked because Firestore "
                                "configuration could not be persisted"
                            )
                        self._log(
                            f"-> Schedule live spectrometer {wavelength}: ready"
                        )
                    continue

                if not line.startswith(LIVE_FRAME_PREFIX):
                    continue
                frame = json.loads(line[len(LIVE_FRAME_PREFIX):])
                last_progress = time.monotonic()
                stage_index = None
                if timed_chronogram:
                    stage_index = timed_runner.classify(
                        frame.get("acquisition_started_monotonic"),
                        frame.get("acquisition_finished_monotonic"),
                    )
                    if stage_index is None:
                        continue
                    timed_stage_counts[stage_index] += 1
                if not timed_chronogram and completed >= repetitions:
                    continue

                completed += 1
                measurement = None
                if is_dark_reference:
                    latest_dark_frame = frame
                if not is_dark_reference and configuration_ready:
                    measurement = frame_to_measurement(frame)
                path = save_live_spectrum_frame(
                    frame,
                    wavelength=str(wavelength),
                    output_directory=output_directory,
                    repetition=completed,
                )
                progress = str(completed) if timed_chronogram else f"{completed}/{repetitions}"
                self._log(f"-> Schedule spectrum {progress} saved: {path}")
                if recovery is not None:
                    point_count = point_digest = None
                    if measurement is not None:
                        try:
                            from gelp.cloud.bigquery.sequence_reconciliation import (
                                read_spectrum,
                                spectrum_digest,
                            )
                            point_count, point_digest = spectrum_digest(read_spectrum(path))
                        except Exception as exc:
                            self._log(f"-> Spectrum verification metadata unavailable: {exc}")
                            if getattr(self, '_background_uploads', None) is not None:
                                raise RuntimeError('Local spectrum verification failed; background upload blocked') from exc
                    recovery.spectrum_saved(
                        self._recovery_step_index,
                        configuration_id=(live_state.get("device_configuration_id")
                                          if measurement is not None else None),
                        timestamp=(measurement.get("captured_at")
                                   if measurement is not None else None),
                        measurement_id=(measurement.get("measurement_id")
                                        if measurement is not None else None),
                        path=path if measurement is not None else None,
                        point_count=point_count, point_digest=point_digest,
                        frame_index=completed if is_chronogram and measurement is not None else None,
                        **({"stage_index": stage_index + block.get("original_stage_offset", 0)} if timed_chronogram else {}),
                    )
                if measurement is not None:
                    cloud_measurements.append(measurement)
                    tracker = getattr(self, '_progress_tracker', None)
                    if tracker is not None:
                        tracker.capture((getattr(self, '_schedule_ingestion_context', None) or {}).get('sequence_run_id'))
                if timed_chronogram:
                    with timed_runner.lock:
                        windows = list(timed_runner.windows)
                    elapsed = sum(max(0.0, min(time.monotonic(), end) - start) for _, start, end in windows)
                    total_duration = sum(stage['duration_s'] for stage in chronogram_plan)
                    self._progress_step(block, min(1.0, elapsed / total_duration), f'{completed} spectra')
                else:
                    self._progress_step(block, min(1.0, completed / repetitions), f'{completed}/{repetitions} spectra')
                self._queue_schedule_spectrum_plot(
                    frame,
                    dark_correction=correction_applied,
                    status=(
                        f"{wavelength} nm — spectrum {progress}"
                        + (" — dark corrected" if correction_applied else " — raw")
                    ),
                )

                if (
                    is_chronogram and not timed_chronogram
                    and completed in chronogram_boundaries[:-1]
                ):
                    next_index = self._chronogram_stage_index + 1
                    self._apply_chronogram_stage(
                        chronogram_plan[self._chronogram_stage_index],
                        chronogram_plan[next_index],
                    )
                    self._chronogram_stage_index = next_index
                    self._log(
                        f"-> Chronogram boundary after spectrum {completed}/{repetitions}"
                    )

                # Start the cloud LIVE lifecycle as soon as the first real
                # sample spectrum exists. This is the earliest valid point for
                # a direct BigQuery insert and the device live transition.
                if (
                    not is_dark_reference
                    and not self._schedule_cloud_live_started()
                    and self._start_schedule_cloud_live(cloud_measurements)
                ):
                    cloud_measurements.clear()

            if not self.sequence_running:
                self._log("-> Schedule live measurement interrupted")
            else:
                if completed == repetitions and is_dark_reference:
                    if latest_dark_frame is None:
                        raise RuntimeError(
                            "dark reference block completed without a spectrum"
                        )
                    dark_path = save_dark_reference_frame(
                        latest_dark_frame,
                        wavelength=str(wavelength),
                        integration_time=integration_time,
                        smooth=smooth,
                        xtiming=xtiming,
                    )
                    if recovery is not None:
                        recovery.preserve_dark(dark_settings, source=dark_path)
                    if not isinstance(schedule_darks, dict):
                        schedule_darks = {}
                    schedule_darks[dark_reference_key] = dark_path
                    self._schedule_dark_references = schedule_darks
                    self._log(
                        "-> Schedule dark reference updated: "
                        f"{dark_path} ({wavelength}, {integration_time} ms, "
                        f"smooth {smooth}, xTiming {xtiming})"
                    )
                acquisition_success = (timed_runner is not None and timed_runner.finished.is_set()
                                       and timed_runner.error is None and all(timed_stage_counts)
                                       if timed_chronogram else completed == repetitions)
                if timed_chronogram and not acquisition_success:
                    raise RuntimeError("Timed chronogram has an incomplete stage")
                if timed_chronogram and recovery is not None:
                    step = recovery.data["steps"][str(self._recovery_step_index)]
                    if recovery.data.get("segment_starts"):
                        from collections import Counter

                        from gelp.workflows.calibration_continuation import (
                            accepted_segment_frames,
                        )
                        frames = accepted_segment_frames(step, recovery.data["segment_starts"])
                        counts = Counter(item["stage_index"] for item in frames)
                        timed_stage_counts = [counts[i] for i in range(len(chronogram_plan) +
                                               block.get("original_stage_offset", 0))]
                        if not all(timed_stage_counts):
                            raise RuntimeError("Recovered calibration lacks a complete stage")
                    step["timed_stage_counts"] = timed_stage_counts
                    recovery.save()
        except Exception as exc:
            acquisition_success = False
            self._log(f"-> Schedule live measurement error: {exc}")
            if "resource busy" in str(exc).lower() or "errno 16" in str(exc).lower():
                self._log("-> Spectrometer USB is busy; close the other application using it and retry Schedule")
            self._set_schedule_spectrum_status(
                f"{wavelength} nm — measurement error; showing last spectrum"
            )
        finally:
            if timed_runner is not None:
                timed_runner.stop()
                self._timed_chronogram_runner = None
            keep_paused = acquisition_success and self.sequence_running
            if keep_paused:
                self._log(f"-> Schedule live spectrometer {wavelength}: pausing")
                try:
                    self._log(
                        f"-> Schedule pause acknowledgement timeout: {measurement_timeout:g}s"
                    )
                    discarded = session.pause_measurement(timeout=measurement_timeout)
                    discarded_frames = sum(
                        1
                        for source, line in discarded
                        if source == "stdout" and line.startswith(LIVE_FRAME_PREFIX)
                    )
                    if discarded_frames:
                        self._log(
                            "-> Schedule live spectrometer: discarded "
                            f"{discarded_frames} in-flight frame(s) while pausing"
                        )
                    # The Schedule still owns the open hardware worker while it
                    # is paused, so keep `running` true to prevent Manual/Sample
                    # controls from opening the same spectrometer concurrently.
                    live_state["running"] = True
                    live_state["acquiring"] = False
                    live_state["status"] = "Schedule live paused"
                    self._set_schedule_spectrum_status(
                        f"{wavelength} nm — paused; showing last spectrum"
                    )
                    self._log(f"-> Schedule live spectrometer {wavelength}: paused")
                except Exception as exc:
                    acquisition_success = False
                    keep_paused = False
                    self._log(f"-> Schedule live spectrometer pause error: {exc}")

            failure_pending_abort = not acquisition_success and self.sequence_running
            if failure_pending_abort:
                self._log(
                    "-> Schedule live spectrometer shutdown deferred until "
                    "discharge-off confirmation"
                )
                live_state["acquiring"] = False
                live_state["status"] = "Measurement error; waiting for discharge off"
            elif not keep_paused:
                self._log(f"-> Schedule live spectrometer {wavelength}: stopping")
                try:
                    session.stop()
                except Exception as exc:
                    self._log(f"-> Schedule live spectrometer stop error: {exc}")
                if self._active_spectrometer_session is session:
                    self._active_spectrometer_session = None
                    self._active_spectrometer_parameters = None
                live_state["running"] = False
                live_state["acquiring"] = False
                live_state["status"] = "Stopped"
                self._log(f"-> Schedule live spectrometer {wavelength}: stopped")
            self._notify_peripheral_state_changed()

        if cloud_measurements:
            background = getattr(self, '_background_uploads', None)
            if background is not None:
                context = getattr(self, '_schedule_ingestion_context', None) or {}
                background.submit(cloud_measurements, context.get('device_configuration_id'))
                self._log('-> Spectra queued for background BigQuery upload')
                return acquisition_success
            if (acquisition_success and self.sequence_running
                    and getattr(self, "_defer_final_calibration_upload", False)):
                self._deferred_calibration_measurements = cloud_measurements
                self._log("-> Final calibration spectra queued for upload after shutdown")
                return acquisition_success
            if acquisition_success and self.sequence_running:
                if not is_dark_reference and not self._schedule_cloud_live_started():
                    if not self._start_schedule_cloud_live(cloud_measurements):
                        self._log(
                            "-> Schedule ingestion failed; local CSV files were preserved"
                        )
                else:
                    upload_active = self._schedule_cloud_live_started()
                    upload_status = "active" if upload_active else "preparing"
                    if not self._upload_schedule_measurements(
                        cloud_measurements,
                        active=upload_active,
                        status=upload_status,
                    ):
                        self._log(
                            "-> Schedule ingestion failed; local CSV files were preserved"
                        )
                    elif upload_status == "preparing":
                        self._log(
                            "-> Schedule dark/reference spectra uploaded; "
                            "cloud live remains idle"
                        )
            elif not self._upload_schedule_measurements(
                cloud_measurements,
                active=False,
                status="failed",
            ):
                self._log(
                    "-> Schedule ingestion failed; local CSV files were preserved"
                )
        return acquisition_success

    def show_library_details(self, _event=None):
        selection = self.library_list.curselection()
        if selection:
            self.show_details(self.available_blocks[selection[0]])

    def show_sequence_details(self, _event=None):
        index = self.selected_sequence_index()
        if index is not None:
            self.show_details(self.sequence_blocks[index])

    def show_details(self, block):
        self.details_text.configure(state="normal")
        self.details_text.delete("1.0", "end")
        if block:
            lines = [
                f"{column}: {_format_schedule_value(block.get(column))}"
                for column in SCHEDULE_BLOCK_COLUMNS
                if block.get(column) not in ("", None)
            ]
            self.details_text.insert("end", "\n".join(lines))
        self.details_text.configure(state="disabled")

    def _start_library_drag(self, event):
        index = self.library_list.nearest(event.y)
        if 0 <= index < len(self.available_blocks):
            self.drag_source = "library"
            self.drag_index = index

    def _start_sequence_drag(self, event):
        self.drag_source = None
        self.drag_index = None
        if event.state & 0x0005 or len(self.sequence_list.curselection()) > 1:
            return
        index = self.sequence_list.nearest(event.y)
        if 0 <= index < len(self.sequence_blocks):
            self.drag_source = "sequence"
            self.drag_index = index

    def _finish_sequence_drag(self, event):
        if self.drag_source == "library":
            self._finish_page_drag(event)
            return
        if self.drag_source == "sequence" and self.drag_index is not None:
            target = self.sequence_list.nearest(event.y)
            target = max(0, min(target, len(self.sequence_blocks) - 1))
            if target != self.drag_index:
                block = self.sequence_blocks.pop(self.drag_index)
                self.sequence_blocks.insert(target, block)
                self.refresh_sequence(target)
        self.drag_source = None
        self.drag_index = None

    def _finish_page_drag(self, event):
        if self.drag_source != "library" or self.drag_index is None:
            return
        widget = event.widget.winfo_containing(event.x_root, event.y_root)
        target = widget
        while target is not None:
            if target is self.sequence_list:
                self.add_block_to_sequence(self.drag_index)
                break
            target = getattr(target, "master", None)
        self.drag_source = None
        self.drag_index = None

    def _log(self, message):
        app = self.winfo_toplevel()
        log_fn = getattr(app, "log", None)
        if callable(log_fn):
            try:
                app.after(0, lambda msg=message: log_fn(msg))
            except Exception:
                log_fn(message)


class SettingsPage(BasePage):
    def __init__(self, master):
        super().__init__(master)

        # ---- Scrollable settings content ----
        sc = ScrollableFrame(self.body, bg=APP_BG)
        sc.pack(fill="both", expand=True)

        sections = tk.Frame(sc.content, bg=APP_BG)
        sections.pack(fill="x", anchor="nw")

        sections.grid_columnconfigure(0, weight=1)

        # ===============================
        # 1. PERISTALTIC PUMP SECTION
        # ===============================
        pump_card = tk.Frame(
            sections,
            bg=APP_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=10,
            pady=8
        )
        pump_card.grid(row=0, column=0, sticky="ew")

        # ---- Section title ----
        tk.Label(
            pump_card,
            text="Peristaltic Pump",
            bg=APP_BG,
            font=(*BASE_FONT, "bold")
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))

        # ---- Image frame ----
        img_frame = tk.Frame(
            pump_card,
            bg=APP_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=2,
            width=150,
            height=90
        )
        img_frame.grid(row=0, column=4, columnspan=2, sticky="e", pady=(0, 6))
        img_frame.grid_propagate(False)

        self._pump_img = None
        self._load_pump_image(img_frame)

        # ---- Per-channel configuration ----
        headers = ("Channel", "Tube ID", "Back angle", "Direction", "Mode", "Flow unit")
        for column, text in enumerate(headers):
            tk.Label(
                pump_card,
                text=text,
                bg=APP_BG,
                font=(*BASE_FONT, "bold"),
            ).grid(row=2, column=column, padx=6, pady=(0, 5))

        cfg = load_config()
        self.channel_settings = {}
        direction_labels = ("Clockwise (0)", "Counter-clockwise (1)")

        for channel_id in range(1, PUMP_CHANNEL_COUNT + 1):
            saved = get_pump_channel_config(cfg, channel_id)
            row = channel_id + 2
            tube_var = tk.IntVar(value=saved["tube_id"])
            back_angle_var = tk.IntVar(value=saved["back_angle"])
            direction_var = tk.StringVar(value=direction_labels[saved["direction"]])
            self.channel_settings[channel_id] = {
                "tube_id": tube_var,
                "back_angle": back_angle_var,
                "direction": direction_var,
            }

            tk.Label(pump_card, text=str(channel_id), bg=APP_BG).grid(
                row=row, column=0, padx=6, pady=4
            )
            sb_cfg = spinbox_config()
            tk.Spinbox(
                pump_card,
                from_=13,
                to=317,
                increment=1,
                textvariable=tube_var,
                justify="center",
                **{**sb_cfg, "width": 7},
            ).grid(row=row, column=1, padx=6, pady=4)
            tk.Spinbox(
                pump_card,
                from_=0,
                to=999,
                increment=1,
                textvariable=back_angle_var,
                justify="center",
                **{**sb_cfg, "width": 7},
            ).grid(row=row, column=2, padx=6, pady=4)
            ttk.Combobox(
                pump_card,
                values=direction_labels,
                textvariable=direction_var,
                state="readonly",
                width=21,
            ).grid(row=row, column=3, padx=6, pady=4)
            tk.Label(pump_card, text="Flow rate (1)", bg=APP_BG).grid(
                row=row, column=4, padx=6, pady=4
            )
            tk.Label(pump_card, text="mL/min (1)", bg=APP_BG).grid(
                row=row, column=5, padx=6, pady=4
            )

        tk.Label(
            pump_card,
            text="Tube ID is diameter ×100 (valid range: 13–317). Flow is selected when running.",
            bg=APP_BG,
            fg="#555555",
        ).grid(row=7, column=0, columnspan=6, sticky="w", pady=(4, 10))

        # ---- Line Assignation ----
        tk.Label(
            pump_card,
            text="Line Assignation:",
            bg=APP_BG,
            font=(*BASE_FONT, "bold")
        ).grid(row=8, column=0, columnspan=6, sticky="w", pady=(5, 5))

        line_assign_cfg = get_line_assignation(cfg)
        self.line_assign = {
            channel: tk.StringVar(value=role)
            for channel, role in line_assign_cfg.items()
        }
        lines = tk.Frame(pump_card, bg=APP_BG)
        lines.grid(row=9, column=0, columnspan=6, sticky="w")
        for index, channel in enumerate(("1", "2", "3", "4")):
            row, column = divmod(index, 2)
            tk.Label(lines, text=f"Line {channel}", bg=APP_BG).grid(
                row=row, column=column * 2, sticky="w", padx=(0, 6), pady=2
            )
            ttk.Combobox(
                lines,
                values=("Blank", "Sample", "Pattern"),
                textvariable=self.line_assign[channel],
                state="readonly",
                width=12,
            ).grid(row=row, column=column * 2 + 1, sticky="w", padx=(0, 16), pady=2)

        composition_area = tk.Frame(pump_card, bg=APP_BG)
        composition_area.grid(
            row=13, column=0, columnspan=6, sticky="ew", pady=(10, 4)
        )
        self.composition_rows = {}
        compositions = get_line_compositions(cfg)
        for column, role in enumerate(("Blank", "Pattern")):
            self._create_composition_editor(
                composition_area, role, compositions[role]
            ).grid(row=0, column=column, sticky="new", padx=(0, 6))
            composition_area.columnconfigure(column, weight=1)

        def save_pump_settings():
            cfg = load_config()
            cfg.setdefault("Peristaltic_Pump", {})
            cfg["Peristaltic_Pump"]["channels"] = {}

            for channel_id, settings in self.channel_settings.items():
                direction = 1 if settings["direction"].get().startswith("Counter") else 0
                channel_cfg = {
                    "tube_id": max(13, min(317, int(settings["tube_id"].get()))),
                    "back_angle": max(0, min(999, int(settings["back_angle"].get()))),
                    "direction": direction,
                    "mode": PUMP_MODE_FLOW_RATE,
                    "flow_unit": PUMP_FLOW_UNIT_ML_MIN,
                }
                cfg["Peristaltic_Pump"]["channels"][str(channel_id)] = channel_cfg

            cfg["Peristaltic_Pump"]["line_assignation"] = {
                channel: var.get() for channel, var in self.line_assign.items()
            }
            try:
                cfg["Peristaltic_Pump"]["compositions"] = (
                    self._composition_settings_payload()
                )
            except ValueError as exc:
                messagebox.showerror("Invalid composition", str(exc))
                return

            ok = save_config(cfg)
            app = self.winfo_toplevel()
            if ok:
                app.log("-> Peristaltic pump settings saved to config.json")
            else:
                app.log("-> Error saving peristaltic pump settings")

        # Column alignment
        for column in range(6):
            pump_card.grid_columnconfigure(column, weight=1)

        # Save area is part of the scrollable content.
        save_area = tk.Frame(sections, bg=APP_BG)
        save_area.grid(row=1, column=0, sticky="ew", pady=(8, 4))
        _btn = tk.Button(save_area, text="Save", command=save_pump_settings)
        style_button(_btn, "primary")
        _btn.pack(anchor="w")

    def _create_composition_editor(self, parent, role, composition):
        section = tk.Frame(parent, bg=APP_BG)
        panel = tk.Frame(
            section, bg=APP_BG, highlightbackground=BORDER_COLOR,
            highlightthickness=1, padx=8, pady=6,
        )

        def toggle():
            if panel.winfo_manager():
                panel.pack_forget()
                toggle_button.configure(text=f"{role} — Composition ▸")
            else:
                panel.pack(fill="x", padx=(10, 0), pady=(2, 5))
                toggle_button.configure(text=f"{role} — Composition ▾")

        toggle_button = tk.Button(
            section, text=f"{role} — Composition ▾", command=toggle,
            bg=APP_BG, relief="flat", anchor="w",
            font=(*BASE_FONT, "bold"),
        )
        toggle_button.pack(fill="x", anchor="w")
        panel.pack(fill="x", padx=(10, 0), pady=(2, 5))
        self.composition_rows[role] = []
        rows_frame = tk.Frame(panel, bg=APP_BG)
        rows_frame.pack(fill="x")
        for component, details in composition.items():
            self._add_composition_row(
                role, rows_frame, component, details["value"], details["unit"]
            )
        add_button = tk.Button(
            panel, text="Add +",
            command=lambda: self._add_composition_row(role, rows_frame),
        )
        style_button(add_button, "ghost")
        add_button.pack(anchor="w", pady=(6, 0))
        return section

    def _add_composition_row(
        self, role, parent, component="", value="", unit="mg/L"
    ):
        row = tk.Frame(parent, bg=APP_BG)
        row.pack(fill="x", pady=2)
        component_var = tk.StringVar(value=component)
        value_var = tk.StringVar(value=str(value))
        unit_var = tk.StringVar(value=unit)
        tk.Entry(row, textvariable=component_var, width=12, **entry_config()).pack(
            side="left", padx=(0, 5)
        )
        tk.Entry(row, textvariable=value_var, width=9, **entry_config()).pack(
            side="left", padx=(0, 5)
        )
        ttk.Combobox(
            row, values=("mg/L", "% v/v"), textvariable=unit_var,
            state="readonly", width=8,
        ).pack(side="left", padx=(0, 5))
        record = {
            "frame": row, "component": component_var,
            "value": value_var, "unit": unit_var,
        }

        def remove():
            row.destroy()
            if record in self.composition_rows[role]:
                self.composition_rows[role].remove(record)

        tk.Button(
            row, text="−", command=remove, fg="#b00020", bg=APP_BG,
            activeforeground="#b00020", relief="flat",
            font=(*BASE_FONT, "bold"),
        ).pack(side="left")
        self.composition_rows[role].append(record)

    def _composition_settings_payload(self):
        payload = {}
        for role, rows in self.composition_rows.items():
            composition = {}
            for row in rows:
                component = row["component"].get().strip()
                if not component:
                    raise ValueError(f"{role} contains an empty component name")
                if component in composition:
                    raise ValueError(f"{role} contains duplicate component {component}")
                try:
                    value = float(row["value"].get())
                except ValueError as exc:
                    raise ValueError(
                        f"{role} component {component} has an invalid value"
                    ) from exc
                if value < 0:
                    raise ValueError(
                        f"{role} component {component} cannot be negative"
                    )
                composition[component] = {
                    "value": int(value) if value.is_integer() else value,
                    "unit": row["unit"].get(),
                }
            if not composition:
                raise ValueError(f"{role} composition cannot be empty")
            payload[role] = composition
        return payload

    def _load_pump_image(self, img_frame):
        import os

        path = os.path.join(os.path.dirname(__file__), "peristaltic_pump.png")
        for w in img_frame.winfo_children():
            w.destroy()

        if not os.path.exists(path):
            tk.Label(img_frame, text="", bg=APP_BG).pack(expand=True)
            return

        if PIL_AVAILABLE:
            img = Image.open(path).convert("RGBA")
            img.thumbnail((144, 84))
            self._pump_img = ImageTk.PhotoImage(img)
        else:
            self._pump_img = tk.PhotoImage(file=path)

        tk.Label(img_frame, image=self._pump_img, bg=APP_BG).pack(expand=True)



if __name__ == "__main__":
    app = App()
    app.mainloop()
