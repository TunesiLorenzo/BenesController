"""Power-meter discovery must expose real reads and preserve failed searches."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from benes.gui.calibration import CalibrationMixin, METER_HP, METER_NEW, METER_VIA_JDSU


class _Value:
    def __init__(self):
        self.value = ""

    def set(self, value):
        self.value = value


class _Label:
    def __init__(self):
        self.options = {}

    def configure(self, **options):
        self.options.update(options)


class _Matrix:
    def __init__(self):
        self.rows = []

    def get_children(self):
        return range(len(self.rows))

    def delete(self, *items):
        self.rows = []

    def insert(self, parent, position, *, values):
        self.rows.append(values)


class PMGUIProgressTests(unittest.TestCase):
    def app(self):
        return SimpleNamespace(
            network=SimpleNamespace(size=6, switches={"S1.1": None, "S1.2": None}),
            cal_status_var=_Value(), cal_sweep_progress_var=_Value(), cal_matrix_title=_Value(),
            cal_matrix=_Matrix(), cal_view={}, cal_pm_failures={},
            cal_rows={"S1.1": {"status": "active", "checks": []},
                      "S1.2": {"status": "active", "checks": []}},
            cal_plot_items={"S1.1": {"points": [], "progress_label": _Label()}},
            update_activity=lambda *args, **kwargs: None,
            draw_calibration_diagram=lambda: None, show_calibration_row=lambda name: None)

    def test_partial_discovery_shows_raw_power_and_unknown_range_without_fake_objective(self):
        app = self.app()
        profile = {"name": "S1.1", "input": 0, "voltage": 0.0}
        CalibrationMixin.pm_new_progress(app, {**profile, "phase": "discovery", "candidate": 1, "candidates": 9})
        self.assertIn("candidate 1/9", app.cal_status_var.value)
        CalibrationMixin.pm_new_progress(app, {**profile, "phase": "raw_read", "output": 0,
                                               "status": "valid", "power_mw": 0.001})
        CalibrationMixin.pm_new_progress(app, {**profile, "phase": "raw_read", "output": 1,
                                               "status": "under_range"})
        self.assertEqual(app.cal_matrix.rows[0][1], "-30.0")
        self.assertEqual(app.cal_matrix.rows[1][1], "< range")
        self.assertEqual(app.cal_matrix.rows[2][1], "pending")
        self.assertIn("Out 2: < range", app.cal_status_var.value)
        self.assertIn("Raw output readings", app.cal_plot_items["S1.1"]["progress_label"].options["text"])
        self.assertEqual(app.cal_plot_items["S1.1"]["points"], [])
        self.assertEqual(app.cal_rows["S1.1"]["status"], "active")

    def test_repeated_voltage_after_new_profile_does_not_reuse_previous_output_reads(self):
        app = self.app()
        profile = {"name": "S1.1", "input": 0, "voltage": 0.0}
        CalibrationMixin.pm_new_progress(app, {**profile, "phase": "raw_read", "output": 0,
                                               "status": "valid", "power_mw": 0.001})
        CalibrationMixin.pm_new_progress(app, {**profile, "phase": "discovery"})
        CalibrationMixin.pm_new_progress(app, {**profile, "phase": "raw_read", "output": 1,
                                               "status": "valid", "power_mw": 0.002})
        self.assertEqual(app.cal_matrix.rows[0][1], "pending")
        self.assertNotEqual(app.cal_matrix.rows[1][1], "pending")

    def test_blocking_read_retries_and_signed_offset_keep_their_actual_status(self):
        app = self.app()
        profile = {"name": "S1.1", "phase": "raw_read", "input": 0, "output": 1, "voltage": 0.0}
        CalibrationMixin.pm_new_progress(app, {**profile, "status": "reading", "attempt": 1,
                                               "total_attempts": 3})
        self.assertEqual(app.cal_matrix.rows[1][1], "reading…")
        self.assertIn("attempt 1/3", app.cal_status_var.value)
        self.assertNotIn("invalid", app.cal_status_var.value)
        CalibrationMixin.pm_new_progress(app, {**profile, "status": "retry", "attempt": 2,
                                               "total_attempts": 3})
        self.assertEqual(app.cal_matrix.rows[1][1], "retrying")
        self.assertIn("attempt 2/3", app.cal_status_var.value)
        CalibrationMixin.pm_new_progress(app, {**profile, "status": "zero_offset", "power_mw": -2e-10})
        self.assertEqual(app.cal_matrix.rows[1][1], "-2e-10 mW")
        self.assertNotIn("dBm", app.cal_status_var.value)
        self.assertEqual(app.cal_plot_items["S1.1"]["points"], [])

    def test_failure_reason_survives_progress_on_next_mzi_and_appears_in_final_summary(self):
        app = self.app()
        reason = "missing power at output 2; meter range unavailable"
        CalibrationMixin.pm_new_failure(app, "S1.1", reason)
        self.assertEqual(app.cal_rows["S1.1"]["status"], "failed")
        self.assertEqual(app.cal_rows["S1.1"]["checks"], [("failure", reason, None)])
        self.assertIn(reason, app.cal_plot_items["S1.1"]["progress_label"].options["text"])
        CalibrationMixin.pm_new_progress(app, {"phase": "laser", "name": "S1.2", "input": 2})
        self.assertEqual(app.cal_rows["S1.1"]["status"], "failed")
        self.assertEqual(app.cal_pm_failures["S1.1"], reason)
        run = SimpleNamespace(rounds=[{}], converged=False, changes=[], labels=[], estimates={},
                              verified=False, saved=False, checks=[], warnings=[(1, "S1.1", reason)])
        summary = CalibrationMixin.pm_new_summary(app, run)
        self.assertIn("S1.1: " + reason, summary)
        self.assertIn("voltages NOT saved", summary)


class PMGUIReadoutSetupTests(unittest.TestCase):
    def app(self, meter_name=METER_NEW, channel="A"):
        meter = SimpleNamespace(channel=2, read_head_id=Mock(return_value="HP 81521B"),
                                read_mw_or_none=Mock(side_effect=(-2e-10, None)),
                                read_dbm_or_none=Mock(return_value=-30.0))
        release = Mock()
        variable = lambda value: SimpleNamespace(get=lambda: value)
        options = {"resource": "GPIB0::23::INSTR", "channel": channel,
                   "wavelength_nm": 1550.0, "range": "Auto"}
        app = SimpleNamespace(
            network=SimpleNamespace(size=6, switches={"S1.1": None}),
            controller=SimpleNamespace(connected=True, settings={"mapping": {"S1.1": 0}}),
            power_meter_method=lambda: True, measurement_busy=lambda: False,
            laser_bank=SimpleNamespace(settings={"slots": {port: port for port in range(1, 7)},
                                                  "settle_s": 0.0}, configure=lambda *args: None),
            laser_slot_vars={port: variable(port) for port in range(1, 7)}, laser_settle_var=variable(0),
            detection_ports=lambda: (tuple(range(6)), tuple(range(6))),
            osa_output_switch=SimpleNamespace(settings={"channel_map": {str(port): port for port in range(1, 7)}}),
            require_jdsu=lambda: None, detection_meter_var=variable(meter_name),
            detection_position_var=variable(METER_VIA_JDSU), newport_controller=SimpleNamespace(connected=True),
            newport_panel=SimpleNamespace(busy=False), hp_meter_busy=False, hp_meter_options=lambda: options,
            acquire_hp_meter=lambda actual_options: (meter, release))
        return app, meter, release

    def test_new_meter_preserves_signed_linear_readings_and_reads_head_metadata_once(self):
        app, meter, release = self.app()
        setup = CalibrationMixin.detection_setup(app)
        detector, close = setup["open"]()
        self.assertEqual(detector.read_power(), -2e-10)
        self.assertIsNone(detector.read_power())
        self.assertEqual(detector.unit, "mW")
        self.assertEqual(setup["unit"], "mW")
        self.assertTrue(detector.allow_negative_readings)
        self.assertEqual(detector.head_id, "HP 81521B")
        self.assertEqual(detector.power_uncertainty, (5e-8, 0.04))
        self.assertEqual(detector.metadata_error, "")
        self.assertEqual(setup["context"]["hp_power_readout"], "linear_watts")
        self.assertEqual(setup["context"]["hp_power_uncertainty_mw"], (5e-8, 0.04))
        meter.read_head_id.assert_called_once_with(2)
        meter.read_dbm_or_none.assert_not_called()
        self.assertIs(close, release)
        close()
        release.assert_called_once_with()

    def test_regular_hp_meter_keeps_log_conversion_and_no_signed_opt_in(self):
        app, meter, _ = self.app(METER_HP)
        setup = CalibrationMixin.detection_setup(app)
        detector, _ = setup["open"]()
        self.assertAlmostEqual(detector.read_power(), 0.001)
        self.assertFalse(getattr(detector, "allow_negative_readings", False))
        self.assertEqual(setup["context"]["hp_power_readout"], "dbm")
        self.assertEqual(setup["unit"], "mW")
        meter.read_mw_or_none.assert_not_called()
        meter.read_head_id.assert_not_called()

    def test_missing_head_metadata_keeps_readout_available_and_records_reason(self):
        app, meter, release = self.app(channel="B")
        del meter.channel
        meter.read_head_id.side_effect = OSError("head identification unavailable")
        setup = CalibrationMixin.detection_setup(app)
        detector, _ = setup["open"]()
        self.assertEqual(detector.head_id, "")
        self.assertIsNone(detector.power_uncertainty)
        self.assertIn("head identification unavailable", detector.metadata_error)
        self.assertEqual(setup["context"]["hp_head_metadata_error"], detector.metadata_error)
        self.assertEqual(detector.read_power(), -2e-10)
        meter.read_head_id.assert_called_once_with(2)
        release.assert_not_called()

    def test_setup_failure_releases_borrowed_connection(self):
        app, meter, release = self.app()
        setup = CalibrationMixin.detection_setup(app)
        with patch("benes.gui.calibration.PowerMeterDetector", side_effect=ValueError("detector setup failed")):
            with self.assertRaisesRegex(ValueError, "detector setup failed"):
                setup["open"]()
        release.assert_called_once_with()
        meter.read_head_id.assert_not_called()


if __name__ == "__main__":
    unittest.main()
