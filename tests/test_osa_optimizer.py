"""The OSA adapter measures only the input line being tuned, in linear mW."""

import math
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from benes.core.heater_circuit import HeaterCircuit
from benes.core.network import BenesNetwork
from benes.measurements.in_place_model import current_model_path, load_model, run_in_place_calibration
from benes.measurements.voltage_optimizer import optimize_paths, osa_line_reader
from tests.test_in_place_model import SimulatedChip, write_netlist


class OSALineReaderTests(unittest.TestCase):
    def setUp(self):
        self.switch = Mock()
        self.read_spectrum = Mock(return_value=(
            [1549.9, 1549.99, 1550.0, 1550.01, 1551.0, 1552.0, 1553.0],
            [-50.0, -22.0, -20.0, -17.0, 10.0, 30.0, 40.0],
        ))

    def test_output_selection_and_spectrum_read_use_one_based_ports(self):
        light, select_output, read = osa_line_reader(self.switch, self.read_spectrum, {0: 1550.0}, 0.02)
        light(0)
        for output in (0, 5, 2):
            with self.subTest(output=output):
                select_output(output)
                read()
                self.switch.select_output.assert_called_with(output + 1)
                self.read_spectrum.assert_called_with(output + 1)

    def test_selected_input_uses_its_peak_in_mw_despite_a_brighter_other_line(self):
        light, select_output, read = osa_line_reader(
            self.switch, self.read_spectrum, {0: 1550.0, 4: 1551.0}, 0.02)
        select_output(2)
        light(0)
        self.assertAlmostEqual(read(), 10 ** (-17.0 / 10))
        light(4)
        self.assertAlmostEqual(read(), 10.0)
        light(0)
        self.assertAlmostEqual(read(), 10 ** (-17.0 / 10))

    def test_unassigned_input_reports_its_one_based_number(self):
        light, _, _ = osa_line_reader(self.switch, self.read_spectrum, {0: 1550.0}, 0.02)
        with self.assertRaisesRegex(ValueError, "Input 5 has no WDM wavelength"):
            light(4)
        self.read_spectrum.assert_not_called()
        self.switch.select_output.assert_not_called()

    def test_line_outside_the_trace_cannot_be_mistaken_for_zero_leak(self):
        light, select_output, read = osa_line_reader(self.switch, self.read_spectrum, {0: 1560.0}, 0.02)
        light(0)
        select_output(0)
        with self.assertRaisesRegex(ValueError, "input 1.*1560.*OSA wavelength range"):
            read()

    def test_invalid_traces_cannot_be_mistaken_for_zero_leak(self):
        light, select_output, read = osa_line_reader(self.switch, self.read_spectrum, {0: 1550.0}, 0.02)
        light(0)
        select_output(0)
        for spectrum, message in (
            (([1550.0, 1551.0, 1552.0], [-20.0, -30.0]), "mismatched"),
            (([1550.0, 1551.0, 1552.0], [float("nan"), -30.0, -40.0]), "non-finite"),
            (([float("inf"), 1551.0, 1552.0], [-20.0, -30.0, -40.0]), "non-finite"),
        ):
            with self.subTest(message=message, spectrum=spectrum):
                self.read_spectrum.return_value = spectrum
                with self.assertRaisesRegex(ValueError, message):
                    read()

    def test_optimize_paths_uses_each_source_line_and_leak_output(self):
        controller = SimpleNamespace(applied_voltages={"S1.1": 2.0, "S1.2": 2.0})
        controller.drive_voltage = lambda name, voltage: controller.applied_voltages.__setitem__(name, voltage)
        current_output = []
        switch = SimpleNamespace(select_output=lambda output: current_output.append(output))
        reads = []

        def spectrum(output):
            self.assertEqual(output, current_output[-1])
            reads.append(output)
            first_leak = 0.01 + (controller.applied_voltages["S1.1"] - 1.85) ** 2
            second_leak = 0.01 + (controller.applied_voltages["S1.2"] - 2.15) ** 2
            first = 1.0 - first_leak if output == 1 else first_leak
            second = second_leak if output == 1 else 1.0 - second_leak
            return ([1550.0, 1551.0, 1552.0, 1553.0],
                    [10 * math.log10(first), 10 * math.log10(second), 30.0, 40.0])

        light, select_output, read = osa_line_reader(switch, spectrum, {0: 1550.0, 1: 1551.0}, 0.02)
        paths = optimize_paths(
            controller, ((0, 0, (("S1.1", 1),)), (1, 1, (("S1.2", 0),))), read,
            light=light, select_output=select_output, settle_s=0, sleep=lambda seconds: None)

        self.assertEqual([(path.source, path.output) for path in paths], [(0, 0), (1, 1)])
        self.assertAlmostEqual(controller.applied_voltages["S1.1"], 1.85)
        self.assertAlmostEqual(controller.applied_voltages["S1.2"], 2.15)
        for path in paths:
            self.assertGreater(path.after_mw, path.before_mw)
            [tuned] = path.switches
            self.assertAlmostEqual(tuned.start_mw, 0.0325)
            self.assertAlmostEqual(tuned.best_mw, 0.01)
            self.assertLess(tuned.best_mw, tuned.start_mw)
        self.assertEqual(current_output, [1, 2, 1, 2, 1, 2])
        self.assertEqual(set(reads), {1, 2})


