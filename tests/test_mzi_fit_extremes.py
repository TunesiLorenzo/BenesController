"""Calibrated states are the first adjacent bright/dark pair of measured readings."""

import math
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from benes.measurements.mzi_fit import MZIFit, SweepPoint, extract_calibration, pick_refined, refine_window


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

    def test_sweep_start_is_never_a_state_without_a_fit_to_confirm_it(self):
        # Heater power goes as V², so 0 V is always flat and only looks like a null.
        result = self.calibrate(sweep(((0.0, -50), (1.5, -20), (2.5, -55), (3.0, -20))))

        self.assertEqual(result.cross.voltage, 2.5)
        self.assertEqual(result.bar.voltage, 1.5)

    def test_null_at_0_v_is_kept_when_the_fit_puts_the_real_null_there(self):
        points = sweep(((0.0, -50), (1.0, -20), (1.5, -45), (2.0, -20)))
        fit = MZIFit(offset=0, amplitude=0.01, x_pi=1.0, phase0=math.pi, rms=0, x_unit="V²")

        result = self.calibrate(points, fit)

        self.assertEqual(result.cross.voltage, 0.0)
        self.assertEqual(result.bar.voltage, 1.0)

    def test_null_needing_negative_power_moves_to_the_next_real_null(self):
        # The fitted null sits 0.4 rad before 0 V: 0 V is only the flat start of the fringe.
        points = sweep(((0.0, -40), (0.5, -32), (1.0, -21), (1.5, -24), (2.0, -50), (2.5, -22)))
        fit = MZIFit(offset=0, amplitude=0.01, x_pi=1.4, phase0=math.pi + 0.4, rms=0, x_unit="V²")

        result = self.calibrate(points, fit)

        self.assertEqual(result.cross.voltage, 2.0)
        self.assertEqual(result.bar.voltage, 1.0)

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
        # The fitted null (0.26 V) is off the grid; the measured 0.3 V point stays the setpoint.
        fit = MZIFit(offset=0, amplitude=0.01, x_pi=2.1, phase0=math.pi - 0.1, rms=0, x_unit="V²")

        result = self.calibrate(probe_points, fit)

        self.assertEqual(result.cross.voltage, 0.3)
        self.assertEqual(result.bar.voltage, 2.0)
        self.assertIn(result.cross, result.points)
        self.assertIn(result.bar, result.points)


class RefineTests(unittest.TestCase):
    """Fine re-scan: window set in phase, state = measured point nearest the real extremum."""

    def setUp(self):
        # x in mW = 4.9 mW/V² · V²; π every 25 mW; dark at x = 20 mW (≈ 2.02 V), bright at 45 mW.
        self.k = 4.9
        self.fit = MZIFit(offset=0.0, amplitude=1.0, x_pi=25.0, phase0=math.pi - math.pi * 20 / 25, rms=0.01,
                          x_unit="mW")

    def reading(self, voltage, noise=0.0):
        return self.fit.model(self.k * voltage * voltage) + noise

    def test_window_spans_the_same_phase_and_uses_board_steps(self):
        volts = refine_window(self.fit, self.k, 2.1, 4.5)
        self.assertTrue(all(abs(v * 100 - round(v * 100)) < 1e-9 for v in volts))
        span = [math.pi * self.k * v * v / 25 for v in (volts[0], volts[-1])]
        self.assertAlmostEqual(span[1] - span[0], 0.7, delta=0.05)
        near_zero = refine_window(self.fit, self.k, 0.3, 4.5)
        self.assertEqual(near_zero[0], 0.0)          # clipped at 0 V, never negative
        self.assertGreater(near_zero[-1] - near_zero[0], 0.5)   # wide in volts where phase moves slowly

    def test_dark_state_is_the_measured_point_nearest_the_real_null(self):
        volts = refine_window(self.fit, self.k, 2.1, 4.5)
        noise = [0.004 * ((-1) ** index) for index in range(len(volts))]
        points = [SweepPoint(v, self.reading(v, n)) for v, n in zip(volts, noise)]
        chosen, extremum_v = pick_refined("dark", points, self.fit, self.k, 2.1)
        true_v = math.sqrt(20 / self.k)
        self.assertAlmostEqual(extremum_v, true_v, delta=0.01)
        self.assertEqual(chosen.voltage, min(volts, key=lambda v: abs(v - true_v)))
        self.assertIn(chosen, points)

    def test_a_null_too_deep_to_read_is_the_dark_state(self):
        volts = refine_window(self.fit, self.k, 2.1, 4.5)
        true_v = math.sqrt(20 / self.k)
        deepest = min(volts, key=lambda v: abs(v - true_v))
        # The meter answers "below range" (None) at the null itself.
        points = [SweepPoint(v, None if v == deepest else self.reading(v)) for v in volts]
        chosen, _ = pick_refined("dark", points, self.fit, self.k, 2.1)
        self.assertEqual(chosen.voltage, deepest)
        self.assertIsNone(chosen.power)

    def test_bright_state_on_a_flat_top_is_not_left_to_noise(self):
        volts = refine_window(self.fit, self.k, 3.0, 4.5)
        # Noise makes the far edge of the flat top the highest single reading.
        points = [SweepPoint(v, self.reading(v) + (0.003 if v == volts[-1] else 0.0)) for v in volts]
        chosen, extremum_v = pick_refined("bright", points, self.fit, self.k, 3.0)
        true_v = math.sqrt(45 / self.k)
        self.assertAlmostEqual(extremum_v, true_v, delta=0.01)
        self.assertLess(abs(chosen.voltage - true_v), 0.03)


if __name__ == "__main__":
    unittest.main()
