import itertools
import json
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from benes.core.network import BenesNetwork
from benes.thermal.optics import (
    MziPhase,
    detected_dbm,
    detector_response,
    equivalent_drive_mw,
    parse_bandwidths,
    load_calibration,
    mzi_transfer,
    optical_outputs,
    parse_routes,
    propagate,
    route_states,
)

NETWORK = BenesNetwork()
SWITCHES = list(NETWORK.switches)


class TransferTests(unittest.TestCase):
    def test_zero_is_cross_and_pi_is_bar(self):
        np.testing.assert_allclose(abs(mzi_transfer(0.0)) ** 2, [[0, 1], [1, 0]], atol=1e-15)
        np.testing.assert_allclose(abs(mzi_transfer(math.pi)) ** 2, [[1, 0], [0, 1]], atol=1e-15)

    def test_lossless_transfer_is_unitary(self):
        for phi, leak in itertools.product(np.linspace(-4, 4, 17), (0.0, 0.01, 0.3)):
            m = mzi_transfer(phi, leak)
            np.testing.assert_allclose(m.conj().T @ m, np.eye(2), atol=1e-12)

    def test_extinction_leaks_equally_at_cross_and_bar_without_loss(self):
        leak = MziPhase(extinction_db=11.0).leak
        for phi, bright in ((0.0, (1, 0)), (math.pi, (0, 0))):
            m = mzi_transfer(phi, leak)
            np.testing.assert_allclose(m.conj().T @ m, np.eye(2), atol=1e-12)
            power = abs(m) ** 2
            dark = (1 - bright[0], bright[1])
            self.assertAlmostEqual(10 * math.log10(power[bright] / power[dark]), 11.0, places=9)
        phi = np.linspace(0, 2 * math.pi, 9)
        np.testing.assert_allclose(abs(mzi_transfer(phi, leak)[1, 0]) ** 2, 0.5 + (0.5 - leak) * np.cos(phi),
                                   atol=1e-12)
        self.assertEqual(MziPhase().leak, 0.0)


class PropagationTests(unittest.TestCase):
    def test_every_cross_bar_state_matches_the_network_routing(self):
        states = list(itertools.product((True, False), repeat=len(SWITCHES)))   # True = cross
        phases = {name: np.array([0.0 if state[k] else math.pi for state in states])
                  for k, name in enumerate(SWITCHES)}
        for source in range(NETWORK.size):
            outputs = propagate(phases, {source: 1.0})
            np.testing.assert_allclose(outputs.sum(axis=0), 1.0, atol=1e-12)
            routed = outputs.argmax(axis=0)
            for column, state in enumerate(states):
                mapping = NETWORK.mapping(dict(zip(SWITCHES, state)))
                self.assertEqual(routed[column], mapping[source])
                self.assertAlmostEqual(outputs[routed[column], column], 1.0, places=12)

    def test_leaky_network_conserves_power(self):
        rng = np.random.default_rng(1)
        phases = {name: rng.uniform(-4, 4, 50) for name in SWITCHES}
        leaks = {name: rng.uniform(0, 0.1) for name in SWITCHES}
        total = propagate(phases, {0: 1.0, 3: 0.5}, leaks=leaks).sum(axis=0)
        np.testing.assert_allclose(total, 1.5, atol=1e-12)

    def test_quadrature_splits_evenly(self):
        phases = dict.fromkeys(SWITCHES, 0.0)
        phases["S1.1"] = math.pi / 2
        outputs = propagate(phases, {0: 2.0})[:, 0]
        lit = np.flatnonzero(outputs > 1e-9)
        self.assertEqual(len(lit), 2)
        np.testing.assert_allclose(outputs[lit], 1.0, atol=1e-12)

    def test_inputs_add_incoherently(self):
        phases = {name: np.array([0.3 * k]) for k, name in enumerate(SWITCHES)}
        both = propagate(phases, {0: 1.0, 1: 2.0})
        np.testing.assert_allclose(both, propagate(phases, {0: 1.0}) + propagate(phases, {1: 2.0}), atol=1e-12)

    def test_loss_counts_only_the_mzis_on_the_path(self):
        states = dict.fromkeys(SWITCHES, True)
        phases = dict.fromkeys(SWITCHES, 0.0)
        for source in range(NETWORK.size):
            hops = len(NETWORK.trace(source, states).states)
            out = propagate(phases, {source: 1.0}, loss_db_per_mzi=0.5)[:, 0]
            self.assertAlmostEqual(-10 * math.log10(out.sum()), 0.5 * hops, places=9)

    def test_missing_switch_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "No phase"):
            propagate({"S1.1": 0.0}, {0: 1.0})


