import json
import tempfile
import unittest
from pathlib import Path

from benes.hardware.dsox2022a import DSOX2022APowerMeter


class FakeScope:
    def __init__(self, identity="AGILENT TECHNOLOGIES,DSO-X 2022A,MY123,01.21"):
        self.identity = identity
        self.writes = []
        self.closed = False
        self.chunk_size = 20_480

    def query(self, command):
        if command == "*IDN?":
            return self.identity + "\n"
        if command == "*OPC?":
            return "1\n"
        raise AssertionError(command)

    def write(self, command):
        self.writes.append(command)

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


if __name__ == "__main__":
    unittest.main()
