"""The physical selector remains usable if its optional UI cache cannot be saved."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from benes.hardware.osa_output_switch import OSAOutputSwitch


class OutputSelectionTests(unittest.TestCase):
    def test_permission_denied_saving_last_output_does_not_abort_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            switch = OSAOutputSwitch(config_path=Path(folder) / "selector.json")
            switch.instrument = object()
            switch._close_channel = Mock()
            switch.save = Mock(side_effect=PermissionError("file in use"))

            self.assertEqual(switch.select_output(3, extra_settle_s=0), 3)
            switch._close_channel.assert_called_once_with(3)
            self.assertEqual(switch.routed_output, 3)
            self.assertEqual(switch.settings["selected_output"], 3)

    def test_explicit_settings_save_still_reports_permission_denied(self):
        with tempfile.TemporaryDirectory() as folder:
            switch = OSAOutputSwitch(config_path=Path(folder) / "selector.json")
            switch.save = Mock(side_effect=PermissionError("file in use"))
            with self.assertRaises(PermissionError):
                switch.configure("GPIB0::25::INSTR", 0.25, switch.settings["channel_map"])


if __name__ == "__main__":
    unittest.main()
