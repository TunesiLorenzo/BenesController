import json
import math
import random
import tempfile
import unittest
from pathlib import Path

from benes.core.heater_circuit import HeaterCircuit
from benes.core.network import BenesNetwork
from benes.measurements.in_place_model import (InPlaceModel, TunedConfiguration, append_configuration, at_bound,
                                              current_model_path, fit_in_place_model, load_configurations,
                                              load_model, migrate_thermal_results, run_in_place_calibration,
                                              validation_summary)
from benes.measurements.in_place_plots import plot_run

R_HEATER = 121.5


def write_netlist(folder: Path, network, ground_ohm=5.0, link_ohm=3.0) -> tuple[Path, dict]:
    """One device per MZI; each stage returns through its own shared ground pad."""
    names = list(network.switches)
    lines, comments = [], []
    for index, name in enumerate(names, start=1):
        stage = int(name[1])
        comments.append(f"* mzi{index}: + t{index - 1}, ground g{stage}, heater nodes h_{index} ret_{index}")
        lines.append(f"Rplus_mzi{index} t{index - 1} h_{index} 25.0")
        lines.append(f"Rheater_mzi{index} h_{index} ret_{index} {R_HEATER}")
        lines.append(f"Rground_{index} ret_{index} g{stage} {ground_ohm}")
    for first, a in enumerate(names, start=1):
        for second, b in enumerate(names, start=1):
            if first < second and a[1] == b[1]:
                lines.append(f"Rlink_{first}_{second} ret_{first} ret_{second} {link_ohm}")
    path = folder / "test.cir"
    path.write_text("\n".join(comments + [".subckt heater_circuit"] + lines + [".ends heater_circuit"]) + "\n",
                    encoding="utf-8")
    return path, {name: f"mzi{index}" for index, name in enumerate(names, start=1)}


class CircuitTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.network = BenesNetwork()
        path, devices = write_netlist(Path(self.folder.name), self.network)
        self.circuit = HeaterCircuit(path, devices)

    def tearDown(self):
        self.folder.cleanup()

    def test_heater_alone_and_shared_ground(self):
        self.assertGreater(self.circuit.pad_resistance("S1.1"), 25 + R_HEATER)
        alone = self.circuit.alone_power_mw("S1.1", 3.0)
        together = self.circuit.heater_powers_mw({"S1.1": 3.0, "S1.2": 3.0, "S1.3": 3.0})["S1.1"]
        other_stage = self.circuit.heater_powers_mw({"S1.1": 3.0, "S2.1": 3.0})["S1.1"]
        self.assertLess(together, alone)
        self.assertAlmostEqual(other_stage, alone)

    def test_shared_offchip_return_couples_stages_and_leads_do_not(self):
        path, devices = write_netlist(Path(self.folder.name), self.network)
        common = HeaterCircuit(path, devices, common_ohm=2.0)
        alone = common.alone_power_mw("S1.1", 3.0)
        self.assertLess(common.heater_powers_mw({"S1.1": 3.0, "S2.1": 3.0})["S1.1"], alone)
        # Idle channels at 0 V also return current through their own heaters, so less than the full 2 Ω adds.
        added = common.pad_resistance("S1.1") - self.circuit.pad_resistance("S1.1")
        self.assertTrue(1.0 < added < 2.0, added)
        leads = HeaterCircuit(path, devices, lead_ohm=1.0, pad_ohm=0.5)
        self.assertAlmostEqual(leads.heater_powers_mw({"S1.1": 3.0, "S2.1": 3.0})["S1.1"],
                               leads.alone_power_mw("S1.1", 3.0))
        voltages = {name: 1.0 + 0.2 * index for index, name in enumerate(self.network.switches)}
        back = common.voltages_for_powers(common.heater_powers_mw(voltages))
        self.assertAlmostEqual(back["S5.3"], voltages["S5.3"], places=9)

    def test_voltages_for_powers_inverts_the_circuit(self):
        voltages = {name: 1.0 + 0.2 * index for index, name in enumerate(self.network.switches)}
        back = self.circuit.voltages_for_powers(self.circuit.heater_powers_mw(voltages))
        for name in self.network.switches:
            self.assertAlmostEqual(back[name], voltages[name], places=9)

    def test_missing_device_is_reported(self):
        with self.assertRaisesRegex(ValueError, "no device"):
            HeaterCircuit(self.circuit.path, {"S1.1": "mzi99"})


