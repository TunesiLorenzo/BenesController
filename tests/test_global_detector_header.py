"""The detector selector above the tabs reflects the active instrument."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from benes.gui.app import BenesApp
from benes.gui.calibration import DETECT_OSA, DETECT_POWER_METER, METER_ARDUINO_HP, METER_HP
from benes.gui.routing import RoutingMixin
from benes.gui.wdm import WDMMixin


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Label:
    def __init__(self, managed=False):
        self.managed = managed
        self.options = {}

    def pack_forget(self):
        self.managed = False

    def pack(self, **_):
        self.managed = True

    def winfo_manager(self):
        return "pack" if self.managed else ""

    def configure(self, **kwargs):
        self.options.update(kwargs)


class GlobalDetectorHeaderTests(unittest.TestCase):
    def make_app(self, method, meter=METER_HP, *, osa=False, hp=False, arduino=False, reference=False):
        return SimpleNamespace(
            detection_method_var=Value(method), detection_meter_var=Value(meter), osa_connected=osa,
            hp_meter_session=object() if hp else None,
            power_meter=SimpleNamespace(connected=arduino), bnc_reference=object() if reference else None,
            global_power_label=Label(managed=True), global_detector_status_var=Value(""),
            global_detector_status=Label(),
        )

    def test_osa_hides_power_and_reports_connection(self):
        app = self.make_app(DETECT_OSA, osa=True)
        BenesApp.refresh_global_detector_status(app)
        self.assertEqual(app.global_detector_status_var.get(), "OSA connected")
        self.assertFalse(app.global_power_label.managed)

    def test_direct_hp_needs_no_arduino_or_bnc_reference(self):
        app = self.make_app(DETECT_POWER_METER, hp=True)
        BenesApp.refresh_global_detector_status(app)
        self.assertEqual(app.global_detector_status_var.get(), "Power meter connected")
        self.assertTrue(app.global_power_label.managed)

    def test_removed_legacy_meter_selection_does_not_require_a_bnc_reference(self):
        app = self.make_app(DETECT_POWER_METER, METER_ARDUINO_HP, hp=True, arduino=True)
        BenesApp.refresh_global_detector_status(app)
        self.assertEqual(app.global_detector_status_var.get(), "Power meter connected")

    def test_direct_hp_reading_formats_the_shared_yellow_value(self):
        app = SimpleNamespace(_route_arduino_busy=True, route_arduino_available=lambda: True,
                              route_arduino_var=Value(""))
        RoutingMixin.finish_direct_hp_power(app, -12.345, METER_HP, None)
        self.assertFalse(app._route_arduino_busy)
        self.assertEqual(app.route_arduino_var.get(), "PM: -12.35 dBm · HP 8152A")

    def test_direct_hp_reading_also_shows_arduino_adc_and_active_range(self):
        ranges = []
        app = SimpleNamespace(_route_arduino_busy=True, route_arduino_available=lambda: True,
                              route_arduino_var=Value(""), show_header_hp_range=ranges.append)
        RoutingMixin.finish_direct_hp_power(app, -12.345, METER_HP, None, -40, 51.25)
        self.assertEqual(app.route_arduino_var.get(),
                         "PM: -12.35 dBm | DSO-X 51.25 V | HP range -40 dBm | HP 8152A")
        self.assertEqual(ranges, [-40])

    def test_direct_hp_header_uses_a_short_dsox_sample(self):
        calls = []

        class ScopeMeter:
            connected = True
            full_scale = 10.0

            def read_current_power(self, **kwargs):
                calls.append(kwargs)
                return SimpleNamespace(raw_mean=0.25)

        hp = SimpleNamespace(
            read_dbm_or_none=lambda: -12.0,
            read_range_dbm=lambda _channel: -40,
        )
        app = SimpleNamespace(
            hp_meter_session=hp,
            hp_meter_session_options={"channel": "A"},
            power_meter=ScopeMeter(),
            _route_arduino_busy=False,
            _route_arduino_started=None,
            route_arduino_available=lambda: True,
            route_arduino_var=Value(""),
            after=lambda _delay, callback, *args: callback(*args),
        )
        app.finish_direct_hp_power = RoutingMixin.finish_direct_hp_power.__get__(app)
        with patch("benes.gui.routing.threading.Thread") as thread:
            thread.side_effect = lambda target, daemon: SimpleNamespace(start=target)
            RoutingMixin.poll_direct_hp_power(app, METER_HP)

        self.assertEqual(calls[0]["duration_s"], 0.1)
        self.assertIn("DSO-X 0.25 V", app.route_arduino_var.get())

    def make_poll_app(self, activities=(), busy=False, started=None):
        app = SimpleNamespace(
            _bnc_reference_busy=False, _route_arduino_busy=busy, _route_arduino_started=started,
            _route_arduino_last_time=None, hp_meter_session=object(), hp_meter_busy=None,
            activities={key: {} for key in activities}, detection_meter_var=Value(METER_ARDUINO_HP),
            power_meter=SimpleNamespace(connected=True, _calibration_capture=False), bnc_reference=object(),
            route_arduino_var=Value("Arduino: -20.00 dBm"), power_meter_method=lambda: True,
            after=lambda *_: None, ROUTE_METER_BLOCKERS=RoutingMixin.ROUTE_METER_BLOCKERS)
        for name in ("route_meter_pause_reason", "route_arduino_available", "route_meter_stalled",
                     "poll_route_arduino"):
            setattr(app, name, getattr(RoutingMixin, name).__get__(app))
        return app

    def test_header_reports_a_pause_instead_of_freezing_on_any_tab(self):
        app = self.make_poll_app(activities=("toggle_transient",))
        RoutingMixin.poll_route_arduino(app)
        self.assertEqual(app.route_arduino_var.get(), "PM: paused during toggle transient")

    def test_header_reports_a_read_that_never_returns(self):
        import time
        app = self.make_poll_app(busy=True, started=time.monotonic() - 10)
        RoutingMixin.poll_route_arduino(app)
        self.assertIn("no answer from the meter", app.route_arduino_var.get())

    def test_osa_samples_follow_the_selected_output_and_clear_without_one(self):
        labels = [Label() for _ in range(6)]
        app = SimpleNamespace(
            osa_output_var=Value("2"), osa_samples_output_var=Value(""), osa_sample_labels=labels,
            osa_sampled_output_cache={}, wdm_plan=SimpleNamespace(settings={"half_window_nm": 0.1}),
            wdm_routes=lambda: [(0, 1550.0, "red"), (1, 1551.0, "blue")],
        )
        app.refresh_osa_sampled_powers = BenesApp.refresh_osa_sampled_powers.__get__(app)
        BenesApp.record_osa_sampled_powers(app, [1549.95, 1550.0, 1551.0], [-30, -12, -21], 2)
        self.assertEqual(app.osa_samples_output_var.get(), "OSA output 2")
        self.assertEqual(labels[0].options["text"], "In 1: -12.00 dBm")
        self.assertEqual(labels[1].options["text"], "In 2: -21.00 dBm")
        app.osa_output_var.set("None")
        app.refresh_osa_sampled_powers()
        self.assertEqual(app.osa_samples_output_var.get(), "OSA: no output selected")
        self.assertEqual(labels[0].options["text"], "In 1: — dBm")

    def make_sample_app(self):
        app = SimpleNamespace(
            osa_output_var=Value("5"), osa_samples_output_var=Value(""),
            osa_sample_labels=[Label() for _ in range(6)], osa_sampled_output_cache={},
            osa_trace_records=[], wdm_plan=SimpleNamespace(settings={"half_window_nm": 0.1}),
            wdm_routes=lambda: [(0, 1550.0, "red")],
        )
        app.refresh_osa_sampled_powers = BenesApp.refresh_osa_sampled_powers.__get__(app)
        return app

    def test_existing_output_trace_populates_the_header(self):
        app = self.make_sample_app()
        app.osa_trace_records = [
            {"output_port": 5, "wave": [1550.0], "power": [-14.25]},
            {"output_port": 2, "wave": [1550.0], "power": [-4.0]},
        ]
        app.refresh_osa_sampled_powers()
        self.assertEqual(app.osa_samples_output_var.get(), "OSA output 5")
        self.assertEqual(app.osa_sample_labels[0].options["text"], "In 1: -14.25 dBm")

    def test_other_outputs_do_not_fill_a_missing_trace(self):
        app = self.make_sample_app()
        BenesApp.record_osa_sampled_powers(app, [1550.0], [-4.0], 2)
        self.assertEqual(app.osa_samples_output_var.get(), "OSA output 5: awaiting trace")
        self.assertEqual(app.osa_sample_labels[0].options["text"], "In 1: — dBm")

    def test_wavelength_edits_resample_the_retained_trace(self):
        app = self.make_sample_app()
        wave, power = [1550.0, 1551.0], [-14.25, -23.5]
        BenesApp.record_osa_sampled_powers(app, wave, power, 5)
        wave.clear()
        power.clear()
        app.wdm_routes = lambda: [(0, 1551.0, "red")]
        WDMMixin.update_wdm_routing(app)
        self.assertEqual(app.osa_sample_labels[0].options["text"], "In 1: -23.50 dBm")

    def test_trace_read_before_wavelength_assignment_is_retained(self):
        app = self.make_sample_app()
        app.wdm_routes = lambda: []
        BenesApp.record_osa_sampled_powers(app, [1550.0], [-14.25], 5)
        self.assertEqual(app.osa_samples_output_var.get(), "OSA output 5")
        self.assertEqual(app.osa_sample_labels[0].options["text"], "In 1: no wavelength")
        app.wdm_routes = lambda: [(0, 1550.0, "red")]
        app.refresh_osa_sampled_powers()
        self.assertEqual(app.osa_sample_labels[0].options["text"], "In 1: -14.25 dBm")


if __name__ == "__main__":
    unittest.main()
