"""Verified calibration pairs must be persisted as one complete table."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from benes.hardware.voltage_controller import BenesVoltageController


class CalibrationCommitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "voltages.json"
        self.controller = BenesVoltageController(("S1.1", "S1.2", "S2.1"), self.path)
        self.controller.set_calibration("S2.1", straight=2.5, cross=1.5)

    def test_complete_batch_is_written_once_and_preserves_untouched_switches(self):
        values = {"S1.1": {"cross": "0.45", "bar": "2.1"},
                  "S1.2": {"cross": 0.6, "bar": 2.4}}
        with patch.object(self.controller, "save", wraps=self.controller.save) as save:
            self.controller.set_calibrations(values)
        save.assert_called_once_with()
        expected = {"S1.1": {"cross": 0.45, "straight": 2.1},
                    "S1.2": {"cross": 0.6, "straight": 2.4},
                    "S2.1": {"cross": 1.5, "straight": 2.5}}
        self.assertEqual(self.controller.settings["calibration"], expected)
        self.assertEqual(json.loads(self.path.read_text())["calibration"], expected)

    def test_invalid_later_voltage_cannot_partially_update_or_save(self):
        original = self.controller.settings["calibration"]
        before = copy.deepcopy(original)
        saved = self.path.read_bytes()
        with patch.object(self.controller, "save") as save:
            with self.assertRaisesRegex(ValueError, "finite"):
                self.controller.set_calibrations({
                    "S1.1": {"cross": 0.45, "bar": 2.1},
                    "S1.2": {"cross": float("nan"), "bar": 2.4}})
        save.assert_not_called()
        self.assertIs(self.controller.settings["calibration"], original)
        self.assertEqual(self.controller.settings["calibration"], before)
        self.assertEqual(self.path.read_bytes(), saved)

    def test_unknown_later_switch_leaves_whole_table_unchanged(self):
        before = copy.deepcopy(self.controller.settings["calibration"])
        with patch.object(self.controller, "save") as save:
            with self.assertRaises(ValueError):
                self.controller.set_calibrations({
                    "S1.1": {"cross": 0.45, "bar": 2.1},
                    "unknown": {"cross": 0.6, "bar": 2.4}})
        save.assert_not_called()
        self.assertEqual(self.controller.settings["calibration"], before)

    def test_save_failure_restores_complete_previous_table(self):
        original = self.controller.settings["calibration"]
        before = copy.deepcopy(original)
        saved = self.path.read_bytes()
        with patch.object(self.controller, "save", side_effect=OSError("storage unavailable")) as save:
            with self.assertRaisesRegex(OSError, "storage unavailable"):
                self.controller.set_calibrations({
                    "S1.1": {"cross": 0.45, "bar": 2.1},
                    "S1.2": {"cross": 0.6, "bar": 2.4}})
        save.assert_called_once_with()
        self.assertIs(self.controller.settings["calibration"], original)
        self.assertEqual(self.controller.settings["calibration"], before)
        self.assertEqual(self.path.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