class SimulatedChip:
    """Each MZI switches with its true heater power, delivered through the shared-ground circuit.

    Light is split incoherently at every MZI, so a leak output collects the
    bar-fraction error of every MZI that sends light there.
    """

    def __init__(self, network, circuit, powers):
        self.network, self.circuit, self.powers = network, circuit, powers
        self.applied_voltages = {}
        # The cold table: each state's voltage with that heater alone, as a single-switch sweep finds it.
        self.settings = {"calibration": {name: {
            "cross": round(math.sqrt(values[True] / circuit.alone_power_mw(name, 1.0)), 2),
            "straight": round(math.sqrt(values[False] / circuit.alone_power_mw(name, 1.0)), 2)}
            for name, values in powers.items()}}
        self.source = self.output = None

    def drive_voltage(self, name, voltage):
        self.applied_voltages[name] = voltage
        return voltage

    def read(self):
        heat = self.circuit.heater_powers_mw(self.applied_voltages)
        bar_fraction = {name: math.sin(math.pi / 2 * (heat[name] - self.powers[name][True])
                                       / (self.powers[name][False] - self.powers[name][True])) ** 2
                        for name in self.network.switches}
        light = [0.0] * self.network.size
        light[self.source] = 1.0
        for stage in range(len(self.network.pairs)):
            after = [0.0] * self.network.size
            for row, power in enumerate(light):
                name = self.network.at.get((stage, row))
                if name is None:
                    after[self.network.step(stage, row, False)] += power
                    continue
                after[self.network.step(stage, row, False)] += power * bar_fraction[name]
                after[self.network.step(stage, row, True)] += power * (1 - bar_fraction[name])
            light = after
        return light[self.output] + 1e-6

    def light(self, source):
        self.source = source

    def select_output(self, output):
        self.output = output


