import json
import math
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from benes.core.heater_circuit import HeaterCircuit
from benes.hardware.hp8152a import HPRangeUnavailable
from benes.core.network import BenesNetwork
from benes.measurements.mzi_probing import plan_crosstalk
from benes.measurements.thermal_coupling import (CouplingPair, QuadratureBias, analyze_toggle, choose_fixed_range,
                                                 combine_quadratures, fit_slow, kappa_by_distance, load_cold_scan,
                                                 reanalyze_results, run_thermal_coupling)
from tests.test_in_place_model import write_netlist

P_CROSS, P_BAR = 10.0, 35.0
SAMPLE_S = 0.0005


class SimulatedChip:
    """One victim read through its probe; it feels the shared ground at once and κ of the heat with lag τ."""

    def __init__(self, circuit, victim, bright_crossed, kappa, tau_s, noise=0.05, seed=4):
        self.circuit, self.victim, self.bright_crossed = circuit, victim, bright_crossed
        self.kappa, self.tau_s = kappa, tau_s
        self.rng = random.Random(seed)
        self.noise = noise
        names = circuit.names
        alone = {name: circuit.alone_power_mw(name, 1.0) for name in names}
        self.settings = {"calibration": {name: {"cross": round(math.sqrt(P_CROSS / alone[name]), 3),
                                                "straight": round(math.sqrt(P_BAR / alone[name]), 3)}
                                         for name in names},
                         "voltage": dict.fromkeys(names, 0.0)}
        self.applied_voltages = dict.fromkeys(names, 0.0)
        self.heat = None
        self.lit = self.output = None
        # Detector gain set by a fake HP range; 1 without the HP.
        self.gain = 1.0

    # Voltage board
    def drive_voltage(self, name, voltage):
        self.applied_voltages[name] = float(voltage)
        return voltage

    def drive_unpaced(self, levels):
        self.applied_voltages.update({name: float(value) for name, value in levels.items()})

    # Detector physics
    def others_power(self, powers):
        return sum(power for name, power in powers.items() if name != self.victim)

    def reading(self):
        powers = self.circuit.heater_powers_mw(self.applied_voltages)
        effective = powers[self.victim] + self.kappa * self.heat
        bar = math.sin(math.pi / 2 * (effective - P_CROSS) / (P_BAR - P_CROSS)) ** 2
        light = (1 - bar) if self.bright_crossed else bar
        return self.gain * (10 + 80 * light) + self.rng.gauss(0, self.noise)

    def capture_with_events(self, total_s, events, stop=None, progress=None):
        events = sorted(events, key=lambda event: event[0])
        # Heat starts settled at the present drive.
        self.heat = self.others_power(self.circuit.heater_powers_mw(self.applied_voltages))
        values, marks, pending, now = [], [], 0, 0.0
        while now < total_s:
            while pending < len(events) and now >= events[pending][0]:
                marks.append((len(values), now))
                events[pending][1]()
                pending += 1
            target = self.others_power(self.circuit.heater_powers_mw(self.applied_voltages))
            self.heat += (target - self.heat) * (1 - math.exp(-SAMPLE_S / self.tau_s))
            values.append(self.reading())
            now += SAMPLE_S
        return {"values": values, "jump_indices": [], "events": marks, "elapsed_s": len(values) * SAMPLE_S,
                "sample_period_s": SAMPLE_S, "skipped_bytes": 0}


class FakeHP:
    """HP 8152A on the BNC: each 10 dB more sensitive range reads 10× higher on the chip."""

    def __init__(self, chip, range_dbm=0, refuse=(), autorange_on_call=None):
        self.chip, self.refuse, self.autorange_on_call = chip, set(refuse), autorange_on_call
        self.autorange, self.autorange_calls, self.commands = True, 0, []
        self.set_range(range_dbm)

    def set_range(self, range_dbm):
        self.range_dbm = range_dbm
        self.chip.gain = 0.5 * 10 ** (-range_dbm / 10)

    def read_range_dbm(self, channel):
        return self.range_dbm

    def set_fixed_analog_range(self, channel, range_dbm):
        self.commands.append(range_dbm)
        self.autorange = False
        if range_dbm in self.refuse:
            raise HPRangeUnavailable(range_dbm, self.range_dbm)
        self.set_range(range_dbm)

    def autorange_enabled(self, channel):
        self.autorange_calls += 1
        if self.autorange_calls == self.autorange_on_call:
            self.autorange = True
        return self.autorange


