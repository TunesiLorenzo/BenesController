"""Main window: shared state, notebook and lifecycle. Each tab lives in its own mixin module."""

import json
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from benes.core.network import BenesNetwork
from benes.gui.theme import ACCENT, BG, OSA_COLOR, POWER_METER_COLOR, WDM_COLORS, apply_theme
from benes.gui.widgets import ScrollableFrame
from benes.hardware.laser_bank import LaserBank
from benes.hardware.newport_laser import NewportLaserController, NewportPanel
from benes.hardware.hp8152a import DEFAULT_RESOURCE
from benes.hardware.osa_output_switch import OUTPUTS, OSAOutputSwitch
from benes.hardware.dsox2022a import DSOX2022APowerMeter
from benes.hardware.power_meter import ArduinoPowerMeter
from benes.hardware.visa_resources import close_default_resource_managers
from benes.hardware.voltage_controller import BenesVoltageController
from benes.measurements.wdm_comb import WDMPlan, line_powers
from benes.gui.bench import BenchMixin
from benes.gui.calibration import (DETECT_OSA, DETECT_POWER_METER, METER_ARDUINO_HP, METER_HP,
                                   METER_VIA_JDSU, CalibrationMixin)
from benes.gui.dataset import DatasetMixin
from benes.gui.hardware import HardwareMixin
from benes.gui.heater_dynamics import HeaterDynamicsMixin
from benes.gui.mapping import MappingMixin
from benes.gui.routing import RoutingMixin
from benes.gui.spectra import SpectraMixin
from benes.gui.voltage_scan import VoltageScanMixin
from benes.gui.wdm import WDMMixin
from benes.paths import app_dir


