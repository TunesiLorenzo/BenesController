import tempfile
import unittest
from pathlib import Path

from benes.core.heater_circuit import HeaterCircuit
from benes.core.network import BenesNetwork
from benes.measurements.measurement_control import CalibrationStopped
from benes.measurements.permutation_analysis import discover_scan_files, load_scan
from benes.measurements.pm_permutation import (DRIVE_ELECTRICAL, DRIVE_IN_PLACE, DRIVE_TABLE, FLOOR_DBM,
                                               drive_voltages, matrix_record, measure_matrix, routed_summary,
                                               save_matrix)
from tests.test_in_place_model import write_netlist


class Lasers:
    def __init__(self):
        self.lit = []

    def light_only(self, source):
        self.lit.append(source)


class PowerMeterPermutationTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.network = BenesNetwork()
        path, devices = write_netlist(self.root, self.network)
        self.circuit = HeaterCircuit(path, devices)
        self.calibration = {name: {"cross": 0.4, "straight": 2.3} for name in self.network.switches}

    def tearDown(self):
        self.folder.cleanup()

    def test_electrical_drive_restores_every_cold_power_in_the_full_configuration(self):
        states = {name: index % 2 == 0 for index, name in enumerate(self.network.switches)}
        table = drive_voltages(DRIVE_TABLE, self.calibration, states)
        compensated = drive_voltages(DRIVE_ELECTRICAL, self.calibration, states, self.circuit)
        powers = self.circuit.heater_powers_mw(compensated)
        for name in self.network.switches:
            cold = self.circuit.alone_power_mw(name, table[name])
            self.assertAlmostEqual(powers[name], cold, delta=0.05 + 0.01 * cold)
        # The shared ground takes power away, so the bar heaters need a little more voltage.
        uncompensated = self.circuit.heater_powers_mw(table)
        bar = [name for name, crossed in states.items() if not crossed]
        self.assertTrue(all(uncompensated[name] < self.circuit.alone_power_mw(name, table[name]) for name in bar))
        self.assertTrue(all(compensated[name] > table[name] for name in bar))

    def test_in_place_drive_needs_a_model(self):
        with self.assertRaises(ValueError):
            drive_voltages(DRIVE_IN_PLACE, self.calibration, dict(self.network.states), self.circuit, None)

    def test_matrix_lights_one_input_at_a_time_and_retries_out_of_range(self):
        lasers, selected, waits = Lasers(), [], []
        values = iter([None] + [-10.0] * 40)
        readings = measure_matrix(lambda: next(values), lasers, selected.append, settle_s=0.2,
                                  sleep=waits.append)
        self.assertEqual(lasers.lit, [0, 1, 2, 3, 4, 5])
        self.assertEqual(selected, [output for _ in range(6) for output in range(6)])
        self.assertEqual(len(readings), 36)
        self.assertEqual(readings[1, 1], -10.0)   # retried after the out-of-range sentinel

    def test_stop_interrupts_the_matrix(self):
        import threading
        stop = threading.Event()
        stop.set()
        with self.assertRaises(CalibrationStopped):
            measure_matrix(lambda: -10.0, Lasers(), lambda output: None, stop=stop, sleep=lambda s: None)

    def test_saved_matrix_is_read_by_the_permutation_analysis(self):
        permutation = (2, 1, 3, 4, 6, 5)
        readings = {(i, o): (-5.0 if permutation[i - 1] == o else -45.0) for i in range(1, 7) for o in range(1, 7)}
        readings[3, 1] = None
        record = matrix_record(permutation, readings, {"drive": DRIVE_ELECTRICAL})
        folder = self.root / "Measurements" / "scan"
        save_matrix(folder, record)
        [path] = discover_scan_files(self.root)
        scan = load_scan(path)
        self.assertEqual(scan.permutation, permutation)
        self.assertEqual(scan.peak_dbm[1][0], -5.0)          # output 2, input 1
        self.assertEqual(scan.peak_dbm[0][2], FLOOR_DBM)     # below range stored at the floor
        self.assertEqual(record["outputs"][0]["lines"]["3"]["below_floor"], True)
        self.assertEqual(routed_summary(record), (-5.0, 40.0))


if __name__ == "__main__":
    unittest.main()
