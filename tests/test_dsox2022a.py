import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from benes.hardware.dsox2022a import DSOX2022APowerMeter
from benes.hardware.osa_output_switch import OSAOutputSwitch
from benes.hardware.visa_resources import close_default_resource_managers


class FakeScope:
    def __init__(self, identity="AGILENT TECHNOLOGIES,DSO-X 2022A,MY123,01.21"):
        self.identity = identity
        self.writes = []
        self.closed = False
        self.clear_calls = 0
        self.chunk_size = 20_480
        self.scale = 1.0
        self.offset = 0.0

    def clear(self):
        self.clear_calls += 1

    def query(self, command):
        if command == "*IDN?":
            return self.identity + "\n"
        self.writes.append(command)
        if command == "*OPC?":
            return "1\n"
        if command in (":AER?", ":TER?"):
            return "1\n"
        if command == ":OPERegister:CONDition?":
            return "0\n"
        if command == ":TRIGger:EDGE:SOURce?":
            return "CHAN1\n"
        if command.endswith(":SCALe?"):
            return f"{self.scale}\n"
        if command.endswith(":OFFSet?"):
            return f"{self.offset}\n"
        raise AssertionError(command)

    def write(self, command):
        self.writes.append(command)
        if ":SCALe " in command:
            self.scale = float(command.split()[-1])
        elif ":OFFSet " in command:
            self.offset = float(command.split()[-1])

    def query_ascii_values(self, command):
        self.writes.append(command)
        return [0, 0, 3, 1, 0.001, -0.001, 0, 0.02, 0, 128]

    def query_binary_values(self, command, **_options):
        self.writes.append(command)
        return [128, 129, 130]

    def close(self):
        self.closed = True


class FakeManager:
    def __init__(self, scope):
        self.scope = scope
        self.opened = []
        self.closed = False

    def open_resource(self, resource):
        self.opened.append(resource)
        return self.scope

    def list_resources(self):
        return ("USB0::scope::INSTR",)

    def close(self):
        self.closed = True