class BenesApp(BenchMixin, RoutingMixin, HardwareMixin, HeaterDynamicsMixin, SpectraMixin, MappingMixin,
               VoltageScanMixin, CalibrationMixin, WDMMixin, DatasetMixin, tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Beneš • 6 × 6 route explorer")
        # Fit the initial window to the actual usable display.  Fixed 1180x880
        # geometry was taller than many laptop displays and hid lower controls.
        usable_width = max(760, self.winfo_screenwidth() - 80)
        usable_height = max(560, self.winfo_screenheight() - 120)
        self.geometry(f"{min(1180, usable_width)}x{min(880, usable_height)}")
        # Tabs scroll when the window is smaller than their content, so it may shrink further.
        self.minsize(480, 360)
        self.configure(bg=BG)
        self.network = BenesNetwork()
        self.controller = BenesVoltageController(tuple(self.network.switches))
        self._approved_unsafe_voltages = set()
        self._approved_over_safe = set()
        self.controller.unsafe_voltage_authorizer = self.confirm_unsafe_voltage
        self.controller.current_density_authorizer = self.confirm_over_safe_current
        self.power_meter = DSOX2022APowerMeter()
        self.arduino_monitor = ArduinoPowerMeter(app_dir() / "benes_arduino_monitor_config.json")
        # Unlike the VISA instruments, an OSA uses a connection per read.  This
        # remembers the latest successful readiness check or acquisition.
        self.osa_connected = False
        self._osa_continuous_pending = False
        self._osa_continuous_busy = False
        self.bnc_reference = None
        self._bnc_reference_busy = False
        self.osa_output_switch = OSAOutputSwitch()
        self.newport_controller = NewportLaserController()
        self.newport_window = None
        self.laser_bank = LaserBank(self.newport_controller)
        self.wdm_plan = WDMPlan()
        self.wdm_running = False
        self.wdm_stop_event = None
        self.dataset_batch_running = False
        self.dataset_batch_stop_event = None
        self.dataset_analysis_lock = threading.Lock()
        self.dataset_analysis_request = 0
        self.scan_settings = {}
        self.crosstalk_running = False
        self.hp_meter_busy = None
        self.hp_meter_session = None
        self.hp_meter_session_options = None
        self.hp_stream_stop = None
        self.crosstalk_data = {}
        self.crosstalk_data_source = None
        self.crosstalk_data_unit = None
        self.crosstalk_result_folder = None
        self.active_scan_kind = "Voltage scan"
        # Switches clicked to 0 V; they route as cross, the chip's unbiased state.
        self.zero_volt_switches = set()
        self.mzi_calibration_running = False
        self.calibration_stop_event = None
        self.source = None
        self.destination = None
        self.routes = []
        self.selected_route = 0
        self.permutation_route_states = ()
        self.permutation_preview_states = None
        self.selected_permutation_route = 0
        self.keep_permutation_var = tk.BooleanVar(value=False)
        self.all_paths = tk.BooleanVar(value=True)
        self.power_meter_output_var = tk.StringVar(value="None")
        self.osa_output_var = tk.StringVar(value="None")
        self.port_var = tk.StringVar(value=self.controller.settings["port"])
        self.baud_var = tk.StringVar(value=str(self.controller.settings["baud"]))
        self.voltage_vars = {
            name: tk.StringVar(value=f"{value:.2f}")
            for name, value in self.controller.settings["voltage"].items()
        }
        self.switch_voltage_entries = {}
        self.osa_host_var = tk.StringVar(value="192.168.0.200")
        self.osa_port_var = tk.StringVar(value="8002")
        self.osa_sweeps_var = tk.StringVar(value=str(self.wdm_plan.settings["osa_sweeps"]))
        # Filled by "Read from OSA"; the instrument keeps its own settings.
        self.osa_mode_var = tk.StringVar()
        self.osa_resolution_var = tk.StringVar()
        self.osa_sensitivity_var = tk.StringVar()
        self.osa_averaging_var = tk.StringVar()
        self.osa_start_nm_var = tk.StringVar()
        self.osa_end_nm_var = tk.StringVar()
        self.osa_settings_status_var = tk.StringVar(value="Read the OSA settings before changing them.")
        self.osa_plot_mode = tk.StringVar(value="Overlay")
        self.osa_axes = None
        self.osa_live_stop = None
        self.trace_count = 0
        self.osa_trace_records = []
        # Retain the traces so edited wavelength assignments can be sampled again.
        self.osa_sampled_output_cache = {}
        self._osa_output_route_serial = 0
        self.osa_switch_resource_var = tk.StringVar(value=self.osa_output_switch.settings["resource"])
        self.osa_switch_settle_var = tk.StringVar(value=str(self.osa_output_switch.settings["settle_s"]))
        channel_map = self.osa_output_switch.settings["channel_map"]
        self.osa_switch_channel_vars = {
            output: tk.StringVar(value="—" if channel_map[str(output)] is None else str(channel_map[str(output)]))
            for output in OUTPUTS
        }
        # Prevents the two linked OSA output pickers from re-triggering each other.
        self._syncing_osa_output = False
        selected_osa_output = self.osa_output_switch.settings["selected_output"]
        self.osa_switch_output_var = tk.StringVar(value="1" if selected_osa_output is None else str(selected_osa_output))
        self.osa_switch_status_var = tk.StringVar(value="OSA output switch not connected")
        self.scope_resource_var = tk.StringVar(value=self.power_meter.settings["resource"])
        self.scope_channel_var = tk.StringVar(value=str(self.power_meter.settings["channel"]))
        self.scope_duration_var = tk.StringVar(value=str(self.power_meter.settings["duration"]))
        self.scope_points_var = tk.StringVar(value=str(self.power_meter.settings["points"]))
        self.scope_scale_var = tk.StringVar(value=str(self.power_meter.settings["scale"]))
        self.scope_offset_var = tk.StringVar(value=str(self.power_meter.settings["offset"]))
        self.scope_unit_var = tk.StringVar(value=self.power_meter.settings["unit"])
        self.scope_ceiling_var = tk.StringVar(value=f"{self.power_meter.settings['ceiling']:g}")
        self.arduino_monitor_port_var = tk.StringVar(value=self.arduino_monitor.settings["port"])
        self.arduino_monitor_baud_var = tk.StringVar(value=str(self.arduino_monitor.settings["baud"]))
        self.arduino_monitor_duration_var = tk.StringVar(value=str(self.arduino_monitor.settings["duration"]))
        self.arduino_monitor_scale_var = tk.StringVar(value=str(self.arduino_monitor.settings["scale"]))
        self.arduino_monitor_offset_var = tk.StringVar(value=str(self.arduino_monitor.settings["offset"]))
        self.arduino_monitor_unit_var = tk.StringVar(value=self.arduino_monitor.settings["unit"])
        self.arduino_monitor_status_var = tk.StringVar(value="Arduino comparison not connected")
        self.power_reading_var = tk.StringVar(value="No DSO-X reading yet")
        self.route_arduino_var = tk.StringVar(value="PM: — dBm (connect DSO-X and HP)")
        try:
            hp_settings = json.loads((app_dir() / "benes_hp8152a_config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hp_settings = {}
        self.hp_meter_resource_var = tk.StringVar(value=hp_settings.get("resource", DEFAULT_RESOURCE))
        self.hp_meter_channel_var = tk.StringVar(value=hp_settings.get("channel", "A"))
        self.hp_meter_wavelength_var = tk.StringVar(value=str(hp_settings.get("wavelength_nm", 1550)))
        self.hp_meter_range_var = tk.StringVar(value=hp_settings.get("range", "Auto"))
        self.global_hp_autorange_var = tk.BooleanVar(value=self.hp_meter_range_var.get() == "Auto")
        self._global_hp_autorange_actual = self.global_hp_autorange_var.get()
        self.global_hp_range_var = tk.StringVar(value="HP range —")
        self.hp_stream_hz_var = tk.StringVar(value="5")
        # How MZI calibration and the crosstalk matrix read a probe (set in the MZI calibration tab).
        self.detection_method_var = tk.StringVar(value=DETECT_OSA)
        self.detection_meter_var = tk.StringVar(value=METER_HP)
        # A useful fixed-range window for the HP 8152A analog BNC as measured
        # in volts by the scope.  The ratio remains >10 for range selection.
        self.hp_bnc_low_adc_var = tk.StringVar(value="0.05")
        self.hp_bnc_high_adc_var = tk.StringVar(value="0.8")
        self.detection_position_var = tk.StringVar(value=METER_VIA_JDSU)
        self.laser_slot_vars = {port: tk.StringVar(value=str(slot))
                                for port, slot in self.laser_bank.settings["slots"].items()}
        self.laser_settle_var = tk.StringVar(value=f"{self.laser_bank.settings['settle_s']:g}")
        apply_theme(self)

        header = ttk.Frame(self, padding=(24, 14, 24, 6))
        header.pack(fill="x")
        ttk.Label(header, text="BENES LAB", foreground=ACCENT, font=("Segoe UI", 10, "bold")).pack(anchor="w")
        ttk.Label(header, text="6 × 6 photonic routing", font=("Segoe UI", 22, "bold")).pack(anchor="w")
        ttk.Label(header, text="Route · calibrate · measure", foreground="#9baec6").pack(anchor="w", pady=(2, 0))

        detector_strip = ttk.Frame(self, padding=(24, 0, 24, 6))
        detector_strip.pack(fill="x")
        ttk.Label(detector_strip, text="Measurement detector", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Radiobutton(detector_strip, text="OSA", value=DETECT_OSA,
                        variable=self.detection_method_var).pack(side="left", padx=(12, 4))
        ttk.Radiobutton(detector_strip, text="Power meter", value=DETECT_POWER_METER,
                        variable=self.detection_method_var).pack(side="left", padx=(8, 14))
        self.global_detector_status_var = tk.StringVar()
        self.global_detector_status = ttk.Label(detector_strip, textvariable=self.global_detector_status_var,
                                                foreground=OSA_COLOR)
        self.global_detector_status.pack(side="left")
        self.global_power_label = ttk.Label(detector_strip, textvariable=self.route_arduino_var,
                                            foreground=POWER_METER_COLOR, font=("Segoe UI", 11, "bold"))
        self.global_power_label.pack(side="right")
        self.global_hp_range_controls = ttk.Frame(detector_strip)
        self.global_hp_range_controls.pack(side="right", padx=(8, 12))
        ttk.Label(self.global_hp_range_controls, textvariable=self.global_hp_range_var,
                  foreground="#9baec6").pack(side="left", padx=(0, 5))
        self.global_hp_range_down_button = ttk.Button(
            self.global_hp_range_controls, text="-10 dB", width=7,
            command=lambda: self.change_header_hp_range(-1))
        self.global_hp_range_down_button.pack(side="left")
        self.global_hp_range_up_button = ttk.Button(
            self.global_hp_range_controls, text="+10 dB", width=7,
            command=lambda: self.change_header_hp_range(1))
        self.global_hp_range_up_button.pack(side="left", padx=(4, 0))
        self.global_hp_autorange_check = ttk.Checkbutton(
            self.global_hp_range_controls, text="Auto", variable=self.global_hp_autorange_var,
            command=self.toggle_header_hp_autorange)
        self.global_hp_autorange_check.pack(side="left", padx=(6, 0))
        self.detection_method_var.trace_add(
            "write", lambda *_: (self.refresh_global_detector_status(), self.request_idle_osa_continuous()))
        self.detection_meter_var.trace_add("write", lambda *_: self.refresh_global_detector_status())
        self.refresh_global_detector_status()

        self.osa_samples_strip = ttk.Frame(self, padding=(24, 0, 24, 6))
        ttk.Label(self.osa_samples_strip, text="OSA sampled power", font=("Segoe UI", 10, "bold")).pack(
            side="left")
        self.osa_samples_output_var = tk.StringVar(value="OSA: no output selected")
        ttk.Label(self.osa_samples_strip, textvariable=self.osa_samples_output_var,
                  foreground="#9baec6").pack(side="left", padx=(12, 16))
        self.osa_sample_labels = []
        for input_port, color in enumerate(WDM_COLORS, start=1):
            label = ttk.Label(self.osa_samples_strip, text=f"In {input_port}: — dBm", foreground=color,
                              font=("Segoe UI", 9, "bold"))
            label.pack(side="left", padx=(0, 12))
            self.osa_sample_labels.append(label)
        self.refresh_global_detector_status()
        self.refresh_osa_sampled_powers()

        self.activities = {}
        self.activity_text = tk.StringVar(value="Ready")
        activity_strip = ttk.Frame(self, padding=(24, 4, 24, 10))
        activity_strip.pack(fill="x")
        ttk.Label(activity_strip, textvariable=self.activity_text).pack(anchor="w")
        self.activity_bar = ttk.Progressbar(activity_strip, mode="determinate", maximum=1,
                                            style="Activity.Horizontal.TProgressbar")
        self.activity_bar.pack(fill="x", pady=(4, 0))

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        # Each tab fills the window when it fits and scrolls when the window is smaller.
        tabs = []
        for text in ("Routing", "Hardware", "MZI calibration", "Heater dynamics", "Dataset coverage"):
            scroller = ScrollableFrame(self.notebook, background=BG)
            self.notebook.add(scroller, text=text)
            tabs.append(scroller.inner)
        (self.route_tab, self.hardware_tab, self.calibration_tab, self.heater_dynamics_tab, self.dataset_tab) = tabs

        self.build_routing_tab()
        # The Newport panel is a page of the hardware tab, which sets ``newport_tab``.
        self.build_hardware_tab()
        self.newport_panel = NewportPanel(self.newport_tab, self.newport_controller,
                                          detach=self.detach_newport,
                                          on_change=lambda: self.draw())
        self.newport_panel.pack(fill="both", expand=True)
        self.build_heater_dynamics_tab()
        self.build_calibration_tab()
        self.build_dataset_tab()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()
        self.after(200, self.auto_connect_devices)
        self.after(100, self.restore_dataset_folder)
        self.after(1000, self.refresh_device_overview)

    @staticmethod
    def tab_page(tab):
        """The notebook page that holds a scrollable tab's content frame."""
        return tab.master.master

    def set_tab_state(self, tab, state):
        self.notebook.tab(self.tab_page(tab), state=state)

    def refresh_global_detector_status(self):
        """Show the selected detector and its readiness above every notebook page."""
        if self.detection_method_var.get() == DETECT_OSA:
            ready = self.osa_connected
            detail = "OSA connected" if ready else "OSA not connected"
            color = OSA_COLOR if ready else "#ff6b6b"
            self.global_power_label.pack_forget()
            if hasattr(self, "global_hp_range_controls"):
                self.global_hp_range_controls.pack_forget()
            if hasattr(self, "osa_samples_strip") and not self.osa_samples_strip.winfo_manager():
                self.osa_samples_strip.pack(fill="x")
        else:
            meter = self.detection_meter_var.get()
            needs_arduino = meter == METER_ARDUINO_HP
            ready = self.hp_meter_session is not None and (self.power_meter.connected if needs_arduino else True)
            reading_ready = (self.hp_meter_session is not None if not needs_arduino else
                             self.power_meter.connected and self.hp_meter_session is not None and
                             self.bnc_reference is not None)
            detail = ("Power meter connected" if ready else "Power meter not connected")
            if ready and not reading_ready:
                detail += " · set BNC dBm reference for the top reading"
            color = POWER_METER_COLOR if ready else "#ff6b6b"
            if not self.global_power_label.winfo_manager():
                self.global_power_label.pack(side="right")
            if hasattr(self, "global_hp_range_controls") and not self.global_hp_range_controls.winfo_manager():
                self.global_hp_range_controls.pack(side="right", padx=(8, 12), before=self.global_power_label)
            if hasattr(self, "osa_samples_strip"):
                self.osa_samples_strip.pack_forget()
        self.global_detector_status_var.set(detail)
        self.global_detector_status.configure(foreground=color)
        if hasattr(self, "refresh_header_hp_range_controls"):
            self.refresh_header_hp_range_controls()

    def record_osa_sampled_powers(self, wave, power, output):
        """Retain one acquired trace per physical output for the sampled-power header."""
        if output is None:
            return
        self.osa_sampled_output_cache[int(output)] = (list(wave), list(power))
        self.refresh_osa_sampled_powers()

    def refresh_osa_sampled_powers(self):
        """Render the cached line powers for the OSA output selected in Routing."""
        if not hasattr(self, "osa_sample_labels"):
            return
        try:
            output = int(self.osa_output_var.get())
        except (ValueError, TypeError):
            output = None
        wavelengths = {row: wavelength for row, wavelength, _ in self.wdm_routes()}
        values = {}
        if output is None:
            self.osa_samples_output_var.set("OSA: no output selected")
        else:
            # Traces already held by the spectrum view are also valid samples.
            if output not in self.osa_sampled_output_cache:
                record = next((item for item in reversed(getattr(self, "osa_trace_records", ()))
                               if item["output_port"] == output), None)
                if record is not None:
                    self.osa_sampled_output_cache[output] = (list(record["wave"]), list(record["power"]))
            trace = self.osa_sampled_output_cache.get(output)
            self.osa_samples_output_var.set(
                f"OSA output {output}" + ("" if trace is not None else ": awaiting trace"))
            if trace is not None:
                try:
                    half_window = float(self.wdm_plan.settings["half_window_nm"])
                    values = line_powers(*trace, wavelengths, half_window)
                except (KeyError, TypeError, ValueError):
                    pass
        for row, label in enumerate(self.osa_sample_labels):
            wavelength = wavelengths.get(row)
            value = values.get(row)
            if wavelength is None:
                text = f"In {row + 1}: no wavelength"
            elif value is None:
                text = f"In {row + 1}: — dBm"
            else:
                text = f"In {row + 1}: {value:.2f} dBm"
            label.configure(text=text)

    def begin_activity(self, key, label, total=None):
        """Show a running job in the fixed status strip; call from the Tk thread."""
        self.activities[key] = {"label": label, "detail": label, "done": 0,
                                "total": total, "time_left": None}
        self._render_activity()

    def update_activity(self, key, done=None, total=None, detail=None, time_left=None):
        if key not in self.activities:
            return
        activity = self.activities[key]
        if done is not None:
            activity["done"] = done
        if total is not None:
            activity["total"] = total
        if detail is not None:
            activity["detail"] = detail
        if time_left is not None:
            activity["time_left"] = time_left
        self._render_activity()

    def finish_activity(self, key, detail):
        self.activities.pop(key, None)
        if self.activities:
            self._render_activity()
        else:
            self.activity_bar.stop()
            self.activity_bar.configure(mode="determinate", maximum=1, value=1)
            self.activity_text.set(detail)
            if hasattr(self, "request_idle_osa_continuous"):
                self.request_idle_osa_continuous()

    def _render_activity(self):
        if not self.activities:
            return
        activity = next(reversed(self.activities.values()))
        total = activity["total"]
        if total is None:
            if str(self.activity_bar.cget("mode")) != "indeterminate":
                self.activity_bar.configure(mode="indeterminate")
                self.activity_bar.start(12)
        else:
            self.activity_bar.stop()
            self.activity_bar.configure(mode="determinate", maximum=max(1, total),
                                        value=min(activity["done"], total))
        detail = activity["detail"]
        if activity["time_left"] is not None:
            detail += f"  ·  Est. time left: {activity['time_left']}"
        self.activity_text.set(detail)

    def fit_dialog_to_screen(self, dialog, preferred_width=900, preferred_height=650):
        """Size a dialog within the current display, leaving OS chrome visible."""
        width = min(preferred_width, max(480, self.winfo_screenwidth() - 100))
        height = min(preferred_height, max(360, self.winfo_screenheight() - 140))
        dialog.geometry(f"{width}x{height}")
        dialog.minsize(min(480, width), min(360, height))

    def _ask_on_main_thread(self, title, message, icon=messagebox.QUESTION):
        """Ask a yes/no question, also from a scan worker thread."""
        accepted = [False]
        ready = threading.Event()

        def ask():
            try:
                accepted[0] = messagebox.askyesno(title, message, icon=icon, parent=self)
            finally:
                ready.set()

        if threading.current_thread() is threading.main_thread():
            ask()
        else:
            self.after(0, ask)
            ready.wait()
        return accepted[0]

    def close(self):
        if getattr(self, "toggle_test_running", False):
            messagebox.showinfo("Heater dynamics",
                                "Stop the heater dynamics measurement and wait for the heaters to be restored first.",
                                parent=self)
            return
        if self.osa_live_stop is not None:
            self.stop_osa_live()
            messagebox.showinfo("OSA recording", "Stopping after the current read. Close again when the CSV is complete.", parent=self)
            return
        if self.hp_meter_busy == "stream":
            self.stop_hp_stream()
            messagebox.showinfo("HP meter stream", "Stopping the HP meter stream. Close again when it has stopped.", parent=self)
            return
        if self.hp_meter_busy in ("test", "connect", "disconnect"):
            messagebox.showinfo("HP meter", "Wait for the HP meter operation to finish.", parent=self)
            return
        if self.newport_panel.busy:
            messagebox.showinfo("Newport operation", "Wait for the Newport command to finish.", parent=self)
            return
        if self.crosstalk_running:
            messagebox.showinfo("Scan in progress", "Wait for the crosstalk scan to finish and reset the switches to 0 V.", parent=self)
            return
        if self.wdm_running:
            messagebox.showinfo("WDM scan in progress", "Stop the WDM scan and wait for it to finish first.", parent=self)
            return
        if self.dataset_batch_running:
            messagebox.showinfo("Dataset batch in progress", "Stop the dataset batch and wait for it to finish first.", parent=self)
            return
        if self.mzi_calibration_running:
            messagebox.showinfo("Calibration in progress",
                                "Stop the MZI calibration and wait for every MZI to return to 0 V first.", parent=self)
            return
        if getattr(self, "_connecting_devices", False):
            messagebox.showinfo("Connecting devices", "Wait for the device connections to finish.", parent=self)
            return
        self.activity_text.set("Closing: turning the lasers off and releasing the instruments…")
        self.update_idletasks()
        errors = self.shutdown_instruments()
        if errors:
            messagebox.showwarning("Closing", "Some instruments did not shut down cleanly:\n\n"
                                   + "\n".join(f"• {error}" for error in errors)
                                   + "\n\nCheck them before leaving the bench.", parent=self)
        self.destroy()

    def shutdown_instruments(self):
        """Lasers off, then every instrument released; a failure never stops the steps after it."""
        errors = []
        if self.newport_controller.connected:
            try:
                errors += [f"Newport {error}: not confirmed off" for error in self.newport_controller.all_off()]
            except Exception as error:
                errors.append(f"Newport lasers could not be turned off: {error}")

        def disconnect_hp():
            session, self.hp_meter_session = self.hp_meter_session, None
            if session is not None:
                session.disconnect()

        def disconnect_arduino_monitor():
            stop = getattr(self, "arduino_live_stop", None)
            if stop is not None:
                stop.set()
            monitor = getattr(self, "arduino_monitor", None)
            if monitor is not None:
                monitor.disconnect()

        for label, disconnect in (("Voltage board", self.controller.disconnect),
                                  ("DSO-X 2022A", self.power_meter.disconnect),
                                  ("Arduino comparison", disconnect_arduino_monitor),
                                  ("HP 8152A", disconnect_hp),
                                  ("JDSU output switch", self.osa_output_switch.disconnect),
                                  ("Newport 9016", self.newport_controller.disconnect)):
            try:
                disconnect()
            except Exception as error:
                errors.append(f"{label} did not disconnect: {error}")
        errors += [f"VISA resource manager did not close: {error}"
                   for error in close_default_resource_managers()]
        return errors

    def detach_newport(self):
        if self.newport_panel.busy or self.newport_window is not None:
            return
        self.newport_panel.destroy()
        window = tk.Toplevel(self)
        window.title("Newport 9016 laser controller")
        window.geometry("980x760")
        window.minsize(620, 400)
        scroller = ScrollableFrame(window, background=BG)
        scroller.pack(fill="both", expand=True)
        self.newport_window = window
        self.newport_panel = NewportPanel(scroller.inner, self.newport_controller,
                                          attach=self.attach_newport,
                                          on_change=lambda: self.draw())
        self.newport_panel.pack(fill="both", expand=True)
        window.protocol("WM_DELETE_WINDOW", self.attach_newport)

    def attach_newport(self):
        if self.newport_panel.busy or self.newport_window is None:
            return
        self.newport_panel.destroy()
        self.newport_window.destroy()
        self.newport_window = None
        self.newport_panel = NewportPanel(self.newport_tab, self.newport_controller,
                                          detach=self.detach_newport,
                                          on_change=lambda: self.draw())
        self.newport_panel.pack(fill="both", expand=True)
