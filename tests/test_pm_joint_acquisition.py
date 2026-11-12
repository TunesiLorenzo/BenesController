"""Instrument ordering, evidence retention, and physical support safeguards."""

import json
import math
import threading
import unittest

from benes.core.network import BenesNetwork
from benes.measurements.measurement_control import CalibrationStopped
from benes.measurements.pm_joint_acquisition import JointAcquisition, MeasurementError


class Controller:
    def __init__(self, network):
        self.applied_voltages = dict.fromkeys(network.switches, 0.0)
        self.commands = []

    def drive_voltage(self, name, voltage):
        self.commands.append((name, voltage))
        self.applied_voltages[name] = voltage


class Lasers:
    def __init__(self):
        self.lit = None
        self.transitions = []

    def light_only(self, source, minimum_settle_s=0):
        if self.lit is not None:
            self.transitions.append((self.lit, False))
        self.lit = source
        self.transitions.append((source, True))

    def dark(self, minimum_settle_s=0):
        self.transitions.append((None, False))
        self.lit = None


class Selector:
    def __init__(self):
        self.output = 0
        self.selections = []

    def select_output(self, output):
        self.output = output - 1
        self.selections.append(output)


class Detector:
    unit = "mW"
    outputs = tuple(range(6))
    background_settle_s = 0

    def __init__(self, controller):
        self.controller = controller
        self.switch, self.lasers = Selector(), Lasers()
        self.reads = []
        self.offset = 0.0
        self.fading = False
        self.read_override = None

    def read_power(self):
        voltage = self.controller.applied_voltages["S1.1"]
        self.reads.append((self.lasers.lit, self.switch.output, voltage))
        if self.read_override is not None:
            return self.read_override(self.lasers.lit, self.switch.output, voltage)
        if self.lasers.lit is None:
            return self.offset
        power = (math.cos(voltage) ** 2, math.sin(voltage) ** 2, 0, 0, 0, 0)[self.switch.output]
        if self.fading and voltage > 1:
            power *= 0.01
        return power + self.offset


class JointAcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.network = BenesNetwork()
        self.controller = Controller(self.network)
        self.detector = Detector(self.controller)
        self.estimates = {name: {"bar": 0.0, "cross": 1.0} for name in self.network.switches}
        self.states = dict.fromkeys(self.network.switches, False)
        self.context = {"states": self.states, "input": 0, "expected_output": 0}
        self.acquisition = JointAcquisition(self.controller, self.detector, self.network,
                                            [0, 1, 2], 0, sleep=lambda _: None)

    def line(self, grid=(0, 0.5, 1), contexts=None, repeats=1):
        return self.acquisition.line("S1.1", grid, contexts or [self.context], self.estimates,
                                     repeats=repeats)

    def test_selector_is_fixed_for_entire_voltage_scan(self):
        points = self.line(grid=(1, 0.25, 0.75), repeats=3)
        self.assertEqual([point["voltage_v"] for point in points], [1, 0.25, 0.75])
        self.assertEqual(self.detector.switch.selections, [1, 2, 3, 4, 5, 6])
        self.assertEqual(len(self.detector.reads), 3 * 3 * 6)
        for output in range(6):
            block = self.detector.reads[output * 9:(output + 1) * 9]
            self.assertEqual([entry[2] for entry in block], [1] * 3 + [0.25] * 3 + [0.75] * 3)
            self.assertTrue(all(entry[1] == output for entry in block))
        # Expected-output power relative to the best in this context.
        best = math.cos(0.25) ** 2
        for voltage, point in zip((1, 0.25, 0.75), points):
            self.assertTrue(point["valid"])
            self.assertAlmostEqual(point["objective"], 1 - math.cos(voltage) ** 2 / best)

    def test_one_known_laser_per_context_and_mean_direct_wrong_power(self):
        contexts = [self.context, {**self.context, "input": 1, "expected_output": 1}]
        points = self.line(contexts=contexts)
        self.assertEqual(self.detector.lasers.transitions, [(0, True), (0, False), (1, True)])
        self.assertEqual(len(self.detector.switch.selections), 12)
        for voltage, point in zip((0, 0.5, 1), points):
            shares = (math.cos(voltage) ** 2, math.sin(voltage) ** 2 / math.sin(1) ** 2)
            self.assertAlmostEqual(point["objective"], 1 - sum(shares) / 2)
            self.assertEqual([profile["input"] for profile in point["profiles"]], [0, 1])

    def test_contexts_sharing_input_share_selector_moves_with_correct_background(self):
        crossed = dict(self.states, **{"S1.2": True})
        contexts = [self.context, {**self.context, "states": crossed}]

        def read(source, output, voltage):
            bar = self.controller.applied_voltages["S1.2"]
            return (bar, 1 - bar, 0, 0, 0, 0)[output]

        self.detector.read_override = read
        points = self.line(contexts=contexts)
        self.assertEqual(len(self.detector.switch.selections), 6)
        self.assertEqual(len(self.detector.reads), 2 * 3 * 6)
        self.assertEqual(self.detector.lasers.transitions, [(0, True)])
        for point in points:
            self.assertAlmostEqual(point["objective"], 0.5)
            self.assertEqual([profile["objective"] for profile in point["profiles"]], [1, 0])

    def test_missing_read_retries_same_port_and_retains_partial_evidence(self):
        self.detector.read_override = lambda source, output, voltage: None if output == 1 else 0.1
        with self.assertRaises(MeasurementError):
            self.line()
        self.assertEqual(self.detector.switch.selections, [1, 2])
        self.assertEqual([entry[1] for entry in self.detector.reads[-3:]], [1, 1, 1])
        attempts = self.acquisition.latest_diagnostics["read_attempts"]
        self.assertEqual([entry["status"] for entry in attempts[-3:]], ["under_range"] * 3)
        profile = self.acquisition.latest_diagnostics["active_measurement"]
        self.assertIsNone(profile["powers_mw"][1])
        self.assertEqual(profile["powers_mw"][0], 0.1)
        json.dumps(self.acquisition.latest_diagnostics, allow_nan=False)

    def test_nonfinite_or_malformed_read_does_not_become_zero(self):
        for bad in (float("nan"), float("inf"), "not a measurement", True):
            with self.subTest(bad=bad):
                self.detector.read_override = lambda *args, bad=bad: bad
                before = len(self.detector.reads)
                with self.assertRaises(MeasurementError):
                    self.line()
                self.assertEqual(len(self.detector.reads), before + 1)
                self.assertIsNone(self.acquisition.latest_diagnostics["active_measurement"]["powers_mw"][0])
                json.dumps(self.acquisition.latest_diagnostics, allow_nan=False)

    def test_known_unavailable_exception_retries_without_reselecting(self):
        class Unavailable(ValueError):
            measurement_retryable = True

        attempts = 0

        def read(source, output, voltage):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise Unavailable("meter under range")
            return 0.1

        self.detector.read_override = read
        self.line(grid=(0,))
        self.assertEqual(len(self.detector.switch.selections), 6)
        self.assertEqual(len(self.detector.reads), 8)

    def test_invalid_waveform_or_unused_estimate_is_rejected_before_hardware(self):
        with self.assertRaises(ValueError):
            self.line(grid=(0, 2.01))
        self.estimates["S5.3"]["cross"] = 10
        with self.assertRaises(ValueError):
            self.line()
        self.assertEqual(self.detector.reads, [])
        self.assertEqual(self.controller.commands, [])
        self.assertEqual(self.detector.lasers.transitions, [])
        self.assertEqual(self.detector.switch.selections, [])

    def test_rounding_stays_inside_the_approved_interval(self):
        acquisition = JointAcquisition(self.controller, self.detector, self.network,
                                       [0.004, 1.996], 0, sleep=lambda _: None)
        estimates = {name: {"bar": 0.004, "cross": 1.996} for name in self.network.switches}
        points = acquisition.line("S1.1", [0.004, 0.755, 1.996], [self.context], estimates)
        self.assertEqual([point["voltage_v"] for point in points], [0.01, 0.76, 1.99])
        self.assertTrue(all(0.004 <= voltage <= 1.996 for _, voltage in self.controller.commands))

    def test_signed_offset_must_have_explicit_permission_and_known_bound(self):
        self.detector.read_override = lambda source, output, voltage: 1 if output == 0 else -0.001
        with self.assertRaises(MeasurementError):
            self.line(grid=(0,))
        self.detector.allow_negative_readings = True
        with self.assertRaises(MeasurementError):
            self.line(grid=(0,))
        self.detector.power_uncertainty = (0.002, 0.04)
        acquisition = JointAcquisition(self.controller, self.detector, self.network,
                                       [0, 2], 0, sleep=lambda _: None)
        point = acquisition.line("S1.1", [0], [self.context], self.estimates)[0]
        self.assertEqual(point["profiles"][0]["raw_signed_powers_mw"][1], -0.001)
        self.assertEqual(point["profiles"][0]["powers_mw"][1], 0)
        self.assertEqual(point["objective"], 0)

    def test_dark_subtraction_uses_measured_offsets_and_preserves_raw_samples(self):
        self.detector.offset = -0.002
        self.detector.allow_negative_readings = True
        dark = self.acquisition.initialise()
        self.assertEqual(dark["offsets_mw"], [-0.002] * 6)
        self.assertEqual(dark["noise_mw"], [0] * 6)
        profile = self.line(grid=(0,))[0]["profiles"][0]
        self.assertEqual(profile["raw_signed_powers_mw"][1], -0.002)
        self.assertEqual(profile["powers_mw"][1], 0)
        self.assertAlmostEqual(profile["total_power_mw"], 1)
        json.dumps(self.acquisition.latest_diagnostics, allow_nan=False)

    def test_large_negative_offset_and_absent_light_are_rejected(self):
        self.detector.allow_negative_readings = True
        self.detector.power_uncertainty = (0.001, 0.04)
        acquisition = JointAcquisition(self.controller, self.detector, self.network,
                                       [0, 2], 0, sleep=lambda _: None)
        self.detector.read_override = lambda source, output, voltage: -0.01
        with self.assertRaisesRegex(MeasurementError, "Negative power"):
            acquisition.line("S1.1", [0], [self.context], self.estimates)
        self.detector.read_override = lambda *args: 0.0001
        with self.assertRaisesRegex(MeasurementError, "No light from input 1"):
            acquisition.line("S1.1", [0], [self.context], self.estimates)

    def test_lost_illumination_cannot_improve_the_objective(self):
        # Light lost into an unread or lossy port scores as missing from the
        # expected output; the scan continues instead of aborting.
        self.detector.fading = True
        points = self.line(grid=(0, 2))
        self.assertLess(points[0]["objective"], 0.01)
        self.assertGreater(points[1]["objective"], 0.99)
        self.assertAlmostEqual(points[1]["profiles"][0]["reference_total_power_mw"], 1)

    def test_stop_retains_the_last_real_reading(self):
        stop = threading.Event()

        def progress(event):
            if event["phase"] == "raw_read" and event.get("status") == "valid":
                stop.set()

        self.acquisition.stop_event, self.acquisition.on_progress = stop, progress
        with self.assertRaises(CalibrationStopped):
            self.line()
        self.assertEqual(len(self.detector.reads), 1)
        self.assertEqual(self.acquisition.latest_diagnostics["read_attempts"][0]["power_mw"], 1)
        self.assertFalse(self.acquisition.latest_diagnostics["active_measurement"]["complete"])

    def test_batch_groups_outputs_by_input_and_returns_original_context_order(self):
        crossed = dict(self.states, **{"S1.1": True})
        contexts = [{**self.context, "input": 1}, {**self.context, "states": crossed},
                    {**self.context, "input": 1, "alternative_output": 1}, self.context]
        records = self.acquisition.batch(contexts, self.estimates, repeats=2)
        self.assertEqual(len(self.detector.switch.selections), 12)
        self.assertEqual(len(self.detector.reads), 4 * 6 * 2)
        self.assertEqual([record["input"] for record in records], [1, 0, 1, 0])
        self.assertEqual([record["context_index"] for record in records], list(range(4)))
        self.assertEqual(records[2]["alternative_output"], 1)
        self.assertTrue(all(record["valid"] for record in records))
        self.assertEqual(self.detector.lasers.transitions, [(1, True), (1, False), (0, True)])

    def test_batch_preflights_later_invalid_context_before_moving_hardware(self):
        contexts = [self.context, {**self.context, "input": 6}]
        with self.assertRaises(ValueError):
            self.acquisition.batch(contexts, self.estimates)
        self.assertEqual(self.controller.commands, [])
        self.assertEqual(self.detector.switch.selections, [])


if __name__ == "__main__":
    unittest.main()