class DSOX2022APowerMeterTests(unittest.TestCase):
    def meter(self, scope=None, resource="USB0::scope::INSTR"):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "meter.json"
        path.write_text(json.dumps({
            "resource": resource, "channel": 1, "duration": 0.1, "points": 1000,
            "scale": 2, "offset": 1, "unit": "mV", "ceiling": 10,
        }), encoding="utf-8")
        fake_scope = scope or FakeScope()
        manager = FakeManager(fake_scope)
        meter = DSOX2022APowerMeter(path, resource_manager_factory=lambda: manager)
        return meter, fake_scope, manager

    def test_reads_and_scales_a_binary_waveform(self):
        meter, scope, manager = self.meter()
        meter.connect()
        reading = meter.read_current_power()
        self.assertAlmostEqual(reading.raw_mean, 0.02)
        self.assertAlmostEqual(reading.value, 1.04)
        self.assertEqual((reading.unit, reading.sample_count), ("mV", 3))
        self.assertIn(":DIGitize CHANnel1", scope.writes)
        self.assertIn(":WAVeform:DATA?", scope.writes)
        meter.disconnect()
        self.assertTrue(scope.closed)
        self.assertTrue(manager.closed)
        self.assertGreaterEqual(scope.clear_calls, 2)

    def test_short_display_read_does_not_replace_saved_capture_span(self):
        meter, scope, _manager = self.meter()
        meter.settings["duration"] = 10.0
        meter.connect()

        reading = meter.read_current_power(duration_s=0.1)

        self.assertEqual(reading.sample_count, 3)
        self.assertIn(":TIMebase:RANGe 0.1", scope.writes)
        self.assertEqual(meter.settings["duration"], 10.0)

    def test_auto_discovers_and_persists_the_scope_resource(self):
        meter, _scope, manager = self.meter(resource="AUTO")
        meter.connect()
        self.assertEqual(manager.opened, ["USB0::scope::INSTR", "USB0::scope::INSTR"])
        self.assertEqual(meter.settings["resource"], "USB0::scope::INSTR")

    def test_rejects_a_different_instrument(self):
        meter, scope, manager = self.meter(FakeScope("KEYSIGHT,34461A,MY123,1.0"))
        with self.assertRaisesRegex(RuntimeError, "not a DSO-X 2022A"):
            meter.connect()
        self.assertTrue(scope.closed)
        self.assertTrue(manager.closed)

    def test_acquisition_window_can_change_without_reconnecting(self):
        meter, _scope, _manager = self.meter()
        meter.configure_acquisition("2.5", "1000000")
        self.assertEqual((meter.settings["duration"], meter.settings["points"]), (2.5, 1_000_000))
        with self.assertRaisesRegex(ValueError, "no more than 500"):
            meter.configure_acquisition(501, 1000)
        with self.assertRaisesRegex(ValueError, "1,000,000"):
            meter.configure_acquisition(1, 1_000_001)

    def test_timed_capture_arms_scope_then_drives_heater_and_returns_post_trigger_volts(self):
        meter, scope, _manager = self.meter()
        meter.connect()
        clock = SimpleNamespace(now=0.0)

        def sleep(seconds):
            clock.now += seconds

        def heater_edge():
            scope.writes.append("HEATER_EDGE")

        with patch("benes.hardware.dsox2022a.time.perf_counter", side_effect=lambda: clock.now), \
                patch("benes.hardware.dsox2022a.time.sleep", side_effect=sleep):
            result = meter.capture_with_events(0.002, [(0.001, heater_edge)])

        self.assertEqual(result["values"], [0.02, 0.04])
        self.assertEqual(result["signal_unit"], "V")
        self.assertEqual(result["events"], [(1, 0.001)])
        self.assertIn(":WAVeform:POINts 1000", scope.writes)
        writes = scope.writes
        self.assertIn(":TIMebase:REFerence LEFT", writes)
        self.assertIn(":ACQuire:TYPE HRESolution", writes)
        self.assertIn(":WAVeform:FORMat WORD", writes)
        single, force = writes.index(":SINGle"), writes.index(":TRIGger:FORCe")
        # The force waits until the scope reports it is armed.
        self.assertIn(":AER?", writes[single:force])
        self.assertLess(force, writes.index("HEATER_EDGE"))
        # A CH1 edge trigger never arms after a vertical change on this
        # firmware: the forced capture triggers from EXT and restores CH1.
        self.assertLess(writes.index(":TRIGger:EDGE:SOURce EXTernal"), single)
        self.assertEqual(writes[-1], ":TRIGger:EDGE:SOURce CHAN1")
        # The scope is stopped once the span is recorded, then the Run bit is
        # checked (not *OPC?) before the whole record is transferred.
        stop_after = writes.index(":STOP", force)
        self.assertLess(writes.index("HEATER_EDGE"), stop_after)
        self.assertLess(stop_after, writes.index(":OPERegister:CONDition?"))
        self.assertIn(":WAVeform:POINts MAXimum", writes)
        self.assertLess(writes.index(":OPERegister:CONDition?"), writes.index(":WAVeform:DATA?"))
        self.assertNotIn("*OPC?", writes[force:])
        self.assertEqual(result["clipped_count"], 0)

    def test_trigger_source_is_restored_when_the_capture_fails(self):
        meter, scope, _manager = self.meter()
        meter.connect()
        original = scope.query
        scope.query = lambda command: "0\n" if command == ":AER?" else original(command)
        clock_patch, sleep_patch = self.fake_clock()
        with clock_patch, sleep_patch, self.assertRaisesRegex(RuntimeError, "did not arm"):
            meter.capture_with_events(0.2, [(0.05, lambda: None)])
        self.assertEqual(scope.writes[-1], ":TRIGger:EDGE:SOURce CHAN1")

    def test_timed_capture_rejects_a_span_beyond_the_scope_timebase(self):
        meter, _scope, _manager = self.meter()
        with self.assertRaisesRegex(ValueError, "no longer than 476.2 s"):
            meter.capture_with_events(477, [])

    def fake_clock(self):
        clock = SimpleNamespace(now=0.0)
        return (patch("benes.hardware.dsox2022a.time.perf_counter", side_effect=lambda: clock.now),
                patch("benes.hardware.dsox2022a.time.sleep",
                      side_effect=lambda seconds: setattr(clock, "now", clock.now + seconds)))

    def test_timed_capture_raises_when_the_forced_trigger_never_fires(self):
        meter, scope, _manager = self.meter()
        meter.connect()
        original = scope.query

        def query(command):
            if command == ":TER?" and ":TRIGger:FORCe" in scope.writes:
                return "0\n"
            return original(command)

        scope.query = query
        clock_patch, sleep_patch = self.fake_clock()
        with clock_patch, sleep_patch, self.assertRaisesRegex(RuntimeError, "never triggered"):
            meter.capture_with_events(0.01, [])

    def test_clipped_samples_are_counted_against_the_screen_edges(self):
        meter, scope, _manager = self.meter()
        meter.connect()
        scope.scale, scope.offset = 0.0025, 0.03  # screen spans 0.02 .. 0.04 V
        clock_patch, sleep_patch = self.fake_clock()
        with clock_patch, sleep_patch:
            result = meter.capture_with_events(0.002, [])
        self.assertEqual(result["values"], [0.02, 0.04])
        self.assertEqual(result["clipped_count"], 2)
        scope.scale, scope.offset = 0.01, 0.03  # 0.00 .. 0.08 V: nothing at an edge
        with clock_patch, sleep_patch:
            self.assertEqual(meter.capture_with_events(0.002, [])["clipped_count"], 0)

    def test_fit_vertical_only_tightens_and_widens_on_clipping(self):
        meter, scope, _manager = self.meter()
        meter.connect()
        self.assertTrue(meter.fit_vertical([0.19, 0.21]))
        self.assertAlmostEqual(scope.scale, 0.05 / 8)  # 2.5 x the 20 mV peak-to-peak
        self.assertAlmostEqual(scope.offset, 0.2)
        self.assertFalse(meter.fit_vertical([0.19, 0.21]))  # already fitted
        self.assertTrue(meter.fit_vertical([0.17, 0.23], clipped=True))
        self.assertAlmostEqual(scope.scale, 4 * 0.05 / 8)

    def test_default_visa_manager_survives_other_device_enumeration_until_shutdown(self):
        configured, scope, manager = self.meter()
        meter = DSOX2022APowerMeter(configured.config_path)
        self.addCleanup(close_default_resource_managers)
        pyvisa = SimpleNamespace(ResourceManager=lambda: manager)
        with patch.dict("sys.modules", {"pyvisa": pyvisa}):
            meter.connect()
            switch = OSAOutputSwitch(config_path=configured.config_path.with_name("switch.json"))
            self.assertEqual(switch.list_resources(), ("USB0::scope::INSTR",))
            self.assertFalse(manager.closed)
            self.assertEqual(meter.read_current_power().sample_count, 3)
            meter.disconnect()
            self.assertTrue(scope.closed)
            self.assertFalse(manager.closed)
            self.assertEqual(close_default_resource_managers(), [])
            self.assertTrue(manager.closed)


if __name__ == "__main__":
    unittest.main()
