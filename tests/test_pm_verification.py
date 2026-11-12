"""End-to-end acceptance, refusal and recovery of shared MZI setpoints."""

import json
import math
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from benes.core.network import BenesNetwork
from benes.measurements.measurement_control import CalibrationStopped
from benes.measurements.pm_calibration import (
    LabelResult, PMCalibrationRun, evaluate_label_test, isolated_probe,
    load_pm_checkpoint, measure_configuration, resolve_labels, run_pm_calibration,
    save_pm_calibration, save_pm_checkpoint, verify_adjacent, verify_all_routes,
)
from tests.test_pm_calibration import ideal_measure
from tests.coherent_pm import CoherentController, CoherentDetector


def instrument_fixture(seed=41):
    network = BenesNetwork()
    controller = CoherentController(network)
    detector = CoherentDetector(controller, network, seed)
    controller.connected = True
    controller.settings = {"mapping": {name: index for index, name in enumerate(network.switches)}}
    controller.commits = []
    controller.set_calibrations = lambda table: controller.commits.append(table)
    select = detector.switch.select_output
    detector.switch.select_output = lambda output, **options: select(output)
    detector.begin = lambda: None
    detector.finished = False

    def finish():
        detector.finished = True
        detector.lasers.lit = None

    detector.finish = finish
    return network, controller, detector


class RoutingEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.network, self.controller, self.detector = instrument_fixture()

    def test_missing_or_zero_clipped_outputs_cannot_certify_labels(self):
        for row in ([1.0, *([None] * 5)], [1.0, *([0.0] * 5)], [None] * 6):
            with self.subTest(row=row):
                test = evaluate_label_test({}, [row] * 6, tuple(range(6)), 10)
                self.assertFalse(any(test.clean(source) for source in range(6)))
                self.assertEqual(test.observed, (None,) * 6)

    def test_unresolved_assignment_is_not_verified(self):
        labels = resolve_labels(self.network, ideal_measure(self.network, set()), max_tests=1)
        self.assertTrue(labels.consistent)
        self.assertGreater(labels.remaining, 1)
        self.assertFalse(labels.resolved)

    def test_valid_zero_power_requires_explicit_uncertainty_and_finite_margin(self):
        powers = [[0.001 if source == output else 0.0 for output in range(6)] for source in range(6)]
        test = evaluate_label_test({}, powers, tuple(range(6)), 10, power_uncertainty=(5e-8, 0.04))
        self.assertTrue(all(test.clean(source) for source in range(6)))
        self.assertTrue(all(math.isfinite(margin) and 40 < margin < 50 for margin in test.margins_db))
        missing = [[None if power == 0 else power for power in row] for row in powers]
        test = evaluate_label_test({}, missing, tuple(range(6)), 10, power_uncertainty=(5e-8, 0.04))
        self.assertFalse(any(test.clean(source) for source in range(6)))

    def test_signal_inside_head_uncertainty_cannot_certify_routing(self):
        powers = [[7e-8 if source == output else 0.0 for output in range(6)] for source in range(6)]
        test = evaluate_label_test({}, powers, tuple(range(6)), 10, power_uncertainty=(5e-8, 0.04))
        self.assertFalse(any(test.clean(source) for source in range(6)))

    def test_label_matrix_shape_and_margin_are_validated(self):
        for powers, margin in (([[1.0]], 10), ([[1.0] * 6] * 6, 0)):
            with self.assertRaises(ValueError):
                evaluate_label_test({}, powers, tuple(range(6)), margin)

    def test_routing_requires_measured_endpoints_for_every_switch(self):
        with self.assertRaisesRegex(ValueError, "no measured endpoints"):
            measure_configuration(self.controller, self.detector, self.network, {},
                                  dict.fromkeys(self.network.switches, True), 0)

    def test_adjacent_check_tests_both_arms_and_detects_reversed_label(self):
        estimates = self.detector.true_estimates()
        probe = isolated_probe(self.network, "S3.1").probe
        good = verify_adjacent(self.controller, self.detector, self.network, estimates, probe,
                               0, sleep=lambda _: None)
        self.assertTrue(good["passed"])
        self.assertEqual(len(good["readings"]), 4)
        self.assertEqual(len({row["input"] for row in good["readings"]}), 2)
        self.assertTrue(all(row["differential"] > 0 for row in good["readings"]))
        estimates["S3.1"]["cross"], estimates["S3.1"]["bar"] = (
            estimates["S3.1"]["bar"], estimates["S3.1"]["cross"])
        bad = verify_adjacent(self.controller, self.detector, self.network, estimates, probe,
                              0, sleep=lambda _: None)
        self.assertFalse(bad["passed"])

    def test_final_plan_covers_all_routes_and_both_heater_states(self):
        check = verify_all_routes(self.controller, self.detector, self.network,
                                  self.detector.true_estimates(), 0, sleep=lambda _: None)
        self.assertTrue(check["passed"])
        self.assertEqual({(row["input"], row["expected_output"]) for row in check["readings"]},
                         {(source, output) for source in range(6) for output in range(6)})
        self.assertTrue(all(len(row["powers_mw"]) == 6 for row in check["readings"]))
        for name in self.network.switches:
            self.assertEqual({row["states"][name] for row in check["readings"]}, {True, False})


