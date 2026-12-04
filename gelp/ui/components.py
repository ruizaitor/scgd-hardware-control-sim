import tkinter as tk
import concurrent.futures
import threading
import hashlib
import json
import math
import os
import queue
import random
import time
import uuid
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from gelp.cloud.firestore.sequence_run import create_sequence_run_id
from gelp.cloud.firestore.device_configuration import (
    build_configuration_from_state,
    configuration_signature,
    ensure_device_configuration_with_retry,
)
from gelp.cloud.bigquery.measurements import (
    DATASET_ID as BIGQUERY_DATASET_ID,
    MEASUREMENT_BATCH_SECONDS,
    TABLE_ID as BIGQUERY_TABLE_ID,
    frame_to_measurement,
    write_measurements as write_bigquery_measurements,
)
from gelp.ui.styles import style_button, spinbox_config, label_config, entry_config, style_entry, SURFACE, BORDER, TITLE_FONT, BASE_FONT


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config.json"
def _load_json_config():
    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as config_file:
            return json.load(config_file)
    except Exception:
        return {}


def _save_json_config(config):
    try:
        with CONFIG_PATH.open("w", encoding="utf-8") as config_file:
            json.dump(config, config_file, indent=2)
        return True
    except Exception:
        return False


def resolve_device_identity():
    """Return a deterministic, host-agnostic demo device identity."""
    env_device_id = (
        os.environ.get("GELP_DEMO_DEVICE_ID", "").strip()
        or os.environ.get("GELP_DEVICE_ID", "").strip()
    )
    if env_device_id:
        return env_device_id, None
    return "sim-scgd-demo-01", None


def load_device_name(default_name):
    env_name = os.environ.get("GELP_DEVICE_NAME", "").strip()
    if env_name:
        return env_name
    config = _load_json_config()
    return config.get("Device", {}).get("name") or default_name


def save_device_name(name):
    config = _load_json_config()
    config.setdefault("Device", {})
    config["Device"]["name"] = name.strip()
    return _save_json_config(config)


class _LogMixin:
    def _log(self, message):
        try:
            app = self.frame.winfo_toplevel()
            log_fn = getattr(app, "log", None)
            if not callable(log_fn):
                return
            if threading.current_thread() is threading.main_thread():
                log_fn(message)
            else:
                app.after(0, log_fn, message)
        except Exception:
            pass

    def _notify_peripheral_state_changed(self):
        try:
            app = self.frame.winfo_toplevel()
            notifier = getattr(app, "notify_peripheral_state_changed", None)
            if callable(notifier):
                notifier()
        except Exception:
            pass


class PeristalticPumpCard(_LogMixin):
    """Creates the peristaltic pump card UI and exposes vars/buttons."""
    def __init__(self, master, title="Peristaltic Pump"):
        self.frame = tk.Frame(master, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=10, pady=10)
        tk.Label(self.frame, text=title, **label_config("title")).grid(row=0, column=0, columnspan=8, sticky="w", pady=(0, 8))

        self.pump_flow_vars = []
        self.pump_running = []
        self.pump_buttons = []

        # LabMate4 exposes four physical pump channels.
        num_channels = 4
        for ch in range(1, num_channels + 1):
            col = tk.Frame(self.frame, bg=SURFACE)
            col.grid(row=1, column=ch - 1, padx=10, pady=8, sticky="nsew")
            # Allow columns to expand evenly
            self.frame.grid_columnconfigure(ch - 1, weight=1)

            tk.Label(col, text=f"Channel {ch}", **label_config("underline")).pack(pady=(0, 6))

            # Manual defaults in mL/min for channels 1 through 4.
            flow_var = tk.DoubleVar(value={1: 3.0, 2: 1.5, 3: 1.5, 4: 5.0}[ch])
            self.pump_flow_vars.append(flow_var)

            flow_row = tk.Frame(col, bg=SURFACE)
            flow_row.pack()

            lbl = tk.Label(flow_row, text="Flow Rate\n(mL/min)", **label_config())
            lbl.pack(side="left", padx=(0, 8))
            sb_cfg = spinbox_config()
            sb_cfg = {**sb_cfg, "width": 7}
            spin = tk.Spinbox(flow_row, from_=0, to=20000, increment=50, justify="center", textvariable=flow_var, **sb_cfg)
            spin.pack(side="left")

            running = tk.BooleanVar(value=False)
            self.pump_running.append(running)

            # Create a container whose width will match the flow_row width, then pack the button to fill it
            control_frame = tk.Frame(col, bg=SURFACE)
            control_frame.pack(pady=(18, 0))
            control_frame.pack_propagate(False)
            # Make Start buttons visually thicker (fixed height)
            control_frame.configure(height=36)

            btn = tk.Button(control_frame, text="Start")
            style_button(btn, "primary")
            # Fill the control frame both horizontally and vertically
            btn.pack(fill="both", expand=True)
            self.pump_buttons.append(btn)

            # Resize the control_frame to match flow_row width once geometry is settled
            def match_width(cf=control_frame, fr=flow_row, tries=8):
                try:
                    fr.update_idletasks()
                    w = fr.winfo_reqwidth()
                    if w and w > 10:
                        cf.configure(width=w, height=36)
                    else:
                        if tries > 0:
                            cf.after(40, lambda: match_width(cf, fr, tries - 1))
                except Exception:
                    pass

            control_frame.after(40, match_width)

    def grid(self, row, column, sticky="nsew", padx=0, pady=0):
        self.frame.grid(row=row, column=column, sticky=sticky, padx=padx, pady=pady)

class PositioningSystemCard(_LogMixin):
    """Creates the positioning system UI as a reusable component."""
    def __init__(self, master, backend=None):
        self.frame = tk.Frame(master, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=10, pady=12)
        tk.Label(self.frame, text="Positioning System", **label_config("title")).pack(anchor="w")

        # Container that will be split into three equal columns: Relative | Absolute | Homing
        self.container = tk.Frame(self.frame, bg=SURFACE)
        self.container.pack(fill="x")

        # Make three equal-width columns so each section stretches proportionally
        for i in range(3):
            self.container.grid_columnconfigure(i, weight=1)

        axes = ["X", "Y", "Z"]
        self.pos_vars = {axis: tk.DoubleVar(value=0.0) for axis in axes}

        # Absolute entries
        self.abs_entries = {axis: tk.DoubleVar(value=0.0) for axis in axes}

        self.axis_buttons = {axis: {} for axis in axes}

        # ------------------- Relative positioning (left column) -------------------
        rel_frame = tk.Frame(self.container, bg=SURFACE)
        rel_frame.grid(row=0, column=0, padx=6, sticky="nsew")

        # Sub-title for the relative section
        tk.Label(rel_frame, text="Relative Positioning", **label_config("underline")).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        # Evenly distribute the three axis columns inside the relative section (tighter spacing)
        for i, axis in enumerate(axes):
            col = tk.Frame(rel_frame, bg=SURFACE)
            col.grid(row=1, column=i, padx=6, sticky="nsew")
            rel_frame.grid_columnconfigure(i, weight=1)

            tk.Label(col, text=f"Axis {axis}", **label_config("underline")).pack()
            tk.Label(col, text="+1 mm", **label_config()).pack()
            up = tk.Button(col, text="▲", width=6)
            style_button(up, "ghost")
            up.pack(pady=(2, 2))

            val_lbl = tk.Label(col, textvariable=self.pos_vars[axis], bg=SURFACE, relief="solid", width=8, font=BASE_FONT)
            val_lbl.pack(pady=6)

            down = tk.Button(col, text="▼", width=6)
            style_button(down, "ghost")
            down.pack(pady=(2, 2))

            tk.Label(col, text="-1 mm", **label_config()).pack()

            # wire the up/down buttons to start threaded relative moves
            up.configure(command=lambda a=axis: self._start_relative_move(a, +1.0))
            down.configure(command=lambda a=axis: self._start_relative_move(a, -1.0))
            self.axis_buttons[axis]["up"] = up
            self.axis_buttons[axis]["down"] = down

        # ------------------- Absolute positioning (center column) -------------------
        abs_frame = tk.Frame(self.container, bg=SURFACE)
        abs_frame.grid(row=0, column=1, padx=8, sticky="nsew")

        # Title for the absolute section
        abs_inner = tk.Frame(abs_frame, bg=SURFACE)
        abs_inner.pack(anchor="center")
        tk.Label(abs_inner, text="Absolute Positioning", **label_config("underline")).pack(anchor="center", pady=(0, 6))

        for axis in axes:
            row = tk.Frame(abs_inner, bg=SURFACE)
            row.pack(pady=4)
            # center label + spinbox for visual balance
            tk.Label(row, text=f"{axis}:", **label_config()).pack(side="left", padx=(0, 8))
            sb_cfg = spinbox_config()
            sb_cfg = {**sb_cfg, "width": 8}
            sb = tk.Spinbox(row, from_=-10000, to=10000, increment=0.1, justify="center", textvariable=self.abs_entries[axis], **sb_cfg)
            sb.pack(side="left")
            # ensure the spinbox has consistent appearance
            try:
                style_entry(sb)
            except Exception:
                pass

        self.move_btn = tk.Button(abs_inner, text="Move")
        style_button(self.move_btn, "primary")
        self.move_btn.pack(pady=(18, 0))
        # wire move button
        self.move_btn.configure(command=self._start_move_to)

        # ------------------- Homing (right column) -------------------
        home_col = tk.Frame(self.container, bg=SURFACE)
        home_col.grid(row=0, column=2, padx=(10, 0), sticky="nsew")
        # Ensure the home column centers its contents
        home_col.grid_rowconfigure(0, weight=1)
        home_col.grid_columnconfigure(0, weight=1)

        self.home_btn = tk.Button(home_col, text="Auto Home", width=14)
        style_button(self.home_btn, "ghost")
        self.home_btn.grid(row=0, column=0, pady=8)
        self.home_btn.configure(command=self._start_auto_home)

        self.disable_btn = tk.Button(home_col, text="Disable Motors", width=14)
        style_button(self.disable_btn, "ghost")
        self.disable_btn.grid(row=1, column=0, pady=8)
        self.disable_btn.configure(command=self._start_disable_motors)

        self.backend = backend

        # simple lock to avoid concurrent operations
        self._op_lock = threading.Lock()

    def grid(self, row, column, sticky="nsew", padx=0, pady=0):
        self.frame.grid(row=row, column=column, sticky=sticky, padx=padx, pady=pady)

    # ------------------ Threaded operation helpers ------------------
    def _start_relative_move(self, axis: str, delta_mm: float):
        if self._op_lock.locked():
            return
        threading.Thread(target=self._do_relative_move, args=(axis, delta_mm), daemon=True).start()

    def _do_relative_move(self, axis: str, delta_mm: float):
        with self._op_lock:
            if self.backend is None:
                self._log("-> Positioning backend unavailable")
                return
            try:
                clear_stop = getattr(self.backend, "clear_stop_request", None)
                if callable(clear_stop) and clear_stop() is False:
                    self._log("-> Positioning is still stopping; try again shortly")
                    return
                actual = self.backend.move_relative(axis, delta_mm)
            except Exception as exc:
                self._log(f"-> Positioning error: {exc}")
                return
            # update UI state on main thread
            def update():
                cur = self.pos_vars[axis].get()
                new = actual[axis] if isinstance(actual, dict) else cur + delta_mm
                if isinstance(actual, dict):
                    for ax, value in actual.items():
                        self.pos_vars[ax].set(value)
                self.pos_vars[axis].set(new)
                # keep absolute entry in sync
                try:
                    self.abs_entries[axis].set(new)
                except Exception:
                    pass

            self.frame.after(0, update)

    def _start_move_to(self):
        if self._op_lock.locked():
            return
        threading.Thread(target=self._do_move_to, daemon=True).start()

    def _do_move_to(self):
        with self._op_lock:
            try:
                x = float(self.abs_entries["X"].get())
                y = float(self.abs_entries["Y"].get())
                z = float(self.abs_entries["Z"].get())
            except Exception:
                return
            if self.backend is None:
                self._log("-> Positioning backend unavailable")
                return
            try:
                clear_stop = getattr(self.backend, "clear_stop_request", None)
                if callable(clear_stop) and clear_stop() is False:
                    self._log("-> Positioning is still stopping; try again shortly")
                    return
                actual = self.backend.move_to(x, y, z)
            except Exception as exc:
                self._log(f"-> Positioning error: {exc}")
                return

            def update():
                for axis, val in (("X", x), ("Y", y), ("Z", z)):
                    self.pos_vars[axis].set(actual[axis] if isinstance(actual, dict) else val)

            self.frame.after(0, update)

    def _start_auto_home(self):
        if self._op_lock.locked():
            return
        threading.Thread(target=self._do_auto_home, daemon=True).start()

    def _do_auto_home(self):
        with self._op_lock:
            if self.backend is None:
                self._log("-> Positioning backend unavailable")
                return
            try:
                clear_stop = getattr(self.backend, "clear_stop_request", None)
                if callable(clear_stop) and clear_stop() is False:
                    self._log("-> Positioning is still stopping; try again shortly")
                    return
                self.backend.auto_home()
            except Exception as exc:
                self._log(f"-> Positioning error: {exc}")
                return

            def update():
                # assume homing to 0.0
                for axis in ("X", "Y", "Z"):
                    self.pos_vars[axis].set(0.0)
                    try:
                        self.abs_entries[axis].set(0.0)
                    except Exception:
                        pass

            self.frame.after(0, update)

    def _start_disable_motors(self):
        if self._op_lock.locked():
            return
        threading.Thread(target=self._do_disable_motors, daemon=True).start()

    def _do_disable_motors(self):
        with self._op_lock:
            if self.backend is None:
                self._log("-> Positioning backend unavailable")
                return
            try:
                self.backend.disable_motors()
            except Exception as exc:
                self._log(f"-> Positioning error: {exc}")
                return
            self._log("-> Positioning: motors disabled")

    def set_axis_callback(self, axis, up_cb=None, down_cb=None):
        if up_cb:
            self.axis_buttons[axis]["up"].configure(command=up_cb)
        if down_cb:
            self.axis_buttons[axis]["down"].configure(command=down_cb)

    def set_move_callback(self, cb):
        self.move_btn.configure(command=cb)

    def set_home_callback(self, cb):
        self.home_btn.configure(command=cb)


