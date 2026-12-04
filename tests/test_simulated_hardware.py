import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import numpy as np

from gelp.hardware.positioning.duet_backend import PositioningBackend
from gelp.hardware.pumps import labmate4_controller as pump_mod
from gelp.hardware.pumps.labmate4_controller import (
    chanInitFlowRateMode,
    convert_flow_rate,
    handle_flow_rate_and_unit_transition,
    is_flow_rate_valid,
    pump_chan_set_safe,
)
from gelp.hardware.spectrometers.backend import (
    LIVE_FRAME_PREFIX,
    LIVE_STATUS_PREFIX,
    LiveSpectrometerSession,
    SpectrometerBackend,
    build_live_worker_command,
    save_dark_reference_frame,
    save_live_spectrum_frame,
)
from gelp.hardware.spectrometers.stellar_spectrometer import save_dark_reference
from gelp.hardware.valves.individual_valve_controller import (
    control_multiple_valves,
    control_valve,
    valve_setup,
)
from gelp.hardware.valves.mpv_controller import Valve, jog_valve_degrees


class SimulatedHardwareTests(unittest.TestCase):
    def test_simulated_pump_start_is_fast_and_preserves_registers(self):
        with patch.object(pump_mod, "instrument", None), redirect_stdout(StringIO()):
            start = time.perf_counter()
            for channel, flow in ((1, 3960), (3, 40), (4, 40)):
                config = chanInitFlowRateMode(channel, 0, 0, 229, 0, flow, 1)
                self.assertTrue(pump_mod.pump_chan_configure_and_start(config))
                self.assertTrue(pump_mod.is_current_config_equal(config))
                self.assertEqual(pump_mod.read_register(pump_mod.register_dic[str(channel)]["start"]), 1)
            elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 1.0, f"Simulated pump setup took {elapsed:.2f} seconds")

    def test_captured_dark_has_no_peaks_and_preserves_corrected_signal(self):
        with self.assertRaisesRegex(ValueError, "without dark correction"):
            build_live_worker_command("300-400", dark_only=True, dark_correction=True)

        def capture_frame(**parameters):
            session = LiveSpectrometerSession()
            try:
                session.start(rate_hz=5.0, **parameters)
                for _ in range(40):
                    msg = session.next_message(timeout=0.5)
                    if msg and msg[0] == "stdout" and msg[1].startswith(LIVE_STATUS_PREFIX):
                        status = json.loads(msg[1][len(LIVE_STATUS_PREFIX):])
                        if status.get("status") == "ready":
                            session.begin_measurement(frame_limit=1)
                        elif status.get("status") == "error":
                            self.fail(status["error"])
                    if msg and msg[0] == "stdout" and msg[1].startswith(LIVE_FRAME_PREFIX):
                        return json.loads(msg[1][len(LIVE_FRAME_PREFIX):])
                self.fail("No spectrum received from simulated worker")
            finally:
                session.stop()

        with tempfile.TemporaryDirectory() as tmp:
            for band, peak in (("300-400", 324.75), ("500-600", 588.99)):
                with self.subTest(band=band):
                    parameters = {
                        "wavelength": band,
                        "integration_time": 50,
                        "scans_avg": 1,
                        "smooth": 2,
                        "xtiming": 3,
                    }
                    dark = capture_frame(**parameters, dark_only=True)
                    wavelengths = np.asarray(dark["wavelength"])
                    dark_intensity = np.asarray(dark["intensity"])
                    baseline = 181.5 + 8 * np.sin((wavelengths - wavelengths[0]) / 25)
                    baseline = np.convolve(baseline, np.ones(5) / 5, mode="same")
                    noise = dark_intensity[10:-10] - baseline[10:-10]
                    self.assertLess(float(np.max(dark_intensity)), 220)
                    self.assertLess(abs(float(np.mean(noise))), 1)
                    self.assertGreater(float(np.std(noise)), 0.5)
                    self.assertLess(float(np.std(noise)), 4)
                    save_dark_reference(
                        dark["wavelength"],
                        dark["intensity"],
                        {
                            "wavelength": band,
                            "inttime": 50,
                            "smooth": 2,
                            "xtiming": 3,
                        },
                        directory=tmp,
                    )

                    corrected = capture_frame(
                        **parameters, dark_correction=True, dark_directory=tmp
                    )
                    wavelengths = np.asarray(corrected["wavelength"])
                    intensity = np.asarray(corrected["intensity"])
                    peak_index = int(np.argmin(np.abs(wavelengths - peak)))
                    self.assertTrue(corrected["dark_correction"])
                    self.assertGreater(float(intensity[peak_index]), 1000)
                    self.assertGreater(float(np.min(intensity)), -50)

    def test_positioning_backend_simulates_moves_and_bounds(self):
        pos = PositioningBackend()
        self.assertTrue(pos.simulate)
        pos.auto_home()
        self.assertTrue(pos.homed)
        self.assertEqual(pos.read_confirmed_position(), {"X": 0.0, "Y": 0.0, "Z": 0.0})

        moved = pos.move_to(12.5, 8.0, 15.0)
        self.assertEqual(moved, {"X": 12.5, "Y": 8.0, "Z": 15.0})

        rel = pos.move_relative("X", 0.5)
        self.assertEqual(rel, {"X": 13.0, "Y": 8.0, "Z": 15.0})

        restored = pos.restore_position({"X": 5.0, "Y": 10.0, "Z": 4.0})
        self.assertEqual(restored, {"X": 5.0, "Y": 10.0, "Z": 4.0})

        with self.assertRaises(ValueError):
            pos.move_to(99.0, 0.0, 0.0)

    def test_pump_mock_registers_and_flow_transitions(self):
        self.assertTrue(is_flow_rate_valid(3960, 1))
        self.assertFalse(is_flow_rate_valid(99000, 1))
        self.assertEqual(convert_flow_rate(40.0, 0, 1), 40)
        self.assertTrue(handle_flow_rate_and_unit_transition(1, 1, 3000))
        self.assertTrue(
            pump_chan_set_safe(
                chanInitFlowRateMode(
                    chan_id=1,
                    speed_direction=0,
                    prime_speed=0,
                    tubing_id=229,
                    back_angle=0,
                    flow_rate=3000,
                    flow_rate_unit=1,
                )
            )
        )

    def test_valves_and_mpv_simulated_motion(self):
        logs = []
        valve_setup()
        control_valve(3, 1, logger=logs.append)
        self.assertTrue(control_multiple_valves({1: 0, 3: 1}, logger=logs.append))

        valve = Valve(2, logger=logs.append)
        self.assertTrue(valve.achieved)
        self.assertEqual(valve.position, 2)
        self.assertTrue(jog_valve_degrees(15, clockwise=True, logger=logs.append))

    def test_spectrometer_measure_and_live_worker_protocol(self):
        backend = SpectrometerBackend(mode=1)
        self.assertEqual(
            backend.get_available_wavelengths(),
            ["200-300", "300-400", "400-500", "500-600"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = backend.measure(
                "300-400", integration_time=50, scans_avg=1, smooth=0, xtiming=3, output_directory=tmp
            )
            self.assertIsNotNone(csv_path)
            self.assertTrue(Path(csv_path).is_file())

            session = LiveSpectrometerSession()
            try:
                session.start(
                    wavelength="300-400",
                    integration_time=50,
                    scans_avg=1,
                    smooth=0,
                    xtiming=3,
                    dark_correction=False,
                    rate_hz=5.0,
                )
                ready = None
                for _ in range(40):
                    msg = session.next_message(timeout=0.5)
                    if msg and msg[0] == "stdout" and msg[1].startswith(LIVE_STATUS_PREFIX):
                        payload = json.loads(msg[1][len(LIVE_STATUS_PREFIX) :])
                        if payload.get("status") == "ready":
                            ready = payload
                            break
                self.assertIsNotNone(ready)
                self.assertTrue(ready["ok"])

                session.begin_measurement(frame_limit=2)
                frames = []
                for _ in range(40):
                    msg = session.next_message(timeout=0.5)
                    if msg and msg[0] == "stdout" and msg[1].startswith(LIVE_FRAME_PREFIX):
                        frames.append(json.loads(msg[1][len(LIVE_FRAME_PREFIX) :]))
                        if len(frames) == 2:
                            break
                self.assertEqual(len(frames), 2)
                self.assertEqual(len(frames[0]["wavelength"]), 2048)
                self.assertEqual(len(frames[0]["intensity"]), 2048)

                saved = save_live_spectrum_frame(frames[0], "300-400", output_directory=tmp)
                self.assertTrue(Path(saved).is_file())
            finally:
                session.stop()

        # Verify dark reference lookup for default synthetic asset if needed
        self.assertTrue(callable(save_dark_reference_frame))


if __name__ == "__main__":
    unittest.main()
