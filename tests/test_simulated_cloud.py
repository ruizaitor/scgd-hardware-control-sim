import sys
import tempfile
import unittest
from pathlib import Path

from gelp.cloud._sim_store import reset_sim_cloud
from gelp.cloud.bigquery import partial_calibration
from gelp.cloud.bigquery.measurements import (
    ensure_measurements_table,
    frame_to_measurement,
    get_bigquery_client,
    write_measurements,
)
from gelp.cloud.bigquery.sequence_reconciliation import (
    _query_points,
    preverify_xy_scan,
    reconcile,
    register_preverification,
    spectrum_digest,
)
from gelp.cloud.firestore.analysis_registry import invalidate_for_resume
from gelp.cloud.firestore.device_configuration import (
    build_configuration_from_state,
    ensure_device_configuration_with_retry,
    get_firestore_client,
)
from gelp.cloud.firestore.optimal_positions import get_latest_optimal_position
from gelp.cloud.firestore.sequence_run import create_sequence_run_id
from gelp.workflows.schedule_recovery import ScheduleRecovery


class SimulatedCloudTests(unittest.TestCase):
    def setUp(self):
        reset_sim_cloud()

    def test_zero_google_cloud_dependency_imported(self):
        self.assertNotIn("google.cloud", sys.modules)
        self.assertIsNotNone(get_firestore_client())
        self.assertIsNotNone(get_bigquery_client())
        self.assertNotIn("google.cloud", sys.modules)

    def test_device_configuration_create_and_reuse(self):
        state = {
            "positioning": {"axes": {"X": 12.5, "Y": 8.0, "Z": 15.0}},
            "multiple_position_valve": {"position_confirmed": True, "last_position": 2},
            "peristaltic_pump": {
                "channels": {
                    "1": {"running": True, "flow": 3.96},
                    "2": {"running": False, "flow": 0.0},
                    "3": {"running": True, "flow": 0.04},
                    "4": {"running": True, "flow": 0.04},
                }
            },
        }
        cfg = build_configuration_from_state(
            device_id="sim-scgd-demo-01",
            peripheral_state=state,
            integration_time=50,
            smooth=0,
            xtiming=3,
            wavelength="300-400",
        )
        doc_id_1, created_1 = ensure_device_configuration_with_retry(cfg, retry_delay_seconds=0)
        doc_id_2, created_2 = ensure_device_configuration_with_retry(cfg, retry_delay_seconds=0)
        self.assertTrue(doc_id_1.startswith("sim-cfg-"))
        self.assertTrue(created_1)
        self.assertEqual(doc_id_1, doc_id_2)
        self.assertFalse(created_2)

    def test_seeded_optimal_positions_and_invalidation(self):
        entry = get_latest_optimal_position("sim-scgd-demo-01", "General")
        self.assertEqual(entry["position"], {"x": 12.5, "y": 8.0, "z": 15.0})
        run_id = entry["sequence_run_id"]
        self.assertTrue(invalidate_for_resume(run_id))
        with self.assertRaises(LookupError):
            get_latest_optimal_position("sim-scgd-demo-01", "General")

    def test_write_measurements_and_reconcile_verified(self):
        run_id = create_sequence_run_id("sim-scgd-demo-01", "XY_SCAN")
        cfg = build_configuration_from_state(
            device_id="sim-scgd-demo-01",
            peripheral_state={
                "positioning": {"axes": {"X": 12.5, "Y": 8.0, "Z": 15.0}},
                "multiple_position_valve": {"position_confirmed": True, "last_position": 1},
                "peristaltic_pump": {"channels": {}},
            },
            integration_time=50,
            smooth=0,
            xtiming=3,
            wavelength="300-400",
            sequence_run_id=run_id,
        )
        cfg_id, _ = ensure_device_configuration_with_retry(cfg, retry_delay_seconds=0)

        frame = {
            "wavelength": [300.0, 310.0, 320.0],
            "intensity": [120.5, 450.2, 130.1],
            "timestamp": 1735689600.123,
        }
        meas = frame_to_measurement(frame)
        submitted = []
        responded = []
        table = ensure_measurements_table()
        ok = write_measurements(
            [meas],
            cfg_id,
            before_insert=submitted.extend,
            responded_rows=responded.extend,
        )
        self.assertTrue(ok)
        self.assertEqual(len(submitted), 3)
        self.assertEqual(submitted, responded)

        points = [(300.0, 120.5), (310.0, 450.2), (320.0, 130.1)]
        count, digest = spectrum_digest(points)
        queried = _query_points(
            get_bigquery_client(),
            table,
            [(0, {"configuration_id": cfg_id, "timestamp": meas["captured_at"]})],
        )
        self.assertEqual(queried[(cfg_id, meas["captured_at"])], points)

        with tempfile.TemporaryDirectory() as tmp:
            blocks = [{"name": "Measure Mn", "type": "measurement", "repetitions": 1}]
            rec = ScheduleRecovery.create(Path(tmp), run_id, blocks, {"X": 12.5, "Y": 8.0, "Z": 15.0})
            rec.begin_step(0, {"X": 12.5, "Y": 8.0, "Z": 15.0})
            rec.spectrum_saved(
                0,
                configuration_id=cfg_id,
                timestamp=meas["captured_at"],
                measurement_id=meas["measurement_id"],
                point_count=count,
                point_digest=digest,
            )
            rec.finish_step(0, {"X": 12.5, "Y": 8.0, "Z": 15.0})
            rec.finish("completed")

            token = register_preverification(run_id)
            self.assertTrue(preverify_xy_scan(rec.data, token=token))
            self.assertTrue(reconcile(rec))
            self.assertEqual(rec.data["cloud_reconciliation"]["status"], "verified")
            self.assertEqual(rec.data["cloud_reconciliation"]["verified_steps"], [0])

    def test_partial_calibration_publish_and_receive(self):
        run_id = create_sequence_run_id("sim-scgd-demo-01", "CALIBRATION_CHRONOGRAM")
        plan = [
            {"duration_s": 3, "role": "pattern", "pulse": 1},
            {"duration_s": 3, "role": "blank", "pulse": 1},
            {"duration_s": 3, "role": "pattern", "pulse": 2},
        ]
        blocks = [
            {
                "name": "Demo calibration",
                "type": "chronogram",
                "chronogram_plan": plan,
                "repetitions": 1,
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            rec = ScheduleRecovery.create(Path(tmp), run_id, blocks, {"X": 12.5, "Y": 8.0, "Z": 15.0})
            rec.begin_step(0, {"X": 12.5, "Y": 8.0, "Z": 15.0})
            rec.spectrum_saved(
                0,
                configuration_id="sim-cfg-001",
                timestamp=1735689600500,
                measurement_id="m-1",
                point_count=3,
                point_digest="a" * 64,
                frame_index=1,
                stage_index=0,
            )
            self.assertIsNotNone(partial_calibration.interrupted_attempt(rec.data))
            self.assertTrue(reconcile(rec, partial=True))
            fs = get_firestore_client()
            self.assertTrue(partial_calibration.receive(rec, fs, None, None))
            self.assertEqual(rec.data["partial_calibration"]["status"], "identified")
            self.assertEqual(rec.data["partial_calibration"]["resume_stage_index"], 2)


if __name__ == "__main__":
    unittest.main()
