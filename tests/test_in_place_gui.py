"""Detector selection and instrument ownership for in-place calibration."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from benes.gui.routing import IN_PLACE_OSA, IN_PLACE_POWER_METER, OptimizerSetup, RoutingMixin
from benes.measurements.measurement_control import CalibrationStopped
from benes.measurements.voltage_optimizer import OBJECTIVE_LEAK, OBJECTIVE_THROUGH


class InPlaceDetectorTests(unittest.TestCase):
    def app(self, detector):
        setup = SimpleNamespace(objective=OBJECTIVE_LEAK, detector="on the OSA")
        return SimpleNamespace(
            measurement_busy=lambda: False, _bnc_reference_busy=False, source=None,
            controller=object(), network=SimpleNamespace(size=6), heater_circuit=Mock(return_value=object()),
            in_place_detector_var=SimpleNamespace(get=lambda: detector),
            power_meter_method=Mock(side_effect=AssertionError("Global detector must not control this run")),
            meter_optimizer_setup=Mock(return_value=setup), osa_optimizer_setup=Mock(return_value=setup),
            run_in_place_calibration=Mock())

    def test_local_detector_selects_osa_independently_of_mzi_calibration(self):
        app = self.app(IN_PLACE_OSA)
        with patch("benes.gui.routing.cold_table"), \
                patch("benes.gui.routing.messagebox.askyesno", return_value=True) as confirm:
            RoutingMixin.start_in_place_calibration(app)
        app.osa_optimizer_setup.assert_called_once_with(all_inputs=True)
        app.meter_optimizer_setup.assert_not_called()
        app.run_in_place_calibration.assert_called_once_with(
            app.osa_optimizer_setup.return_value, app.heater_circuit.return_value)
        self.assertIn("OSA sweep time", confirm.call_args.args[1])

    def test_local_detector_selects_meter_independently_of_mzi_calibration(self):
        app = self.app(IN_PLACE_POWER_METER)
        with patch("benes.gui.routing.cold_table"), \
                patch("benes.gui.routing.messagebox.askyesno", return_value=True):
            RoutingMixin.start_in_place_calibration(app)
        app.meter_optimizer_setup.assert_called_once_with()
        app.osa_optimizer_setup.assert_not_called()
        app.run_in_place_calibration.assert_called_once()

    def test_fixed_meter_is_rejected_before_starting(self):
        app = self.app(IN_PLACE_POWER_METER)
        app.meter_optimizer_setup.return_value.objective = OBJECTIVE_THROUGH
        with patch("benes.gui.routing.cold_table"), \
                patch("benes.gui.routing.messagebox.showerror") as error, \
                patch("benes.gui.routing.messagebox.askyesno") as confirm:
            RoutingMixin.start_in_place_calibration(app)
        self.assertIn("behind the JDSU", error.call_args.args[1])
        confirm.assert_not_called()
        app.run_in_place_calibration.assert_not_called()

    def test_incomplete_wavelength_plan_is_rejected_before_starting(self):
        app = self.app(IN_PLACE_OSA)
        app.calibration_hardware = Mock(return_value=(Mock(), {i: 1550 + i for i in range(5)}, 0.1, False))
        app.osa_optimizer_setup = lambda **options: RoutingMixin.osa_optimizer_setup(app, **options)
        with patch("benes.gui.routing.cold_table"), \
                patch("benes.gui.routing.messagebox.showerror") as error, \
                patch("benes.gui.routing.messagebox.askyesno") as confirm:
            RoutingMixin.start_in_place_calibration(app)
        self.assertIn("Input 6 has no WDM wavelength", error.call_args.args[1])
        confirm.assert_not_called()
        app.run_in_place_calibration.assert_not_called()

    def test_osa_claims_lasers_and_releases_them_after_use(self):
        app = self.app(IN_PLACE_OSA)
        app.calibration_hardware = Mock(return_value=(Mock(), {i: 1550 + i for i in range(6)}, 0.1, False))
        app.osa_output_switch = Mock()
        app.light_osa_lasers = Mock()
        app.finish_osa_lasers = Mock()
        app.set_osa_reading = Mock()
        app.newport_panel = SimpleNamespace(busy=False, render=Mock())
        app.newport_controller = Mock()
        def claim_lasers(busy):
            app.newport_panel.busy = busy
            if not busy:
                app.newport_controller.read_states()
            app.newport_panel.render()
        app.claim_osa_lasers = claim_lasers
        setup = RoutingMixin.osa_optimizer_setup(app, all_inputs=True)
        self.assertEqual(setup.sources, list(range(6)))
        setup.claim(True)
        self.assertTrue(app.newport_panel.busy)
        read, light, select_output = setup.open()
        self.assertTrue(all(callable(callback) for callback in (read, light, select_output)))
        app.light_osa_lasers.assert_called_once_with()
        setup.claim(False)
        self.assertFalse(app.newport_panel.busy)
        self.assertEqual(app.set_osa_reading.call_args_list, [call(True), call(False)])
        app.newport_controller.read_states.assert_called_once_with()
        self.assertEqual(app.newport_panel.render.call_count, 2)

    def test_meter_optimizer_reads_hp_directly_without_scope_or_bnc_reference(self):
        configured = []
        hp = SimpleNamespace(read_dbm_or_none=Mock(return_value=-10.0))
        options = {"resource": "GPIB0::23::INSTR", "channel": "A",
                   "wavelength_nm": 1550.0, "range": "-40"}
        app = SimpleNamespace(
            controller=SimpleNamespace(connected=True), hp_meter_session=hp,
            hp_meter_session_options=options, hp_meter_busy=None,
            newport_controller=SimpleNamespace(connected=False), source=2,
            network=SimpleNamespace(size=6),
            detection_position_var=SimpleNamespace(get=lambda: "Output 4"),
            osa_output_switch=SimpleNamespace(connected=False),
            configure_hp_meter=lambda meter, settings: configured.append((meter, dict(settings))),
        )

        setup = RoutingMixin.meter_optimizer_setup(app)
        read, light, select_output = setup.open()
        self.assertAlmostEqual(read(), 0.1)
        self.assertIsNone(light)
        self.assertIsNone(select_output)
        self.assertEqual(configured[0][1]["range"], "Auto")
        self.assertEqual(setup.close(), [])
        self.assertEqual(configured[-1][1], options)
        self.assertEqual(setup.sources, [2])
        self.assertEqual(setup.fixed_output, 3)
        self.assertIn("GPIB", setup.detector)


class InPlaceCleanupTests(unittest.TestCase):
    def test_failure_and_stop_restore_output_and_unlock_detector(self):
        for failure in (RuntimeError("OSA disconnected"), CalibrationStopped()):
            with self.subTest(failure=type(failure).__name__):
                switch = SimpleNamespace(routed_output=3, select_output=Mock())
                setup = OptimizerSetup(list(range(6)), OBJECTIVE_LEAK, "on the OSA",
                                       Mock(return_value=(Mock(), Mock(), Mock())),
                                       Mock(return_value=[]), Mock(), switch)
                before, circuit = object(), object()
                app = SimpleNamespace(
                    in_place_button=Mock(), in_place_detector_box=Mock(), optimize_button=Mock(),
                    evaluate_button=Mock(), controller=object(), network=object(),
                    bench_snapshot=lambda: before, begin_activity=Mock(), finish_activity=Mock(),
                    optimizer_voltage_allowed=Mock(), power_down_after=Mock())
                app.after = lambda _delay, callback, *args: callback(*args)
                app.finish_in_place_calibration = lambda *args: RoutingMixin.finish_in_place_calibration(app, *args)
                with patch("benes.gui.routing.run_in_place_calibration", side_effect=failure), \
                        patch("benes.gui.routing.threading.Thread",
                              side_effect=lambda *, target, daemon: SimpleNamespace(start=target)), \
                        patch("benes.gui.routing.messagebox.showerror") as error:
                    RoutingMixin.run_in_place_calibration(app, setup, circuit)
                setup.close.assert_called_once_with()
                switch.select_output.assert_called_once_with(3)
                self.assertEqual(setup.claim.call_args_list, [call(True), call(False)])
                self.assertEqual(app.in_place_detector_box.configure.call_args_list,
                                 [call(state="disabled"), call(state="readonly")])
                self.assertFalse(app.in_place_running)
                self.assertFalse(app.route_optimizer_running)
                self.assertIsNone(app.route_optimizer_stop)
                app.power_down_after.assert_called_once_with("in_place_calibration", before)
                self.assertEqual(error.called, not isinstance(failure, CalibrationStopped))


if __name__ == "__main__":
    unittest.main()
