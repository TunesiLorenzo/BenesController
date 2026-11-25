"""Calibrated states are the first adjacent bright/dark pair of measured readings."""

import math
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from benes.measurements.mzi_fit import MZIFit, SweepPoint, extract_calibration


def sweep(readings_dbm):
    return [SweepPoint(voltage, 10 ** (dbm / 10)) for voltage, dbm in readings_dbm]


class MZIFitExtremesTests(unittest.TestCase):
    def setUp(self):
        self.probe = SimpleNamespace(name="S2.2", input=4, output=2, bright_crossed=False)

    def calibrate(self, points, fit=None):
        with patch("benes.measurements.mzi_fit.fit_mzi_response", return_value=fit):
            return extract_calibration(self.probe, points, [point.voltage ** 2 for point in points])

    def test_first_adjacent_fringes_win_over_a_deeper_later_null(self):
        points = sweep(((0.0, -30), (1.0, -20), (2.0, -40), (3.0, -20), (3.5, -55), (4.0, -20)))
        fit = MZIFit(offset=0, amplitude=0.01, x_pi=1.0, phase0=0, rms=0, x_unit="V²")

        result = self.calibrate(points, fit)

        self.assertEqual(result.bar.voltage, 1.0)
        self.assertEqual(result.cross.voltage, 2.0)

    def test_null_at_the_sweep_start_is_the_first_fringe(self):
        result = self.calibrate(sweep(((0.0, -50), (1.5, -20), (2.5, -55), (3.0, -20))))

        self.assertEqual(result.cross.voltage, 0.0)
        self.assertEqual(result.bar.voltage, 1.5)

    def test_mid_slope_sweep_start_is_not_a_fringe(self):
        result = self.calibrate(sweep(((0.0, -30), (1.0, -20), (2.0, -50), (3.0, -20))))

        self.assertEqual(result.bar.voltage, 1.0)
        self.assertEqual(result.cross.voltage, 2.0)

    def test_unfinished_last_lobe_counts_when_it_reaches_the_extreme(self):
        result = self.calibrate(sweep(((0.0, -35), (1.0, -20), (2.0, -21), (3.0, -48))))

        self.assertEqual(result.bar.voltage, 1.0)
        self.assertEqual(result.cross.voltage, 3.0)

    def test_trusted_fit_cannot_shift_setpoints_off_measured_extrema(self):
        probe_points = sweep(((0.3, -65), (0.89, -52), (2.0, -33), (2.52, -39), (3.2, -32.5)))
        fit = MZIFit(offset=0, amplitude=0.01, x_pi=2.1, phase0=math.pi, rms=0, x_unit="V²")

        result = self.calibrate(probe_points, fit)

        self.assertEqual(result.cross.voltage, 0.3)
        self.assertEqual(result.bar.voltage, 2.0)
        self.assertIn(result.cross, result.points)
        self.assertIn(result.bar, result.points)


if __name__ == "__main__":
    unittest.main()
