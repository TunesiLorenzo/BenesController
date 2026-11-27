"""run_calibration re-scans each coarse state finely and saves the measured point nearest the real extremum."""

import json
import math
import tempfile
import unittest
from pathlib import Path

from benes.core.network import BenesNetwork
from benes.measurements.mzi_characterization import run_calibration, save_calibration
from benes.measurements.mzi_fit import Reading
from benes.measurements.mzi_probing import Probe

K_MW_PER_V2 = 4.9
X_PI = 25.0
DARK_X = 20.0      # real null at 20 mW ≈ 2.020 V, between the 0.1 V grid points 2.0 and 2.1


class FakeController:
    connected = True

    def __init__(self, names):
        self.settings = {"mapping": {name: index for index, name in enumerate(names)},
                         "calibration": {name: {"cross": None, "straight": None} for name in names}}
        self.applied_voltages = dict.fromkeys(names, 0.0)
        self.saved = {}

    def drive_voltage(self, name, voltage):
        self.applied_voltages[name] = float(voltage)
        return voltage

    def heater_power_mw(self, name, voltage):
        return K_MW_PER_V2 * voltage * voltage

    def set_calibration(self, name, bar, cross):
        self.saved[name] = (bar, cross)


class FakeDetector:
    unit = "mW"

    def __init__(self, controller, name):
        self.controller, self.name, self.reads = controller, name, 0

    def begin(self):
        pass

    def prepare(self, probe):
        pass

    def finish(self):
        pass

    def read(self, probe):
        self.reads += 1
        x = K_MW_PER_V2 * self.controller.applied_voltages[self.name] ** 2
        phase = math.pi * (x - DARK_X) / X_PI + math.pi
        return Reading(1e-6 + 1e-3 * (1 + math.cos(phase)) / 2)


class CalibrationRefineTests(unittest.TestCase):
    def run_one(self, refine):
        network = BenesNetwork()
        controller = FakeController(network.switches)
        name = "S2.2"
        # Bright when bar: the dark state is cross.
        probe = Probe(name, 2, 0, False, tuple((other, True) for other in network.switches if other != name), 3)
        detector = FakeDetector(controller, name)
        voltages = [round(step * 0.1, 1) for step in range(46)]
        results = run_calibration(controller, detector, network, [probe], voltages, 0.0, refine=refine,
                                  sleep=lambda s: None)
        return results[name], controller, detector

    def test_fine_rescan_moves_the_dark_state_onto_the_real_null(self):
        coarse, _, coarse_detector = self.run_one(refine=False)
        result, controller, detector = self.run_one(refine=True)
        true_v = math.sqrt(DARK_X / K_MW_PER_V2)
        self.assertGreater(abs(coarse.cross.voltage - true_v), 0.015)
        self.assertLessEqual(abs(result.cross.voltage - true_v), 0.011)
        self.assertAlmostEqual(result.refine["cross"]["fitted_extremum_v"], true_v, delta=0.005)
        self.assertEqual(result.refine["cross"]["coarse_voltage_v"], coarse.cross.voltage)
        self.assertEqual(controller.saved["S2.2"], (result.bar.voltage, result.cross.voltage))
        self.assertGreater(detector.reads, coarse_detector.reads + 20)
        # The bright (bar) state: real maximum at 45 mW ≈ 3.03 V.
        self.assertLessEqual(abs(result.bar.voltage - math.sqrt(45 / K_MW_PER_V2)), 0.011)
        # Every heater ends at 0 V.
        self.assertEqual(set(controller.applied_voltages.values()), {0.0})

    def test_fine_points_never_reach_the_coarse_point_callback(self):
        network = BenesNetwork()
        controller = FakeController(network.switches)
        probe = Probe("S2.2", 2, 0, False, tuple((other, True) for other in network.switches if other != "S2.2"), 3)
        coarse, fine = [], []
        voltages = [round(step * 0.1, 1) for step in range(46)]
        run_calibration(controller, FakeDetector(controller, "S2.2"), network, [probe], voltages, 0.0,
                        on_point=lambda name, index, total, point: coarse.append(index),
                        on_refine_point=lambda name, state, index, total, point: fine.append((state, index)),
                        sleep=lambda s: None)
        # The live plot treats a repeated index as a rescan of that coarse point, so indices must not restart.
        self.assertEqual(coarse, list(range(1, len(voltages) + 1)))
        self.assertEqual({state for state, _ in fine}, {"cross", "bar"})

    def test_refine_rows_are_saved_beside_the_coarse_sweep(self):
        result, _, _ = self.run_one(refine=True)
        with tempfile.TemporaryDirectory() as folder:
            save_calibration(Path(folder), {"comment": ""}, {"S2.2": result})
            record = json.loads((Path(folder) / "mzi_calibration.json").read_text(encoding="utf-8"))
            saved = record["mzi_calibrations"]["S2.2"]
            self.assertEqual(saved["cross_voltage_v"], result.cross.voltage)
            self.assertIn("coarse_voltage_v", saved["refine"]["cross"])
            rows = (Path(folder) / "mzi_sweeps.csv").read_text(encoding="utf-8")
            self.assertIn("refine_cross,S2.2", rows)
            self.assertIn("refine_bar,S2.2", rows)


if __name__ == "__main__":
    unittest.main()