class Lasers:
    def __init__(self):
        self.calls = []

    def begin(self):
        self.calls.append("begin")

    def light_only(self, source):
        self.calls.append(("light", source))

    def finish(self):
        self.calls.append("finish")


class ThermalCouplingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.network = BenesNetwork()
        path, devices = write_netlist(self.root, self.network)
        self.circuit = HeaterCircuit(path, devices)

    def tearDown(self):
        self.folder.cleanup()

    def write_cold_scan(self, victim, probe):
        fit = {"offset": 0.01, "amplitude": 0.08, "x_pi": 25.0, "phase0_rad": 0.1,
               "rms": 0.001, "x_unit": "mW"}
        record = {"unit": "mW", "mzi_calibrations": {victim: {
            "input": probe.input + 1, "output": probe.output + 1, "fit": fit}}}
        (self.root / "mzi_calibration.json").write_text(json.dumps(record), encoding="utf-8")
        lines = ["sweep,mzi,input,output,voltage_v,power_mW,power_dbm,reference_mW"]
        for index in range(61):
            voltage = index / 10
            power = fit["offset"] + fit["amplitude"] * (
                1 + math.cos(math.pi * voltage * voltage / fit["x_pi"] + fit["phase0_rad"])) / 2
            lines.append(f"calibration,{victim},{probe.input + 1},{probe.output + 1},{voltage},{power},,")
        (self.root / "mzi_sweeps.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_pair(self, victim, aggressor, kappa, tau_s, half_s, verify_opposite=False, with_cold=False):
        plan = plan_crosstalk(self.network, [victim], [aggressor], range(6), range(6),
                              known=set(self.network.switches), min_leak_order=0)
        [group] = plan.groups
        if with_cold:
            self.write_cold_scan(victim, group.probe)
        chip = SimulatedChip(self.circuit, victim, group.probe.bright_crossed, kappa, tau_s)
        lasers, outputs = Lasers(), []
        out = self.root / "run"
        out.mkdir()
        pairs, failures = run_thermal_coupling(
            chip, self.network, self.circuit, plan, chip, lasers, outputs.append, out,
            half_period_s=half_s, cycles=6, jitter_s=0.0, settle_s=0.0, level_s=0.05, edge_ms=0.0,
            verify_opposite_quadrature=verify_opposite, calibration_root=self.root if with_cold else None,
            sleep=lambda s: None)
        self.assertEqual(failures, {})
        self.assertEqual(outputs, [group.probe.output])
        self.assertEqual(lasers.calls, ["begin", ("light", group.probe.input), "finish"])
        # Every heater is back where it started.
        self.assertEqual(set(chip.applied_voltages.values()), {0.0})
        return pairs, out

    def test_cold_scan_is_loaded_in_calibration_power_and_added_to_pair_plot(self):
        [pair], out = self.run_pair("S1.1", "S2.1", kappa=0.02, tau_s=0.02, half_s=0.2, with_cold=True)
        scan = load_cold_scan(self.root, "S1.1", 1, 5)
        self.assertIsNotNone(scan)
        self.assertAlmostEqual(scan.fit.x_pi, 25.0)
        self.assertAlmostEqual(scan.power_mw[-1], 36.0, delta=0.1)
        self.assertTrue((out / pair.folder / "calibration_movement.png").exists())

    def test_requested_s1_1_case_uses_input_1_output_5_for_both_aggressors(self):
        plan = plan_crosstalk(self.network, ["S1.1"], ["S2.1", "S3.1"], range(6), range(6),
                              known=set(self.network.switches), min_leak_order=2)
        self.assertEqual(plan.pair_count, 2)
        self.assertEqual(len(plan.groups), 1)
        group = plan.groups[0]
        self.assertEqual((group.probe.input, group.probe.output), (0, 4))
        self.assertEqual(group.aggressors, ("S2.1", "S3.1"))
        self.assertIn(("S4.1", False), group.probe.background)

    def test_kappa_and_ground_drop_are_recovered_for_a_same_stage_pair(self):
        [pair], out = self.run_pair("S1.1", "S1.2", kappa=0.04, tau_s=0.02, half_s=0.2)
        self.assertEqual(pair.stage_distance, 0)
        self.assertLess(pair.victim_delta_mw, -0.1)  # the shared ground takes power from the victim
        self.assertAlmostEqual(pair.electrical_ratio, 1.0, delta=0.15)
        self.assertTrue(pair.settled)
        self.assertAlmostEqual(pair.kappa, 0.04, delta=0.006)
        self.assertAlmostEqual(pair.tau_ms, 20, delta=6)
        record = json.loads((out / "thermal_coupling.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(record["kappa_by_stage_distance"]["0"]["kappa"], pair.kappa)
        self.assertTrue((out / "thermal_coupling.csv").exists())
        self.assertTrue((out / pair.folder / "averaged.csv").exists())

    def test_opposite_quadrature_reverses_raw_sign_and_preserves_kappa_sign(self):
        [pair], out = self.run_pair(
            "S1.1", "S1.2", kappa=0.04, tau_s=0.02, half_s=0.2, verify_opposite=True)
        self.assertIsNotNone(pair.check_bias)
        self.assertLess(pair.bias.slope_adc_per_mw * pair.check_bias.slope_adc_per_mw, 0)
        self.assertEqual(pair.quadrature_check, "pass")
        self.assertGreater(pair.kappa * pair.check_kappa, 0)
        self.assertTrue((out / pair.check_folder / "averaged.csv").exists())

    def test_saved_run_is_reanalysed_with_both_quadratures(self):
        [pair], out = self.run_pair(
            "S1.1", "S1.2", kappa=0.04, tau_s=0.02, half_s=0.2, verify_opposite=True)
        self.assertEqual(pair.best_kappa[2], "combined")
        self.assertAlmostEqual(pair.best_kappa[0], 0.04, delta=0.006)
        self.assertAlmostEqual(pair.combined["light_change"], 0.0, delta=0.01)
        [again] = reanalyze_results(out)
        self.assertAlmostEqual(again.best_kappa[0], pair.best_kappa[0])
        record = json.loads((out / "thermal_coupling.json").read_text(encoding="utf-8"))
        row = record["pairs"][0]
        self.assertEqual(row["kappa_source"], "combined")
        self.assertFalse(row["optical_leak"])
        self.assertAlmostEqual(record["kappa_by_stage_distance"]["0"]["kappa"], row["combined_kappa"])

    def test_a_slow_tail_is_extrapolated_from_the_fit(self):
        [pair], _ = self.run_pair("S2.1", "S3.1", kappa=0.02, tau_s=0.08, half_s=0.2)
        self.assertEqual(pair.stage_distance, 1)
        self.assertAlmostEqual(pair.victim_delta_mw, 0.0, delta=1e-6)  # different stage ground
        self.assertFalse(pair.settled)
        self.assertAlmostEqual(pair.kappa, 0.02, delta=0.004)

    def test_fit_slow_finds_the_time_constant(self):
        times = [index * 0.5 for index in range(600)]
        values = [1.0 + 3.0 * (1 - math.exp(-t / 40.0)) for t in times]
        tau, c, a, rms = fit_slow(times, values, 0.0)
        self.assertAlmostEqual(tau, 40.0, delta=5)
        self.assertAlmostEqual(c + a, 4.0, delta=0.05)

    def test_kappa_by_distance_uses_the_scatter_when_pairs_disagree(self):
        bias = QuadratureBias("S1.1", 1.0, 50, 90, 10, 20, -2.0)

        def pair(distance, kappa):
            return CouplingPair("S1.1", "S1.2", distance, None, "", bias, 0, 1, 50, 0, fast_mw=0, window_mw=0,
                                settled_mw=0, settled_se_mw=0.01, tau_ms=None, asymptote_mw=None, settled=True,
                                kappa=kappa, kappa_se=0.001, folder="")

        summary = kappa_by_distance([pair(0, 0.03), pair(0, 0.05), pair(1, 0.01)])
        kappa, se, count = summary[0]
        self.assertAlmostEqual(kappa, 0.04)
        self.assertGreater(se, 0.005)
        self.assertEqual(summary[1][2], 1)

    def test_analyze_converts_steps_to_victim_power(self):
        bias = QuadratureBias("S1.1", 1.0, 50, 90, 10, 20, -4.0)
        times = [-5 + 0.5 * index for index in range(410)]
        rise = [50 + (0 if t < 0 else -8.0) for t in times]
        fall = [50 + (0 if t < 0 else 8.0) for t in times]
        result = {"pre": 10, "time_ms": times, "half_period_s": 0.2,
                  "rising": {"mean": rise, "std": [1.0] * len(rise), "count": 100},
                  "falling": {"mean": fall, "std": [1.0] * len(fall), "count": 100}}
        analysis = analyze_toggle(result, bias, aggressor_delta_mw=50.0, victim_delta_mw=1.0)
        self.assertAlmostEqual(analysis["fast_mw"], 2.0)
        self.assertAlmostEqual(analysis["kappa"], (2.0 - 1.0) / 50.0)

    def test_tau_at_search_ceiling_is_fit_limited_not_settled(self):
        bias = QuadratureBias("S1.1", 1.0, 50, 90, 10, 20, -4.0)
        times = [-5 + 0.5 * index for index in range(1010)]
        response = [0.0 if t < 0 else -2.0 - 0.01 * t for t in times]
        result = {"pre": 10, "time_ms": times, "half_period_s": 0.5,
                  "rising": {"mean": [50 + value for value in response],
                             "std": [1.0] * len(times), "count": 100},
                  "falling": {"mean": [50 - value for value in response],
                              "std": [1.0] * len(times), "count": 100}}
        analysis = analyze_toggle(result, bias, aggressor_delta_mw=50.0, victim_delta_mw=0.0)
        self.assertEqual(analysis["tau_ms"], 10000.0)
        self.assertTrue(analysis["fit_limited"])
        self.assertFalse(analysis["settled"])

    def test_complete_batch_selects_every_mzi_and_starts_adjacent_plan(self):
        from benes.gui.heater_dynamics import HeaterDynamicsMixin

        calls = []

        class Listbox:
            def selection_clear(self, first, last):
                calls.append(("clear", first, last))

            def selection_set(self, first, last):
                calls.append(("set", first, last))

        adjacent = SimpleNamespace(value=False)
        adjacent.set = lambda value: setattr(adjacent, "value", value)
        app = SimpleNamespace(
            network=self.network,
            coupling_selected={"Victims": (), "Aggressors": ()},
            coupling_adjacent_var=adjacent,
            coupling_lists={"Victims": Listbox(), "Aggressors": Listbox()},
            show_coupling_plan=lambda: calls.append("plan"),
            start_thermal_coupling=lambda: calls.append("start"),
        )

        HeaterDynamicsMixin.start_complete_thermal_coupling(app)

        names = tuple(self.network.switches)
        self.assertEqual(app.coupling_selected, {"Victims": names, "Aggressors": names})
        self.assertTrue(adjacent.value)
        self.assertEqual(calls[-2:], ["plan", "start"])
        self.assertEqual(calls.count(("set", 0, "end")), 2)


class QuadratureCombinationTests(unittest.TestCase):
    def pair(self, phase_mw, light_change, circuit_mw=-1.0, leak_order=None, fast_mw=None, tau_ms=200.0,
             s_main=-4.0, s_check=3.0, l_main=30.0, l_check=25.0, aggressor_mw=20.0):
        """A pair whose two quadratures saw ``phase_mw`` of victim phase and a ``light_change`` fraction."""
        main = QuadratureBias("S1.1", 1.0, l_main, 60, 0, 20, s_main)
        check = QuadratureBias("S1.1", 2.0, l_check, 60, 0, 30, s_check)

        def kappa(slope, level):
            seen_mw = (slope * phase_mw + light_change * level) / slope
            return (seen_mw - circuit_mw) / aggressor_mw

        total = kappa(s_main, l_main) * aggressor_mw + circuit_mw
        return CouplingPair("S1.1", "S1.2", 0, leak_order, "", main, 0, 1, aggressor_mw, circuit_mw,
                            fast_mw=total if fast_mw is None else fast_mw, window_mw=0, settled_mw=total,
                            settled_se_mw=0.01, tau_ms=tau_ms, asymptote_mw=None, settled=True,
                            kappa=kappa(s_main, l_main), kappa_se=0.001, folder="", check_bias=check,
                            check_kappa=kappa(s_check, l_check), check_kappa_se=0.001, quadrature_check="pass")

    def test_light_change_is_separated_from_the_phase(self):
        pair = self.pair(phase_mw=-0.6, light_change=0.05)
        # A single quadrature is far off, the combination is not.
        self.assertGreater(abs(pair.kappa - 0.02), 0.01)
        combined = combine_quadratures(pair)
        self.assertAlmostEqual(combined["phase_mw"], -0.6)
        self.assertAlmostEqual(combined["kappa"], 0.02)
        self.assertAlmostEqual(combined["light_change"], 0.05)
        self.assertEqual(pair.best_kappa[2], "combined")

    def test_no_combination_without_opposite_slopes(self):
        pair = self.pair(phase_mw=-0.6, light_change=0.0, s_check=-3.0)
        self.assertIsNone(combine_quadratures(pair))
        self.assertEqual(pair.best_kappa[2], "main")

    def test_instant_step_through_a_leaking_aggressor_is_optical_and_excluded(self):
        optical = self.pair(phase_mw=1.0, light_change=0.0, circuit_mw=0.0, leak_order=2, fast_mw=0.95)
        slow = self.pair(phase_mw=1.0, light_change=0.0, circuit_mw=0.0, leak_order=2, fast_mw=0.1)
        isolated = self.pair(phase_mw=1.0, light_change=0.0, circuit_mw=0.0, leak_order=3, fast_mw=0.95)
        self.assertTrue(optical.optical_leak)
        self.assertFalse(slow.optical_leak)
        self.assertFalse(isolated.optical_leak)
        summary = kappa_by_distance([optical, slow, isolated])
        self.assertEqual(summary[0][2], 2)


class FixedHPRangeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.network = BenesNetwork()
        path, devices = write_netlist(self.root, self.network)
        self.circuit = HeaterCircuit(path, devices)

    def tearDown(self):
        self.folder.cleanup()

    def chip(self):
        return SimpleNamespace(gain=1.0)

    def test_saturated_start_steps_up_to_the_range_that_fits(self):
        chip = self.chip()
        hp = FakeHP(chip, range_dbm=-20)
        # Bright 90 counts at gain 1: −20 dBm reads 4500, −10 dBm 450, 0 dBm 45.
        chosen = choose_fixed_range(hp, 1, lambda: 90 * chip.gain, pause=lambda s: None)
        self.assertEqual(chosen, 0)
        self.assertFalse(hp.autorange)

    def test_weak_light_steps_down_while_ten_times_more_still_fits(self):
        chip = self.chip()
        hp = FakeHP(chip, range_dbm=10)
        # 10 dBm reads 4.5, 0 dBm 45: one more range down would read 450.
        self.assertEqual(choose_fixed_range(hp, 1, lambda: 90 * chip.gain, pause=lambda s: None), 0)

    def test_refused_sensitive_range_keeps_the_one_that_fits(self):
        chip = self.chip()
        hp = FakeHP(chip, range_dbm=10, refuse={0})
        self.assertEqual(choose_fixed_range(hp, 1, lambda: 90 * chip.gain, pause=lambda s: None), 10)
        self.assertEqual(hp.range_dbm, 10)

    def run_with_hp(self, autorange_on_call=None):
        plan = plan_crosstalk(self.network, ["S1.1"], ["S2.1"], range(6), range(6),
                              known=set(self.network.switches), min_leak_order=0)
        [group] = plan.groups
        chip = SimulatedChip(self.circuit, "S1.1", group.probe.bright_crossed, 0.02, 0.02)
        hp = FakeHP(chip, range_dbm=-20, autorange_on_call=autorange_on_call)
        out = self.root / "run"
        out.mkdir()
        pairs, failures = run_thermal_coupling(
            chip, self.network, self.circuit, plan, chip, Lasers(), lambda output: None, out,
            half_period_s=0.2, cycles=6, jitter_s=0.0, settle_s=0.0, level_s=0.05, edge_ms=0.0,
            hp=hp, hp_channel=1, sleep=lambda s: None)
        return pairs, failures, hp, out

    def test_run_fixes_the_range_and_records_it(self):
        [pair], failures, hp, out = self.run_with_hp()
        self.assertEqual(failures, {})
        self.assertEqual(pair.hp_range_dbm, 0)
        self.assertFalse(hp.autorange)
        record = json.loads((out / "thermal_coupling.json").read_text(encoding="utf-8"))
        self.assertTrue(record["settings"]["hp_fixed_range"])
        self.assertEqual(list(record["settings"]["hp_ranges_dbm"].values()), [0])
        self.assertEqual(record["pairs"][0]["hp_range_dbm"], 0)

    def test_pair_is_rejected_when_autorange_returns_during_the_toggle(self):
        # Calls: after the quadrature, before the toggle, after the toggle.
        pairs, failures, hp, _ = self.run_with_hp(autorange_on_call=3)
        self.assertEqual(pairs, [])
        self.assertIn("autorange", failures["S2.1", "S1.1"])
        # The fixed range is put back.
        self.assertFalse(hp.autorange)
        self.assertEqual(hp.range_dbm, 0)


class QuadratureSlopeTests(unittest.TestCase):
    """Bright at 0 mW, dark at 24 mW: the reading must fall with power, steepest at −42.5·π/24 ADC/mW."""

    X_PI = 24.0

    def setUp(self):
        self.circuit = SimpleNamespace(heater_powers_mw=lambda voltages: {"S1.1": 10 * voltages["S1.1"] ** 2})
        self.driven = []

    def level(self, voltage):
        return 45 + 42.5 * math.cos(math.pi * 10 * voltage ** 2 / self.X_PI)

    def find(self, lag):
        from benes.measurements.thermal_coupling import find_quadrature

        def read():
            # With lag, the slope readings (after bright, dark and 8 bisection steps) still show
            # the voltage driven one step earlier.
            index = -2 if lag and len(self.driven) > 10 else -1
            return self.level(self.driven[index])

        return find_quadrature(self.driven.append, read, self.circuit, {}, "S1.1",
                               0.0, math.sqrt(self.X_PI / 10))

    def test_settled_readings_keep_the_measured_slope(self):
        bias = self.find(lag=False)

        self.assertEqual(bias.slope_source, "measured")
        self.assertAlmostEqual(bias.slope_adc_per_mw, -42.5 * math.pi / self.X_PI, delta=0.1)

    def test_wrong_sign_slope_falls_back_to_the_fringe_model(self):
        bias = self.find(lag=True)

        self.assertGreater(bias.measured_slope_adc_per_mw, 0)
        self.assertEqual(bias.slope_source, "fringe model")
        self.assertAlmostEqual(bias.slope_adc_per_mw, -42.5 * math.pi / self.X_PI, delta=0.2)


if __name__ == "__main__":
    unittest.main()
