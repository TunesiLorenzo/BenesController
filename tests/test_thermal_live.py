import math
import unittest

import numpy as np

from benes.core.network import BenesNetwork
from benes.thermal.live import LiveSession, compute_step_response
from benes.thermal.model import (
    MATERIAL_PRESETS,
    ArmProbe,
    CircuitNetwork,
    Heater,
    Pad,
    Resistor,
    Waveform,
    build_thermal_grid,
    extract_heater,
    network_domain,
    simulate_network,
)
from benes.thermal.optics import MziPhase
from tests.test_thermal_simulator import strip_layers, strip_layout

SUBSTRATE_H = 7e5


class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.layout, cls.layers = strip_layout(count=2), strip_layers()
        heaters = [Heater("H1", (2, 2), (98, 2)), Heater("H2", (2, 62), (98, 62))]
        cls.solutions = [extract_heater(cls.layout, h, cls.layers) for h in heaters]
        # S1.1 sits on H1 (hot arm on the heater, cold arm 28 um away); S1.2 on H2.
        cls.probes = (ArmProbe("S1.1", np.array(((0.0, 2.0), (100.0, 2.0))), np.array(((0.0, 30.0), (100.0, 30.0)))),
                      ArmProbe("S1.2", np.array(((0.0, 62.0), (100.0, 62.0))), np.array(((0.0, 90.0), (100.0, 90.0)))))
        bounds = network_domain(cls.solutions, cls.probes, 20.0)
        cls.grid = build_thermal_grid(cls.layout, cls.layers, MATERIAL_PRESETS["Silicon dioxide"], bounds, 2.0)
        cls.response = compute_step_response(cls.grid, cls.solutions, SUBSTRATE_H, cls.probes)

    def circuit(self, w1=Waveform(), w2=Waveform()):
        pads = [Pad("P1", "Drive", 0, 0, w1), Pad("P2", "Drive", 0, 60, w2), Pad("G", "Ground", 0, 0)]
        resistors = [Resistor("R1", "P1", "H1:A", 20.0), Resistor("R2", "P2", "H2:A", 20.0),
                     Resistor("G1", "H1:B", "G", 2.0), Resistor("G2", "H2:B", "G", 2.0)]
        return CircuitNetwork([(s.heater, s.resistance_ohm) for s in self.solutions], pads, resistors)

    def session(self, models=None):
        return LiveSession(self.response, self.circuit(), {"S1.1": "H1", "S1.2": "H2"}, models or {}, {0: 0.0})

    def test_response_settles_on_the_steady_state(self):
        self.assertTrue(self.response.settled)
        np.testing.assert_allclose(self.response.response[-1], self.response.steady,
                                   atol=3e-3 * np.abs(self.response.steady).max())

    def test_replay_matches_the_full_transient(self):
        # P1 on at 0, P2 on at 150 us, P1 off at 300 us, against the grid stepped at 0.5 us.
        circuit = self.circuit(Waveform("square", 0.0, 1.0, 600e-6, 0.5, 0.0),
                               Waveform("step", 0.0, 1.5, delay_s=150e-6))
        full = simulate_network(self.grid, self.solutions, circuit, 450e-6, 0.5e-6, 0.0, SUBSTRATE_H, self.probes)
        live = self.session()
        live.reset(steady=True)
        samples = []
        for until, channel, volts in ((150e-6, 0, 1.0), (300e-6, 1, 1.5), (450e-6, 0, 0.0)):
            live.set_voltage(channel, volts)
            start = live.time_s
            while live.time_s < until - 1e-12:
                live.advance(min(10e-6, until - live.time_s), samples=1)
                samples.append((live.time_s, live.arm_rise([live.time_s])[0]))
            self.assertAlmostEqual(start + (until - start), live.time_s, places=12)
        rows = np.vstack([[trace.hot_temperature_c, trace.cold_temperature_c] for trace in
                          (full.arm_traces["S1.1"], full.arm_traces["S1.2"])])
        scale = np.abs(rows).max()
        for t, rise in samples:
            expected = rows[:, int(round(t / 0.5e-6))]
            np.testing.assert_allclose(rise, expected, atol=0.02 * scale, err_msg=f"t = {t * 1e6:.0f} us")

    def test_bar_voltage_reaches_pi_once_settled(self):
        models = {"S1.1": MziPhase(24.0, -0.3, 25.0), "S1.2": MziPhase(26.0, 0.2, None)}
        live = self.session(models)
        live.set_voltage(live.channel_of("S1.1"), live.solo_voltage("S1.1", live.state_drive_mw("S1.1", True)))
        frame = live.advance(10 * live.response.settle_s, samples=3)
        self.assertEqual(live.events, [])                     # folded into the settled power
        names = BenesNetwork().switches
        index = list(names).index("S1.1")
        self.assertAlmostEqual(frame.phase_rad[index, -1], math.pi, places=4)
        self.assertAlmostEqual(live.state_drive_mw("S1.2", False), (2 * math.pi - 0.2) * 26.0 / math.pi)
        self.assertEqual(live.state_drive_mw("S1.2", False, trim_cross=False), 0.0)
        # S1.2 picks up only crosstalk: its phase moves a little from its 0 V value.
        other = list(names).index("S1.2")
        self.assertNotEqual(frame.phase_rad[other, -1], 0.2)
        self.assertLess(abs(frame.phase_rad[other, -1] - 0.2), 0.3)

    def test_compensated_voltages_undo_a_shared_ground(self):
        # H2 returns through H1:B, so both share the 2 ohm path to ground.
        pads = [Pad("P1", "Drive", 0, 0), Pad("P2", "Drive", 0, 60), Pad("G", "Ground", 0, 0)]
        resistors = [Resistor("R1", "P1", "H1:A", 20.0), Resistor("R2", "P2", "H2:A", 20.0),
                     Resistor("G1", "H1:B", "G", 2.0), Resistor("C2", "H2:B", "H1:B", 2.0)]
        circuit = CircuitNetwork([(s.heater, s.resistance_ohm) for s in self.solutions], pads, resistors)
        live = LiveSession(self.response, circuit, {"S1.1": "H1", "S1.2": "H2"}, {}, {0: 0.0})
        drives = {"S1.1": 25.0, "S1.2": 10.0}
        live.set_voltages(live.state_voltages(drives))
        solo = live.power * 1e3
        self.assertLess(solo[0], 24.9)                     # the lifted ground steals power from H1
        live.set_voltages(live.state_voltages(drives, compensate=True))
        np.testing.assert_allclose(live.power * 1e3, [25.0, 10.0], rtol=1e-9)
        self.assertEqual(len(live.events), 2)

    def test_cold_reset_starts_from_ambient(self):
        live = self.session()
        live.set_voltage(0, 1.0)
        live.reset(steady=False)
        self.assertTrue(np.allclose(live.arm_rise([live.time_s]), 0.0))
        live.reset(steady=True)
        np.testing.assert_allclose(live.arm_rise([live.time_s])[0], self.response.steady @ live.power)

    def test_switch_without_probe_holds_its_phase(self):
        live = self.session({"S5.3": MziPhase(25.0, 0.4)})
        frame = live.advance(1e-6, samples=2)
        index = list(BenesNetwork().switches).index("S5.3")
        np.testing.assert_allclose(frame.phase_rad[index], 0.4)
        self.assertIsNone(live.channel_of("S5.3"))


class LiveProbeCallbackTests(LiveTests):
    test_response_settles_on_the_steady_state = test_replay_matches_the_full_transient = None

    def test_live_probes_match_the_recorded_arm_traces(self):
        seen = []
        circuit = self.circuit(Waveform("step", 0.0, 1.0, delay_s=10e-6))
        result = simulate_network(self.grid, self.solutions, circuit, 40e-6, 2e-6, 20.0, SUBSTRATE_H, self.probes,
                                  probe_heaters={"S1.1": "H1"},
                                  live_probes=lambda t, arm, gains: seen.append((t, arm.copy(), dict(gains))))
        self.assertEqual(len(seen), len(result.times_s))
        t, arm, gains = seen[-1]
        trace = result.arm_traces["S1.1"]
        self.assertAlmostEqual(arm[0], trace.hot_temperature_c[-1] - 20.0)
        self.assertAlmostEqual(arm[1], trace.cold_temperature_c[-1] - 20.0)
        self.assertAlmostEqual(gains["S1.1"], result.arm_gain_k_per_w["S1.1"])


if __name__ == "__main__":
    unittest.main()
