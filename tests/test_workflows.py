import tempfile
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import patch

import main as ui_main
from gelp.cloud._sim_store import reset_sim_cloud
from gelp.cloud.firestore.sequence_run import create_sequence_run_id
from gelp.workflows.background_upload import BackgroundUploads, merge_upload_journals
from gelp.workflows.calibration_continuation import (
    interrupted_calibration,
    remaining_stages,
)
from gelp.workflows.schedule_progress import ScheduleProgress, estimate_block_seconds
from gelp.workflows.schedule_recovery import ScheduleRecovery
from gelp.workflows.timed_chronogram import TimedChronogram


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        reset_sim_cloud()

    def run_completed_sequence(
        self, *, pumps_stopped=True, valves_stopped=True, spectrometer_stops=True,
        positioning_available=True,
    ):
        events = []
        state = {"spectrometer": {"live": {"running": True, "schedule_reserved": True}}}

        def record(name, result=None):
            def action(*_args, **_kwargs):
                events.append(name)
                return result
            return action

        def stop_spectrometer():
            events.append("spectrometer_stopped")
            if not spectrometer_stops:
                raise RuntimeError("spectrometer stop not confirmed")

        session = SimpleNamespace(request_stop=record("request_stop"), stop=stop_spectrometer)
        backend = SimpleNamespace(
            request_stop=record("position_stop"),
            disable_motors=record("motors_stopped"),
        )
        page = SimpleNamespace(
            sequence_running=True,
            _running_sequence_blocks=[{"name": "last", "type": "measurement"}],
            _schedule_ingestion_context=None,
            _schedule_recovery=None,
            _background_uploads=None,
            _progress_tracker=None,
            _active_spectrometer_session=session,
            _active_spectrometer_parameters={},
            _sequence_failed=False,
            _initial_prime_boundary=lambda _blocks: 0,
            _is_calibration_chronogram=lambda _block: False,
            _progress_step=lambda *_args: None,
            _execute_block=lambda *_args: setattr(page, "_deferred_calibration_measurements", [1]),
            _confirm_discharge_before_pump_stop=record("finish_confirmed", True),
            _ensure_positioning_backend=lambda: backend if positioning_available else None,
            _stop_active_pump_channels=record("pumps_stopped", pumps_stopped),
            _shared_peripheral_state=lambda: state,
            _notify_peripheral_state_changed=lambda: None,
            _show_sequence_success=record("finish_notice"),
            _set_schedule_spectrum_status=lambda _status: None,
            _log=lambda _message: None,
            after=lambda _delay, callback: callback(),
        )
        for name in (
            "stop_sequence",
            "_complete_peripheral_shutdown",
            "_close_schedule_spectrometer",
            "_release_spectrometer_reservation",
            "_finish_schedule_ingestion",
        ):
            setattr(page, name, MethodType(getattr(ui_main.ScheduleTestingPage, name), page))

        def upload(*_args, **_kwargs):
            events.append(("upload", state["spectrometer"]["live"]["schedule_reserved"]))
            return True

        page._upload_schedule_measurements = upload
        with patch.object(
            ui_main, "control_multiple_valves", side_effect=record("valves_stopped", valves_stopped)
        ):
            ui_main.ScheduleTestingPage._run_sequence(page)
        return events, state

    def test_sequence_releases_spectrometer_before_final_upload(self):
        events, state = self.run_completed_sequence()
        self.assertLess(events.index("finish_confirmed"), events.index("pumps_stopped"))
        self.assertLess(events.index("valves_stopped"), events.index("finish_notice"))
        self.assertLess(events.index("spectrometer_stopped"), events.index("finish_notice"))
        self.assertLess(events.index("finish_notice"), events.index(("upload", False)))
        self.assertFalse(state["spectrometer"]["live"]["running"])

    def test_sequence_does_not_report_completion_when_shutdown_fails(self):
        for failure in ("pumps", "valves", "spectrometer", "positioning"):
            with self.subTest(failure=failure):
                events, state = self.run_completed_sequence(
                    pumps_stopped=failure != "pumps",
                    valves_stopped=failure != "valves",
                    spectrometer_stops=failure != "spectrometer",
                    positioning_available=failure != "positioning",
                )
                self.assertNotIn("finish_notice", events)
                if failure == "spectrometer":
                    self.assertTrue(state["spectrometer"]["live"]["schedule_reserved"])
                    self.assertTrue(state["spectrometer"]["live"]["running"])

    def test_discharge_confirmation_updates_progress_before_measurement(self):
        for block_type in ("chronogram", "measurement"):
            for confirmed in (True, False):
                with self.subTest(block_type=block_type, confirmed=confirmed):
                    events = []
                    page = SimpleNamespace(
                        sequence_running=True,
                        _schedule_initial_route_prepared=True,
                        _schedule_discharge_confirmed_before_measurement=False,
                        _is_plasma_measurement=lambda _block: True,
                        _is_calibration_chronogram=lambda _block: False,
                        _apply_individual_valves=lambda _block: True,
                        _progress_waiting=events.append,
                        _execute_chronogram_block=lambda *_args, events=events: events.append("measure") or True,
                        _execute_measurement_block=lambda *_args, events=events: events.append("measure") or True,
                        _abort_sequence=lambda _reason, events=events: events.append("abort"),
                        _log=lambda _message: None,
                    )
                    with patch.object(ui_main, "confirm_operator_action", return_value=confirmed):
                        ui_main.ScheduleTestingPage._execute_block(
                            page, {"type": block_type}, 1
                        )
                    self.assertEqual(events[0], "Waiting for discharge-on confirmation")
                    if confirmed:
                        self.assertEqual(
                            events[1:],
                            ["Preparing spectrometer and simulated cloud configuration", "measure"],
                        )
                    else:
                        self.assertEqual(events[1:], ["abort"])

    def test_schedule_progress_lifecycle(self):
        prog = ScheduleProgress()
        run_id = create_sequence_run_id("sim-scgd-demo-01", "TUNNING")
        blocks = [
            {"name": "Move", "type": "positioning"},
            {"name": "Measure", "type": "measurement", "repetitions": 2, "integration_time_ms": 50},
        ]
        self.assertGreater(estimate_block_seconds(blocks[1]), 0.0)
        prog.start(run_id, "TUNNING", blocks)
        prog.step(run_id, 1, "Measure", 0.5, "Capturing")
        prog.capture(run_id)
        prog.upload(run_id, 1)
        prog.verification(run_id, 1, 1, status="verified")
        prog.finish(run_id, "verified")
        snap = prog.snapshot()
        self.assertEqual(snap["phase"], "complete")
        self.assertEqual(snap["percent"], 100.0)
        self.assertEqual(snap["text"], "Cloud upload and verification complete")

    def test_background_uploads_and_journal_merge(self):
        run_id = create_sequence_run_id("sim-scgd-demo-01", "XY_SCAN")
        uploaded_counts = []
        logs = []
        with tempfile.TemporaryDirectory() as tmp:
            rec = ScheduleRecovery.create(
                Path(tmp),
                run_id,
                [{"name": "Measure", "type": "measurement", "repetitions": 1}],
                {"X": 1.0, "Y": 2.0, "Z": 3.0},
            )
            bg = BackgroundUploads(rec.path, logs.append, on_uploaded=uploaded_counts.append)
            bg.submit(
                [
                    {
                        "measurement_id": "m-bg-1",
                        "captured_at": 1735689600123,
                        "spectrum": [
                            {"wavelength_nm": 300.0, "intensity": 100.0},
                            {"wavelength_nm": 310.0, "intensity": 200.0},
                        ],
                    }
                ],
                "sim-cfg-abc",
            )
            self.assertTrue(bg.finish())
            self.assertEqual(uploaded_counts, [1])
            merge_upload_journals(rec)
            self.assertIn("m-bg-1", rec.data.get("cloud_repair_attempts", {}))

    def test_timed_chronogram_stage_classification_and_continuation(self):
        plan = [
            {"duration_s": 0.05, "role": "pattern", "pulse": 1},
            {"duration_s": 0.05, "role": "blank", "pulse": 1},
        ]
        applied = []
        now = [0.0]
        running = [True]
        tc = TimedChronogram(plan, lambda idx, st: applied.append((idx, st)), lambda: running[0], clock=lambda: now[0])
        tc.windows = [[0, 10.0, 14.0], [1, 14.0, 18.0]]
        self.assertEqual(tc.classify(10.5, 11.0), 0)
        self.assertEqual(tc.classify(15.2, 15.8), 1)
        self.assertEqual(len(applied), 0)

        run_id = create_sequence_run_id("sim-scgd-demo-01", "CALIBRATION_CHRONOGRAM")
        full_plan = [
            *plan,
            {"duration_s": 3, "role": "pattern", "pulse": 2},
            {"duration_s": 3, "role": "blank", "pulse": 2},
        ]
        data = {
            "sequence_run_id": run_id,
            "status": "failed",
            "next_index": 0,
            "blocks": [{"type": "chronogram", "chronogram_plan": full_plan}],
            "partial_calibration": {
                "protocol_version": 2,
                "request_id": "req-sim-1",
                "block_index": 0,
                "status": "identified",
                "resume_stage_index": 2,
                "attempt": 1,
            },
            "steps": {"0": {"attempts": 1, "spectra_saved": 2}},
        }
        self.assertTrue(interrupted_calibration(data))
        start_idx, rem = remaining_stages(data)
        self.assertEqual(start_idx, 2)
        self.assertEqual(len(rem), 2)


if __name__ == "__main__":
    unittest.main()
