import csv
import json
import random
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from benes.hardware.power_meter import ArduinoPowerMeter
from benes.hardware.voltage_controller import BenesVoltageController
from benes.core.network import BenesNetwork
from benes.measurements.toggle_transient import (edge_average, plan_levels, run_toggle_transient,
                                                 light_path_folder, plan_random_light_paths,
                                                 run_triangle_transient, save_toggle_transient,
                                                 triangle_ramp_parameters, write_light_path_plan,
                                                 write_light_path_scan_settings,
                                                 validate_detector_baseline)


class FakeBoard:
    def __init__(self, **kwargs):
        self.sent = []

    def send(self, pin, voltage):
        self.sent.append((pin, voltage))

    def close(self):
        pass


class ToggleTransientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_blank_high_uses_each_calibrated_bar_voltage(self):
        calibration = {"S1.1": {"straight": 2.1, "cross": 0.0}, "S1.2": {"straight": None, "cross": 0.0}}
        lows, highs = plan_levels(["S1.1"], "0", "", calibration)
        self.assertEqual((lows, highs), ({"S1.1": 0.0}, {"S1.1": 2.1}))
        self.assertEqual(plan_levels(["S1.2"], 0.5, "3", calibration)[1], {"S1.2": 3.0})
        with self.assertRaisesRegex(ValueError, "no calibrated bar"):
            plan_levels(["S1.2"], 0, "", calibration)
        with self.assertRaisesRegex(ValueError, "at least one"):
            plan_levels([], 0, "1", calibration)

    def test_edge_average_skips_windows_off_either_end(self):
        values = [0, 0, 1, 1, 0, 0, 1, 1]
        mean, std, count = edge_average(values, [0, 2, 6, 7], pre=1, post=2)
        self.assertEqual(count, 2)  # 0 runs off the start, 7 off the end; 6 + 2 == len still fits
        mean, std, count = edge_average(values, [2, 6], pre=2, post=2)
        self.assertEqual((mean, std, count), ([0, 0, 1, 1], [0, 0, 0, 0], 2))

    def test_random_light_path_plan_covers_three_distinct_output_switches_per_input(self):
        network = BenesNetwork()
        plans = plan_random_light_paths(network, random.Random(17))
        self.assertEqual(len(plans), 18)
        for input_port in range(1, 7):
            chosen = [plan for plan in plans if plan["input"] == input_port]
            self.assertEqual(len(chosen), 3)
            self.assertEqual({(plan["output"] - 1) // 2 for plan in chosen}, {0, 1, 2})
            for plan in chosen:
                self.assertEqual(tuple(plan["states"]), plan["switches"])
                self.assertEqual(network.trace(input_port - 1, {
                    **dict.fromkeys(network.switches, True), **plan["states"]}).rows[-1], plan["output"] - 1)

        folder = light_path_folder(self.folder, 2, 6, datetime(2026, 12, 15, 14, 30, 45))
        self.assertEqual(folder.name, "20261215-143045-input2-output6")

    def test_light_path_plan_csv_lists_every_planned_route(self):
        plans = [
            {
                "input": 1,
                "output": 6,
                "switches": ("S1.1", "S3.1", "S5.3"),
                "states": {"S1.1": False, "S3.1": True, "S5.3": False},
                "voltages": {"S1.1": 2.1, "S3.1": 0.0, "S5.3": 2.7},
                "aggressors": ("S2.1", "S4.1"),
            },
            {
                "input": 2,
                "output": 3,
                "switches": ("S1.1", "S3.2", "S5.2"),
                "states": {"S1.1": True, "S3.2": False, "S5.2": True},
                "voltages": {"S1.1": 0.0, "S3.2": 2.2, "S5.2": 0.0},
                "aggressors": ("S2.2",),
            },
        ]
        path = write_light_path_plan(self.folder, plans, datetime(2026, 12, 15, 16, 5, 7))

        self.assertEqual(path.name, "20261215-160507-light-paths.csv")
        with open(path, newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([row["order"] for row in rows], ["1", "2"])
        self.assertEqual((rows[0]["input"], rows[0]["output"]), ("1", "6"))
        self.assertEqual(rows[0]["path_switches"], "S1.1 -> S3.1 -> S5.3")
        self.assertEqual(rows[0]["path_states"], "S1.1=bar; S3.1=cross; S5.3=bar")
        self.assertEqual(rows[0]["path_voltages"], "S1.1=2.1 V; S3.1=0 V; S5.3=2.7 V")
        self.assertEqual(rows[0]["off_path_switches"], "S2.1; S4.1")

        settings_path = write_light_path_scan_settings(path, {
            "mode": "random_light_path_scan", "half_period_ms": 8000, "cycles": 30,
        })
        self.assertEqual(settings_path.name, "20261215-160507-light-paths-settings.json")
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(settings["light_path_plan"], path.name)
        self.assertEqual((settings["half_period_ms"], settings["cycles"]), (8000, 30))

    def test_random_path_remaining_time_is_compact_and_rounds_up(self):
        from benes.gui.heater_dynamics import remaining_time_text

        self.assertEqual(remaining_time_text(0), "0 s")
        self.assertEqual(remaining_time_text(4.01), "5 s")
        self.assertEqual(remaining_time_text(65), "1 min 05 s")
        self.assertEqual(remaining_time_text(3725), "1 h 02 min")

    def test_detector_baseline_rejects_saturated_random_path(self):
        self.assertEqual(validate_detector_baseline(SimpleNamespace(raw_mean=0.57), 0.8), 0.57)
        with self.assertRaisesRegex(RuntimeError, r"3\.32 V exceeds.*0\.8 V.*saturated"):
            validate_detector_baseline(SimpleNamespace(raw_mean=3.32), 0.8)

    def test_unpaced_drive_is_one_write_and_refuses_everything_on_one_bad_value(self):
        writes = []
        controller = BenesVoltageController(("S1.1", "S1.2"), self.folder / "v.json", board_factory=FakeBoard)
        controller.connect()
        controller.board.serial = SimpleNamespace(write=lambda payload: writes.append(payload) or len(payload))
        controller.drive_unpaced({"S1.1": 2, "S1.2": 1.5})
        self.assertEqual(writes, [b"DC 0 2.00\nDC 1 1.50\n"])
        self.assertEqual(controller.applied_voltages, {"S1.1": 2.0, "S1.2": 1.5})
        with self.assertRaisesRegex(ValueError, "outside the default"):
            controller.drive_unpaced({"S1.1": 1, "S1.2": 7})
        self.assertEqual(len(writes), 1)

    def test_capture_marks_each_event_at_the_newest_received_sample(self):
        clock = SimpleNamespace(now=0.0)

        def sleep(duration):
            clock.now += duration

        class Serial:
            def __init__(self):
                self.incoming = bytearray()

            @property
            def in_waiting(self):
                # One frame arrives every 0.1 ms of simulated time.
                clock.now += 0.0001
                self.incoming.extend((10, 0xC0))
                return len(self.incoming)

            def reset_input_buffer(self):
                self.incoming.clear()

            def read(self, count):
                data = bytes(self.incoming[:count])
                del self.incoming[:count]
                return data

        meter = ArduinoPowerMeter(self.folder / "m.json")
        meter.settings["stream_format"] = "raw"
        meter.serial = Serial()
        fired = []
        with patch("benes.hardware.power_meter.time.perf_counter", side_effect=lambda: clock.now), \
                patch("benes.hardware.power_meter.time.sleep", side_effect=sleep):
            result = meter.capture_with_events(0.01, [(0.005, lambda: fired.append(clock.now))])
        self.assertEqual(len(fired), 1)
        index, seconds = result["events"][0]
        self.assertGreaterEqual(seconds, 0.005)
        self.assertGreater(index, 0)
        self.assertLess(index, len(result["values"]))
        self.assertFalse(meter._raw_running)

    def test_run_toggles_alternately_restores_and_saves(self):
        driven = []

        class Controller:
            applied_voltages = {"S1.1": 1.25}
            settings = {"voltage": {"S1.1": 0.0}}

            def drive_unpaced(self, levels):
                driven.append(dict(levels))

            def drive_voltage(self, name, voltage):
                driven.append(("restore", name, voltage))

        class Meter:
            def capture_with_events(self, total_s, events, stop=None, progress=None):
                values = []
                marks = []
                level = 0
                for time_s, action in events:
                    values += [level] * 100
                    marks.append((len(values), time_s))
                    action()
                    level = 1 - level
                values += [level] * 100
                return {"values": values, "jump_indices": [], "events": marks,
                        "elapsed_s": total_s, "sample_period_s": total_s / len(values), "skipped_bytes": 0}

        result = run_toggle_transient(Meter(), Controller(), {"S1.1": 0.0}, {"S1.1": 2.0}, 10.0, 3)
        self.assertEqual(result["half_period_s"], 10.0)
        with self.assertRaisesRegex(ValueError, "10 s"):
            run_toggle_transient(Meter(), Controller(), {"S1.1": 0.0}, {"S1.1": 2.0}, 10.001, 3)
        self.assertEqual(driven[0], {"S1.1": 0.0})
        self.assertEqual(driven[1:7:2], [{"S1.1": 2.0}] * 3)
        self.assertEqual(driven[2:7:2], [{"S1.1": 0.0}] * 3)
        self.assertEqual(driven[-1], ("restore", "S1.1", 1.25))
        self.assertEqual(result["rising"]["count"], 3)
        self.assertEqual(result["rising"]["mean"][result["pre"]], 1)
        self.assertEqual(result["falling"]["mean"][result["pre"]], 0)
        folder = save_toggle_transient(result, self.folder, {"output": 3})
        settings = json.loads((folder / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual((settings["output"], settings["rising_edges"]), (3, 3))
        self.assertTrue((folder / "trace.csv").exists() and (folder / "averaged.csv").exists())

    @staticmethod
    def synthetic_result(step=2.0, common=0.5):
        """Rising edge goes +step, falling −step; both carry the same ``common`` dip after the edge."""
        pre, post = 4, 12
        rise = [0.0] * pre + [step - common] * post
        fall = [0.0] * pre + [-step - common] * post
        flat = [0.1] * (pre + post)
        return {"pre": pre, "time_ms": [(i - pre) * 0.1 for i in range(pre + post)],
                "rising": {"mean": rise, "std": flat, "count": 100},
                "falling": {"mean": fall, "std": flat, "count": 100},
                "values": [40.0] * 200, "events": [(50, 0.0), (100, 0.0), (150, 0.0)],
                "sample_period_s": 1e-4, "half_period_s": 0.005, "jump_indices": []}

    def test_decomposition_separates_the_toggle_step_from_the_non_flipping_part(self):
        from benes.measurements.toggle_transient import decompose, summarize
        result = self.synthetic_result(step=2.0, common=0.5)
        parts = decompose(result)
        self.assertEqual(parts["anti"][-1], 2.0)
        self.assertEqual(parts["sym"][-1], -0.5)
        summary = summarize(result)
        self.assertAlmostEqual(summary["anti_step_adc"], 2.0)
        self.assertAlmostEqual(summary["sym_peak_adc"], -0.5)
        self.assertAlmostEqual(summary["anti_step_se_adc"], 0.1 * 2 ** 0.5 / 10 / 2)

    def test_scan_exports_one_figure_per_aggressor_and_a_summary(self):
        from benes.measurements.toggle_transient import (export_figure, scan_folder, summarize,
                                                         switch_folder_name, write_scan_summary)
        dataset = self.folder / "Dataset"
        dataset.mkdir()
        folder = scan_folder(dataset, self.folder / "fallback", "aggressor_scan", 3)
        self.assertEqual(folder.parent, dataset / "aggressor_toggle")
        self.assertTrue(folder.name.endswith("_aggressor_scan_out3"))
        self.assertTrue(scan_folder(None, self.folder, "toggle_S1_1", None).parent.name == "Toggle_transient")
        rows = []
        for name, step in (("S1.1", 2.0), ("S2.1", 0.3)):
            result = self.synthetic_result(step=step)
            target = folder / switch_folder_name(name)
            save_toggle_transient(result | {"lows": {name: 0}, "highs": {name: 2}, "cycles": 1,
                                            "completed_edges": 3, "elapsed_s": 0.1, "skipped_bytes": 0},
                                  target)
            export_figure(result, target / "toggle_edges.png", (1.0, 0.5, 2.0), name)
            rows.append({"aggressor": name, **summarize(result)})
        rows.append({"aggressor": "S3.1", "error": "unplugged"})
        write_scan_summary(folder, rows)
        self.assertTrue((folder / "S1_1" / "toggle_edges.png").stat().st_size > 0)
        self.assertTrue((folder / "S2_1" / "averaged.csv").exists())
        self.assertTrue((folder / "summary.png").exists())
        summary = (folder / "summary.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(summary), 4)
        self.assertIn("unplugged", summary[-1])

    def test_gui_aggressor_scan_runs_each_switch_alone_into_the_dataset(self):
        from benes.gui.heater_dynamics import HeaterDynamicsMixin

        dataset = self.folder / "Dataset"
        dataset.mkdir()
        (dataset / "benes_dataset.json").write_text("{}", encoding="utf-8")
        runs, finished, optical = [], [], []
        var = lambda value: SimpleNamespace(get=lambda: value, set=lambda *_: None)
        selected = ("S1.1", "S1.2")
        app = SimpleNamespace(
            measurement_busy=lambda: False, toggle_test_running=False,
            controller=SimpleNamespace(connected=True, applied_voltages={},
                                       settings={"calibration": {name: {"straight": 2.0} for name in selected}}),
            power_meter=SimpleNamespace(connected=True, settings={"stream_format": "raw"}),
            newport_controller=SimpleNamespace(connected=True),
            laser_slot_vars={port: var(7 - port) for port in range(1, 7)}, laser_settle_var=var("0"),
            laser_bank=SimpleNamespace(
                configure=lambda slots, settle: optical.append(("configure", slots, settle)),
                begin=lambda: optical.append("lasers_begin"),
                light_only=lambda source: optical.append(("light_only", source)),
                finish=lambda: optical.append("lasers_finish")),
            toggle_switch_list=SimpleNamespace(curselection=lambda: (0, 1), get=lambda i: selected[i]),
            toggle_low_var=var("0"), toggle_high_var=var(""), toggle_half_ms_var=var("250"),
            toggle_ramp_ms_per_v_var=var("100"),
            toggle_cycles_var=var("5"), toggle_output_var=var("Keep current"),
            toggle_latency_ms_var=var("1"), toggle_self_tau_ms_var=var("0.5"), toggle_xt_tau_ms_var=var("1"),
            toggle_jitter_ms_var=var("24"), toggle_notch_var=var(True), toggle_notch_hz_var=var("41.75, 83.5"),
            osa_output_switch=SimpleNamespace(
                connected=True, routed_output=4,
                select_output=lambda output: optical.append(("select_output", output))),
            network=SimpleNamespace(states={"S1.1": True, "S1.2": False},
                                    mapping=lambda: (0, 1, 2, 3, 4, 5)),
            confirm_voltage_sweep=lambda *args, **kwargs: None,
            dataset_folder_var=var(str(dataset)),
            toggle_start_button=SimpleNamespace(configure=lambda **kw: None),
            toggle_scan_button=SimpleNamespace(configure=lambda **kw: None),
            toggle_stop_button=SimpleNamespace(configure=lambda **kw: None),
            toggle_status_var=var(""), begin_activity=lambda *a, **k: None,
            update_activity=lambda *a, **k: None, after=lambda delay, callback: callback(),
            finish_toggle_transient=lambda *args: finished.append(args))
        app.toggle_markers_ms = lambda: HeaterDynamicsMixin.toggle_markers_ms(app)
        app.toggle_dataset_root = lambda: HeaterDynamicsMixin.toggle_dataset_root(app)
        app.toggle_notch = lambda: HeaterDynamicsMixin.toggle_notch(app)
        def fake_run(meter, controller, lows, highs, half_s, cycles, stop=None, progress=None, **_kwargs):
            name = next(iter(lows))
            runs.append((name, lows[name], highs[name], half_s))
            return self.synthetic_result() | {"lows": lows, "highs": highs,
                                               "cycles": cycles, "waveform": "square",
                                               "half_period_s": half_s, "jitter_s": 0.0,
                                               "completed_edges": 10, "elapsed_s": 0.2, "skipped_bytes": 0}

        class Inline:
            def __init__(self, target, daemon=None):
                self.target = target

            def start(self):
                self.target()

        with patch("benes.gui.heater_dynamics.run_toggle_transient", fake_run), \
                patch("benes.gui.heater_dynamics.threading.Thread", Inline):
            HeaterDynamicsMixin.start_toggle_transient(app, scan=True)
        self.assertEqual(runs, [("S1.1", 0.0, 2.0, 0.25),
                                ("S1.2", 0.0, 2.0, 0.25)])
        results, rows, folder, error, root = finished[0]
        self.assertIsNone(error)
        self.assertEqual(root, dataset)
        self.assertEqual(folder.parent, dataset / "aggressor_toggle")
        self.assertTrue(folder.name.endswith("_aggressor_scan_out4"))
        for name in ("S1_1", "S1_2"):
            self.assertTrue((folder / name / "toggle_edges.png").exists())
            settings = json.loads((folder / name / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(settings["mode"], "aggressor_scan")
            self.assertEqual(settings["output"], 4)
            self.assertEqual(settings["jitter_ms"], 0)
            self.assertEqual(settings["waveform"], "square")
            self.assertEqual(settings["half_period_s"], 0.25)
            self.assertTrue((folder / name / "toggle_edges_notch.png").exists())
        self.assertEqual(optical[1:], ["lasers_begin", ("select_output", 4),
                                       ("light_only", 3), "lasers_finish"])
        settings = json.loads((folder / "S1_1" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual((settings["input"], settings["output"]), (4, 4))
        for name in ("summary.png", "overlay.png", "overlay_notch.png"):
            self.assertTrue((folder / name).exists(), name)

    def test_random_light_path_scan_zeros_off_path_switches_and_restores_the_bench(self):
        from benes.gui.heater_dynamics import HeaterDynamicsMixin

        names = ("S1.1", "S2.1", "S3.1")
        unpaced_drives, paced_drives, optical, finished, waits, run_starts = [], [], [], [], [], []
        var = lambda value: SimpleNamespace(get=lambda: value, set=lambda *_: None)

        class Controller:
            connected = True
            applied_voltages = dict.fromkeys(names, 0.5)
            settings = {
                "voltage": dict.fromkeys(names, 0.5),
                "calibration": {name: {"straight": 2.0, "cross": 0.0} for name in names},
            }

            def drive_unpaced(self, voltages):
                unpaced_drives.append(dict(voltages))
                self.applied_voltages.update(voltages)

            def drive_voltage(self, name, voltage):
                paced_drives.append((name, voltage))
                self.applied_voltages[name] = voltage
                return voltage

        app = SimpleNamespace(
            measurement_busy=lambda: False, toggle_test_running=False,
            controller=Controller(),
            power_meter=SimpleNamespace(
                connected=True, settings={"stream_format": "raw"},
                read_current_power=lambda **_kwargs: SimpleNamespace(raw_mean=0.25)),
            newport_controller=SimpleNamespace(connected=True),
            laser_slot_vars={port: var(7 - port) for port in range(1, 7)}, laser_settle_var=var("0"),
            laser_bank=SimpleNamespace(
                configure=lambda *args: optical.append("configure"),
                begin=lambda: optical.append("begin"),
                light_only=lambda source: optical.append(("light", source)),
                finish=lambda: optical.append("finish")),
            osa_output_switch=SimpleNamespace(
                connected=True, routed_output=6,
                select_output=lambda output: (optical.append(("output", output)),
                                              setattr(app.osa_output_switch, "routed_output", output))),
            network=SimpleNamespace(size=6, switches=dict.fromkeys(names), states=dict.fromkeys(names, True)),
            path_scan_folder_var=var(str(self.folder)),
            toggle_low_var=var("0"), toggle_high_var=var("4"), toggle_cycles_var=var("2"),
            toggle_half_ms_var=var("50"), path_restore_ms_var=var("25"),
            toggle_start_button=SimpleNamespace(configure=lambda **kw: None),
            toggle_scan_button=SimpleNamespace(configure=lambda **kw: None),
            path_scan_button=SimpleNamespace(configure=lambda **kw: None),
            toggle_stop_button=SimpleNamespace(configure=lambda **kw: None),
            toggle_status_var=var(""),
            hp_bnc_high_adc_var=var("4.5"),
            confirm_voltage_sweep=lambda *args, **kwargs: None,
            dynamics_detector_high=lambda: 4.5,
            toggle_notch=lambda: None, toggle_markers_ms=lambda: (1.0, 0.5, 2.0),
            begin_activity=lambda *args, **kwargs: None,
            update_activity=lambda *args, **kwargs: None,
            after=lambda _delay, callback: callback(),
            finish_random_light_path_scan=lambda *args: finished.append(args),
        )

        def fake_run(_meter, controller, lows, highs, half_s, cycles, **_kwargs):
            run_starts.append(dict(controller.applied_voltages))
            # Simulate a run disturbing every cached voltage.  The random-path
            # loop must still restore the complete path before the next run.
            controller.applied_voltages.update(dict.fromkeys(names, 9.0))
            return self.synthetic_result() | {
                "lows": lows, "highs": highs, "half_period_s": half_s, "cycles": cycles,
                "completed_edges": 4, "elapsed_s": 0.2, "skipped_bytes": 0, "jitter_s": 0.0,
            }

        class Inline:
            def __init__(self, target, daemon=None):
                self.target = target

            def start(self):
                self.target()

        plan = [{"input": 1, "output": 2, "states": {"S1.1": False}, "switches": ("S1.1",)}]
        with patch("benes.gui.heater_dynamics.plan_random_light_paths", return_value=plan), \
                patch("benes.gui.heater_dynamics.run_toggle_transient", fake_run), \
                patch("benes.gui.heater_dynamics.export_figure"), \
                patch("benes.gui.heater_dynamics.write_scan_summary"), \
                patch("benes.gui.heater_dynamics.wait", lambda seconds, *_args: waits.append(seconds)), \
                patch("benes.gui.heater_dynamics.threading.Thread", Inline):
            HeaterDynamicsMixin.start_random_light_path_scan(app)

        path_voltages = {"S1.1": 2.0, "S2.1": 0.0, "S3.1": 0.0}
        self.assertEqual(unpaced_drives, [])
        self.assertEqual(run_starts, [path_voltages, path_voltages])
        self.assertEqual(waits, [0.025, 0.025])
        path_write = [("S2.1", 0.0), ("S3.1", 0.0), ("S1.1", 2.0)]
        self.assertEqual(paced_drives[:-3], path_write * 5)
        self.assertEqual(paced_drives[-3:], [(name, 0.5) for name in names])
        self.assertEqual(app.network.states, dict.fromkeys(names, True))
        self.assertEqual(optical, ["configure", "begin", ("output", 2), ("light", 0), "finish", ("output", 6)])
        last_result, completed_paths, error, parent, total_runs = finished[0]
        self.assertIsNone(error)
        self.assertEqual((len(completed_paths), parent, total_runs), (1, self.folder, 2))
        path_folder = completed_paths[0]
        self.assertRegex(path_folder.name, r"^\d{8}-\d{6}-input1-output2$")
        plan_files = list(self.folder.glob("*-light-paths.csv"))
        self.assertEqual(len(plan_files), 1)
        settings_files = list(self.folder.glob("*-light-paths-settings.json"))
        self.assertEqual(len(settings_files), 1)
        scan_settings = json.loads(settings_files[0].read_text(encoding="utf-8"))
        self.assertEqual(scan_settings["light_path_plan"], plan_files[0].name)
        self.assertEqual(scan_settings["strategy"]["output_pairs"], [[1, 2], [3, 4], [5, 6]])
        self.assertEqual(scan_settings["resolved_low_v"], dict.fromkeys(names, 0.0))
        self.assertEqual(scan_settings["resolved_high_v"], dict.fromkeys(names, 4.0))
        self.assertEqual(scan_settings["path_restore_ms"], 25.0)
        self.assertEqual(scan_settings["detector"]["max_mean_v"], 4.5)
        self.assertEqual(scan_settings["laser"], {
            "input_to_slot": {"1": 6, "2": 5, "3": 4, "4": 3, "5": 2, "6": 1},
            "settle_s": 0.0,
        })
        path_record = json.loads((path_folder / "path.json").read_text(encoding="utf-8"))
        self.assertEqual(path_record["off_path_switches"], ["S2.1", "S3.1"])
        self.assertEqual(path_record["restore_delay_s"], 0.025)
        self.assertEqual(path_record["detector_baseline_v"], 0.25)
        self.assertEqual(path_record["scan_settings_file"], settings_files[0].name)
        self.assertEqual(path_record["aggressor_low_voltages"], {"S2.1": 0.0, "S3.1": 0.0})
        self.assertEqual(path_record["aggressor_high_voltages"], {"S2.1": 4.0, "S3.1": 4.0})
        self.assertEqual(path_record["light_path_plan"], plan_files[0].name)
        for name in ("S2_1", "S3_1"):
            self.assertTrue((path_folder / name / "settings.json").is_file())

    def test_triangle_scan_sends_gradual_up_and_down_ramps_and_restores_voltage(self):
        self.assertAlmostEqual(triangle_ramp_parameters(0, 4, 100)[0], 0.4)
        self.assertAlmostEqual(triangle_ramp_parameters(0, 4, 10)[0], 0.04)
        with self.assertRaisesRegex(ValueError, "between 10 ms and 10 s"):
            triangle_ramp_parameters(0, 4, 1)
        with self.assertRaisesRegex(ValueError, "increase Half-period"):
            triangle_ramp_parameters(0, 4, 100, 0.2)

        class Controller:
            applied_voltages = {"S1.1": 1.25}
            settings = {"voltage": {"S1.1": 1.25}}

            def __init__(self):
                self.current = 1.25
                self.writes = []

            def drive_unpaced(self, levels):
                self.current = levels["S1.1"]
                self.writes.append(self.current)

            def drive_voltage(self, name, voltage):
                self.current = voltage
                self.writes.append(("restore", name, voltage))

        controller = Controller()

        def capture(total_s, events, stop=None, progress=None):
            period = 0.0005
            scheduled = list(events)
            marks, values = [], []
            pending = 0
            for index in range(round(total_s / period) + 1):
                elapsed = index * period
                while pending < len(scheduled) and scheduled[pending][0] <= elapsed + 1e-10:
                    scheduled[pending][1]()
                    marks.append((index, elapsed))
                    pending += 1
                values.append(controller.current)
            return {"values": values, "events": marks, "jump_indices": [],
                    "elapsed_s": total_s, "sample_period_s": period, "skipped_bytes": 0}

        result = run_triangle_transient(
            SimpleNamespace(capture_with_events=capture, max_capture_s=0.6), controller,
            0, 2, 50, 0.25, 2, "S1.1")
        ramp = [value for _planned, _actual, value in result["ramp_commands"]]
        self.assertEqual(result["captures"], 2)
        self.assertGreaterEqual(result["elapsed_s"], 1.25)
        self.assertAlmostEqual(result["time_ms"][-1], 249.0, delta=0.5)
        self.assertAlmostEqual(result["rising"]["mean"][result["pre"] + 300], 2.0)
        self.assertAlmostEqual(result["falling"]["mean"][result["pre"] + 300], 0.0)
        self.assertEqual(len(ramp), 160)
        self.assertEqual(ramp[39], 2.0)
        self.assertEqual(ramp[79], 0.0)
        self.assertEqual(ramp[119], 2.0)
        self.assertEqual(ramp[159], 0.0)
        self.assertTrue(all(a < b for a, b in zip(ramp[:40], ramp[1:40])))
        self.assertTrue(all(a > b for a, b in zip(ramp[40:80], ramp[41:80])))
        self.assertEqual(result["rising"]["count"], 2)
        self.assertEqual(result["falling"]["count"], 2)
        self.assertEqual(controller.writes[-1], ("restore", "S1.1", 1.25))
        folder = save_toggle_transient(result, self.folder / "triangle")
        self.assertEqual(len((folder / "voltage_ramp.csv").read_text(encoding="utf-8").splitlines()), 161)

    def test_jitter_lengthens_levels_reproducibly_and_never_shortens_them(self):
        from benes.measurements.toggle_transient import plan_level_durations
        plain, _ = plan_level_durations(0.3, 4)
        self.assertEqual(plain, [0.3] * 8)
        first, seed = plan_level_durations(0.3, 50, 0.024)
        again, _ = plan_level_durations(0.3, 50, 0.024, seed)
        self.assertEqual(first, again)
        self.assertTrue(all(0.3 <= value <= 0.324 for value in first))
        self.assertGreater(max(first) - min(first), 0.01)
        with self.assertRaises(ValueError):
            plan_level_durations(0.3, 1, -0.001)

    def test_run_schedules_jittered_edges_and_records_the_seed(self):
        times = []
        controller = SimpleNamespace(applied_voltages={}, settings={"voltage": {"S1.1": 0.0}},
                                     drive_unpaced=lambda levels: None, drive_voltage=lambda *a: None)

        def capture(total_s, events, stop=None, progress=None):
            times.extend(time_s for time_s, _ in events)
            values = [0.0] * 4000
            return {"values": values, "jump_indices": [], "events": [(400 * (i + 1), t) for i, t in enumerate(times)],
                    "elapsed_s": total_s, "sample_period_s": 1e-3, "skipped_bytes": 0}

        result = run_toggle_transient(SimpleNamespace(capture_with_events=capture), controller,
                                      {"S1.1": 0.0}, {"S1.1": 2.0}, 0.1, 4, jitter_s=0.05, seed=7)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertAlmostEqual(times[0], 0.1)
        self.assertTrue(all(0.1 <= gap <= 0.15 for gap in gaps))
        self.assertEqual((result["seed"], result["jitter_s"]), (7, 0.05))
        self.assertEqual(len(result["time_ms"]) - result["pre"], 99)  # window = one half-period

    def test_notch_removes_a_vibration_line_and_keeps_the_step(self):
        import math
        from benes.measurements.toggle_transient import notch_filter
        period = 4e-5
        n = 250000  # 10 s; the line is deliberately not a whole number of cycles
        step = [0.0 if i < n // 2 else 2.0 for i in range(n)]
        hum = [0.5 * math.sin(2 * math.pi * 83.37 * i * period + 0.3) for i in range(n)]
        filtered = notch_filter([a + b for a, b in zip(step, hum)], period, (83.5,), 1.0)
        residual = [f - s for f, s in zip(filtered, step)]
        second = round(1 / period)
        inner = residual[second:n - second]
        self.assertLess(max(abs(value) for value in inner), 0.05)  # 0.5 ADC line → <0.05 incl. step artefact
        self.assertAlmostEqual(sum(filtered[n // 2 + 5000:n // 2 + 10000]) / 5000, 2.0, delta=0.02)

    def test_notch_skips_lines_on_a_toggle_harmonic_unless_jittered(self):
        from benes.measurements.toggle_transient import locked_notch_lines
        lines = (41.75, 83.5, 167.0)
        # 300 ms half-period: 41.67 Hz is the 25th (odd) harmonic, 83.3 Hz is even (no step content).
        self.assertEqual(locked_notch_lines({"half_period_s": 0.3}, lines), ((83.5, 167.0), (41.75,)))
        self.assertEqual(locked_notch_lines({"half_period_s": 0.3, "jitter_s": 0.024}, lines), (lines, ()))

    def test_saved_run_reloads_and_notched_overlay_is_written(self):
        from benes.measurements.toggle_transient import load_saved_result, write_scan_overlay
        result = self.synthetic_result() | {"lows": {"S1.1": 0}, "highs": {"S1.1": 2}, "cycles": 1,
                                            "completed_edges": 3, "elapsed_s": 0.1, "skipped_bytes": 0}
        save_toggle_transient(result, self.folder / "scan" / "S1_1")
        loaded = load_saved_result(self.folder / "scan" / "S1_1")
        self.assertEqual(loaded["values"], result["values"])
        self.assertEqual(loaded["pre"], result["pre"])
        self.assertEqual([index for index, _ in loaded["events"]], [50, 100, 150])
        path = write_scan_overlay(self.folder / "scan", notch=((83.5,), 1.0))
        self.assertEqual(path.name, "overlay_notch.png")
        self.assertTrue(path.exists())

    def test_restore_runs_even_when_the_capture_fails(self):
        restored = []
        controller = SimpleNamespace(applied_voltages={}, settings={"voltage": {"S1.1": 0.5}},
                                     drive_unpaced=lambda levels: None,
                                     drive_voltage=lambda name, voltage: restored.append((name, voltage)))
        meter = SimpleNamespace(capture_with_events=lambda *args, **kwargs: (_ for _ in ()).throw(OSError("gone")))
        with self.assertRaises(OSError):
            run_toggle_transient(meter, controller, {"S1.1": 0.0}, {"S1.1": 2.0}, 0.01, 1, stop=threading.Event())
        self.assertEqual(restored, [("S1.1", 0.5)])

    def test_sparse_scope_trace_is_rejected_instead_of_averaged(self):
        controller = SimpleNamespace(applied_voltages={}, settings={"voltage": {"S1.1": 0.0}},
                                     drive_unpaced=lambda levels: None, drive_voltage=lambda *args: None)
        capture = {"values": [0.0] * 20, "jump_indices": [], "events": [(5, 0.01), (10, 0.02)],
                   "elapsed_s": 0.03, "sample_period_s": 0.002, "skipped_bytes": 0}
        meter = SimpleNamespace(capture_with_events=lambda *args, **kwargs: capture)
        with self.assertRaisesRegex(RuntimeError, "trace is too sparse"):
            run_toggle_transient(meter, controller, {"S1.1": 0.0}, {"S1.1": 2.0}, 0.01, 1)


if __name__ == "__main__":
    unittest.main()
