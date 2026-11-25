import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from benes.measurements.impulse_response import (run_impulse_response, save_impulse_response,
                                                 summarize_impulse)


class ImpulseResponseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_repeated_pulses_are_averaged_and_previous_voltage_is_restored(self):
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
                period = 0.001
                count = round(total_s / period)
                values = [10.0] * count
                marks = []
                high = False
                for seconds, action in events:
                    index = round(seconds / period)
                    marks.append((index, seconds))
                    action()
                    high = not high
                    if high:
                        for sample in range(index, min(count, index + 4)):
                            values[sample] += 3.0
                return {"values": values, "jump_indices": [], "events": marks,
                        "elapsed_s": total_s, "sample_period_s": period, "skipped_bytes": 0}

        result = run_impulse_response(Meter(), Controller(), {"S1.1": 0.0}, {"S1.1": 2.0},
                                      pulse_s=0.004, recovery_s=0.010, repeats=3, pre_s=0.003,
                                      jitter_s=0, seed=7)
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["completed_pulses"], 3)
        zero = min(range(len(result["time_ms"])), key=lambda i: abs(result["time_ms"][i]))
        self.assertAlmostEqual(result["mean"][zero], 3.0)
        self.assertEqual(driven[0], {"S1.1": 0.0})
        self.assertEqual(driven[1:7:2], [{"S1.1": 2.0}] * 3)
        self.assertEqual(driven[2:7:2], [{"S1.1": 0.0}] * 3)
        self.assertEqual(driven[-1], ("restore", "S1.1", 1.25))

    def test_save_records_output_timing_and_summary(self):
        result = {
            "values": [10.0] * 4 + [12.0, 11.0, 10.0, 10.0],
            "jump_indices": [], "events": [(4, 0.004), (6, 0.006)],
            "elapsed_s": 0.008, "sample_period_s": 0.001, "skipped_bytes": 0,
            "lows": {"S1.1": 0.0}, "highs": {"S1.1": 2.0},
            "pulse_s": 0.002, "recovery_s": 0.004, "repeats": 1,
            "completed_pulses": 1, "jitter_s": 0.0, "seed": 1,
            "pre": 2, "post": 4, "time_ms": [-2, -1, 0, 1, 2, 3],
            "mean": [0, 0, 2, 1, 0, 0], "std": [0] * 6, "count": 1,
        }
        save_impulse_response(result, self.folder, {"output": 4, "aggressors": ["S1.1"]})
        settings = json.loads((self.folder / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["output"], 4)
        self.assertEqual(settings["averaged_pulses"], 1)
        self.assertEqual(settings["summary"]["peak_time_ms"], 0)
        self.assertTrue((self.folder / "trace.csv").is_file())
        self.assertTrue((self.folder / "events.csv").is_file())
        self.assertTrue((self.folder / "averaged.csv").is_file())
        self.assertEqual(summarize_impulse(result)["peak_delta_adc"], 2)

    def test_plot_overlays_a_low_level_noise_baseline(self):
        from matplotlib.figure import Figure
        from benes.measurements.impulse_response import draw_impulse

        result = {
            "values": [10.0] * 20, "events": [(5, 0.005), (7, 0.007)],
            "elapsed_s": 0.02, "sample_period_s": 0.001,
            "pulse_s": 0.002, "recovery_s": 0.010, "jitter_s": 0,
            "time_ms": [-2, -1, 0, 1, 2, 3],
            "mean": [0, 0, 2, 1, 0, 0], "std": [0.1] * 6, "count": 10,
        }
        baseline = {**result, "mean": [0, 0, 0.2, -0.1, 0, 0], "count": 5}
        axes = Figure().subplots(1, 3)
        draw_impulse(axes, result, baseline=baseline)
        labels = [line.get_label() for line in axes[0].lines]
        self.assertTrue(any("pulse response" in label for label in labels))
        self.assertTrue(any("noise baseline" in label for label in labels))

    def test_invalid_or_failed_capture_still_restores_voltage(self):
        restored = []
        controller = SimpleNamespace(
            applied_voltages={}, settings={"voltage": {"S1.1": 0.5}},
            drive_unpaced=lambda _levels: None,
            drive_voltage=lambda name, voltage: restored.append((name, voltage)))
        meter = SimpleNamespace(capture_with_events=lambda *a, **k: (_ for _ in ()).throw(OSError("gone")))
        with self.assertRaises(OSError):
            run_impulse_response(meter, controller, {"S1.1": 0.0}, {"S1.1": 2.0}, 0.002, 0.01, 1)
        self.assertEqual(restored, [("S1.1", 0.5)])
        with self.assertRaisesRegex(ValueError, "Pulse width"):
            run_impulse_response(meter, controller, {"S1.1": 0.0}, {"S1.1": 2.0}, 0.001, 0.01, 1)


if __name__ == "__main__":
    unittest.main()