class SpectrometerCard(_LogMixin):
    """Creates a spectrometer section with 4 blocks (one per frequency band)."""

    def __init__(self, master, state=None):
        self.frame = tk.Frame(master, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=10, pady=12)
        tk.Label(self.frame, text="Spectrometers", **label_config("title")).pack(anchor="w")
        self.state = state if state is not None else {}
        self.state.setdefault("params", {})

        default_output = PROJECT_ROOT / "data" / "spectra"
        self.config_path = CONFIG_PATH
        self.output_directory = tk.StringVar(
            value=self._load_output_directory(default_output)
        )

        output_row = tk.Frame(self.frame, bg=SURFACE)
        output_row.pack(fill="x", pady=(8, 4))
        tk.Label(output_row, text="Output folder:", **label_config()).pack(
            side="left", padx=(0, 6)
        )
        output_entry = tk.Entry(
            output_row,
            textvariable=self.output_directory,
            state="readonly",
            readonlybackground="white",
        )
        output_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        folder_btn = tk.Button(
            output_row,
            text="📁",
            width=3,
            command=self._choose_output_directory,
        )
        style_button(folder_btn, "ghost")
        folder_btn.pack(side="right")

        # Container for 4 spectrometer blocks side-by-side
        self.container = tk.Frame(self.frame, bg=SURFACE)
        self.container.pack(fill="both", expand=True, pady=(8, 0))

        # 4 frequency bands
        bands = ["200-300", "300-400", "400-500", "500-600"]
        self.specs = {}  # band -> {params: dict of Vars, button: Button}

        for band in bands:
            col = tk.Frame(self.container, bg=SURFACE)
            col.pack(side="left", fill="both", expand=True, padx=20, pady=6)

            # Band label
            tk.Label(col, text=f"{band} nm", **label_config("underline")).pack(anchor="center", pady=(0, 8))

            # Parameters frame
            params_frame = tk.Frame(col, bg=SURFACE)
            params_frame.pack(fill="both", expand=True)

            params = {}
            param_names = [
                ("Integration Time (ms)", "integration_time", 1, 10000, 100, 50),
                ("Scans to Average", "scans_avg", 1, 100, 1, 1),
                ("Smooth", "smooth", 0, 10, 1, 0),
                ("xTiming", "xtiming", 1, 4, 1, 3),
            ]
            band_state = self.state["params"].setdefault(band, {})

            for label_text, param_key, from_val, to_val, increment, default in param_names:
                row = tk.Frame(params_frame, bg=SURFACE)
                row.pack(fill="x", pady=4)

                lbl = tk.Label(row, text=label_text, **label_config())
                lbl.pack(side="left", padx=(0, 6), anchor="w")

                var = tk.IntVar(value=int(band_state.get(param_key, default)))
                params[param_key] = var
                band_state.setdefault(param_key, int(var.get()))

                sb_cfg = spinbox_config()
                sb_cfg = {**sb_cfg, "width": 6}
                sb = tk.Spinbox(
                    row,
                    from_=from_val,
                    to=to_val,
                    increment=increment,
                    justify="center",
                    textvariable=var,
                    **sb_cfg
                )
                sb.pack(side="right")
                try:
                    style_entry(sb)
                except Exception:
                    pass

                def remember_param(
                    variable=var,
                    target_state=band_state,
                    key=param_key,
                ):
                    try:
                        target_state[key] = int(variable.get())
                    except (tk.TclError, ValueError):
                        pass

                var.trace_add("write", lambda *_args, cb=remember_param: cb())

            # Start Measurement button
            start_btn = tk.Button(col, text="Start Measurement")
            style_button(start_btn, "primary")
            start_btn.pack(pady=(12, 0), fill="x")
            
            # Wire button to threaded measurement handler
            start_btn.configure(command=lambda b=band: self._start_measurement(b))

            self.specs[band] = {"params": params, "button": start_btn}

        self.backend = None

        def _init_backend():
            try:
                from gelp.hardware.spectrometers.backend import SpectrometerBackend

                self.backend = SpectrometerBackend(mode=1)
                if self.backend.initialized:
                    self._log("-> Spectrometer backend initialized via Python 3.9 bridge")
                else:
                    self._log(
                        f"-> Spectrometer backend unavailable: "
                        f"{self.backend.last_error or 'unknown initialization error'}"
                    )
            except Exception as exc:
                self.backend = None
                self._log(f"-> Spectrometer backend import failed: {exc}")

        threading.Thread(target=_init_backend, daemon=True).start()

        # Lock to prevent concurrent measurements
        self._measure_lock = threading.Lock()

    def _load_output_directory(self, default_output: Path) -> str:
        try:
            with self.config_path.open("r", encoding="utf-8") as config_file:
                config = json.load(config_file)
            saved = config.get("Spectrometer", {}).get("output_directory")
            if saved:
                return str(Path(saved).expanduser())
        except Exception:
            pass
        return str(default_output)

    def _choose_output_directory(self):
        selected = filedialog.askdirectory(
            title="Select spectrometer output folder",
            initialdir=self.output_directory.get(),
        )
        if not selected:
            return

        selected_path = Path(selected).expanduser()
        try:
            selected_path.mkdir(parents=True, exist_ok=True)
            config = {}
            if self.config_path.exists():
                with self.config_path.open("r", encoding="utf-8") as config_file:
                    config = json.load(config_file)
            config.setdefault("Spectrometer", {})
            config["Spectrometer"]["output_directory"] = str(selected_path)
            with self.config_path.open("w", encoding="utf-8") as config_file:
                json.dump(config, config_file, indent=2)
            self.output_directory.set(str(selected_path))
            self._log(f"-> Spectrometer output folder: {selected_path}")
        except Exception as exc:
            self._log(f"-> Unable to save spectrometer output folder: {exc}")

    def grid(self, row, column, sticky="nsew", padx=0, pady=0):
        self.frame.grid(row=row, column=column, sticky=sticky, padx=padx, pady=pady)

    def pack(self, **kwargs):
        self.frame.pack(**kwargs)

    def get_spec_params(self, band: str) -> dict:
        """Return a dict of {param_name: value} for a given band."""
        if band not in self.specs:
            return {}
        params = {}
        band_state = self.state.setdefault("params", {}).setdefault(band, {})
        for key, variable in self.specs[band]["params"].items():
            try:
                value = variable.get()
            except (tk.TclError, ValueError):
                value = band_state.get(key)
            params[key] = value
            if value is not None:
                band_state[key] = value
        return params

    def set_start_callback(self, band: str, cb):
        """Set the callback for a spectrometer's Start Measurement button."""
        if band in self.specs:
            self.specs[band]["button"].configure(command=cb)

    def sync_from_state(self):
        """Reflect a live Sample/Schedule session in the Manual controls."""
        live_state = self.state.get("live", {})
        live_running = bool(live_state.get("running", False) or live_state.get("schedule_reserved", False))
        live_band = str(live_state.get("band", ""))

        for band, widgets in self.specs.items():
            if live_running and band == live_band:
                for key, variable in widgets["params"].items():
                    if key in live_state:
                        try:
                            variable.set(int(live_state[key]))
                        except (tk.TclError, TypeError, ValueError):
                            pass
            widgets["button"].configure(
                state="disabled" if live_running else "normal",
                text=(
                    "Live active"
                    if live_running and band == live_band
                    else "Start Measurement"
                ),
            )

    # ------------------- Measurement threading helpers -------------------
    def _start_measurement(self, band: str):
        """Start a measurement for the given band in a background thread."""
        if self.state.get("live", {}).get("schedule_reserved"):
            self._log("-> Spectrometer is reserved by Schedule")
            return
        if self._measure_lock.locked():
            return
        
        # Log start immediately on main thread
        app = self.frame.winfo_toplevel()
        if hasattr(app, 'log'):
            app.log(f"-> Spectrometer {band}: starting measurement...")
        
        self.state.setdefault("live", {})["manual_measurement_pending"] = True
        def run_measurement():
            try:
                self._do_measurement(band)
            finally:
                self.state.setdefault("live", {})["manual_measurement_pending"] = False
        try:
            threading.Thread(target=run_measurement, daemon=True).start()
        except Exception:
            self.state.setdefault("live", {})["manual_measurement_pending"] = False
            raise

    def _do_measurement(self, band: str):
        """Execute the measurement (blocking operation in background thread)."""
        with self._measure_lock:
            if not self.backend:
                app = self.frame.winfo_toplevel()
                if hasattr(app, 'log'):
                    app.log(f"-> Spectrometer {band}: backend not available")
                return

            # Collect parameters
            params = self.get_spec_params(band)
            
            # Log collected parameters
            app = self.frame.winfo_toplevel()
            if hasattr(app, 'log'):
                app.log(f"-> Spectrometer {band}: parameters collected - integration_time: {params.get('integration_time', 50)} ms, scans: {params.get('scans_avg', 1)}, smooth: {params.get('smooth', 0)}, xtiming: {params.get('xtiming', 3)}")
            
            # Disable button during measurement
            def disable_button():
                self.specs[band]["button"].configure(state="disabled", text="Measuring...")

            self.frame.after(0, disable_button)

            try:
                # Call backend measurement
                if hasattr(app, 'log'):
                    app.log(f"-> Spectrometer {band}: calling backend.measure()...")
                
                result = self.backend.measure(
                    wavelength=band,
                    integration_time=params.get("integration_time", 50),
                    scans_avg=params.get("scans_avg", 1),
                    smooth=params.get("smooth", 0),
                    xtiming=params.get("xtiming", 3),
                    output_directory=self.output_directory.get(),
                )

                # Update UI on success
                def update_success():
                    self.specs[band]["button"].configure(state="normal", text="Start Measurement")
                    app = self.frame.winfo_toplevel()
                    if hasattr(app, 'log'):
                        if result:
                            app.log(f"-> Spectrometer {band}: measurement complete, saved to {result}")
                        else:
                            app.log(f"-> Spectrometer {band}: measurement complete (demo mode)")

                self.frame.after(0, update_success)

            except Exception as e:
                print(f"[spec-ui] Measurement error for {band}: {e}")
                error_message = str(e)
                # Update UI on error
                def update_error(message=error_message):
                    self.specs[band]["button"].configure(state="normal", text="Start Measurement")
                    app = self.frame.winfo_toplevel()
                    if hasattr(app, 'log'):
                        app.log(f"-> Spectrometer {band}: measurement error: {message}")

                self.frame.after(0, update_error)


