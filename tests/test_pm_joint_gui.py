"""Safety and independent-loss presentation for the integrated joint table run."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from benes.gui.calibration import CalibrationMixin
from benes.measurements.mzi_fit import SweepPoint


class JointCalibrationGUITests(unittest.TestCase):
    def test_planned_voltage_permission_covers_every_hardware_step_and_cleanup(self):
        planned = CalibrationMixin.pm_new_voltage_plan([0.125, 0.5, 1.235])
        self.assertEqual(planned[0], 0.0)
        self.assertEqual(planned[1], 0.13)
        self.assertEqual(planned[-1], 1.23)
        self.assertEqual(len(planned), 112)
        self.assertIn(0.67, planned)
        self.assertNotIn(0.12, planned)
        self.assertNotIn(1.24, planned)

    def test_invalid_or_unresolvable_voltage_interval_is_rejected(self):
        for values in ([], [-1, 0, 1], [0, float('nan'), 1], [0, float('inf')], [0.101, 0.119]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                CalibrationMixin.pm_new_voltage_plan(values)

    def test_selected_action_dispatches_complete_run_for_shared_table_method(self):
        app = SimpleNamespace(pm_new_method=lambda: True, start_complete_calibration=Mock())
        CalibrationMixin.start_single_calibration(app)
        app.start_complete_calibration.assert_called_once_with()

    def test_cross_and_bar_curves_use_their_own_measured_loss(self):
        axis = Mock()
        bar_line, cross_line, power_line = Mock(), Mock(), Mock()
        plot = {'points': [SweepPoint(0.5, 0.3)], 'power_line': power_line,
                'state_lines': {'bar': bar_line, 'cross': cross_line},
                'state_points': {'bar': {'points': [{'voltage_v': 0.5, 'objective': 0.02}]},
                                 'cross': {'points': [{'voltage_v': 1.5, 'objective': 0.01}]}},
                'reference_line': None, 'reconstructed_line': None, 'markers': [],
                'result': None, 'axes': [axis], 'canvas': Mock()}
        app = SimpleNamespace(cal_plot_items={'S1.1': plot},
                              calibration_x=lambda name, values: (list(values), 'Voltage [V]'),
                              plotted_power=lambda value: value)
        CalibrationMixin.draw_calibration_sweep(app, 'S1.1')
        bar_line.set_data.assert_called_once_with([0.5], [0.02])
        cross_line.set_data.assert_called_once_with([1.5], [0.01])
        power_line.set_data.assert_called_once_with([0.5], [0.3])


if __name__ == '__main__':
    unittest.main()