class CalibrationTests(unittest.TestCase):
    def write(self, root, run, calibrations):
        folder = Path(root) / run
        folder.mkdir(parents=True)
        (folder / "mzi_calibration.json").write_text(json.dumps({"mzi_calibrations": calibrations}))

    @staticmethod
    def record(x_pi, phase0, bright="cross", rms=1e-5, extinction=25.0, unit="mW"):
        return {"bright_state": bright, "extinction_db": extinction,
                "fit": {"offset": 0.0, "amplitude": 1e-3, "x_pi": x_pi, "phase0_rad": phase0, "rms": rms,
                        "x_unit": unit}}

    def test_newest_trusted_fit_in_cross_convention(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "20261101_000000", {"S1.1": self.record(20.0, 0.1), "S1.2": self.record(21.0, 0.2)})
            self.write(root, "20261203_000000", {
                "S1.1": self.record(24.6, 6.2),                       # cross probe: wraps to -0.08
                "S1.2": self.record(25.0, 3.0, bright="bar"),         # bar probe: +pi
                "S1.3": self.record(24.0, 0.0, rms=5e-4),             # untrusted fit
                "S2.1": self.record(2.0, 0.0, unit="V2"),             # not in mW
            })
            fits = load_calibration(Path(root))
        self.assertEqual(set(fits), {"S1.1", "S1.2"})
        self.assertAlmostEqual(fits["S1.1"].x_pi_mw, 24.6)
        self.assertAlmostEqual(fits["S1.1"].phase0_rad, 6.2 - 2 * math.pi)
        self.assertAlmostEqual(fits["S1.2"].phase0_rad, 3.0 + math.pi - 2 * math.pi)
        self.assertEqual(fits["S1.2"].extinction_db, 25.0)
        self.assertEqual(fits["S1.1"].source, "20261203_000000")

    def test_calibrated_state_voltages_are_kept(self):
        with tempfile.TemporaryDirectory() as root:
            record = {**self.record(24.0, 0.1), "cross_voltage_v": 0.44, "bar_voltage_v": 2.44}
            self.write(root, "run", {"S5.3": record, "S1.1": self.record(24.0, 0.1)})
            fits = load_calibration(Path(root))
        self.assertEqual(fits["S5.3"].state_voltage("cross"), 0.44)
        self.assertEqual(fits["S5.3"].state_voltage("bar"), 2.44)
        self.assertEqual(fits["S5.3"].state_voltage("off"), 0.0)
        self.assertIsNone(fits["S1.1"].state_voltage("bar"))

    def test_bar_probe_fit_reproduces_its_own_sweep(self):
        # A bar-bright probe sees offset + amp (1 + cos(pi x / x_pi + phase0)) / 2 on the bar output.
        x_pi, phase0 = 25.0, 2.9
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "run", {"S1.1": self.record(x_pi, phase0, bright="bar")})
            model = load_calibration(Path(root))["S1.1"]
        x = np.linspace(0, 60, 31)
        bar = abs(mzi_transfer(model.phase(x), model.leak)[0, 0]) ** 2
        expected = model.leak + (1 - 2 * model.leak) * (1 + np.cos(np.pi * x / x_pi + phase0)) / 2
        np.testing.assert_allclose(bar, expected, atol=1e-12)


