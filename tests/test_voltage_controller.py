import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from benes.core.heater_circuit import DEFAULT_CIRCUIT
from benes.hardware.voltage_controller import BenesVoltageController
from benes.core.network import BenesNetwork


class FakeBoard:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.sent = []
        self.closed = False

    def send(self, pin, voltage):
        self.sent.append((pin, voltage))

    def close(self):
        self.closed = True


class VoltageControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "config.json"
        self.names = ("S1.1", "S1.2")

    def tearDown(self):
        self.temp.cleanup()

    def controller(self):
        return BenesVoltageController(self.names, self.path, board_factory=FakeBoard,
                                      unsafe_voltage_authorizer=lambda name, voltage: True)

    def test_unsafe_voltage_requires_approval_before_board_send(self):
        controller = BenesVoltageController(self.names, self.path, board_factory=FakeBoard)
        controller.connect()
        with self.assertRaisesRegex(ValueError, "outside the default"):
            controller.drive_voltage("S1.1", -1)
        self.assertNotIn((0, -1.0), controller.board.sent)
        with self.assertRaisesRegex(ValueError, "outside the default"):
            controller.set_voltage("S1.1", 7)
        self.assertEqual(controller.settings["voltage"]["S1.1"], 0.0)

    def test_mirrored_edge_is_one_unpaced_write_on_a_real_serial_board(self):
        class Serial:
            def __init__(self):
                self.writes = []

            def write(self, payload):
                self.writes.append(payload)
                return len(payload)

        controller = self.controller()
        controller.connect()
        controller.board.serial = Serial()
        target_time, mirror_time = controller.drive_with_mirror("S1.1", 2.5, 8)
        self.assertEqual(controller.board.serial.writes, [b"DC 0 2.50\nDC 8 2.50\n"])
        self.assertAlmostEqual(mirror_time - target_time, 10 * 10 / 115200)
        guarded = BenesVoltageController(self.names, self.path, board_factory=FakeBoard)
        guarded.connect()
        with self.assertRaisesRegex(ValueError, "outside the default"):
            guarded.drive_with_mirror("S1.1", 7, 8)
        self.assertNotIn((0, 7.0), guarded.board.sent)

    def test_heater_circuit_defaults_to_the_layout_netlist_and_persists_an_import(self):
        controller = BenesVoltageController(self.names, self.path, board_factory=FakeBoard)
        self.assertEqual(controller.heater_circuit_path(), DEFAULT_CIRCUIT)
        controller.set_heater_circuit(Path("other") / "chip.cir")
        reloaded = BenesVoltageController(self.names, self.path, board_factory=FakeBoard)
        self.assertEqual(reloaded.heater_circuit_path(), Path("other") / "chip.cir")
        reloaded.set_heater_circuit(None)
        self.assertEqual(reloaded.heater_circuit_path(), DEFAULT_CIRCUIT)
        self.assertEqual(reloaded.settings["offchip_ohm"], {"lead": 0.0, "pad": 0.0, "common": 0.0})
        reloaded.set_offchip_resistances("0.4", "", 0.2)
        again = BenesVoltageController(self.names, self.path, board_factory=FakeBoard)
        self.assertEqual(again.settings["offchip_ohm"], {"lead": 0.4, "pad": 0.0, "common": 0.2})
        with self.assertRaises(ValueError):
            again.set_offchip_resistances(-1, 0, 0)

    def test_heater_resistance_per_pin_with_global_default_persists(self):
        controller = self.controller()
        controller.set_mapping({"S1.1": 3, "S1.2": 5})
        self.assertIsNone(controller.heater_power_mw("S1.1", 2.0))
        controller.set_heater_resistances({3: "1000", 5: ""}, "500")
        self.assertEqual(controller.heater_resistance("S1.1"), 1000)
        self.assertEqual(controller.heater_resistance("S1.2"), 500)
        self.assertAlmostEqual(controller.heater_power_mw("S1.1", 2.0), 4.0)

        restored = self.controller()
        self.assertEqual(restored.heater_resistance("S1.1"), 1000)
        self.assertEqual(restored.settings["default_heater_resistance_ohm"], 500)
        # The resistance belongs to the pin, so it follows a remapped MZI's new pin.
        restored.set_mapping({"S1.1": 5, "S1.2": 3})
        self.assertEqual(restored.heater_resistance("S1.2"), 1000)
        restored.set_heater_resistances({3: ""}, "")
        self.assertIsNone(restored.heater_resistance("S1.2"))
        with self.assertRaisesRegex(ValueError, "positive"):
            restored.set_heater_resistances({3: "-5"}, "")

    def test_total_resistance_sets_current_and_heater_power_and_limits(self):
        from benes.core.heater_setup import HeaterDevice

        controller = self.controller()
        controller.set_mapping({"S1.1": 3, "S1.2": 5})
        controller.set_imported_heaters({"mzi1": HeaterDevice("mzi1", 200.0, 150.0, 10.0)})
        controller.set_heater_parameters(
            {3: {"r_heater": "150", "r_total": "200", "j_per_v": "10", "device": "mzi1"}}, "")
        self.assertAlmostEqual(controller.heater_current_ma("S1.1", 2.0), 10.0)
        # I^2 R_heater = (10 mA)^2 * 150 Ω = 15 mW, not V^2 / R_total = 20 mW.
        self.assertAlmostEqual(controller.heater_power_mw("S1.1", 2.0), 15.0)
        self.assertEqual(controller.voltage_limits("S1.1"), (5.0, 7.0))
        self.assertEqual(controller.voltage_limits("S1.2"), (None, None))

        restored = self.controller()
        self.assertEqual(restored.heater_device("S1.1"), "mzi1")
        self.assertEqual(restored.total_resistance("S1.1"), 200.0)
        self.assertEqual(restored.imported_heaters()["mzi1"].r_heater_ohm, 150.0)
        # Without R total the current flows through the heater alone.
        restored.set_heater_parameters({3: {"r_total": ""}}, "")
        self.assertAlmostEqual(restored.heater_power_mw("S1.1", 3.0), 9 / 150 * 1000)

    def test_break_density_is_a_hard_limit_and_safe_density_needs_approval(self):
        asked = []
        controller = BenesVoltageController(
            self.names, self.path, board_factory=FakeBoard,
            unsafe_voltage_authorizer=lambda name, voltage: True,
            current_density_authorizer=lambda name, voltage, safe: asked.append((name, voltage, safe)) or approve)
        controller.set_heater_parameters({0: {"r_heater": "150", "j_per_v": "10"}}, "")
        controller.connect()
        approve = True
        controller.drive_voltage("S1.1", 4.9)
        self.assertEqual(asked, [])
        # Safe 5 V: above it the authorizer decides; negative voltages count too.
        controller.drive_voltage("S1.1", -6.0)
        self.assertEqual(asked, [("S1.1", -6.0, 5.0)])
        approve = False
        with self.assertRaisesRegex(ValueError, "safe current density"):
            controller.set_voltage("S1.1", 6.0)
        self.assertEqual(controller.settings["voltage"]["S1.1"], 0.0)
        # Break 7 V can never be sent, even when approval would be given.
        approve = True
        for send in (lambda: controller.drive_voltage("S1.1", 7.0),
                     lambda: controller.drive_with_mirror("S1.1", -7.5, 8)):
            with self.assertRaisesRegex(ValueError, "break current density"):
                send()
        self.assertNotIn((0, 7.0), controller.board.sent)
        self.assertNotIn((0, -7.5), controller.board.sent)
        # Switches without a current density keep only the 0–5 V rule.
        controller.drive_voltage("S1.2", 9.0)
        self.assertEqual(controller.board.sent[-1], (1, 9.0))

    def test_new_default_mapping_reserves_pin_8(self):
        names = tuple(BenesNetwork().switches)
        controller = BenesVoltageController(names, self.path, board_factory=FakeBoard)
        self.assertNotIn(8, controller.settings["mapping"].values())

    def test_mapping_and_voltage_persist(self):
        controller = self.controller()
        controller.set_mapping({"S1.1": 7, "S1.2": None})
        self.assertEqual(controller.set_voltage("S1.1", 11), 10.0)

        restored = self.controller()
        self.assertEqual(restored.settings["mapping"], {"S1.1": 7, "S1.2": None})
        self.assertEqual(restored.settings["voltage"]["S1.1"], 10.0)

    def test_save_retries_transient_access_error_without_overwriting_pending_file(self):
        controller = self.controller()
        old_pending = self.path.with_suffix(".json.tmp")
        old_pending.write_text("previous pending save", encoding="utf-8")
        original_replace = os.replace
        attempts = 0

        def briefly_blocked(source, destination):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise PermissionError("file is in use")
            return original_replace(source, destination)

        with patch("benes.hardware.voltage_controller.os.replace", side_effect=briefly_blocked), \
             patch("benes.hardware.voltage_controller.time.sleep") as sleep:
            controller.set_calibration("S1.1", straight=2.53, cross=0.81)

        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(old_pending.read_text(encoding="utf-8"), "previous pending save")
        self.assertEqual(self.controller().settings["calibration"]["S1.1"],
                         {"straight": 2.53, "cross": 0.81})

    def test_failed_save_preserves_existing_config_and_new_settings(self):
        controller = self.controller()
        controller.set_calibration("S1.1", straight=2.52, cross=0.76)
        with patch("benes.hardware.voltage_controller.os.replace",
                   side_effect=PermissionError("file is in use")), \
             patch("benes.hardware.voltage_controller.time.sleep"):
            with self.assertRaisesRegex(OSError, "new settings remain in"):
                controller.set_calibration("S1.1", straight=2.53, cross=0.81)

        self.assertEqual(self.controller().settings["calibration"]["S1.1"],
                         {"straight": 2.52, "cross": 0.76})
        [pending] = self.path.parent.glob("config.json.*.tmp")
        self.assertIn('"cross": 0.81', pending.read_text(encoding="utf-8"))

    def test_connect_sends_saved_values_and_calibration_follows_state(self):
        controller = self.controller()
        controller.set_voltage("S1.1", 1.25)
        controller.set_calibration("S1.1", straight=2, cross=3)
        controller.connect()
        self.assertEqual(controller.board.sent, [(0, 1.25), (1, 0.0)])
        controller.apply_calibrated_states({"S1.1": True, "S1.2": False})
        self.assertEqual(controller.board.sent[-1], (0, 3.0))
        self.assertEqual(controller.applied_voltages["S1.1"], 3.0)
        controller.drive_voltage("S1.1", -1.5)
        self.assertEqual(controller.applied_voltages["S1.1"], -1.5)
        self.assertEqual(controller.settings["voltage"]["S1.1"], 1.25)

    def test_duplicate_pins_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "only be assigned"):
            self.controller().set_mapping({"S1.1": 2, "S1.2": 2})

    def test_switch_toggle_sends_only_its_selected_calibration(self):
        controller = self.controller()
        controller.set_calibration("S1.1", straight=-2, cross=4)
        controller.connect()
        controller.board.sent.clear()
        self.assertEqual(controller.apply_calibrated_state("S1.1", True), 4.0)
        self.assertEqual(controller.apply_calibrated_state("S1.1", False), -2.0)
        self.assertEqual(controller.board.sent, [(0, 4.0), (0, -2.0)])
        self.assertIsNone(controller.apply_calibrated_state("S1.2", True))
        self.assertEqual(len(controller.board.sent), 2)

    def test_forget_one_or_all_calibrations_persists_without_sending_voltage(self):
        controller = self.controller()
        controller.set_calibration("S1.1", straight=1, cross=2)
        controller.set_calibration("S1.2", straight=3, cross=4)
        controller.connect()
        sent_before = list(controller.board.sent)

        controller.clear_calibration(("S1.1",), "straight")
        self.assertEqual(self.controller().settings["calibration"]["S1.1"],
                         {"straight": None, "cross": 2.0})
        controller.clear_calibration(("S1.1",))
        self.assertEqual(controller.board.sent, sent_before)
        self.assertIsNone(controller.apply_calibrated_state("S1.1", True))
        self.assertEqual(self.controller().settings["calibration"]["S1.2"],
                         {"straight": 3.0, "cross": 4.0})

        controller.clear_calibration(self.names)
        restored = self.controller()
        self.assertTrue(all(values == {"straight": None, "cross": None}
                            for values in restored.settings["calibration"].values()))
        self.assertEqual(controller.board.sent, sent_before)


if __name__ == "__main__":
    unittest.main()
