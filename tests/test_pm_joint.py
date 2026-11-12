"""Joint table optimization against coherent, externally measured powers."""

import cmath
import json
import math
import threading
import unittest

from benes.core.network import BenesNetwork
from benes.measurements.measurement_control import CalibrationStopped
from benes.measurements.pm_joint import JointTableCalibrator, fit_fringe, routing_contexts
from tests.coherent_pm import CoherentController, CoherentDetector


class PhysicalDetector(CoherentDetector):
    """Keep common heater phase, static port phases and unequal output loss.

    A heater's common phase matters when paths later recombine.  Omitting it
    accidentally makes some external measurements too easy to calibrate.
    This fixture remains intentionally distinct from the power-only GUI sim.
    """

    def __init__(self, controller, network, seed=41):
        super().__init__(controller, network, seed)
        self.common_phase = True
        self.output_gains = (0.94, 0.81, 0.89, 0.97, 0.86, 0.92)

    def powers(self, source):
        key = source, tuple(self.controller.applied_voltages.values()), tuple(self.dispersion.items())
        if key in self.profile_cache:
            return self.profile_cache[key]
        fields = [0j] * self.network.size
        fields[source] = 1
        for stage, pairs in enumerate(self.network.pairs):
            outgoing = fields[:]
            for index, (a, b) in enumerate(pairs):
                name = f"S{stage + 1}.{index + 1}"
                phase = self.phase(name, source)
                common = cmath.exp(0.5j * phase) if self.common_phase else 1
                bar, cross = common * math.cos(phase / 2), common * 1j * math.sin(phase / 2)
                # Fixed port phases do not move the physical switch states,
                # but do change interference minima of a complete path.
                first = fields[a] * cmath.exp(0.17j * (stage + index + 1))
                second = fields[b] * cmath.exp(-0.31j * (stage + 2 * index + 1))
                outgoing[a], outgoing[b] = bar * first + cross * second, cross * first + bar * second
            fields = [0j] * self.network.size
            for row, value in enumerate(outgoing):
                fields[self.network.links[stage][row]] = value
        result = tuple(gain * abs(value) ** 2 + self.floor
                       for gain, value in zip(self.output_gains, fields))
        self.profile_cache[key] = result
        return result


