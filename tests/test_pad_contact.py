import json
import math
import tempfile
import unittest
from pathlib import Path

from benes.core.network import BenesNetwork
from benes.measurements.mzi_fit import Reading, SweepPoint
from benes.measurements.mzi_probing import plan_calibration
from benes.measurements.pad_contact import (evaluate_pad_contact, optical_change_db,
                                            run_pad_contact_test, save_pad_contact_test)


class Controller:
    connected = True

    def __init__(self, names):
        self.settings = {"mapping": {name: index for index, name in enumerate(names)}}
        self.applied_voltages = dict.fromkeys(names, 0.0)

    def drive_voltage(self, name, voltage):
        self.applied_voltages[name] = float(voltage)


class Detector:
    background_settle_s = 0.0

    def __init__(self, controller, disconnected=()):
        self.controller = controller
        self.disconnected = set(disconnected)
        self.began = self.finished = False

    def begin(self):
        self.began = True

    def prepare(self, probe):
        self.probe = probe

    def read(self, probe):
        voltage = self.controller.applied_voltages[probe.name]
        power = 1.0 if probe.name in self.disconnected else 1.0 + voltage * voltage
        return Reading(power)

    def finish(self):
        self.finished = True


class PadContactTests(unittest.TestCase):
    def test_change_uses_powered_points_against_repeated_zero_baseline(self):
        points = [SweepPoint(0, 1.0), SweepPoint(1, 2.0), SweepPoint(2, 4.0), SweepPoint(0, 1.0)]
        self.assertAlmostEqual(optical_change_db(points), 10 * math.log10(4.0))
        result = evaluate_pad_contact(type("Probe", (), {"name": "S1.1"})(), 2.0, points, 3.0)
        self.assertTrue(result.passed)

    def test_detector_floor_crossing_is_a_pass_but_no_readings_are_suspect(self):
        crossing = [SweepPoint(0, None), SweepPoint(1, 0.001),
                    SweepPoint(2, 0.01), SweepPoint(0, None)]
        missing = [SweepPoint(0, None), SweepPoint(1, None),
                   SweepPoint(2, None), SweepPoint(0, None)]
        self.assertTrue(math.isinf(optical_change_db(crossing)))
        self.assertIsNone(optical_change_db(missing))

    def test_one_powered_point_at_detector_floor_is_not_discarded(self):
        points = [SweepPoint(0, 1e-4), SweepPoint(1, 8e-5),
                  SweepPoint(2, None), SweepPoint(0, 1e-4)]
        self.assertTrue(math.isinf(optical_change_db(points)))
        probe = type("Probe", (), {"name": "S1.1"})()
        self.assertTrue(evaluate_pad_contact(probe, 2.0, points, 3.0).passed)

    def test_one_late_baseline_does_not_turn_missing_measurements_into_a_pass(self):
        points = [SweepPoint(0, None), SweepPoint(1, None),
                  SweepPoint(2, None), SweepPoint(0, 1e-4)]
        self.assertIsNone(optical_change_db(points))

    def test_run_grades_every_pad_and_resets_the_whole_chip(self):
        network = BenesNetwork()
        names = tuple(network.switches)
        controller = Controller(names)
        probes = plan_calibration(network).steps[:2]
        detector = Detector(controller, disconnected={probes[1].name})
        results = run_pad_contact_test(
            controller, detector, network, probes, {probe.name: 2.0 for probe in probes},
            0.0, 1.0, sleep=lambda _seconds: None)

        self.assertTrue(results[probes[0].name].passed)
        self.assertFalse(results[probes[1].name].passed)
        self.assertEqual(set(controller.applied_voltages.values()), {0.0})
        self.assertTrue(detector.began)
        self.assertTrue(detector.finished)

    def test_report_contains_pin_and_four_readings(self):
        network = BenesNetwork()
        probe = plan_calibration(network).steps[0]
        points = [SweepPoint(0, 1.0), SweepPoint(1, 2.0), SweepPoint(2, 4.0), SweepPoint(0, 1.0)]
        result = evaluate_pad_contact(probe, 2.0, points, 1.0)
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            save_pad_contact_test(folder, {"switch_pins": {probe.name: 7}}, {probe.name: result})
            record = json.loads((folder / "pad_contact.json").read_text(encoding="utf-8"))
            self.assertEqual(record["passed"], 1)
            self.assertEqual(record["results"][0]["pin"], 7)
            self.assertEqual(len(record["results"][0]["readings"]), 4)
            self.assertTrue((folder / "pad_contact.csv").is_file())


if __name__ == "__main__":
    unittest.main()