class DetectorTests(unittest.TestCase):
    def test_step_reaches_one_minus_one_over_e_at_tau(self):
        bandwidth = 1e3
        tau = 1 / (2 * math.pi * bandwidth)
        times = np.linspace(0, 10 * tau, 2001)
        step = np.where(times > 0, 1.0, 0.0)
        step[1] = 1.0
        out = detector_response(times, step, bandwidth)
        expected = 1 - np.exp(-times / tau)
        # The first interval ramps 0 -> 1 instead of jumping: an error of one sample at most.
        np.testing.assert_allclose(out, expected, atol=times[1] / tau)
        self.assertAlmostEqual(float(np.interp(tau, times, out)), 1 - math.exp(-1), places=2)

    def test_result_does_not_depend_on_the_sampling(self):
        bandwidth = 500.0
        fine = np.linspace(0, 5e-3, 5001)
        coarse = np.unique(np.concatenate([np.linspace(0, 5e-3, 37), np.geomspace(1e-6, 5e-3, 40)]))
        signal = lambda t: 1 + np.sin(2 * np.pi * 300 * t)            # smooth: linear between samples is fine
        dense = detector_response(fine, signal(fine), bandwidth)
        sparse = detector_response(coarse, signal(coarse), bandwidth)
        np.testing.assert_allclose(sparse, np.interp(coarse, fine, dense), atol=0.02)

    def test_starts_settled_and_passes_dc(self):
        times = np.linspace(0, 1e-3, 11)
        power = np.vstack([np.full(11, 2.0), np.zeros(11)])
        np.testing.assert_allclose(detector_response(times, power, 100.0), power)
        dbm = detected_dbm(times, np.vstack([np.full(11, 3.0), np.full(11, -np.inf)]), 100.0)
        np.testing.assert_allclose(dbm[0], 3.0)
        self.assertTrue(np.all(dbm[1] == -np.inf))

    def test_parse_bandwidths(self):
        self.assertEqual(parse_bandwidths("1000"), (1000.0,))
        self.assertEqual(parse_bandwidths(1000.0), (1000.0,))
        for text in ("300-1000", "300 to 1000 Hz", "1k, 300", "300–1e3"):
            self.assertEqual(parse_bandwidths(text), (300.0, 1000.0), text)
        for bad in ("", "0", "fast", "100, 200, 300", "-5"):
            with self.assertRaises(ValueError, msg=bad):
                parse_bandwidths(bad)

    def test_rejects_a_bad_bandwidth(self):
        for bandwidth in (0.0, -1.0, math.nan):
            with self.assertRaises(ValueError):
                detector_response([0, 1], [0, 1], bandwidth)


class RouteTests(unittest.TestCase):
    def test_parse_routes(self):
        self.assertEqual(parse_routes("1>4, 3->2; 6→6"), [(0, 3), (2, 1), (5, 5)])
        for bad in ("1-4", "0>3", "1>2, 1>3", "1>2, 3>2"):
            with self.assertRaises(ValueError):
                parse_routes(bad)

    def test_route_states_carry_every_path(self):
        for source, destination in itertools.product(range(6), repeat=2):
            states = route_states([(source, destination)])
            full = {**dict.fromkeys(SWITCHES, True), **states}
            self.assertEqual(NETWORK.mapping(full)[source], destination)

    def test_route_states_prefer_cross_and_honour_several_paths(self):
        identity_from_cross = NETWORK.mapping(dict.fromkeys(SWITCHES, True))
        self.assertTrue(all(route_states([(0, identity_from_cross[0])]).values()))
        paths = [(0, 3), (2, 1), (4, 5)]
        states = route_states(paths)
        full = {**dict.fromkeys(SWITCHES, True), **states}
        for source, destination in paths:
            self.assertEqual(NETWORK.mapping(full)[source], destination)


class OpticalOutputTests(unittest.TestCase):
    def test_own_heater_at_x_pi_switches_to_bar(self):
        gain = 2000.0       # K/W
        times = np.linspace(0, 1e-3, 5)
        rise = np.linspace(0, 1, 5) * gain * 25e-3          # ends at x_pi = 25 mW of own power
        trace = SimpleNamespace(differential_temperature_c=rise)
        result = SimpleNamespace(times_s=times, arm_traces={"S1.1": trace}, arm_gain_k_per_w={"S1.1": gain})
        optical = optical_outputs(result, {}, {0: 3.0})
        np.testing.assert_allclose(optical.drive_mw[0], np.linspace(0, 25, 5))
        self.assertAlmostEqual(optical.phase_rad[0, -1], math.pi)
        all_cross = NETWORK.mapping(dict.fromkeys(SWITCHES, True))
        s11_bar = NETWORK.mapping({**dict.fromkeys(SWITCHES, True), "S1.1": False})
        self.assertAlmostEqual(optical.output_dbm[all_cross[0], 0], 3.0)
        self.assertAlmostEqual(optical.output_dbm[s11_bar[0], -1], 3.0)
        self.assertEqual(optical.output_dbm[s11_bar[0], 0], -np.inf)
        self.assertEqual(len(optical.notes), len(SWITCHES) - 1)

    def test_equivalent_drive_needs_a_gain(self):
        with self.assertRaises(ValueError):
            equivalent_drive_mw([1.0], 0.0)


if __name__ == "__main__":
    unittest.main()