class LiveSpectrometerPanel(_LogMixin):
    """Sample Test controls and a live spectrum plot capped at 2 updates/s."""

    BANDS = ("200-300", "300-400", "400-500", "500-600")
    POSITION_LIMITS = {
        "X": (0.0, 14.0),
        "Y": (0.0, 37.0),
        "Z": (0.0, 18.0),
    }
    FRAME_PREFIX = "GELP_SPECTROMETER_FRAME="
    STATUS_PREFIX = "GELP_SPECTROMETER_STATUS="
    BIGQUERY_BATCH_SECONDS = MEASUREMENT_BATCH_SECONDS
    BIGQUERY_TABLE = f"{BIGQUERY_DATASET_ID}.{BIGQUERY_TABLE_ID}"

    def __init__(
        self,
        master,
        state=None,
        positioning_state=None,
        positioning_backend=None,
        plot_only=False,
    ):
        self.frame = tk.Frame(
            master,
            bg=SURFACE,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=12,
            pady=12,
        )
        if plot_only:
            self.state = state if state is not None else {}
            self.dark_correction = tk.BooleanVar(
                value=bool(self.state.get("dark_correction", False))
            )
            self.status = tk.StringVar(value=self.state.get("status", "Waiting"))
            self.spectrum_x_view = None
            self.spectrum_drag = None
            self.spectrum_hover_index = None
            self.spectrum_pinned_index = None
            self._build_plot()
            return

        self.process = None
        self.live_session = None
        self.demo_thread = None
        self.demo_stop_event = threading.Event()
        self.demo_mode = False
        self.message_queue = queue.Queue()
        self.running = False
        self.last_plot_update = 0.0
        self.last_frame_timestamp = None
        self.observed_frame_rate = None
        self.poll_job = None
        self._measurement_run_token = None
        self._sequence_run_id = None
        self.pending_measurements = []
        self._failed_bigquery_payloads = []
        self.pending_lock = threading.Lock()
        self._bigquery_executor = None
        self._bigquery_executor_lock = threading.Lock()
        self._bigquery_futures = set()
        self.device_configuration_id = None
        self._measurement_configuration = None
        self._device_configuration_status = "idle"
        self._device_configuration_ids = {}
        self._device_configuration_lock = threading.Lock()
        self._active_dark_correction = False
        self._cloud_dark_correction = False
        self._capturing_dark = False
        self._dark_capture_in_progress = False
        self._measurement_worker_ready = False
        self.spectrum_x_view = None
        self.spectrum_drag = None
        self.spectrum_hover_index = None
        self.spectrum_pinned_index = None
        self.last_ingestion_flush = time.monotonic()
        self.state = state if state is not None else {}
        self.positioning_state = positioning_state if positioning_state is not None else {}
        self.positioning_backend = positioning_backend
        self.positioning_lock = threading.Lock()
        self.device_id, self.raspberry_pi_id = resolve_device_identity()
        self.device_name = tk.StringVar(
            value=self.state.get(
                "device_name",
                load_device_name(self.device_id),
            )
        )

        controls = tk.Frame(self.frame, bg=SURFACE)
        controls.pack(fill="x", pady=(0, 8))

        self.band = tk.StringVar(value=self.state.get("band", "500-600"))
        self.integration_time = tk.IntVar(value=int(self.state.get("integration_time", 50)))
        self.scans_avg = tk.IntVar(value=int(self.state.get("scans_avg", 1)))
        self.smooth = tk.IntVar(value=int(self.state.get("smooth", 0)))
        self.xtiming = tk.IntVar(value=int(self.state.get("xtiming", 3)))
        self.dark_correction = tk.BooleanVar(
            value=bool(self.state.get("dark_correction", False))
        )
        self.status = tk.StringVar(value=self.state.get("status", "Stopped"))
        self.state.update(
            {
                "band": self.band.get(),
                "integration_time": int(self.integration_time.get()),
                "scans_avg": int(self.scans_avg.get()),
                "smooth": int(self.smooth.get()),
                "xtiming": int(self.xtiming.get()),
                "dark_correction": bool(self.dark_correction.get()),
                "running": False,
                "status": self.status.get(),
                "device_id": self.device_id,
                "device_name": self.device_name.get(),
            }
        )

        def remember_live_state():
            try:
                self.state.update(
                    {
                        "band": self.band.get(),
                        "integration_time": int(self.integration_time.get()),
                        "scans_avg": int(self.scans_avg.get()),
                        "smooth": int(self.smooth.get()),
                        "xtiming": int(self.xtiming.get()),
                        "dark_correction": bool(self.dark_correction.get()),
                        "status": self.status.get(),
                        "device_name": self.device_name.get(),
                    }
                )
            except (tk.TclError, ValueError):
                pass

        for variable in (
            self.band,
            self.integration_time,
            self.scans_avg,
            self.smooth,
            self.xtiming,
            self.dark_correction,
            self.status,
            self.device_name,
        ):
            variable.trace_add("write", lambda *_args, cb=remember_live_state: cb())

        fields = [
            ("Spectrometer", self.band, self.BANDS),
            ("Integration (ms)", self.integration_time, (1, 10000, 1)),
            ("Scans average", self.scans_avg, (1, 100, 1)),
            ("Smooth", self.smooth, (0, 10, 1)),
            ("xTiming", self.xtiming, (1, 4, 1)),
        ]

        self.input_widgets = []
        for column, (label, variable, values) in enumerate(fields):
            field = tk.Frame(controls, bg=SURFACE)
            field.grid(row=0, column=column, padx=4, sticky="w")
            tk.Label(field, text=label, **label_config()).pack(anchor="w")
            if label == "Spectrometer":
                widget = ttk.Combobox(
                    field,
                    textvariable=variable,
                    values=values,
                    state="readonly",
                    width=11,
                )
            else:
                minimum, maximum, increment = values
                widget = tk.Spinbox(
                    field,
                    from_=minimum,
                    to=maximum,
                    increment=increment,
                    textvariable=variable,
                    justify="center",
                    **{**spinbox_config(), "width": 8},
                )
            widget.pack()
            self.input_widgets.append(widget)

        dark_box = tk.Checkbutton(
            controls,
            text="Dark correction",
            variable=self.dark_correction,
            bg=SURFACE,
            command=self._update_intensity_axis_label,
        )
        dark_box.grid(row=0, column=len(fields), padx=(10, 4), sticky="s")
        self.input_widgets.append(dark_box)

        button_area = tk.Frame(controls, bg=SURFACE)
        button_area.grid(row=0, column=len(fields) + 1, padx=(10, 4), sticky="s")
        self.start_button = tk.Button(
            button_area, text="Start Live", command=self.start
        )
        style_button(self.start_button, "primary")
        self.start_button.pack(side="left", padx=3)
        self.stop_button = tk.Button(
            button_area, text="Stop", command=self.stop, state="disabled"
        )
        style_button(self.stop_button, "danger")
        self.stop_button.pack(side="left", padx=3)

        self._build_compact_positioning_controls(controls)
        self._build_device_controls(controls, len(fields) + 2)

        tk.Label(
            controls,
            textvariable=self.status,
            **label_config(),
        ).grid(row=3, column=0, columnspan=len(fields) + 2, sticky="w", padx=6, pady=(6, 0))

        self._build_plot()
        self.band.trace_add("write", self._reset_spectrum_interaction)
        self.frame.bind("<Destroy>", self._on_destroy, add="+")

    def _build_device_controls(self, controls, columnspan):
        device_row = tk.Frame(controls, bg=SURFACE)
        device_row.grid(
            row=2,
            column=0,
            columnspan=columnspan,
            sticky="ew",
            padx=6,
            pady=(8, 0),
        )

        tk.Label(device_row, text="Device:", **label_config("underline")).pack(
            side="left", padx=(0, 8)
        )
        tk.Label(device_row, text=self.device_id, **label_config()).pack(
            side="left", padx=(0, 12)
        )
        tk.Label(device_row, text="Name", **label_config()).pack(
            side="left", padx=(0, 6)
        )
        name_entry = tk.Entry(
            device_row,
            textvariable=self.device_name,
            width=24,
            **entry_config(),
        )
        name_entry.pack(side="left", padx=(0, 6))
        self.input_widgets.append(name_entry)

        save_button = tk.Button(
            device_row,
            text="Save Name",
            command=self._save_device_name,
        )
        style_button(save_button, "ghost")
        save_button.pack(side="left")

    def _save_device_name(self):
        name = self.device_name.get().strip()
        if not name:
            self._log("-> Device name cannot be empty")
            return
        self.state["device_name"] = name
        if save_device_name(name):
            self._log(f"-> Device name saved: {name}")
        else:
            self._log("-> Device name could not be saved to config.json")

    def _build_compact_positioning_controls(self, controls):
        position_row = tk.Frame(controls, bg=SURFACE)
        position_row.grid(
            row=1,
            column=0,
            columnspan=7,
            sticky="ew",
            padx=6,
            pady=(8, 0),
        )

        tk.Label(position_row, text="Positioning:", **label_config("underline")).pack(
            side="left", padx=(0, 8)
        )

        self.position_vars = {}
        for axis in ("X", "Y", "Z"):
            self.positioning_state.setdefault(axis, 0.0)
            axis_box = tk.Frame(position_row, bg=SURFACE)
            axis_box.pack(side="left", padx=(0, 10))

            tk.Label(axis_box, text=f"{axis}", **label_config()).pack(side="left")

            var = tk.DoubleVar(value=float(self.positioning_state.get(axis, 0.0)))
            self.position_vars[axis] = var
            minimum, maximum = self.POSITION_LIMITS[axis]
            position_input_config = {
                **spinbox_config(),
                "width": 6,
            }
            position_input = tk.Spinbox(
                axis_box,
                textvariable=var,
                from_=minimum,
                to=maximum,
                increment=0.1,
                justify="center",
                **position_input_config,
            )
            position_input.pack(side="left", padx=(4, 2))

        move_btn = tk.Button(
            position_row,
            text="Move To",
            command=self._start_compact_move_to,
        )
        style_button(move_btn, "primary")
        move_btn.pack(side="left", padx=(4, 4))

        home_btn = tk.Button(
            position_row,
            text="Auto Home",
            command=self._start_compact_auto_home,
        )
        style_button(home_btn, "ghost")
        home_btn.pack(side="left", padx=(8, 4))

        disable_btn = tk.Button(
            position_row,
            text="Disable Motors",
            command=self._start_compact_disable_motors,
        )
        style_button(disable_btn, "ghost")
        disable_btn.pack(side="left", padx=4)

    def sync_positioning_from_state(self):
        if not hasattr(self, "position_vars"):
            return
        for axis in ("X", "Y", "Z"):
            try:
                value = float(self.positioning_state.get(axis, 0.0))
                if abs(float(self.position_vars[axis].get()) - value) > 1e-6:
                    self.position_vars[axis].set(value)
            except (tk.TclError, ValueError):
                pass

    def sync_live_from_state(self):
        """Show a Schedule-owned live session without taking ownership of it."""
        if self.running:
            return
        externally_running = bool(self.state.get("running", False) or self.state.get("schedule_reserved", False))
        if externally_running:
            for key, variable in (
                ("band", self.band),
                ("integration_time", self.integration_time),
                ("scans_avg", self.scans_avg),
                ("smooth", self.smooth),
                ("xtiming", self.xtiming),
                ("dark_correction", self.dark_correction),
            ):
                if key in self.state:
                    try:
                        variable.set(self.state[key])
                    except (tk.TclError, TypeError, ValueError):
                        pass
            self.status.set(self.state.get("status", "Schedule live"))
            self.start_button.configure(state="disabled")
            self.stop_button.configure(state="disabled")
            for widget in self.input_widgets:
                widget.configure(state="disabled")
            return

        self.start_button.configure(state="disabled" if self.state.get("schedule_reserved") else "normal")
        self.stop_button.configure(state="disabled")
        self.status.set(self.state.get("status", "Stopped"))
        for widget in self.input_widgets:
            if isinstance(widget, ttk.Combobox):
                widget.configure(state="readonly")
            else:
                widget.configure(state="normal")

    def _compact_target_positions(self):
        targets = {}
        for axis, (minimum, maximum) in self.POSITION_LIMITS.items():
            try:
                value = float(self.position_vars[axis].get())
            except (KeyError, tk.TclError, TypeError, ValueError):
                raise ValueError(f"invalid {axis} target position")
            if not minimum <= value <= maximum:
                raise ValueError(
                    f"{axis} target must be between {minimum:g} and {maximum:g} mm"
                )
            targets[axis] = value
        return targets

    def _start_compact_move_to(self):
        if self.positioning_lock.locked():
            return
        try:
            targets = self._compact_target_positions()
        except ValueError as exc:
            self._log(f"-> Positioning target rejected: {exc}")
            return
        threading.Thread(
            target=self._do_compact_move_to,
            args=(targets,),
            daemon=True,
        ).start()

    def _do_compact_move_to(self, targets=None):
        with self.positioning_lock:
            if self.positioning_backend is None:
                self._log("-> Positioning backend unavailable")
                return
            if targets is None:
                try:
                    targets = self._compact_target_positions()
                except ValueError as exc:
                    self._log(f"-> Positioning target rejected: {exc}")
                    return
            requested = dict(targets)
            try:
                clear_stop = getattr(
                    self.positioning_backend, "clear_stop_request", None
                )
                if callable(clear_stop) and clear_stop() is False:
                    self._log("-> Positioning is still stopping; try again shortly")
                    return
                actual = self.positioning_backend.move_to(
                    requested["X"],
                    requested["Y"],
                    requested["Z"],
                )
                readback = dict(actual) if isinstance(actual, dict) else dict(requested)
                readback_source = (
                    "Duet" if not getattr(self.positioning_backend, "simulate", True)
                    else "simulation"
                )
                if isinstance(actual, dict):
                    targets = readback
            except Exception as exc:
                self._log(f"-> Positioning error: {exc}")
                return

            def update():
                for axis, value in targets.items():
                    self.positioning_state[axis] = value
                    self.position_vars[axis].set(value)
                self._notify_peripheral_state_changed()
                correction_count = getattr(
                    self.positioning_backend, "last_position_correction_count", 0
                )
                correction_history = getattr(
                    self.positioning_backend, "last_position_correction_diagnostics", []
                )
                self._log(
                    "-> Positioning confirmed: "
                    f"target=(X={requested['X']:.6f}, Y={requested['Y']:.6f}, "
                    f"Z={requested['Z']:.6f}) mm; "
                    f"{readback_source}=(X={readback['X']:.6f}, Y={readback['Y']:.6f}, "
                    f"Z={readback['Z']:.6f}) mm; "
                    "error_mm=("
                    f"X={readback['X'] - requested['X']:+.6f}, "
                    f"Y={readback['Y'] - requested['Y']:+.6f}, "
                    f"Z={readback['Z'] - requested['Z']:+.6f}); "
                    f"corrections={correction_count}"
                    + (f"; correction_history={correction_history}" if correction_count else "")
                )

            self.frame.after(0, update)

    def _start_compact_auto_home(self):
        if self.positioning_lock.locked():
            return
        threading.Thread(target=self._do_compact_auto_home, daemon=True).start()

    def _do_compact_auto_home(self):
        with self.positioning_lock:
            if self.positioning_backend is None:
                self._log("-> Positioning backend unavailable")
                return
            try:
                clear_stop = getattr(
                    self.positioning_backend, "clear_stop_request", None
                )
                if callable(clear_stop) and clear_stop() is False:
                    self._log("-> Positioning is still stopping; try again shortly")
                    return
                self.positioning_backend.auto_home()
            except Exception as exc:
                self._log(f"-> Positioning error: {exc}")
                return

            def update():
                for axis in ("X", "Y", "Z"):
                    self.positioning_state[axis] = 0.0
                    self.position_vars[axis].set(0.0)
                self._notify_peripheral_state_changed()
                self._log("-> Positioning: auto home completed")

            self.frame.after(0, update)

    def _start_compact_disable_motors(self):
        if self.positioning_lock.locked():
            return
        threading.Thread(target=self._do_compact_disable_motors, daemon=True).start()

    def _do_compact_disable_motors(self):
        with self.positioning_lock:
            if self.positioning_backend is None:
                self._log("-> Positioning backend unavailable")
                return
            try:
                self.positioning_backend.disable_motors()
            except Exception as exc:
                self._log(f"-> Positioning error: {exc}")
                return
            self._log("-> Positioning: motors disabled")

    def _build_plot(self):
        self.plot_backend = "matplotlib"
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
            from matplotlib.figure import Figure
        except Exception as exc:
            self.plot_backend = "tk"
            self.figure = object()
            self.axes = None
            self.canvas = tk.Canvas(
                self.frame,
                bg="white",
                highlightthickness=1,
                highlightbackground=BORDER,
                height=420,
            )
            self.canvas.pack(fill="both", expand=True)
            self.canvas.bind("<Configure>", lambda _event: self._redraw_tk_plot())
            self.canvas.bind("<MouseWheel>", self._on_tk_spectrum_wheel)
            self.canvas.bind("<Button-4>", self._on_tk_spectrum_wheel)
            self.canvas.bind("<Button-5>", self._on_tk_spectrum_wheel)
            self.canvas.bind("<Motion>", self._on_tk_spectrum_motion)
            self.canvas.bind("<Leave>", self._on_tk_spectrum_leave)
            self.canvas.bind("<ButtonPress-1>", self._on_tk_spectrum_press)
            self.canvas.bind("<B1-Motion>", self._on_tk_spectrum_drag)
            self.canvas.bind("<ButtonRelease-1>", self._on_tk_spectrum_release)
            self.tk_plot_frame = None
            self._draw_tk_empty_plot(f"Matplotlib unavailable: {exc}")
            self._log(
                "-> Matplotlib is unavailable; using Tk fallback for live "
                f"spectrum plot: {type(exc).__name__}: {exc}"
            )
            return

        self.figure = Figure(figsize=(8, 4.4), dpi=100)
        self.axes = self.figure.add_subplot(111)
        self.axes.set_xlabel("Wavelength (nm)", fontsize=12)
        self.axes.tick_params(labelsize=11)
        self._update_intensity_axis_label()
        self.axes.grid(True, alpha=0.25)
        (self.line,) = self.axes.plot([], [], color="#1565c0", linewidth=1.2)
        self.spectrum_cursor_line = self.axes.axvline(
            0, color="#475467", linestyle="--", linewidth=0.9, visible=False
        )
        (self.spectrum_cursor_point,) = self.axes.plot(
            [], [], marker="o", markersize=7, markerfacecolor="white",
            markeredgecolor="#1565c0", markeredgewidth=1.5, linestyle="none",
            visible=False,
        )
        self.spectrum_cursor_label = self.axes.annotate(
            "", xy=(0, 0), xytext=(9, 9), textcoords="offset points",
            bbox={"boxstyle": "round,pad=0.35", "fc": "white", "ec": "#98a2b3", "alpha": 0.96},
            fontsize=10, visible=False,
        )
        self.figure.tight_layout()

        self.canvas = FigureCanvasTkAgg(self.figure, master=self.frame)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.canvas.mpl_connect("scroll_event", self._on_mpl_spectrum_wheel)
        self.canvas.mpl_connect("motion_notify_event", self._on_mpl_spectrum_motion)
        self.canvas.mpl_connect("button_press_event", self._on_mpl_spectrum_press)
        self.canvas.mpl_connect("button_release_event", self._on_mpl_spectrum_release)
        self.canvas.draw_idle()

    def _reset_spectrum_interaction(self, *_args):
        self.spectrum_x_view = None
        self.spectrum_drag = None
        self.spectrum_hover_index = None
        self.spectrum_pinned_index = None
        if getattr(self, "plot_backend", None) == "tk":
            self._redraw_tk_plot()

    @staticmethod
    def _spectrum_nearest_index(wavelengths, wavelength):
        if len(wavelengths) == 0:
            return None
        return min(range(len(wavelengths)), key=lambda index: abs(wavelengths[index] - wavelength))

    def _spectrum_zoom(self, center, factor):
        frame = getattr(self, "tk_plot_frame", None)
        if getattr(self, "plot_backend", None) != "tk":
            frame = (self.line.get_xdata(), self.line.get_ydata())
        if not frame or len(frame[0]) < 3:
            return
        wavelengths = [float(value) for value in frame[0]]
        data_min, data_max = min(wavelengths), max(wavelengths)
        view_min, view_max = self.spectrum_x_view or (data_min, data_max)
        span = view_max - view_min
        if span <= 0:
            return
        next_span = max((data_max - data_min) * 2 / (len(wavelengths) - 1),
                        min(data_max - data_min, span * factor))
        ratio = min(1.0, max(0.0, (center - view_min) / span))
        next_min = center - ratio * next_span
        next_max = next_min + next_span
        if next_min < data_min:
            next_max += data_min - next_min
            next_min = data_min
        if next_max > data_max:
            next_min -= next_max - data_max
            next_max = data_max
        self.spectrum_x_view = (next_min, next_max)

    def _on_mpl_spectrum_wheel(self, event):
        if event.inaxes is not self.axes or event.xdata is None:
            return
        self._spectrum_zoom(event.xdata, 0.75 if event.step > 0 else 1.35)
        self._redraw_current_spectrum()

    def _on_mpl_spectrum_motion(self, event):
        if event.inaxes is not self.axes or event.xdata is None:
            if self.spectrum_hover_index is not None and self.spectrum_drag is None:
                self.spectrum_hover_index = None
                self._redraw_current_spectrum()
            return
        wavelengths = list(self.line.get_xdata())
        if not wavelengths:
            return
        if self.spectrum_drag is not None:
            start_pixel, start_view = self.spectrum_drag
            axes_width = max(1.0, self.axes.bbox.width)
            delta = (start_pixel - event.x) / axes_width * (start_view[1] - start_view[0])
            data_min, data_max = min(wavelengths), max(wavelengths)
            span = start_view[1] - start_view[0]
            left = min(data_max - span, max(data_min, start_view[0] + delta))
            self.spectrum_x_view = (left, left + span)
        else:
            self.spectrum_hover_index = self._spectrum_nearest_index(wavelengths, event.xdata)
        self._redraw_current_spectrum()

    def _on_mpl_spectrum_press(self, event):
        if event.inaxes is self.axes and event.xdata is not None:
            self.spectrum_drag = (event.x, tuple(self.axes.get_xlim()))

    def _on_mpl_spectrum_release(self, event):
        if self.spectrum_drag is None:
            return
        dragged = abs(event.x - self.spectrum_drag[0]) > 3
        self.spectrum_drag = None
        if not dragged and event.inaxes is self.axes and event.xdata is not None:
            index = self._spectrum_nearest_index(list(self.line.get_xdata()), event.xdata)
            self.spectrum_pinned_index = None if index == self.spectrum_pinned_index else index
        self._redraw_current_spectrum()

    def _redraw_current_spectrum(self):
        if getattr(self, "plot_backend", None) == "tk":
            self._redraw_tk_plot()
        elif getattr(self, "canvas", None) is not None:
            self._draw_spectrum_cursor()
            self.canvas.draw_idle()

    def _draw_spectrum_cursor(self):
        index = self.spectrum_pinned_index
        if index is None:
            index = self.spectrum_hover_index
        wavelengths = list(self.line.get_xdata())
        intensities = list(self.line.get_ydata())
        visible = index is not None and 0 <= index < len(wavelengths)
        self.spectrum_cursor_line.set_visible(visible)
        self.spectrum_cursor_point.set_visible(visible)
        self.spectrum_cursor_label.set_visible(visible)
        if visible:
            wavelength, intensity = float(wavelengths[index]), float(intensities[index])
            self.spectrum_cursor_line.set_xdata([wavelength, wavelength])
            self.spectrum_cursor_point.set_data([wavelength], [intensity])
            self.spectrum_cursor_label.xy = (wavelength, intensity)
            self.spectrum_cursor_label.set_text(f"({wavelength:.1f}, {intensity:.2f})")

    def _update_intensity_axis_label(self):
        if getattr(self, "plot_backend", None) == "tk":
            self._redraw_tk_plot()
            return
        if not hasattr(self, "axes"):
            return
        if self.dark_correction.get():
            self.axes.set_ylabel("Dark-corrected intensity (counts)", fontsize=12)
        else:
            self.axes.set_ylabel("Raw intensity (counts)", fontsize=12)
        if getattr(self, "canvas", None) is not None:
            self.canvas.draw_idle()

    def _build_demo_frame(self, sample_index):
        band_start = int(self.band.get().split("-")[0])
        wavelengths = [band_start + (index * 0.5) for index in range(201)]
        center = band_start + 50 + 8 * math.sin(sample_index / 8)
        width = 9 + 2 * math.sin(sample_index / 13)
        baseline = 120 + 12 * math.sin(sample_index / 4)
        intensities = []
        for wavelength in wavelengths:
            peak = 950 * math.exp(-((wavelength - center) ** 2) / (2 * width ** 2))
            noise = random.uniform(-18, 18)
            intensities.append(round(max(0, baseline + peak + noise), 3))
        return {
            "wavelength": wavelengths,
            "intensity": intensities,
            "timestamp": time.time(),
        }

    def _frame_to_measurement(self, frame):
        return frame_to_measurement(frame)

    def _build_live_configuration_snapshot(self):
        app = self.frame.winfo_toplevel()
        if not getattr(self, "_sequence_run_id", None):
            self._sequence_run_id = create_sequence_run_id(self.device_id, "live")
        return build_configuration_from_state(
            device_id=self.device_id,
            sequence_run_id=self._sequence_run_id,
            peripheral_state=getattr(app, "peripheral_state", {}),
            integration_time=self.integration_time.get(),
            scans_avg=self.scans_avg.get(),
            smooth=self.smooth.get(),
            xtiming=self.xtiming.get(),
            dark_correction=getattr(
                self,
                "_cloud_dark_correction",
                self._active_dark_correction,
            ),
            wavelength=self.band.get(),
            repetitions=1,
        )

    def _refresh_device_configuration_if_needed(self):
        if self._capturing_dark:
            return
        try:
            current_configuration = self._build_live_configuration_snapshot()
        except Exception as exc:
            self._device_configuration_status = "failed"
            self._log(
                "-> Firestore device configuration could not be prepared: "
                f"{exc}"
            )
            return

        previous_configuration = getattr(self, "_measurement_configuration", None)
        if previous_configuration is None:
            self._measurement_configuration = current_configuration
            if self._device_configuration_status == "idle":
                self._prepare_device_configuration(configuration=current_configuration)
            return

        try:
            previous_signature = configuration_signature(previous_configuration)
            current_signature = configuration_signature(current_configuration)
        except Exception as exc:
            self._device_configuration_status = "failed"
            self._log(
                "-> Firestore device configuration signature failed: "
                f"{exc}"
            )
            return

        if current_signature == previous_signature:
            return

        self._measurement_configuration = current_configuration
        self.device_configuration_id = None
        self.state.pop("device_configuration_id", None)
        self._device_configuration_status = "idle"
        self._prepare_device_configuration(configuration=current_configuration)

    def _queue_ingestion_measurement(self, frame):
        wavelengths = frame.get("wavelength", [])
        intensities = frame.get("intensity", [])
        if not wavelengths or len(wavelengths) != len(intensities):
            return
        self._refresh_device_configuration_if_needed()
        if self._device_configuration_status == "idle":
            self._prepare_device_configuration()
        if self._device_configuration_status == "failed":
            return
        with self.pending_lock:
            self.pending_measurements.append(self._frame_to_measurement(frame))

    def _prepare_device_configuration(self, configuration=None):
        """Resolve Firestore once while the spectrometer prepares its background."""
        if self._device_configuration_status != "idle":
            return
        try:
            if configuration is None:
                configuration = self._build_live_configuration_snapshot()
        except Exception as exc:
            self._device_configuration_status = "failed"
            self._log(
                "-> Firestore device configuration could not be prepared: "
                f"{exc}"
            )
            return

        self._measurement_configuration = configuration
        self._device_configuration_status = "pending"
        measurement_run_token = self._measurement_run_token

        def persist():
            try:
                document_id, created = self._ensure_device_configuration(configuration)
                error = None
            except Exception as exc:
                document_id, created, error = None, False, exc

            def finish():
                if measurement_run_token is not self._measurement_run_token:
                    return
                if error is not None:
                    self._device_configuration_status = "failed"
                    self._log(
                        "-> Firestore device configuration failed after retry; "
                        f"BigQuery ingestion remains blocked: {error}"
                    )
                    session = self.live_session
                    if session is not None and session.is_running():
                        session.request_stop()
                    return
                self.device_configuration_id = document_id
                self.state["device_configuration_id"] = document_id
                self._device_configuration_status = "ready"
                action = "created" if created else "reused"
                self._log(
                    f"-> Firestore device configuration {action}: {document_id}"
                )
                self._release_measurement_if_ready()
                with self.pending_lock:
                    has_measurements = bool(self.pending_measurements)
                if has_measurements:
                    self._flush_ingestion_batch(
                        force=True,
                        active=self.running,
                        status="active" if self.running else "completed",
                    )

            try:
                self.frame.after(0, finish)
            except Exception:
                finish()

        threading.Thread(target=persist, daemon=True).start()

    def _release_measurement_if_ready(self):
        """Open the normal acquisition gate after worker and Firestore are ready."""
        if self.demo_mode or self._capturing_dark:
            return False
        if self._device_configuration_status != "ready":
            return False
        if not getattr(self, "_measurement_worker_ready", False):
            return False
        session = self.live_session
        if session is None or not session.is_running():
            return False
        try:
            session.begin_measurement()
        except Exception as exc:
            self._device_configuration_status = "failed"
            self.status.set("Measurement start failed")
            self._log(f"-> Spectrometer measurement could not start: {exc}")
            session.request_stop()
            return False
        self.status.set(f"Live: {self.band.get()} nm — max 2 updates/s")
        return True

    def _ensure_device_configuration(self, configuration):
        """Resolve the configuration with one queued retry on failure."""
        signature = configuration_signature(configuration)
        with self._device_configuration_lock:
            known_id = self._device_configuration_ids.get(signature)
            if known_id is not None:
                return known_id, False
            # Keep resolution serialized across upload threads so two batches
            # cannot race and create duplicate documents for one signature.
            document_id, created = ensure_device_configuration_with_retry(
                configuration,
                logger=self._log,
            )
            self._device_configuration_ids[signature] = document_id
        return document_id, created

    def _flush_ingestion_batch(
        self,
        force=False,
        active=None,
        status=None,
        allow_empty=False,
    ):
        elapsed = time.monotonic() - self.last_ingestion_flush
        if not force and elapsed < self.BIGQUERY_BATCH_SECONDS:
            return

        with self.pending_lock:
            if (
                self.pending_measurements
                and self._device_configuration_status != "ready"
            ):
                return False
            measurements = self.pending_measurements
            self.pending_measurements = []
            configuration_id = self.device_configuration_id
            run_token = self._measurement_run_token
            retries = getattr(self, "_failed_bigquery_payloads", [])
            self._failed_bigquery_payloads = []

        for retry in retries:
            threading.Thread(target=self._submit_bigquery_payload, args=(retry,), daemon=True).start()

        measurements.sort(key=lambda item: item.get("captured_at", 0))

        self.last_ingestion_flush = time.monotonic()
        if not measurements and not allow_empty:
            return

        payload = {
            "measurements": measurements,
            "configuration_id": configuration_id,
            "run_token": run_token,
        }
        threading.Thread(
            target=self._submit_bigquery_payload,
            args=(payload,),
            daemon=True,
        ).start()

    def _submit_bigquery_payload(self, payload):
        """Submit one chronological batch to an isolated cloud process."""
        measurements = payload.get("measurements", [])
        if not measurements:
            return None
        configuration_id = payload.get("configuration_id")
        if configuration_id is None and self._device_configuration_status != "ready":
            self._log(
                "-> BigQuery write skipped: Firestore device configuration is not ready"
            )
            return None
        configuration_id = configuration_id or self.device_configuration_id
        run_token = payload.get("run_token", self._measurement_run_token)

        def retain_failed_batch():
            with self.pending_lock:
                if run_token is self._measurement_run_token:
                    self.pending_measurements = measurements + self.pending_measurements
                else:
                    if not hasattr(self, "_failed_bigquery_payloads"):
                        self._failed_bigquery_payloads = []
                    self._failed_bigquery_payloads.append({
                        "measurements": measurements,
                        "configuration_id": configuration_id,
                        "run_token": run_token,
                    })

        lock = getattr(self, "_bigquery_executor_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._bigquery_executor_lock = lock
        try:
            with lock:
                executor = getattr(self, "_bigquery_executor", None)
                if executor is None:
                    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                    self._bigquery_executor = executor
                future = executor.submit(
                    write_bigquery_measurements,
                    measurements,
                    configuration_id,
                )
                futures = getattr(self, "_bigquery_futures", None)
                if futures is None:
                    futures = set()
                    self._bigquery_futures = futures
                futures.add(future)
        except Exception as exc:
            retain_failed_batch()
            self._log(f"-> BigQuery upload process could not start: {exc}")
            return None

        def completed(done):
            with lock:
                self._bigquery_futures.discard(done)
            try:
                uploaded = done.result()
            except Exception as exc:
                uploaded = False
                self._log(f"-> BigQuery upload process failed: {exc}")
            if uploaded:
                self._log(
                    "-> BigQuery: live batch uploaded asynchronously "
                    f"({len(measurements)} measurements)"
                )
                return
            # Preserve failed data at the front so the next timed flush retries
            # it before measurements captured later.
            retain_failed_batch()
            self._log("-> BigQuery: live batch retained in memory for retry")

        future.add_done_callback(completed)
        return future

    def _write_bigquery_payload(self, payload):
        if (
            payload.get("measurements")
            and not payload.get("configuration_id")
            and self._device_configuration_status != "ready"
        ):
            self._log(
                "-> BigQuery write skipped: Firestore device configuration is not ready"
            )
            return False
        return write_bigquery_measurements(
            payload.get("measurements", []),
            payload.get("configuration_id") or getattr(self, "device_configuration_id", None),
            logger=self._log,
        )

    def _begin_live_run(self):
        """Start a new identity without relabelling batches from an earlier run."""
        with self.pending_lock:
            if self.pending_measurements and self.device_configuration_id:
                if not hasattr(self, "_failed_bigquery_payloads"):
                    self._failed_bigquery_payloads = []
                self._failed_bigquery_payloads.append({
                    "measurements": self.pending_measurements,
                    "configuration_id": self.device_configuration_id,
                    "run_token": self._measurement_run_token,
                })
            self.pending_measurements = []
            self._measurement_run_token = object()
            self._sequence_run_id = create_sequence_run_id(self.device_id, "live")

    def _start_demo_live(self, reason):
        self.demo_stop_event.clear()
        self.demo_mode = True
        self.running = True
        self.state["running"] = True
        self._notify_peripheral_state_changed()
        self._begin_live_run()
        self.device_configuration_id = None
        self._measurement_configuration = None
        self._device_configuration_status = "idle"
        self.state.pop("device_configuration_id", None)
        self.last_ingestion_flush = time.monotonic()
        self.last_frame_timestamp = None
        self.observed_frame_rate = None
        self.status.set(f"Demo live: {self.band.get()} nm")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        for widget in self.input_widgets:
            widget.configure(state="disabled")
        self._update_intensity_axis_label()
        self._log(f"-> Live spectrometer demo started: {reason}")
        self._log(f"-> BigQuery target: {self.BIGQUERY_TABLE}")
        self.demo_thread = threading.Thread(target=self._demo_live_loop, daemon=True)
        self.demo_thread.start()

    def _demo_live_loop(self):
        sample_index = 0
        while not self.demo_stop_event.is_set():
            frame = self._build_demo_frame(sample_index)
            sample_index += 1
            self._queue_ingestion_measurement(frame)
            self.frame.after(0, lambda current=frame: self._update_demo_frame(current))
            self._flush_ingestion_batch()
            interval = max(0.5, int(self.integration_time.get()) / 1000.0)
            self.demo_stop_event.wait(interval)
        self.running = False
        self._flush_ingestion_batch(
            force=True,
            active=False,
            status="completed",
            allow_empty=True,
        )

    def _update_demo_frame(self, frame):
        if not self.running or not self.demo_mode:
            return
        self.display_frame(frame)
        frame_timestamp = frame.get("timestamp")
        if isinstance(frame_timestamp, (int, float)):
            if self.last_frame_timestamp is not None:
                elapsed = frame_timestamp - self.last_frame_timestamp
                if elapsed > 0:
                    self.observed_frame_rate = 1.0 / elapsed
            self.last_frame_timestamp = frame_timestamp
        if self.observed_frame_rate:
            self.status.set(
                f"Demo live: {self.band.get()} nm - {self.observed_frame_rate:.2f} updates/s"
            )

    def start(self):
        if self.state.get("schedule_reserved"):
            self._log("-> Live spectrometer start blocked: reserved by Schedule")
            return
        if self.state.get("running") and not self.running:
            self._log("-> Live spectrometer start blocked: spectrometer is already in use")
            return
        if self.running or self.figure is None:
            return

        capture_dark = bool(self.dark_correction.get())
        if capture_dark and not messagebox.askokcancel(
            "Dark measurement",
            "Turn off the plasma discharge before capturing the dark reference, then press Okay to continue.",
            parent=self.frame.winfo_toplevel(),
        ):
            self._log("-> Live spectrometer dark capture cancelled")
            return

        self._start_hardware_live(
            dark_correction=False,
            capture_dark=capture_dark,
        )

    def _start_hardware_live(
        self,
        dark_correction,
        capture_dark=False,
        preserve_run=False,
    ):
        """Start a background or normal worker within one logical live run."""

        if self.state.get("schedule_reserved"):
            self._log("-> Live spectrometer start blocked: reserved by Schedule")
            return False

        try:
            from gelp.hardware.spectrometers.backend import LiveSpectrometerSession

            self.live_session = LiveSpectrometerSession()
            self.process = self.live_session.start(
                wavelength=self.band.get(),
                integration_time=self.integration_time.get(),
                scans_avg=self.scans_avg.get(),
                smooth=self.smooth.get(),
                xtiming=self.xtiming.get(),
                rate_hz=2,
                dark_correction=dark_correction,
                dark_only=capture_dark,
            )
            self.message_queue = self.live_session.messages
        except RuntimeError as exc:
            self.live_session = None
            self.process = None
            if capture_dark:
                self.status.set("Dark capture failed")
                self._log(
                    "-> Dark reference could not be captured; measurement was not started: "
                    f"{exc}"
                )
                return False
            self._start_demo_live(str(exc))
            return False
        except Exception as exc:
            self.live_session = None
            self.status.set("Start failed")
            self._log(f"-> Live spectrometer start failed: {exc}")
            return False

        self.running = True
        self.state["running"] = True
        self._notify_peripheral_state_changed()
        self.demo_mode = False
        self._active_dark_correction = bool(dark_correction)
        self._capturing_dark = bool(capture_dark)
        self._dark_capture_in_progress = False
        self._measurement_worker_ready = False
        if not preserve_run:
            self._begin_live_run()
            self.device_configuration_id = None
            self._measurement_configuration = None
            self._device_configuration_status = "idle"
            self._cloud_dark_correction = bool(dark_correction or capture_dark)
            self.state.pop("device_configuration_id", None)
            self.last_ingestion_flush = time.monotonic()
            self.last_frame_timestamp = None
            self.observed_frame_rate = None
        phase = "dark reference" if capture_dark else self.band.get()
        self.status.set(f"Starting {phase}...")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        for widget in self.input_widgets:
            widget.configure(state="disabled")

        self._update_intensity_axis_label()
        correction_text = "dark correction on" if dark_correction else "raw intensity"
        self._log(
            f"-> Live spectrometer {self.band.get()}: starting live plot "
            f"(max 2 updates/s, limited by measurement time, {correction_text})"
        )
        if not preserve_run:
            # Firestore and the optional raw background acquisition progress in
            # parallel. The normal measurement waits for both prerequisites.
            self._prepare_device_configuration()
        self._schedule_poll()
        return True

    def _schedule_poll(self):
        if self.frame.winfo_exists():
            self.poll_job = self.frame.after(100, self._poll_messages)

    def _poll_messages(self):
        received_frames = []
        while True:
            try:
                source, line = self.message_queue.get_nowait()
            except queue.Empty:
                break

            if source == "stdout" and line.startswith(self.FRAME_PREFIX):
                try:
                    received_frames.append(
                        json.loads(line[len(self.FRAME_PREFIX):])
                    )
                except Exception as exc:
                    self._log(f"-> Live plot frame error: {exc}")
            elif source == "stdout" and line.startswith(self.STATUS_PREFIX):
                try:
                    status = json.loads(line[len(self.STATUS_PREFIX):])
                    if status.get("ok"):
                        if self._capturing_dark:
                            try:
                                self.live_session.begin_measurement()
                            except Exception as exc:
                                self.status.set("Dark capture failed")
                                self._log(
                                    "-> Dark reference could not start after confirmation: "
                                    f"{exc}"
                                )
                                self.live_session.request_stop()
                                continue
                            self.status.set("Capturing dark reference...")
                            continue
                        if self._active_dark_correction and not status.get(
                            "dark_correction", False
                        ):
                            self.status.set("Dark correction unavailable")
                            self._log(
                                "-> Corrected measurement blocked: the worker could not "
                                "apply the captured dark reference"
                            )
                            if self.live_session is not None:
                                self.live_session.request_stop()
                            continue
                        self._measurement_worker_ready = True
                        if not self._release_measurement_if_ready():
                            self.status.set("Waiting for Firestore configuration...")
                    else:
                        self.status.set("Worker error")
                        self._log(
                            f"-> Live spectrometer error: {status.get('error')}"
                        )
                except Exception:
                    pass
            elif source == "stderr" and line:
                self._log(f"-> Live spectrometer: {line}")

        for current_frame in received_frames:
            if self._capturing_dark:
                self._capture_dark_frame(current_frame)
                break

            # The worker is already capped at 2 Hz. Process every emitted frame
            # instead of collapsing a polling cycle to only its newest value.
            self.display_frame(current_frame)
            self._queue_ingestion_measurement(current_frame)
            self._flush_ingestion_batch()
            self.last_plot_update = time.monotonic()
            frame_timestamp = current_frame.get("timestamp")
            if isinstance(frame_timestamp, (int, float)):
                if self.last_frame_timestamp is not None:
                    elapsed = frame_timestamp - self.last_frame_timestamp
                    if elapsed > 0:
                        self.observed_frame_rate = 1.0 / elapsed
                self.last_frame_timestamp = frame_timestamp
            if self.observed_frame_rate:
                self.status.set(
                    f"Live: {self.band.get()} nm — {self.observed_frame_rate:.2f} updates/s "
                    "(target 2 Hz, measurement-time limited)"
                )
            else:
                self.status.set(
                    f"Live: {self.band.get()} nm — measuring (target 2 Hz)"
                )

        if self.process is not None and self.process.poll() is not None:
            if self.running:
                return_code = self.process.returncode
                self._finish_stop(
                    f"Stopped (worker exit {return_code})"
                    if return_code
                    else "Stopped"
                )
            return
        if self.running:
            self._schedule_poll()

    def _capture_dark_frame(self, frame):
        """Persist exactly one raw dark frame before starting corrected live data."""
        if self._dark_capture_in_progress:
            return
        self._dark_capture_in_progress = True
        self.status.set("Saving dark reference...")
        self.display_frame(frame)
        run_token = self._measurement_run_token
        session = self.live_session
        band = self.band.get()
        integration_time = self.integration_time.get()
        smooth = self.smooth.get()
        xtiming = self.xtiming.get()
        # The worker is now owned by the persistence thread.  Detaching its
        # process prevents the regular poll loop from treating the intentional
        # one-frame shutdown as an unexpected end of the whole measurement.
        self.process = None

        def persist_dark():
            error = None
            dark_path = None
            try:
                from gelp.hardware.spectrometers.backend import save_dark_reference_frame

                dark_path = save_dark_reference_frame(
                    frame,
                    wavelength=band,
                    integration_time=integration_time,
                    smooth=smooth,
                    xtiming=xtiming,
                )
            except Exception as exc:
                error = exc
            finally:
                try:
                    session.stop()
                except Exception as exc:
                    if error is None:
                        error = exc

            def finish():
                if run_token is not self._measurement_run_token or not self.running:
                    return
                self.process = None
                self.live_session = None
                if error is not None:
                    self._log(f"-> Dark reference capture failed: {error}")
                    self._finish_stop("Dark capture failed")
                    return
                self._log(f"-> Dark reference saved locally: {dark_path}")
                self._capturing_dark = False
                if self.poll_job is not None:
                    try:
                        self.frame.after_cancel(self.poll_job)
                    except Exception:
                        pass
                    self.poll_job = None
                if not self._start_hardware_live(
                    dark_correction=True,
                    capture_dark=False,
                    preserve_run=True,
                ):
                    self._finish_stop("Corrected measurement failed")

            try:
                self.frame.after(0, finish)
            except Exception:
                finish()

        threading.Thread(target=persist_dark, daemon=True).start()

    def _update_plot(self, frame):
        wavelengths = frame.get("wavelength", [])
        intensities = frame.get("intensity", [])
        if not wavelengths or len(wavelengths) != len(intensities):
            return

        if getattr(self, "plot_backend", None) == "tk":
            self.tk_plot_frame = (list(wavelengths), list(intensities))
            if self.spectrum_x_view is None:
                self.spectrum_hover_index = None
                self.spectrum_pinned_index = None
            self._redraw_tk_plot()
            return

        old_view = self.spectrum_x_view or tuple(self.axes.get_xlim())
        self.line.set_data(wavelengths, intensities)
        data_min, data_max = min(wavelengths), max(wavelengths)
        span = min(data_max - data_min, old_view[1] - old_view[0])
        if self.spectrum_x_view is None or span <= 0:
            self.spectrum_x_view = (data_min, data_max)
        else:
            left = min(data_max - span, max(data_min, old_view[0]))
            self.spectrum_x_view = (left, left + span)
        self.axes.set_xlim(*self.spectrum_x_view)
        visible_intensities = [
            intensity for wavelength, intensity in zip(wavelengths, intensities)
            if self.spectrum_x_view[0] <= wavelength <= self.spectrum_x_view[1]
        ] or list(intensities)
        y_min = min(visible_intensities)
        y_max = max(visible_intensities)
        margin = max(1.0, (y_max - y_min) * 0.08)
        self.axes.set_ylim(y_min - margin, y_max + margin)
        self._draw_spectrum_cursor()
        self.canvas.draw_idle()

    def display_frame(self, frame, dark_correction=None):
        """Render an existing frame without acquiring or ingesting it."""
        if dark_correction is not None:
            requested = bool(dark_correction)
            if bool(self.dark_correction.get()) != requested:
                self.dark_correction.set(requested)
                self._update_intensity_axis_label()
        self._update_plot(frame)

    def _draw_tk_empty_plot(self, message="Waiting for spectrum data"):
        if getattr(self, "plot_backend", None) != "tk":
            return
        self.canvas.delete("all")
        width = max(1, self.canvas.winfo_width())
        height = max(1, self.canvas.winfo_height())
        self.canvas.create_text(
            width / 2,
            height / 2,
            text=message,
            fill="#555555",
            font=BASE_FONT,
        )

    def _redraw_tk_plot(self):
        if getattr(self, "plot_backend", None) != "tk":
            return
        if not self.tk_plot_frame:
            self._draw_tk_empty_plot()
            return

        wavelengths, intensities = self.tk_plot_frame
        if not wavelengths or len(wavelengths) != len(intensities):
            self._draw_tk_empty_plot()
            return

        self.canvas.delete("all")
        width = max(1, self.canvas.winfo_width())
        height = max(1, self.canvas.winfo_height())
        left, right, top, bottom = 62, 18, 18, 46
        plot_width = max(1, width - left - right)
        plot_height = max(1, height - top - bottom)

        data_min = min(wavelengths)
        data_max = max(wavelengths)
        if self.spectrum_x_view is None:
            self.spectrum_x_view = (data_min, data_max)
        x_min = max(data_min, self.spectrum_x_view[0])
        x_max = min(data_max, self.spectrum_x_view[1])
        if x_max <= x_min:
            x_min, x_max = data_min, data_max
            self.spectrum_x_view = (x_min, x_max)
        visible_intensities = [
            intensity for wavelength, intensity in zip(wavelengths, intensities)
            if x_min <= wavelength <= x_max
        ] or list(intensities)
        y_min = min(visible_intensities)
        y_max = max(visible_intensities)
        if x_max == x_min:
            x_max = x_min + 1.0
        if y_max == y_min:
            y_max = y_min + 1.0
        y_margin = max(1.0, (y_max - y_min) * 0.08)
        y_min -= y_margin
        y_max += y_margin

        x0, y0 = left, height - bottom
        x1, y1 = width - right, top
        self.canvas.create_rectangle(x0, y1, x1, y0, outline="#bdbdbd")

        for step in range(6):
            fraction = step / 5
            x = x0 + plot_width * fraction
            y = y0 - plot_height * fraction
            self.canvas.create_line(x, y1, x, y0, fill="#eeeeee")
            self.canvas.create_line(x0, y, x1, y, fill="#eeeeee")

        points = []
        for wavelength, intensity in zip(wavelengths, intensities):
            if wavelength < x_min or wavelength > x_max:
                continue
            x = x0 + ((wavelength - x_min) / (x_max - x_min)) * plot_width
            y = y0 - ((intensity - y_min) / (y_max - y_min)) * plot_height
            points.extend((x, y))
        if len(points) >= 4:
            self.canvas.create_line(*points, fill="#1565c0", width=2)

        selected_index = self.spectrum_pinned_index
        if selected_index is None:
            selected_index = self.spectrum_hover_index
        if selected_index is not None and 0 <= selected_index < len(wavelengths):
            wavelength = float(wavelengths[selected_index])
            intensity = float(intensities[selected_index])
            if x_min <= wavelength <= x_max:
                x = x0 + ((wavelength - x_min) / (x_max - x_min)) * plot_width
                y = y0 - ((intensity - y_min) / (y_max - y_min)) * plot_height
                self.canvas.create_line(x, y1, x, y0, fill="#475467", dash=(4, 3))
                self.canvas.create_oval(x - 5, y - 5, x + 5, y + 5,
                                        fill="white", outline="#1565c0", width=2)
                label = f"({wavelength:.1f}, {intensity:.2f})"
                self.canvas.create_rectangle(x + 9, y - 28, x + 145, y - 4,
                                             fill="white", outline="#98a2b3")
                self.canvas.create_text(x + 15, y - 16, text=label,
                                        fill="#17202a", anchor="w", font=("Arial", 9))

        label_y = (
            "Dark-corrected intensity (counts)"
            if self.dark_correction.get()
            else "Raw intensity (counts)"
        )
        self.canvas.create_text(
            width / 2,
            height - 16,
            text="Wavelength (nm)",
            fill="#222222",
            font=BASE_FONT,
        )
        self.canvas.create_text(
            16,
            height / 2,
            text=label_y,
            fill="#222222",
            font=BASE_FONT,
            angle=90,
        )
        self.canvas.create_text(
            x0,
            height - 31,
            text=f"{x_min:.0f}",
            fill="#444444",
            font=BASE_FONT,
            anchor="w",
        )
        self.canvas.create_text(
            x1,
            height - 31,
            text=f"{x_max:.0f}",
            fill="#444444",
            font=BASE_FONT,
            anchor="e",
        )
        self.canvas.create_text(
            58,
            y1,
            text=f"{y_max:.0f}",
            fill="#444444",
            font=BASE_FONT,
            anchor="e",
        )
        self.canvas.create_text(
            58,
            y0,
            text=f"{y_min:.0f}",
            fill="#444444",
            font=BASE_FONT,
            anchor="e",
        )

    def _tk_plot_coordinates(self, event):
        width, height = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        left, right, top, bottom = 62, 18, 18, 46
        if event.x < left or event.x > width - right or event.y < top or event.y > height - bottom:
            return None
        wavelengths, _ = self.tk_plot_frame or ([], [])
        if not wavelengths:
            return None
        view_min, view_max = self.spectrum_x_view or (min(wavelengths), max(wavelengths))
        wavelength = view_min + ((event.x - left) / max(1, width - left - right)) * (view_max - view_min)
        return wavelength

    def _on_tk_spectrum_wheel(self, event):
        center = self._tk_plot_coordinates(event)
        if center is None:
            return "break"
        direction = 1 if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0 else -1
        self._spectrum_zoom(center, 0.75 if direction > 0 else 1.35)
        self._redraw_tk_plot()
        return "break"

    def _on_tk_spectrum_motion(self, event):
        wavelength = self._tk_plot_coordinates(event)
        if wavelength is None:
            if self.spectrum_hover_index is not None and self.spectrum_drag is None:
                self.spectrum_hover_index = None
                self._redraw_tk_plot()
            return
        wavelengths = self.tk_plot_frame[0]
        if self.spectrum_drag is not None:
            start_x, start_view = self.spectrum_drag
            width = max(1, self.canvas.winfo_width() - 80)
            delta = (start_x - event.x) / width * (start_view[1] - start_view[0])
            data_min, data_max = min(wavelengths), max(wavelengths)
            span = start_view[1] - start_view[0]
            left = min(data_max - span, max(data_min, start_view[0] + delta))
            self.spectrum_x_view = (left, left + span)
        else:
            self.spectrum_hover_index = self._spectrum_nearest_index(wavelengths, wavelength)
        self._redraw_tk_plot()

    def _on_tk_spectrum_leave(self, _event):
        if self.spectrum_drag is None and self.spectrum_hover_index is not None:
            self.spectrum_hover_index = None
            self._redraw_tk_plot()

    def _on_tk_spectrum_press(self, event):
        if self._tk_plot_coordinates(event) is not None:
            self.spectrum_drag = (event.x, tuple(self.spectrum_x_view))

    def _on_tk_spectrum_drag(self, event):
        self._on_tk_spectrum_motion(event)

    def _on_tk_spectrum_release(self, event):
        if self.spectrum_drag is None:
            return
        start_x, _start_view = self.spectrum_drag
        was_dragged = abs(event.x - start_x) > 3
        self.spectrum_drag = None
        wavelength = self._tk_plot_coordinates(event)
        if not was_dragged and wavelength is not None:
            index = self._spectrum_nearest_index(self.tk_plot_frame[0], wavelength)
            self.spectrum_pinned_index = None if index == self.spectrum_pinned_index else index
        self._redraw_tk_plot()

    def stop(self):
        if not self.running:
            return
        self.status.set("Stopping...")
        if self.demo_mode:
            self.demo_stop_event.set()
            self._finish_stop("Stopped")
            return
        session = self.live_session
        if session is not None and session.is_running():
            session.request_stop()
            threading.Thread(
                target=self._wait_for_stop, args=(session,), daemon=True
            ).start()
        else:
            self._finish_stop("Stopped")

    def _wait_for_stop(self, session):
        try:
            session.stop()
        except Exception as exc:
            self._log(f"-> Live spectrometer stop error: {exc}")
        try:
            self.frame.after(0, lambda: self._finish_stop("Stopped"))
        except Exception:
            pass

    def _finish_stop(self, status):
        was_running = self.running
        self.running = False
        self._measurement_run_token = object()
        self.state["running"] = False
        self._notify_peripheral_state_changed()
        self.demo_mode = False
        self._capturing_dark = False
        self._dark_capture_in_progress = False
        if was_running:
            self._flush_ingestion_batch(
                force=True,
                active=False,
                status="completed",
                allow_empty=True,
            )
        self.process = None
        self.live_session = None
        self.status.set(status)
        self.start_button.configure(state="disabled" if self.state.get("schedule_reserved") else "normal")
        self.stop_button.configure(state="disabled")
        for widget in self.input_widgets:
            if isinstance(widget, ttk.Combobox):
                widget.configure(state="readonly")
            else:
                widget.configure(state="normal")
        self._log("-> Live spectrometer stopped")

    def _on_destroy(self, event):
        if event.widget is self.frame:
            was_running = self.running
            if self.demo_mode:
                self.demo_stop_event.set()
            process = self.process
            session = self.live_session
            self.running = False
            self.state["running"] = False
            self.state["status"] = "Stopped"
            if was_running:
                self._flush_ingestion_batch(
                    force=True,
                    active=False,
                    status="completed",
                    allow_empty=True,
                )
            if session is not None:
                session.request_stop()
            elif process is not None and process.poll() is None:
                process.terminate()
            executor = getattr(self, "_bigquery_executor", None)
            self._bigquery_executor = None
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=False)

    def pack(self, **kwargs):
        self.frame.pack(**kwargs)

    def grid(self, **kwargs):
        self.frame.grid(**kwargs)
