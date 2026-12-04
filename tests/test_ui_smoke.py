import json
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace

import main as ui_main

REPO_ROOT = Path(__file__).resolve().parents[1]


class UISmokeTests(unittest.TestCase):
    def test_logs_expand_with_window_height(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"No GUI display available: {exc}")
            return

        try:
            root.withdraw()
            logs = tk.Frame(root, height=125)
            app = SimpleNamespace(logs=logs)
            ui_main.App._size_logs(app, SimpleNamespace(height=650))
            small_height = int(logs.cget("height"))
            ui_main.App._size_logs(app, SimpleNamespace(height=900))
            large_height = int(logs.cget("height"))
            self.assertGreaterEqual(small_height, 200)
            self.assertGreater(large_height, small_height)
            self.assertLess(large_height, 900 // 2)
        finally:
            root.destroy()

    def test_config_and_synthetic_excel_assets_load_cleanly(self):
        cfg = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["Peristaltic_Pump"]["port"], "SIMULATED_PORT")
        self.assertGreaterEqual(len(cfg["Schedule_Testing"]["sequence"]), 2)

        blocks = ui_main.load_schedule_blocks_from_excel(str(REPO_ROOT / "schedule_blocks.xlsx"))
        seqs = ui_main.load_schedule_sequences_from_excel(str(REPO_ROOT / "schedule_sequences.xlsx"))
        self.assertGreaterEqual(len(blocks), 5)
        self.assertIn("CALIBRATION_CHRONOGRAM", seqs)
        self.assertIn("XY_SCAN", seqs)
        self.assertIn("TUNNING", seqs)

    def test_app_instantiates_all_four_tabs_hardware_free(self):
        try:
            app = ui_main.App()
        except tk.TclError as exc:
            self.skipTest(f"No GUI display available: {exc}")
            return

        try:
            app.withdraw()
            app.update_idletasks()
            expected_tabs = {"Manual", "Sample Test", "Schedule\nTesting", "Settings"}
            self.assertEqual(set(app.tabs.keys()), expected_tabs)
            for tab in ("Manual", "Sample Test", "Schedule\nTesting", "Settings"):
                app.select_tab(tab)
                app.update_idletasks()
                self.assertEqual(app.active_tab, tab)
            self.assertEqual(set(app.pages.keys()), expected_tabs)
        finally:
            try:
                import matplotlib.pyplot as plt

                plt.close("all")
            except Exception:
                pass
            app.destroy()


if __name__ == "__main__":
    unittest.main()
