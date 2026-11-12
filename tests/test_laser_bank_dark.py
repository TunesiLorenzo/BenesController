import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from benes.hardware.laser_bank import LaserBank


class LaserBankDarkTests(unittest.TestCase):
    def test_all_laser_session_restores_its_initial_state(self):
        modules = [SimpleNamespace(laser=index == 2, tec=True) for index in range(16)]
        commands = []

        def set_output(slot, kind, on):
            commands.append((slot, kind, on))
            setattr(modules[slot - 1], kind, on)

        controller = SimpleNamespace(connected=True, read_states=lambda: modules, set_output=set_output)
        with tempfile.TemporaryDirectory() as folder:
            bank = LaserBank(controller, Path(folder) / "lasers.json", sleep=lambda _: None)
            initial = [module.laser for module in modules]
            bank.begin()
            bank.light_all()
            self.assertTrue(all(modules[bank.slot_for(port) - 1].laser for port in range(6)))
            bank.finish()
        self.assertEqual([module.laser for module in modules], initial)
        self.assertTrue(all(kind == "laser" for _, kind, _ in commands))

    def test_repeated_dark_measurements_keep_the_original_session_snapshot_and_tecs(self):
        modules = [SimpleNamespace(laser=index in (1, 4), tec=True) for index in range(16)]
        commands = []
        def set_output(slot, kind, on):
            commands.append((slot, kind, on))
            setattr(modules[slot - 1], kind, on)
        controller = SimpleNamespace(connected=True, read_states=lambda: modules, set_output=set_output)
        with tempfile.TemporaryDirectory() as folder:
            bank = LaserBank(controller, Path(folder) / "lasers.json", sleep=lambda _: None)
            initial = [module.laser for module in modules]
            bank.begin()
            bank.light_only(0)
            bank.dark()
            bank.light_only(1)
            bank.dark()
            self.assertTrue(all(not module.laser for module in modules[:6]))
            bank.finish()
        self.assertEqual([module.laser for module in modules], initial)
        self.assertTrue(all(module.tec for module in modules))
        self.assertTrue(all(kind == "laser" for _, kind, _ in commands))


if __name__ == "__main__":
    unittest.main()