class OSAInPlacePipelineTests(unittest.TestCase):
    def test_osa_pipeline_matches_a_power_meter_with_the_same_simulated_chip(self):
        network = BenesNetwork()
        rng = random.Random(5)
        powers = {name: {True: rng.uniform(8.0, 15.0), False: rng.uniform(40.0, 60.0)}
                  for name in network.switches}
        wavelengths = {source: 1550.0 + source for source in range(network.size)}
        outputs_read = set()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            netlist, devices = write_netlist(folder, network)
            circuit = HeaterCircuit(netlist, devices)
            meter_chip = SimulatedChip(network, circuit, powers)
            osa_chip = SimulatedChip(network, circuit, powers)
            selector = SimpleNamespace(select_output=lambda output: osa_chip.select_output(output - 1))

            def spectrum(output):
                self.assertEqual(output, osa_chip.output + 1)
                outputs_read.add(output)
                line_dbm = []
                for source in range(network.size):
                    osa_chip.light(source)
                    line_dbm.append(10 * math.log10(osa_chip.read()))
                return list(wavelengths.values()) + [1556.0, 1557.0], line_dbm + [30.0, 40.0]

            light, select_output, read = osa_line_reader(selector, spectrum, wavelengths, 0.02)
            meter_run = run_in_place_calibration(
                meter_chip, network, circuit, meter_chip.read, meter_chip.light, meter_chip.select_output,
                folder / "meter", train=3, validate=1, seed=1, settle_s=0, sleep=lambda seconds: None)
            osa_run = run_in_place_calibration(
                osa_chip, network, circuit, read, light, select_output, folder / "osa",
                train=3, validate=1, seed=1, settle_s=0, sleep=lambda seconds: None)
            saved = load_model(current_model_path(folder / "osa"))

        self.assertEqual(outputs_read, set(range(1, network.size + 1)))
        self.assertEqual(osa_run.training, meter_run.training)
        self.assertEqual(saved.power_mw, meter_run.model.power_mw)
        self.assertEqual(len(osa_run.validation), 1)
        for field in ("table_mw", "model_mw", "tuned_mw"):
            osa_leaks = getattr(osa_run.validation[0], field)
            meter_leaks = getattr(meter_run.validation[0], field)
            self.assertEqual(osa_leaks.keys(), set(network.switches))
            for name in network.switches:
                with self.subTest(field=field, switch=name):
                    self.assertAlmostEqual(osa_leaks[name], meter_leaks[name], places=12)


if __name__ == "__main__":
    unittest.main()