class FullCalibrationTests(unittest.TestCase):
    voltages = tuple(index / 10 for index in range(51))

    def calibrate(self, network, controller, detector, **options):
        return run_pm_calibration(controller, detector, network, self.voltages, 0,
                                  sleep=lambda _: None, **options)

    def test_arbitrary_coherent_start_converges_and_commits_one_shared_pair(self):
        network, controller, detector = instrument_fixture()
        wavelengths = {index: 1545.0 + index for index in range(6)}
        run = self.calibrate(network, controller, detector, max_rounds=6, input_wavelengths_nm=wavelengths)
        self.assertTrue(run.converged, run.warnings)
        self.assertTrue(run.verified)
        self.assertTrue(run.saved)
        self.assertEqual(len(controller.commits), 1)
        self.assertEqual(controller.commits[0], run.estimates)
        self.assertEqual(run.input_wavelengths_nm, {str(k): v for k, v in wavelengths.items()})
        for name, estimate in run.estimates.items():
            for state, ideal in (("bar", 0.0), ("cross", 1.0)):
                controller.drive_voltage(name, estimate[state])
                self.assertAlmostEqual(math.sin(detector.phase(name) / 2) ** 2, ideal, delta=0.002)
                controller.drive_voltage(name, 0)
        self.assertTrue(detector.finished)
        self.assertTrue(all(value == 0 for value in controller.applied_voltages.values()))

    def test_failed_routes_never_replace_saved_calibration(self):
        network, controller, detector = instrument_fixture()
        with patch("benes.measurements.pm_calibration._joint_verify", return_value=False):
            run = self.calibrate(network, controller, detector, max_rounds=6)
        self.assertFalse(run.converged)
        self.assertFalse(run.verified)
        self.assertFalse(run.saved)
        self.assertEqual(controller.commits, [])

    def test_signed_linear_readings_at_dark_outputs_complete_with_uncertainty_checks(self):
        network, controller, detector = instrument_fixture()
        detector.floor = 0
        detector.allow_negative_readings = True
        detector.power_uncertainty = (5e-8, 0.04)
        detector.head_id = "81521B"
        read = detector.read_power
        detector.read_power = lambda: read() - 1e-12
        run = self.calibrate(network, controller, detector, max_rounds=6)
        self.assertTrue(run.saved, run.warnings)
        self.assertEqual(run.power_uncertainty, (5e-8, 0.04))
        self.assertTrue(any(value < 0 for check in run.checks for row in check["readings"]
                            for value in row["raw_signed_powers_mw"]))
        self.assertTrue(all(math.isfinite(row["margin_db"]) for check in run.checks
                            for row in check["readings"] if row["passed"]))

    def test_real_first_output_failure_stops_with_reason_and_keeps_target_resumable(self):
        network, controller, detector = instrument_fixture()
        detector.missing_output = 1
        run = PMCalibrationRun()
        started, progress, failures, checkpoints = [], [], [], []
        # The dark measurement reads every output first, so the missing
        # output stops the run before any heater is swept.
        with self.assertRaisesRegex(ValueError, "output 2"):
            self.calibrate(network, controller, detector, max_rounds=5, run=run,
                           on_step=lambda probe, *args: started.append(probe.name), on_progress=progress.append,
                           on_failure=lambda name, message: failures.append((name, message)),
                           on_checkpoint=lambda current: checkpoints.append(len(current.rounds)))
        self.assertEqual(started, [])
        self.assertEqual(len(failures), 1)
        self.assertIn("output 2", failures[0][1])
        self.assertEqual(sum(event["phase"] == "raw_read" and event.get("status") == "retry"
                             for event in progress), 2)
        self.assertEqual(run.rounds, [])
        self.assertEqual(run.changes, [])
        self.assertFalse(run.initialized)
        self.assertEqual(controller.commits, [])
        self.assertTrue(detector.finished)
        self.assertTrue(checkpoints)

    def test_all_half_split_start_and_stale_saved_hints_do_not_define_labels(self):
        network, controller, detector = instrument_fixture()
        detector.phase0 = dict.fromkeys(network.switches, math.pi / 2)
        stale = {name: {"cross": 0.0, "bar": 0.0} for name in network.switches}
        run = self.calibrate(network, controller, detector, start=stale, max_rounds=6)
        self.assertTrue(run.saved, run.warnings)
        self.assertTrue(all(pair["cross"] != pair["bar"] for pair in run.estimates.values()))

    def test_configuration_dependent_thermal_shift_is_not_silently_saved(self):
        network, controller, detector = instrument_fixture()
        phase = detector.phase
        detector.phase = lambda name, source=0: phase(name, source) + (
            0.25 * controller.applied_voltages["S3.2"] ** 2 if name == "S3.1" else 0)
        run = self.calibrate(network, controller, detector, max_rounds=3)
        self.assertFalse(run.verified)
        self.assertFalse(run.saved)
        self.assertEqual(controller.commits, [])

    def test_ambiguous_labels_are_never_applied_or_saved(self):
        network, controller, detector = instrument_fixture()
        labels = LabelResult((), ("S1.1",), 2, 0, (), ())
        on_labels = []
        with patch("benes.measurements.pm_calibration.resolve_labels", return_value=labels):
            run = self.calibrate(network, controller, detector, max_rounds=6,
                                 on_labels=lambda *args: on_labels.append(args))
        self.assertFalse(run.verified)
        self.assertTrue(run.labels)
        self.assertEqual(controller.commits, [])
        self.assertEqual(on_labels, [])
        self.assertEqual(run.results["S1.1"].cross, run.rounds[-1]["S1.1"].cross)

    def test_unsupported_wavelength_pair_never_commits(self):
        network, controller, detector = instrument_fixture()
        # A single fixed laser sees a significantly different phase response.
        for name in network.switches:
            detector.dispersion[name, 1] = 0.4
        run = self.calibrate(network, controller, detector, max_rounds=2)
        self.assertFalse(run.verified)
        self.assertFalse(run.saved)
        self.assertEqual(controller.commits, [])

    def test_stop_during_final_verification_resumes_completed_measurements(self):
        network, controller, detector = instrument_fixture()
        run = PMCalibrationRun()
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            checkpoint = Path(folder) / "pm_checkpoint.json"

            def save(current):
                save_pm_checkpoint(checkpoint, {"kind": "complete_pm_new"}, current)

            def stop_routes(*args, **kwargs):
                stop.set()
                raise CalibrationStopped()

            with patch("benes.measurements.pm_calibration.joint_verification_contexts", side_effect=stop_routes):
                with self.assertRaises(CalibrationStopped):
                    self.calibrate(network, controller, detector, max_rounds=6, run=run,
                                   stop_event=stop, on_checkpoint=save)
            self.assertEqual(controller.commits, [])
            self.assertTrue(all(value == 0 for value in controller.applied_voltages.values()))
            _, restored = load_pm_checkpoint(checkpoint)
            # Stopped inside the final round's verification: its sweeps are
            # complete but the round itself is not yet recorded.
            self.assertEqual(len(restored.rounds[-1]), len(network.switches))
            self.assertEqual(len(restored.changes), len(restored.rounds) - 1)
            stop.clear()
            resumed = self.calibrate(network, controller, detector, max_rounds=6, run=restored,
                                     stop_event=stop, on_checkpoint=save)
            self.assertTrue(resumed.saved, resumed.warnings)

    def test_partial_run_archives_provisional_status_without_saving(self):
        network, controller, detector = instrument_fixture()
        # One shared table cannot be calibrated a switch at a time.
        with self.assertRaisesRegex(ValueError, "all 12 MZIs"):
            self.calibrate(network, controller, detector, names=["S1.1"], max_rounds=2)
        run = self.calibrate(network, controller, detector, max_rounds=2)
        self.assertFalse(run.saved)
        self.assertEqual(controller.commits, [])
        with tempfile.TemporaryDirectory() as folder:
            save_pm_calibration(folder, {}, run)
            record = json.loads((Path(folder) / "pm_calibration.json").read_text(encoding="utf-8"))
            self.assertFalse(record["saved_voltages"])
            self.assertFalse(record["verified"])
            self.assertEqual(record["method"], "joint_table_v3")

    def test_old_checkpoint_cannot_resume_as_new_calibration(self):
        with tempfile.TemporaryDirectory() as folder:
            checkpoint = Path(folder) / "old.json"
            checkpoint.write_text(json.dumps({"version": 1, "context": {}, "run": {}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "removed calibration method"):
                load_pm_checkpoint(checkpoint)

    def test_checkpoint_head_change_is_rejected_before_any_drive(self):
        network, controller, detector = instrument_fixture()
        detector.head_id = "81524A"
        run = PMCalibrationRun(meter_head_id="81521B", power_uncertainty=(5e-8, 0.04))
        with self.assertRaisesRegex(ValueError, "meter head changed"):
            self.calibrate(network, controller, detector, run=run)
        self.assertEqual(controller.sent, [])
        self.assertEqual(controller.commits, [])


if __name__ == "__main__":
    unittest.main()