class PipelineTests(unittest.TestCase):
    def test_pipeline_fits_powers_that_beat_the_cold_table(self):
        network = BenesNetwork()
        rng = random.Random(5)
        powers = {name: {True: rng.uniform(8.0, 15.0), False: rng.uniform(40.0, 60.0)} for name in network.switches}
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            path, devices = write_netlist(folder, network)
            circuit = HeaterCircuit(path, devices)
            chip = SimulatedChip(network, circuit, powers)
            run = run_in_place_calibration(chip, network, circuit, chip.read, chip.light, chip.select_output, folder,
                                          train=6, validate=3, seed=1, sleep=lambda seconds: None)
            saved = load_model(current_model_path(folder))
            files = plot_run(run.folder, circuit)
            self.assertTrue(all((run.folder / name).exists() for name in files))
        self.assertEqual(saved.power_mw, run.model.power_mw)
        self.assertEqual(len(run.validation), 3)

        def median_leak(key):
            values = sorted(v for r in run.validation for v in getattr(r, key).values())
            return values[len(values) // 2]

        self.assertLess(median_leak("model_mw"), median_leak("table_mw") / 3)
        self.assertIn("model voltages", validation_summary(run.validation))


class FitTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.network = BenesNetwork()
        path, devices = write_netlist(Path(self.folder.name), self.network)
        self.circuit = HeaterCircuit(path, devices)
        self.prior = {name: {True: 1.0, False: 2.0} for name in self.network.switches}

    def tearDown(self):
        self.folder.cleanup()

    def configuration(self, voltage, crossed, tuned=None, pinned=()):
        names = tuple(self.network.switches)
        return TunedConfiguration(dict.fromkeys(names, crossed), dict.fromkeys(names, voltage),
                                  names if tuned is None else tuned, pinned)

    def test_median_power_ignores_pinned_rows_and_keeps_the_prior_for_unseen_states(self):
        rows = [self.configuration(v, True) for v in (1.0, 1.1, 1.2)]
        rows.append(self.configuration(4.0, True, tuned=tuple(self.network.switches)[1:],
                                       pinned=tuple(self.network.switches)[:1]))
        model = fit_in_place_model(self.circuit, rows, self.prior)
        middle = self.circuit.heater_powers_mw(rows[1].voltages)
        self.assertAlmostEqual(model.power_mw["S1.1"][True], middle["S1.1"])
        self.assertEqual(model.rows["S1.1"], 3)
        self.assertEqual(model.power_mw["S1.1"][False], 2.0)

    def coupled_configurations(self, model, count, noise_mw, seed=3):
        rng = random.Random(seed)
        rows = []
        for _ in range(count):
            states = {name: bool(rng.getrandbits(1)) for name in self.network.switches}
            powers = {name: max(0.0, power + rng.gauss(0.0, noise_mw))
                      for name, power in model.heater_powers(states).items()}
            voltages = self.circuit.voltages_for_powers(powers)
            rows.append(TunedConfiguration(states, voltages, tuple(self.network.switches)))
        return rows

    def test_heat_coupling_is_recovered_and_predicted(self):
        rng = random.Random(7)
        truth = InPlaceModel({name: {True: rng.uniform(10.0, 30.0), False: rng.uniform(40.0, 80.0)}
                              for name in self.network.switches}, kappa_same=0.04, kappa_adjacent=0.01)
        rows = self.coupled_configurations(truth, 30, noise_mw=0.3)
        model = fit_in_place_model(self.circuit, rows, self.prior)
        self.assertAlmostEqual(model.kappa_same, 0.04, delta=0.005)
        self.assertAlmostEqual(model.kappa_adjacent, 0.01, delta=0.005)
        states = {name: index % 2 == 0 for index, name in enumerate(self.network.switches)}
        expected = self.circuit.voltages_for_powers(truth.heater_powers(states))
        for name, voltage in model.predict_voltages(self.circuit, states).items():
            self.assertAlmostEqual(voltage, expected[name], delta=0.03)

    def test_coupling_stays_off_when_the_data_do_not_resolve_it(self):
        rng = random.Random(8)
        truth = InPlaceModel({name: {True: rng.uniform(10.0, 30.0), False: rng.uniform(40.0, 80.0)}
                              for name in self.network.switches})
        model = fit_in_place_model(self.circuit, self.coupled_configurations(truth, 30, noise_mw=2.0), self.prior)
        few = fit_in_place_model(self.circuit, self.coupled_configurations(truth, 3, noise_mw=0.3), self.prior)
        self.assertEqual((few.kappa_same, few.kappa_adjacent), (0.0, 0.0))
        self.assertLess(model.kappa_same, 0.01)

    def test_states_near_zero_power_are_not_coupled(self):
        model = InPlaceModel({name: {True: 1.0, False: 50.0} for name in self.network.switches}, kappa_same=0.05)
        powers = model.heater_powers(dict.fromkeys(self.network.switches, True) | {"S1.1": False})
        self.assertEqual(powers["S1.2"], 1.0)
        self.assertAlmostEqual(powers["S1.1"], 50.0 - 0.05 * 2.0)

    def test_records_round_trip_and_old_format_is_refused(self):
        model = InPlaceModel({"S1.1": {True: 1.0, False: 2.0}}, kappa_same=0.03, kappa_adjacent=0.002)
        self.assertEqual(InPlaceModel.from_record(json.loads(json.dumps(model.record()))), model)
        older = model.record()
        del older["heat_coupling"]
        self.assertEqual(InPlaceModel.from_record(older).kappa_same, 0.0)
        configuration = self.configuration(1.5, False, pinned=("S1.1",))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "log.jsonl"
            append_configuration(path, configuration, self.circuit)
            [loaded] = load_configurations(path)
            self.assertIn("heater_power_mw", json.loads(path.read_text()))
            old = Path(folder) / "old.json"
            old.write_text(json.dumps({"unit": "mW", "baseline": {}, "kappa": {}}))
            with self.assertRaisesRegex(ValueError, "older"):
                load_model(old)
        self.assertEqual(loaded, configuration)

    def test_runs_saved_before_the_rename_are_moved_once(self):
        with tempfile.TemporaryDirectory() as folder:
            results = Path(folder)
            run = results / "Thermal_model" / "20261110_100927"
            run.mkdir(parents=True)
            (run / "thermal_fit.png").write_text("figure")
            (results / "Thermal_model" / "in_place_model.json").write_text("older")
            (results / "Thermal_model" / "thermal_model.json").write_text("newer")
            self.assertTrue(migrate_thermal_results(results))
            self.assertFalse((results / "Thermal_model").exists())
            self.assertTrue((results / "In_place_model" / "20261110_100927" / "in_place_fit.png").exists())
            self.assertEqual(current_model_path(results).read_text(), "newer")
            self.assertFalse(migrate_thermal_results(results))

    def test_search_bounds(self):
        self.assertTrue(at_bound(0.3, 0.0))
        self.assertTrue(at_bound(2.0, 2.5))
        self.assertFalse(at_bound(2.0, 2.2))


if __name__ == "__main__":
    unittest.main()
