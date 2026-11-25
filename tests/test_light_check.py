import json
import tempfile
import unittest
from pathlib import Path

from benes.core.heater_circuit import HeaterCircuit
from benes.core.network import BenesNetwork
from benes.measurements.light_check import DEFAULT_PAIRS, plan_light_check, run_light_check
from tests.test_in_place_model import write_netlist
from tests.test_thermal_coupling import Lasers, SimulatedChip


class RouteLightChip(SimulatedChip):
    """No heat coupling; the aggressor's high state scales the detected light by a per-output factor."""

    def __init__(self, circuit, victim, bright_crossed, aggressor, change_by_output):
        super().__init__(circuit, victim, bright_crossed, kappa=0.0, tau_s=0.01, noise=0.0)
        self.aggressor, self.change_by_output = aggressor, change_by_output
        self.output = None

    def reading(self):
        value = super().reading()
        high = self.applied_voltages[self.aggressor] == self.high_v
        return value * (1 + self.change_by_output.get(self.output, 0.0)) if high else value


class LightCheckTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.network = BenesNetwork()
        path, devices = write_netlist(self.root, self.network)
        self.circuit = HeaterCircuit(path, devices)

    def tearDown(self):
        self.folder.cleanup()

    def test_default_pairs_get_two_distinct_routes(self):
        plan, skipped = plan_light_check(self.network, DEFAULT_PAIRS, known=set(self.network.switches))
        self.assertEqual(skipped, {})
        for victim, aggressor in DEFAULT_PAIRS:
            routes = [item for item in plan if (item.victim, item.aggressor) == (victim, aggressor)]
            self.assertEqual(len(routes), 2)
            self.assertNotEqual({(r.probe.input, r.probe.output) for r in routes}.__len__(), 1)
            for item in routes:
                self.assertNotIn(aggressor, item.path)
                self.assertIn(victim, item.path)

    def test_bright_step_recovers_a_route_dependent_light_change(self):
        victim, aggressor = "S3.1", "S3.2"
        plan, _ = plan_light_check(self.network, [(victim, aggressor)], known=set(self.network.switches))
        outputs = [item.probe.output for item in plan]
        change = {outputs[0]: -0.05, outputs[1]: 0.0}
        chip = RouteLightChip(self.circuit, victim, plan[0].probe.bright_crossed, aggressor, change)
        calibration = chip.settings["calibration"][aggressor]

        def select(output):
            chip.output = output

        def high_for(item):
            crossed = dict(item.probe.background)[aggressor]
            return calibration["straight" if crossed else "cross"]

        steps = []
        for item in plan:
            chip.bright_crossed = item.probe.bright_crossed
            chip.high_v = high_for(item)
            out = self.root / f"run_{item.probe.output}"
            out.mkdir()
            found, failures = run_light_check(chip, self.network, [item], chip, Lasers(), select, out,
                                              half_period_s=0.1, cycles=4, jitter_s=0.0, settle_s=0.0,
                                              level_s=0.02, sleep=lambda s: None)
            self.assertEqual(failures, {})
            steps.extend(found)
            self.assertTrue((out / "light_check.csv").is_file())
            self.assertEqual(len(json.loads((out / "light_check.json").read_text())["steps"]), 1)
        self.assertAlmostEqual(steps[0].bright_change_pct, -5.0, delta=0.2)
        # The victim's own shared-ground drop moves it off the extremum: a small second-order dip remains.
        self.assertAlmostEqual(steps[1].bright_change_pct, 0.0, delta=0.5)
        self.assertEqual(set(chip.applied_voltages.values()), {0.0})


if __name__ == "__main__":
    unittest.main()