class JointTests(unittest.TestCase):
    def bench(self, seed=41):
        network = BenesNetwork()
        controller = CoherentController(network)
        detector = PhysicalDetector(controller, network, seed)
        calibrator = JointTableCalibrator(controller, detector, network,
                                          [i / 10 for i in range(51)], 0,
                                          tolerance_v=0.02, sleep=lambda _: None)
        calibrator.acq.initialise()
        return network, controller, detector, calibrator

    def test_unknown_frequency_fit_predicts_period_without_assigning_state(self):
        points = [(math.sqrt(i * 2), 0.4 + 0.3 * math.cos(0.7 * i * 2 + 1.2)) for i in range(13)]
        fit = fit_fringe(points)
        self.assertIsNotNone(fit)
        self.assertAlmostEqual(fit.frequency_v2, 0.7, delta=0.001)
        self.assertAlmostEqual(fit.half_period_v2, math.pi / 0.7, delta=0.01)
        self.assertLess(fit.rms, 1e-4)
        self.assertTrue(fit.minima(0, 24))
        self.assertIsNone(fit_fringe([(i, 0.2) for i in range(13)]))

    def test_contexts_cover_both_local_arms_and_multiple_full_backgrounds(self):
        network = BenesNetwork()
        for name, (stage, pair) in network.switches.items():
            for crossed in (False, True):
                contexts = routing_contexts(network, name, crossed)
                self.assertEqual(len(contexts), 4)
                self.assertEqual(len({context["input"] for context in contexts}), 2)
                self.assertGreater(len({tuple(context["states"].values()) for context in contexts}), 1)
                for background in (0, 1):
                    selected = [context for context in contexts if context["background"] == background]
                    self.assertEqual({network.trace(c["input"], c["states"]).rows[stage] for c in selected}, set(pair))
                for context in contexts:
                    self.assertEqual(set(context["states"]), set(network.switches))
                    self.assertEqual(context["states"][name], crossed)
                    self.assertEqual(network.mapping(context["states"])[context["input"]], context["expected_output"])

    def test_initialization_is_bounded_and_never_claims_verified_states(self):
        network, controller, detector, calibrator = self.bench()
        updates = []
        table = calibrator.initialize(on_update=lambda *args: updates.append(args))
        self.assertEqual(set(table), set(network.switches))
        # One update per coarse scan, plus one after the measured label orientation.
        self.assertEqual(len(updates), len(table) + 1)
        self.assertTrue(all(values["bar"] != values["cross"] for values in table.values()))
        self.assertTrue(all(0 <= value <= 5 for _, value in controller.sent))
        self.assertTrue(all(not value["verified"] for value in calibrator.initialization.values()))
        self.assertTrue(any(value["period_resolved"] for value in calibrator.initialization.values()))
        json.dumps(calibrator.initialization, allow_nan=False)

    def test_saved_table_is_only_a_starting_hint_and_still_measured(self):
        network, controller, detector, calibrator = self.bench()
        start = detector.true_estimates()
        table = calibrator.initialize(start)
        self.assertEqual(table, start)
        self.assertTrue(all(value["used_saved_hint"] for value in calibrator.initialization.values()))
        self.assertGreater(calibrator.acq.completed_reads, 100)

    def test_real_local_refinement_uses_both_states_and_fresh_confirmation(self):
        network, controller, detector, calibrator = self.bench()
        table = detector.true_estimates()
        table["S3.1"]["bar"] += 0.12
        table["S3.1"]["cross"] -= 0.1
        updates = []
        updated, sweeps, diagnostics = calibrator.refine(table, 1,
            skip_names=set(network.switches) - {"S3.1"}, on_update=lambda *args: updates.append(args))
        self.assertEqual(len(updates), 1)
        self.assertEqual(set(sweeps), {"S3.1"})
        self.assertEqual(sweeps["S3.1"].unit, "fraction")
        self.assertFalse(diagnostics["S3.1"]["table_verified"])
        for state in ("bar", "cross"):
            evidence = diagnostics["S3.1"]["states"][state]
            self.assertLess(evidence["objective"], 0.002)
            confirmation = evidence["confirmation"]
            self.assertIn(updated["S3.1"][state], [p["voltage_v"] for p in confirmation])
            self.assertEqual(evidence["attempts"][-1]["mode"], "confirmation")
            expected = len(calibrator.contexts("S3.1", state))
            self.assertTrue(all(len(p["profiles"]) == expected for p in confirmation))
            self.assertTrue(all(len(p["profiles"][0]["samples_mw"][0]) == 3 for p in confirmation))
        self.assertEqual(table["S3.1"]["bar"], detector.true_estimates()["S3.1"]["bar"] + 0.12)

    def test_cancelled_refinement_retains_current_estimates(self):
        network, controller, detector, calibrator = self.bench()
        stop = threading.Event()
        stop.set()
        calibrator.stop_event = stop
        table = detector.true_estimates()
        with self.assertRaises(CalibrationStopped):
            calibrator.refine(table, 1)
        self.assertEqual(calibrator.current_estimates, table)

    def test_restart_does_not_create_out_of_range_or_collapse_pairs(self):
        network, controller, detector, calibrator = self.bench()
        table = detector.true_estimates()
        restarted = calibrator.restart(table)
        self.assertNotEqual(table, restarted)
        self.assertTrue(all(0 <= value <= 5 for pair in restarted.values() for value in pair.values()))
        self.assertTrue(all(pair["bar"] != pair["cross"] for pair in restarted.values()))


if __name__ == "__main__":
    unittest.main()
