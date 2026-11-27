import csv
import json
import math
import tempfile
import unittest
from pathlib import Path

from benes.core.heater_circuit import HeaterCircuit
from benes.core.network import BenesNetwork
from benes.measurements.electrical_jump import (CalibrationFit, latest_fits, lit_input, predict_jump, predict_scan,
                                                read_scan, write_prediction)
from tests.test_in_place_model import write_netlist


def fit_record(x_pi=25.0, phase0=0.0, amplitude=1.0, rms=0.01):
    return {"offset": 0.0, "amplitude": amplitude, "x_pi": x_pi, "phase0_rad": phase0, "rms": rms, "x_unit": "mW"}


class ElectricalJumpTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.network = BenesNetwork()
        path, devices = write_netlist(self.root, self.network)
        self.circuit = HeaterCircuit(path, devices)
        # Every MZI at 0 V is cross; input 1 then reaches output lit_input says.
        self.states = dict.fromkeys(self.network.switches, True)
        self.voltages = dict.fromkeys(self.network.switches, 0.0)

    def tearDown(self):
        self.folder.cleanup()

    def path_of(self, output):
        return [name for name, _ in self.network.trace(lit_input(self.network, self.states, output),
                                                       self.states).states]

    def test_only_heaters_sharing_a_lit_path_ground_jump(self):
        output = 0
        path = self.path_of(output)
        # phase0 < 0 puts each path heater just before its peak, so a power drop dims the light.
        fits = {name: CalibrationFit(25.0, -0.3, "run") for name in self.network.switches}
        voltages = {**self.voltages, **{name: 0.5 for name in path}}
        stage_mates = {name: [other for other in self.network.switches
                              if other != name and other[1] == name[1]] for name in path}
        aggressor = next(mate for name in path for mate in stage_mates[name] if mate not in path)
        prediction = predict_jump(self.circuit, self.network, fits, self.states, voltages, output, aggressor, 0.0, 4.0)
        self.assertFalse(prediction.on_path)
        [moved] = prediction.moved
        self.assertEqual(moved.name[1], aggressor[1])
        self.assertLess(moved.delta_mw, 0)
        self.assertLess(prediction.relative_change, 0)
        # A path heater toggled itself is switching, not a jump.
        own = predict_jump(self.circuit, self.network, fits, self.states, voltages, output, path[0], 0.0, 4.0)
        self.assertTrue(own.on_path)
        self.assertIsNone(own.relative_change)

    def test_a_moved_heater_without_a_fit_gives_no_number(self):
        output = 0
        path = self.path_of(output)
        mate = next(other for other in self.network.switches if other[1] == path[0][1] and other not in path)
        prediction = predict_jump(self.circuit, self.network, {}, self.states, self.voltages, output, mate, 0.0, 4.0)
        self.assertEqual(prediction.unfitted, (path[0],))
        self.assertIsNone(prediction.relative_change)

    def test_newest_usable_fit_wins(self):
        calibration = self.root / "calibration"
        for name, fits in (("20261101_000000_complete", {"S1.1": fit_record(20.0), "S1.2": fit_record(21.0)}),
                           ("20261102_000000_single", {"S1.1": fit_record(30.0),
                                                       "S1.2": fit_record(31.0, rms=0.5)})):
            (calibration / name).mkdir(parents=True)
            record = {"mzi_calibrations": {mzi: {"fit": fit} for mzi, fit in fits.items()}}
            (calibration / name / "mzi_calibration.json").write_text(json.dumps(record), encoding="utf-8")
        fits = latest_fits(calibration)
        self.assertEqual(fits["S1.1"].x_pi, 30.0)
        # The newer S1.2 fit is too poor to trust.
        self.assertEqual(fits["S1.2"].x_pi, 21.0)
        self.assertEqual(fits["S1.2"].source, "20261101_000000_complete")

    def test_saved_scan_is_read_predicted_and_written(self):
        output = 0
        path = self.path_of(output)
        mate = next(other for other in self.network.switches if other[1] == path[0][1] and other not in path)
        scan = self.root / "scan"
        target = scan / mate.replace(".", "_")
        target.mkdir(parents=True)
        voltages = {**self.voltages, path[0]: 0.5}
        settings = {"aggressors": [mate], "lows": {mate: 0.0}, "highs": {mate: 4.0}, "output": output + 1,
                    "switch_states": {name: "cross" for name in self.network.switches},
                    "applied_voltages": voltages}
        (target / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        with (target / "averaged.csv").open("w", encoding="utf-8", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["time_ms", "rising_mean", "rising_std", "falling_mean", "falling_std",
                             "toggle_response", "non_flipping"])
            for step in range(-10, 300):
                writer.writerow([step, 80.0, 1, 80.0, 1, -2.0 if step >= 0 else 0.0, 0.0])
        [item] = read_scan(scan, (3.0, 15.0))
        self.assertEqual(item.level_adc, 80.0)
        self.assertAlmostEqual(item.fast_adc, -2.0)
        fits = {name: CalibrationFit(25.0, -0.3, "run") for name in self.network.switches}
        [(measured, prediction, predicted)] = predict_scan(self.circuit, self.network, fits, [item], dark_adc=10.0)
        self.assertAlmostEqual(predicted, 70.0 * prediction.relative_change)
        self.assertTrue(math.isfinite(predicted) and predicted < 0)
        csv_path = write_prediction(scan, [(measured, prediction, predicted)], fits)
        with csv_path.open(encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[0]["path_mzi"], path[0])


if __name__ == "__main__":
    unittest.main()
