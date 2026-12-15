"""Hardware tab: voltage board, optical meters, JDSU switch and voltage prompts."""

from collections import deque
import csv
import math
import json
import socket
from queue import Empty, Full, Queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from benes.core.heater_setup import BREAK_CURRENT_DENSITY, SAFE_CURRENT_DENSITY
from benes.gui.theme import ACCENT, BG
from benes.hardware import osa
from benes.hardware.hp8152a import HP8152A, RANGES_DBM, validate_stream_rate
from benes.hardware.osa_output_switch import JDSU_CHANNELS, OUTPUTS, fiber_number
from benes.hardware.power_meter import RANGE_TRACKING_OFF
from benes.paths import app_dir


# (key, label) of every instrument tried by "Connect all", in connection order.
DEVICES = (("board", "Voltage board"), ("arduino", "DSO-X 2022A"),
           ("arduino_monitor", "Arduino comparison"), ("hp", "HP 8152A"),
           ("jdsu", "JDSU output switch"), ("newport", "Newport 9016"), ("osa", "OSA"))
DEVICE_OK_COLOR = "#53dfbb"
DEVICE_FAIL_COLOR = "#ff6b6b"


class HardwareMixin:
    """Mixed into ``BenesApp``; relies on the state it sets up."""

    def build_hardware_tab(self):
        """Device overview, then one page per instrument: voltage board, OSA/JDSU, meters and Newport lasers."""
        devices = ttk.LabelFrame(self.hardware_tab, text="Devices", padding=(18, 8))
        devices.pack(fill="x", padx=18, pady=(16, 0))
        self.device_status_labels = {}
        for row, (key, label) in enumerate(DEVICES):
            ttk.Label(devices, text=label, font=("Segoe UI", 10, "bold")).grid(row=row, column=0, sticky="w", pady=1)
            status = ttk.Label(devices, text="not tried yet", foreground="#9baec6")
            status.grid(row=row, column=1, sticky="w", padx=(14, 0), pady=1)
            self.device_status_labels[key] = status
        self.connect_all_button = ttk.Button(devices, text="Connect all", command=self.auto_connect_devices)
        self.connect_all_button.grid(row=0, column=2, rowspan=2, sticky="ne", padx=(24, 0))
        ttk.Label(devices, text="Tried at startup; a device that does not answer is skipped with a warning.",
                  foreground="#9baec6").grid(row=2, column=2, rowspan=3, sticky="nw", padx=(24, 0))
        devices.columnconfigure(1, weight=1)

        hardware_tabs = ttk.Notebook(self.hardware_tab)
        hardware_tabs.pack(fill="both", expand=True, padx=18, pady=16)
        voltage_page = ttk.Frame(hardware_tabs)
        osa_page = ttk.Frame(hardware_tabs)
        jdsu_page = ttk.Frame(hardware_tabs)
        meter_page = ttk.Frame(hardware_tabs)
        arduino_page = ttk.Frame(hardware_tabs)
        hp_page = ttk.Frame(hardware_tabs)
        self.newport_tab = ttk.Frame(hardware_tabs)
        scan_page = ttk.Frame(hardware_tabs)
        hardware_tabs.add(voltage_page, text="Voltage board")
        hardware_tabs.add(osa_page, text="OSA")
        hardware_tabs.add(jdsu_page, text="JDSU switch")
        hardware_tabs.add(meter_page, text="DSO-X 2022A")
        hardware_tabs.add(arduino_page, text="Arduino comparison")
        hardware_tabs.add(hp_page, text="HP 8152A meter")
        hardware_tabs.add(self.newport_tab, text="Newport lasers")
        hardware_tabs.add(scan_page, text="Voltage scan")

        hardware = ttk.LabelFrame(voltage_page, text="Voltage controller", padding=(18, 12))
        hardware.pack(fill="x")
        ttk.Label(hardware, text="Voltage board", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Label(hardware, text="Port").pack(side="left", padx=(14, 4))
        ttk.Entry(hardware, textvariable=self.port_var, width=9).pack(side="left")
        ttk.Label(hardware, text="Baud").pack(side="left", padx=(10, 4))
        ttk.Entry(hardware, textvariable=self.baud_var, width=8).pack(side="left")
        ttk.Button(hardware, text="Connect", command=self.connect_board).pack(side="left")
        ttk.Button(hardware, text="Disconnect", command=self.disconnect_board).pack(side="left", padx=6)
        ttk.Button(hardware, text="MZI ↔ pin mapping / calibration…", command=self.show_mapping).pack(side="left", padx=10)
        self.hardware_status = ttk.Label(hardware)
        self.hardware_status.pack(side="right")

        osa_controls = ttk.LabelFrame(osa_page, text="OSA spectrum analyser", padding=(18, 12))
        osa_controls.pack(fill="x")
        ttk.Label(osa_controls, text="OSA", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Label(osa_controls, text="Host").pack(side="left", padx=(28, 4))
        ttk.Entry(osa_controls, textvariable=self.osa_host_var, width=16).pack(side="left")
        ttk.Label(osa_controls, text="Port").pack(side="left", padx=(10, 4))
        ttk.Entry(osa_controls, textvariable=self.osa_port_var, width=6).pack(side="left")
        ttk.Label(osa_controls, text="Sweeps per reading").pack(side="left", padx=(10, 4))
        ttk.Entry(osa_controls, textvariable=self.osa_sweeps_var, width=4).pack(side="left")
        ttk.Label(osa_controls, text="Evaluate Configuration in Routing performs the routed OSA measurement.",
                  foreground="#9baec6").pack(side="left", padx=(18, 0))
        # Shared busy state for OSA routines; the duplicate manual trace action
        # is deliberately not displayed.
        self.osa_button = ttk.Button(osa_controls)

        acquisition = ttk.LabelFrame(osa_page, text="OSA acquisition settings", padding=(18, 12))
        acquisition.pack(fill="x", pady=(12, 0))
        for column, (label, variable, values) in enumerate((
                ("Acquisition", self.osa_mode_var, tuple(osa.MODES)),
                ("Resolution", self.osa_resolution_var, osa.RESOLUTIONS),
                ("High sensitivity", self.osa_sensitivity_var, osa.SENSITIVITIES),
                ("OSA averaging", self.osa_averaging_var, osa.AVERAGING))):
            ttk.Label(acquisition, text=label).grid(row=0, column=2 * column, sticky="w", padx=(0 if column == 0 else 14, 4))
            ttk.Combobox(acquisition, textvariable=variable, values=values, state="readonly", width=11).grid(
                row=0, column=2 * column + 1, sticky="w")
        ttk.Label(acquisition, text="Range [nm]").grid(row=1, column=0, sticky="w", pady=(10, 0))
        span = ttk.Frame(acquisition)
        span.grid(row=1, column=1, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Entry(span, textvariable=self.osa_start_nm_var, width=9).pack(side="left")
        ttk.Label(span, text="to").pack(side="left", padx=4)
        ttk.Entry(span, textvariable=self.osa_end_nm_var, width=9).pack(side="left")
        buttons = ttk.Frame(acquisition)
        buttons.grid(row=1, column=4, columnspan=4, sticky="e", pady=(10, 0))
        self.osa_settings_buttons = (
            ttk.Button(buttons, text="Read from OSA", command=self.read_osa_settings),
            ttk.Button(buttons, text="Apply to OSA", style="Accent.TButton", command=self.apply_osa_settings),
            ttk.Button(buttons, text="Time a reading", command=self.time_osa_reading))
        for button in self.osa_settings_buttons:
            button.pack(side="left", padx=(6, 0))
        ttk.Label(acquisition, text=("Single makes each reading start one sweep after the change and wait for it, "
                                     "instead of waiting out two continuous sweeps. A narrower range, lower "
                                     "sensitivity and no OSA averaging sweep faster; Time a reading measures it."),
                  foreground="#9baec6", wraplength=760).grid(row=2, column=0, columnspan=8, sticky="w", pady=(10, 0))
        ttk.Label(acquisition, textvariable=self.osa_settings_status_var, wraplength=760).grid(
            row=3, column=0, columnspan=8, sticky="w", pady=(6, 0))

        live_controls = ttk.LabelFrame(osa_page, text="Live OSA fluctuation recording", padding=(18, 10))
        live_controls.pack(fill="x", pady=(12, 0))
        self.osa_live_button = ttk.Button(live_controls, text="Record overlay…", command=self.start_osa_live)
        self.osa_live_button.pack(side="left")
        self.osa_live_stop_button = ttk.Button(live_controls, text="Stop", command=self.stop_osa_live, state="disabled")
        self.osa_live_stop_button.pack(side="left", padx=8)
        ttk.Label(live_controls, text="Saves every spectrum to CSV; the plot shows the latest 20 traces.",
                  foreground="#9baec6").pack(side="left", padx=8)

        osa_router = ttk.LabelFrame(jdsu_page, text="JDSU SC optical switch", padding=(18, 12))
        osa_router.pack(fill="x")
        ttk.Label(osa_router, text="Measurement routines select and verify the JDSU channel automatically.",
                  foreground="#9baec6").grid(
            row=0, column=0, columnspan=6, sticky="w")
        self.osa_port_read_button = ttk.Button(osa_router)
        self.osa_all_outputs_button = ttk.Button(osa_router)
        ttk.Button(osa_router, text="Selector setup…", command=self.show_osa_output_switch_setup).grid(
            row=1, column=0, sticky="w", pady=(10, 0))
        self.osa_switch_connect_button = ttk.Button(
            osa_router, text="Connect", command=self.connect_osa_output_switch)
        self.osa_switch_connect_button.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(10, 0))
        self.osa_switch_disconnect_button = ttk.Button(
            osa_router, text="Disconnect", command=self.disconnect_osa_output_switch, state="disabled")
        self.osa_switch_disconnect_button.grid(row=1, column=2, sticky="w", padx=(8, 0), pady=(10, 0))
        ttk.Label(osa_router, text="Manual JDSU port").grid(row=2, column=0, sticky="w", pady=(12, 0))
        self.osa_switch_manual_channel_box = ttk.Combobox(
            osa_router, textvariable=self.osa_switch_manual_channel_var,
            values=tuple(map(str, JDSU_CHANNELS)), state="disabled", width=6)
        self.osa_switch_manual_channel_box.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(12, 0))
        self.osa_switch_manual_select_button = ttk.Button(
            osa_router, text="Switch port", command=self.select_manual_jdsu_channel, state="disabled")
        self.osa_switch_manual_select_button.grid(row=2, column=2, sticky="w", padx=(8, 0), pady=(12, 0))
        self.osa_switch_manual_read_button = ttk.Button(
            osa_router, text="Read current", command=self.read_manual_jdsu_channel, state="disabled")
        self.osa_switch_manual_read_button.grid(row=2, column=3, sticky="w", padx=(8, 0), pady=(12, 0))
        ttk.Label(osa_router, text=("Direct control accepts all 16 physical ports; automatic scans still use "
                                    "the saved output mapping."), foreground="#9baec6", wraplength=650).grid(
            row=3, column=0, columnspan=6, sticky="w", pady=(5, 0))
        ttk.Label(osa_router, textvariable=self.osa_switch_status_var, wraplength=650).grid(
            row=4, column=0, columnspan=6, sticky="w", pady=(10, 0))

        scope = ttk.LabelFrame(meter_page, text="Agilent DSO-X 2022A detector input", padding=(18, 12))
        scope.pack(fill="x")
        ttk.Label(scope, text="VISA resource").grid(row=0, column=0, sticky="w")
        ttk.Entry(scope, textvariable=self.scope_resource_var, width=46).grid(
            row=0, column=1, columnspan=3, sticky="ew", padx=(4, 12))
        ttk.Label(scope, text="Channel").grid(row=0, column=4, sticky="w")
        ttk.Combobox(scope, textvariable=self.scope_channel_var, values=("1", "2"),
                     state="readonly", width=4).grid(row=0, column=5, sticky="w", padx=(4, 12))
        ttk.Button(scope, text="Connect", command=self.connect_power_meter).grid(row=0, column=6, sticky="w")
        ttk.Button(scope, text="Disconnect", command=self.disconnect_power_meter).grid(
            row=0, column=7, sticky="w", padx=6)
        ttk.Label(scope, text="Acquisition span [s, ≤500]").grid(row=1, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(scope, textvariable=self.scope_duration_var, width=9).grid(
            row=1, column=1, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(scope, text="Points [≤1M]").grid(row=1, column=2, sticky="w", pady=(10, 0))
        ttk.Entry(scope, textvariable=self.scope_points_var, width=9).grid(
            row=1, column=3, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(scope, text="Ceiling [V]").grid(row=1, column=4, sticky="w", pady=(10, 0))
        ttk.Entry(scope, textvariable=self.scope_ceiling_var, width=9).grid(
            row=1, column=5, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(scope, text="Reading = mean volts ×").grid(row=2, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(scope, textvariable=self.scope_scale_var, width=9).grid(
            row=2, column=1, sticky="w", padx=(4, 4), pady=(10, 0))
        ttk.Label(scope, text="+").grid(row=2, column=2, sticky="w", pady=(10, 0))
        ttk.Entry(scope, textvariable=self.scope_offset_var, width=9).grid(
            row=2, column=3, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(scope, text="Unit").grid(row=2, column=4, sticky="w", pady=(10, 0))
        ttk.Entry(scope, textvariable=self.scope_unit_var, width=14).grid(
            row=2, column=5, sticky="w", padx=(4, 12), pady=(10, 0))
        self.scope_live_button = ttk.Button(scope, text="Open live plotter…", command=self.open_scope_live_plotter)
        self.scope_live_button.grid(row=2, column=6, columnspan=2, sticky="w", pady=(10, 0))
        self.read_power_button = ttk.Button(scope)
        ttk.Label(scope, text=("The program digitizes the selected channel, downloads a binary waveform, "
                              "converts it using the scope preamble, and averages the samples. The live plotter "
                              "can also capture the configured span once and save that waveform to CSV."),
                  wraplength=760, foreground="#9baec6").grid(
            row=3, column=0, columnspan=8, sticky="w", pady=(12, 0))
        self.scope_live_window = None
        self.scope_live_stop = None
        self.scope_live_thread = None
        self.scope_live_poll_id = None
        self.scope_live_queue = Queue(maxsize=2)
        self.scope_live_figure = None

        arduino = ttk.LabelFrame(arduino_page, text="Arduino ADC comparison input", padding=(18, 12))
        arduino.pack(fill="x")
        ttk.Label(arduino, text="Serial port").grid(row=0, column=0, sticky="w")
        ttk.Entry(arduino, textvariable=self.arduino_monitor_port_var, width=12).grid(
            row=0, column=1, sticky="w", padx=(4, 12))
        ttk.Label(arduino, text="Baud").grid(row=0, column=2, sticky="w")
        ttk.Combobox(arduino, textvariable=self.arduino_monitor_baud_var,
                     values=("1000000", "2000000"), width=10).grid(
            row=0, column=3, sticky="w", padx=(4, 12))
        ttk.Button(arduino, text="Connect", command=self.connect_arduino_monitor).grid(
            row=0, column=4, sticky="w")
        ttk.Button(arduino, text="Disconnect", command=self.disconnect_arduino_monitor).grid(
            row=0, column=5, sticky="w", padx=6)
        ttk.Label(arduino, text="Capture span [s, ≤10]").grid(row=1, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_monitor_duration_var, width=10).grid(
            row=1, column=1, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(arduino, text="Display = raw ×").grid(row=1, column=2, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_monitor_scale_var, width=10).grid(
            row=1, column=3, sticky="w", padx=(4, 4), pady=(10, 0))
        ttk.Label(arduino, text="+").grid(row=1, column=4, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_monitor_offset_var, width=10).grid(
            row=1, column=5, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(arduino, text="Unit").grid(row=1, column=6, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_monitor_unit_var, width=12).grid(
            row=1, column=7, sticky="w", padx=(4, 12), pady=(10, 0))
        self.arduino_live_button = ttk.Button(
            arduino, text="Open live plotter…", command=self.open_arduino_live_plotter)
        self.arduino_live_button.grid(row=2, column=0, columnspan=2, sticky="w", pady=(12, 0))
        ttk.Label(arduino, textvariable=self.arduino_monitor_status_var).grid(
            row=2, column=2, columnspan=6, sticky="w", padx=(12, 0), pady=(12, 0))
        ttk.Label(
            arduino,
            text=("Raw is the 10-bit ADC code divided by 8 (0 to 127.875). To display volts, use "
                  "scale = measured Vref × 8 / 1023 and offset = 0. The DSO-X and Arduino windows "
                  "capture independently, so compare level and noise unless they share an external trigger."),
            wraplength=820, foreground="#9baec6",
        ).grid(row=3, column=0, columnspan=8, sticky="w", pady=(12, 0))
        self.arduino_live_window = None
        self.arduino_live_stop = None
        self.arduino_live_thread = None
        self.arduino_live_poll_id = None
        self.arduino_live_queue = Queue(maxsize=2)
        self.arduino_live_figure = None

        self.build_hp_meter_page(hp_page)
        self.build_voltage_scan_page(scan_page)

    def hp_meter_options(self):
        resource = self.hp_meter_resource_var.get().strip()
        channel = self.hp_meter_channel_var.get()
        range_text = self.hp_meter_range_var.get()
        try:
            wavelength = float(self.hp_meter_wavelength_var.get())
        except ValueError as error:
            raise ValueError("Enter the HP meter wavelength in nm") from error
        if not resource:
            raise ValueError("Enter the HP meter VISA resource, for example GPIB0::23::INSTR")
        if channel not in ("A", "B"):
            raise ValueError("Select HP meter channel A or B")
        if not math.isfinite(wavelength) or not 400 <= wavelength <= 1700:
            raise ValueError("HP meter wavelength must be between 400 and 1700 nm")
        if range_text != "Auto" and range_text not in tuple(map(str, RANGES_DBM)):
            raise ValueError("Select Auto or a fixed HP meter range from the list")
        options = {"resource": resource, "channel": channel,
                   "wavelength_nm": wavelength,
                   "range": range_text}
        (app_dir() / "benes_hp8152a_config.json").write_text(
            json.dumps(options, indent=2) + "\n", encoding="utf-8")
        return options

    @staticmethod
    def open_hp_meter(options):
        meter = HP8152A(options["resource"])
        try:
            meter.connect()
            HardwareMixin.configure_hp_meter(meter, options)
        except Exception:
            meter.disconnect()
            raise
        return meter

    @staticmethod
    def configure_hp_meter(meter, options):
        meter.configure(1 if options["channel"] == "A" else 2,
                        options["wavelength_nm"],
                        None if options["range"] == "Auto" else int(options["range"]))

    def acquire_hp_meter(self, options, *, configure=True):
        """Borrow the connected HP session, or open one for a single job."""
        session = self.hp_meter_session
        if session is not None:
            saved = self.hp_meter_session_options
            if options["resource"] != saved["resource"]:
                raise ValueError("Disconnect the HP 8152A before changing its GPIB resource")
            if not configure and options != saved:
                raise ValueError("Disconnect and reconnect the HP 8152A after changing its settings")
            if configure:
                self.configure_hp_meter(session, options)
            return session, lambda: self.configure_hp_meter(session, saved)
        if configure:
            meter = self.open_hp_meter(options)
        else:
            meter = HP8152A(options["resource"])
            try:
                meter.connect()
            except Exception:
                meter.disconnect()
                raise
        return meter, meter.disconnect

    def test_hp_meter(self):
        if self.crosstalk_running or self.hp_meter_busy:
            self.hp_stream_status_var.set("HP meter is in use; stop the stream or current check first.")
            return
        try:
            options = self.hp_meter_options()
        except (OSError, ValueError) as error:
            messagebox.showerror("HP meter settings", str(error), parent=self)
            return
        self.hp_meter_test_button.configure(state="disabled")
        self.hp_meter_busy = "test"
        self.refresh_hp_connection_buttons()
        self.begin_activity("hp_meter_test", "Checking HP meter GPIB read rate...")
        self.hp_stream_status_var.set("Checking 12 HP meter readings over GPIB...")

        def worker():
            meter = None
            release = None
            result, error = None, None
            try:
                meter, release = self.acquire_hp_meter(options)
                result = meter.sample_rate(12)
            except Exception as failure:
                error = str(failure)
            finally:
                if release is not None:
                    try:
                        release()
                    except Exception as restore_error:
                        error = error or f"Could not restore HP meter settings: {restore_error}"
            self.after(0, lambda result=result, error=error:
                       self.finish_hp_meter_test(result=result, error=error))

        threading.Thread(target=worker, daemon=True).start()

    def finish_hp_meter_test(self, result=None, error=None):
        self.hp_meter_busy = None
        self.refresh_hp_connection_buttons()
        self.hp_meter_test_button.configure(state="normal")
        if error:
            self.finish_activity("hp_meter_test", "HP meter check failed")
            self.hp_stream_status_var.set(f"HP meter check failed: {error}")
            messagebox.showerror("HP meter check failed", error, parent=self)
            return
        valid = result["valid_values_dbm"]
        detail = (f"HP meter: {result['rate_hz']:.1f} GPIB reads/s; "
                  f"{len(valid)}/{result['samples']} numeric readings")
        if valid:
            detail += f"; latest {valid[-1]:.2f} dBm"
        else:
            detail += ". Check optical input or range before scanning."
        self.hp_stream_status_var.set(detail)
        self.finish_activity("hp_meter_test", detail)

    def build_hp_meter_page(self, page):
        controls = ttk.LabelFrame(page, text="HP 8152A optical power meter", padding=(18, 12))
        controls.pack(fill="x")
        fields = (("GPIB resource", self.hp_meter_resource_var),
                  ("Channel", self.hp_meter_channel_var),
                  ("Wavelength [nm]", self.hp_meter_wavelength_var),
                  ("Range [dBm]", self.hp_meter_range_var),
                  ("Requested GPIB reads [Hz]", self.hp_stream_hz_var))
        for index, (label, variable) in enumerate(fields):
            ttk.Label(controls, text=label).grid(row=index // 3, column=2 * (index % 3),
                                                  sticky="w", padx=(0, 4), pady=4)
            if label == "Channel":
                field = ttk.Combobox(controls, textvariable=variable, values=("A", "B"),
                                     state="readonly", width=9)
            elif label == "Range [dBm]":
                field = ttk.Combobox(controls, textvariable=variable,
                                     values=("Auto",) + tuple(map(str, RANGES_DBM)),
                                     state="readonly", width=9)
            else:
                field = ttk.Entry(controls, textvariable=variable, width=19 if index == 0 else 10)
            field.grid(row=index // 3, column=2 * (index % 3) + 1, sticky="w", padx=(0, 12), pady=4)
        self.hp_stream_start_button = ttk.Button(controls, text="Start stream", command=self.start_hp_stream)
        self.hp_stream_start_button.grid(row=2, column=0, sticky="w", pady=(10, 0))
        self.hp_stream_stop_button = ttk.Button(controls, text="Stop", command=self.stop_hp_stream,
                                                state="disabled")
        self.hp_stream_stop_button.grid(row=2, column=1, sticky="w", pady=(10, 0))
        ttk.Button(controls, text="Apply read rate", command=self.apply_hp_stream_rate).grid(
            row=2, column=2, columnspan=2, sticky="w", pady=(10, 0))
        self.hp_connect_button = ttk.Button(controls, text="Connect", command=self.connect_hp_meter)
        self.hp_connect_button.grid(row=2, column=4, sticky="w", pady=(10, 0))
        self.hp_disconnect_button = ttk.Button(controls, text="Disconnect", command=self.disconnect_hp_meter,
                                               state="disabled")
        self.hp_disconnect_button.grid(row=2, column=5, sticky="w", pady=(10, 0))
        self.hp_range_test_button = ttk.Button(controls, text="Test -60 dBm range",
                                               command=self.test_hp_low_range)
        self.hp_range_test_button.grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Button(controls, text="Copy result", command=self.copy_hp_range_test_result).grid(
            row=3, column=2, sticky="w", pady=(10, 0))
        ttk.Label(controls, text="For a clear test, turn the lasers off first. The HP settings are restored.",
                  wraplength=440).grid(row=3, column=3, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Label(controls, text="Rate sets the requested GPIB read cadence. The meter's 2/8 Hz filter limits "
                  "optical response; the achieved read rate appears below.", wraplength=660).grid(
            row=4, column=0, columnspan=6, sticky="w", pady=(10, 0))
        self.hp_meter_test_button = ttk.Button(controls, text="Test reading and GPIB read rate",
                                                command=self.test_hp_meter)
        self.hp_meter_test_button.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(controls, text="12 triggered readings with the settings above; the HP filter is 8 Hz off, "
                  "2 Hz on, so the GPIB rate is not the optical bandwidth.", wraplength=440).grid(
            row=5, column=2, columnspan=4, sticky="w", pady=(10, 0))

        self.hp_connection_status_var = tk.StringVar(value="HP 8152A disconnected")
        ttk.Label(page, textvariable=self.hp_connection_status_var).pack(anchor="w", pady=(10, 0))
        self.hp_range_test_var = tk.StringVar(value="")
        ttk.Label(page, textvariable=self.hp_range_test_var, wraplength=800).pack(anchor="w", pady=(0, 4))
        self.hp_stream_status_var = tk.StringVar(value="Stopped. Set the meter input and start the stream.")
        ttk.Label(page, textvariable=self.hp_stream_status_var, wraplength=800).pack(anchor="w", pady=(10, 4))
        self.hp_stream_power_var = tk.StringVar(value="— dBm")
        ttk.Label(page, textvariable=self.hp_stream_power_var,
                  font=("Segoe UI", 16, "bold")).pack(anchor="w", pady=(0, 8))

        self.hp_stream_canvas = None
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
            from matplotlib.figure import Figure
        except ImportError:
            ttk.Label(page, text="Install matplotlib to show the live plot; readings remain in the table.").pack(
                anchor="w", pady=8)
        else:
            figure = Figure(figsize=(7, 3), dpi=100)
            self.hp_stream_axes = figure.add_subplot(111)
            self.hp_stream_axes.set(xlabel="Time since start [s]", ylabel="Optical power [dBm]")
            self.hp_stream_axes.grid(True)
            self.hp_stream_line, = self.hp_stream_axes.plot([], [], color=ACCENT, linewidth=1.2)
            self.hp_stream_canvas = FigureCanvasTkAgg(figure, master=page)
            self.hp_stream_canvas.get_tk_widget().pack(fill="both", expand=True)
        self.hp_stream_rows = ttk.Treeview(page, columns=("time", "power"), show="headings", height=6)
        self.hp_stream_rows.heading("time", text="Time [s]")
        self.hp_stream_rows.heading("power", text="Power [dBm]")
        self.hp_stream_rows.column("time", width=100, anchor="e", stretch=False)
        self.hp_stream_rows.column("power", width=140, anchor="e")
        self.hp_stream_rows.pack(fill="x", pady=(8, 0))
        self.hp_stream_points = deque(maxlen=2000)
        self.hp_stream_times = deque(maxlen=100)
        self.hp_stream_queue = Queue(maxsize=3000)
        self.hp_stream_count = 0
        self.hp_stream_rate_hz = 5.0
        self.hp_stream_poll_id = None

    def refresh_hp_connection_buttons(self):
        busy = self.hp_meter_busy is not None
        self.hp_connect_button.configure(state="disabled" if busy or self.hp_meter_session is not None else "normal")
        self.hp_disconnect_button.configure(state="normal" if not busy and self.hp_meter_session is not None
                                            else "disabled")
        self.refresh_header_hp_range_controls()

    def refresh_header_hp_range_controls(self):
        """Enable the compact range controls shown beside the global power readout."""
        if not hasattr(self, "global_hp_range_down_button"):
            return
        available = self.hp_meter_session is not None and self.hp_meter_busy is None
        state = "normal" if available else "disabled"
        self.global_hp_range_down_button.configure(state=state)
        self.global_hp_range_up_button.configure(state=state)
        self.global_hp_autorange_check.configure(state=state)
        if self.hp_meter_session is None:
            self.global_hp_range_var.set("HP range —")

    def show_header_hp_range(self, range_dbm):
        """Update active range text without changing the Auto/fixed setting."""
        if not hasattr(self, "global_hp_range_var") or range_dbm is None:
            return
        mode = "auto, " if self._global_hp_autorange_actual else ""
        self.global_hp_range_var.set(f"HP {mode}{int(range_dbm):+d} dBm")

    def change_header_hp_range(self, step):
        """Move the active HP range by one 10 dB step and leave it fixed."""
        if step not in (-1, 1):
            raise ValueError("Range step must be -1 or +1")
        if self.hp_meter_session is None:
            messagebox.showerror("HP range", "Connect the HP 8152A first.", parent=self)
            return
        if self.hp_meter_busy or self.measurement_busy():
            messagebox.showinfo("HP range", "Wait for the current measurement or HP operation to finish.", parent=self)
            return
        meter = self.hp_meter_session
        options = self.hp_meter_session_options
        channel = 1 if options["channel"] == "A" else 2
        self.hp_meter_busy = "range control"
        self.refresh_hp_connection_buttons()
        self.global_hp_range_var.set("HP range changing…")

        def worker():
            try:
                current = meter.read_range_dbm(channel)
                target_index = RANGES_DBM.index(current) + step
                if not 0 <= target_index < len(RANGES_DBM):
                    raise ValueError(f"HP range is already at {current:+d} dBm")
                target = RANGES_DBM[target_index]
                meter.set_fixed_analog_range(channel, target)
                actual = meter.read_range_dbm(channel)
                error = None
            except Exception as failure:
                actual, error = None, str(failure)
            self.after(0, self.finish_header_hp_range_action, actual, False, error)

        threading.Thread(target=worker, daemon=True).start()

    def toggle_header_hp_autorange(self):
        """Apply the header Auto checkbox, holding the active range when switched off."""
        desired = bool(self.global_hp_autorange_var.get())
        if self.hp_meter_session is None or self.hp_meter_busy or self.measurement_busy():
            self.global_hp_autorange_var.set(self._global_hp_autorange_actual)
            messagebox.showinfo("HP autorange", "Connect the meter and wait for the current measurement to finish.",
                                parent=self)
            return
        meter = self.hp_meter_session
        options = self.hp_meter_session_options
        channel = 1 if options["channel"] == "A" else 2
        self.hp_meter_busy = "range control"
        self.refresh_hp_connection_buttons()
        self.global_hp_range_var.set("HP autorange changing…")

        def worker():
            try:
                actual = meter.set_autorange(channel, desired)
                error = None
            except Exception as failure:
                actual, error = None, str(failure)
            self.after(0, self.finish_header_hp_range_action, actual, desired, error)

        threading.Thread(target=worker, daemon=True).start()

    def finish_header_hp_range_action(self, range_dbm, autorange, error):
        self.hp_meter_busy = None
        if error is None:
            self._global_hp_autorange_actual = bool(autorange)
            self.global_hp_autorange_var.set(bool(autorange))
            setting = "Auto" if autorange else str(int(range_dbm))
            self.hp_meter_range_var.set(setting)
            self.hp_meter_session_options = {**self.hp_meter_session_options, "range": setting}
            try:
                self.hp_meter_options()  # persist the header choice with the rest of the HP settings
            except (OSError, ValueError) as save_error:
                error = f"Range changed, but its setting was not saved: {save_error}"
            self.show_header_hp_range(range_dbm)
        else:
            self.global_hp_autorange_var.set(self._global_hp_autorange_actual)
            self.global_hp_range_var.set("HP range error")
        self.refresh_hp_connection_buttons()
        if error:
            messagebox.showerror("HP range", error, parent=self)

    def connect_hp_meter(self):
        if self.hp_meter_busy or self.hp_meter_session is not None:
            return
        try:
            options = self.hp_meter_options()
        except (OSError, ValueError) as error:
            messagebox.showerror("HP meter settings", str(error), parent=self)
            return
        self.hp_meter_busy = "connect"
        self.refresh_hp_connection_buttons()
        self.hp_connection_status_var.set(f"Connecting HP 8152A on {options['resource']}...")

        def worker():
            try:
                meter = self.open_hp_meter(options)
            except Exception as error:
                self.after(0, lambda message=str(error): self.finish_hp_connect(None, None, message))
            else:
                self.after(0, lambda: self.finish_hp_connect(meter, options, None))

        threading.Thread(target=worker, daemon=True).start()

    def finish_hp_connect(self, meter, options, error):
        self.hp_meter_busy = None
        self.hp_meter_session = meter
        self.hp_meter_session_options = options
        self.bnc_reference = None
        self.refresh_hp_connection_buttons()
        if error:
            self.hp_connection_status_var.set(f"HP 8152A connection failed: {error}")
            messagebox.showerror("HP 8152A connection failed", error, parent=self)
        else:
            self._global_hp_autorange_actual = options["range"] == "Auto"
            self.global_hp_autorange_var.set(self._global_hp_autorange_actual)
            if options["range"] != "Auto":
                self.show_header_hp_range(int(options["range"]))
            self.hp_connection_status_var.set(f"HP 8152A connected on {options['resource']}")
        self.refresh_global_detector_status()

    def disconnect_hp_meter(self):
        if self.hp_meter_busy or self.hp_meter_session is None:
            return
        meter = self.hp_meter_session
        self.hp_meter_busy = "disconnect"
        self.refresh_hp_connection_buttons()
        self.hp_connection_status_var.set("Disconnecting HP 8152A...")

        def worker():
            try:
                meter.disconnect()
            except Exception as error:
                message = str(error)
            else:
                message = None
            self.after(0, lambda: self.finish_hp_disconnect(message))

        threading.Thread(target=worker, daemon=True).start()

    def finish_hp_disconnect(self, error):
        self.hp_meter_session = None
        self.hp_meter_session_options = None
        self.bnc_reference = None
        self.hp_meter_busy = None
        self._global_hp_autorange_actual = False
        self.global_hp_autorange_var.set(False)
        self.refresh_hp_connection_buttons()
        self.hp_connection_status_var.set("HP 8152A disconnected" if error is None else
                                          f"HP 8152A disconnect failed: {error}")
        if error:
            messagebox.showerror("HP 8152A disconnect failed", error, parent=self)
        self.refresh_global_detector_status()

    def test_hp_low_range(self):
        """Diagnose the HP fixed range remotely with the selected meter channel."""
        if self.hp_meter_busy or self.measurement_busy():
            self.hp_range_test_var.set("Wait for the current HP measurement or scan to finish.")
            return
        try:
            options = self.hp_meter_session_options if self.hp_meter_session is not None else self.hp_meter_options()
            channel = 1 if options["channel"] == "A" else 2
        except (OSError, ValueError) as error:
            messagebox.showerror("HP range test", str(error), parent=self)
            return
        self.hp_meter_busy = "range_test"
        self.refresh_hp_connection_buttons()
        self.hp_range_test_button.configure(state="disabled")
        self.hp_range_test_var.set("Testing -60 dBm over GPIB and recording the HP readback...")
        self.begin_activity("hp_range_test", "Testing the HP -60 dBm range...")

        def worker():
            meter = release = result = error = None
            try:
                if self.hp_meter_session is not None:
                    meter = self.hp_meter_session
                else:
                    meter, release = self.acquire_hp_meter(options, configure=False)
                result = meter.diagnose_fixed_range(channel, -60)
            except Exception as failure:
                error = str(failure)
            finally:
                if release is not None:
                    try:
                        release()
                    except Exception as failure:
                        error = error or f"Could not restore HP settings: {failure}"
            self.after(0, lambda: self.finish_hp_low_range_test(result, error))

        threading.Thread(target=worker, daemon=True).start()

    def finish_hp_low_range_test(self, result, error):
        self.hp_meter_busy = None
        self.refresh_hp_connection_buttons()
        self.hp_range_test_button.configure(state="normal")
        self.finish_activity("hp_range_test", "HP range test complete" if error is None else "HP range test failed")
        if error is not None:
            self.hp_range_test_var.set(f"HP range test failed: {error}")
            return
        accepted = result["actual_dbm"] == result["requested_dbm"]
        steps = ", ".join(f"{step['requested_dbm']} -> {step['actual_dbm']} "
                          f"(ERR {step['error']})" for step in result["steps"])
        self.hp_range_test_var.set(
            f"Head: {result['head_id']}; selected CH{result['selected_before']}; "
            f"range {result['range_before_dbm']} -> requested {result['requested_dbm']} -> "
            f"reported {result['actual_dbm']} dBm ({'accepted' if accepted else 'refused'}). "
            f"Separate steps: {steps}. "
            f"Auto: {result['autorange_before']} -> {result['autorange_after']}; "
            f"HP error: {result['error_before']} -> {result['error_after']}. Previous settings restored.")

    def copy_hp_range_test_result(self):
        self.clipboard_clear()
        self.clipboard_append(self.hp_range_test_var.get())

    def apply_hp_stream_rate(self):
        try:
            rate = validate_stream_rate(self.hp_stream_hz_var.get())
        except ValueError as error:
            messagebox.showerror("HP meter read rate", str(error), parent=self)
            return False
        self.hp_stream_rate_hz = rate
        if self.hp_meter_busy == "stream":
            self.hp_stream_status_var.set(f"Requested {rate:g} GPIB reads/s; measuring achieved rate...")
        return True

    def start_hp_stream(self):
        if self.hp_meter_busy or self.crosstalk_running:
            messagebox.showerror("HP meter busy", "Wait for the HP meter test or scan to finish.", parent=self)
            return
        if not self.apply_hp_stream_rate():
            return
        try:
            options = self.hp_meter_options()
        except (OSError, ValueError) as error:
            messagebox.showerror("HP meter settings", str(error), parent=self)
            return
        self.hp_stream_points.clear()
        self.hp_stream_times.clear()
        self.hp_stream_count = 0
        self.hp_stream_queue = Queue(maxsize=3000)
        for row in self.hp_stream_rows.get_children():
            self.hp_stream_rows.delete(row)
        if self.hp_stream_canvas is not None:
            self.hp_stream_line.set_data([], [])
            self.hp_stream_canvas.draw_idle()
        self.hp_stream_power_var.set("— dBm")
        self.hp_stream_stop = threading.Event()
        self.hp_meter_busy = "stream"
        self.refresh_hp_connection_buttons()
        self.hp_stream_start_button.configure(state="disabled")
        self.hp_stream_stop_button.configure(state="normal")
        self.hp_stream_status_var.set(f"Connecting to {options['resource']}...")
        self.begin_activity("hp_stream", "HP meter: connecting...")
        threading.Thread(target=self._hp_stream_worker, args=(options, self.hp_stream_stop), daemon=True).start()
        self.hp_stream_poll_id = self.after(100, self._poll_hp_stream)

    def _hp_stream_worker(self, options, stop):
        meter = None
        release = None
        error = None
        try:
            meter, release = self.acquire_hp_meter(options)
            started = time.monotonic()
            next_due = started
            while not stop.is_set():
                if stop.wait(max(0, next_due - time.monotonic())):
                    break
                power = meter.read_dbm_or_none()
                measured_at = time.monotonic()
                try:
                    self.hp_stream_queue.put_nowait((measured_at - started, power))
                except Full:
                    pass
                next_due = max(next_due + 1 / self.hp_stream_rate_hz, measured_at)
        except Exception as failure:
            error = str(failure)
        finally:
            if release is not None:
                try:
                    release()
                except Exception as restore_error:
                    error = error or f"Could not restore HP meter settings: {restore_error}"
        self.after(0, lambda message=error: self.finish_hp_stream(message))

    def stop_hp_stream(self):
        if self.hp_meter_busy == "stream" and self.hp_stream_stop is not None:
            self.hp_stream_stop.set()
            self.hp_stream_stop_button.configure(state="disabled")
            self.hp_stream_status_var.set("Stopping HP meter stream and restoring settings...")

    def _poll_hp_stream(self, schedule=True):
        self.hp_stream_poll_id = None
        changed = False
        while True:
            try:
                elapsed, power = self.hp_stream_queue.get_nowait()
            except Empty:
                break
            self.hp_stream_count += 1
            self.hp_stream_times.append(elapsed)
            self.hp_stream_points.append((elapsed, float("nan") if power is None else power))
            self.hp_stream_power_var.set("Out of range" if power is None else f"{power:.3f} dBm")
            self.hp_stream_rows.insert("", 0, values=(f"{elapsed:.3f}",
                                                      "Out of range" if power is None else f"{power:.4f}"))
            changed = True
        if changed:
            children = self.hp_stream_rows.get_children()
            for row in children[200:]:
                self.hp_stream_rows.delete(row)
            xs, ys = zip(*self.hp_stream_points)
            if self.hp_stream_canvas is not None:
                self.hp_stream_line.set_data(xs, ys)
                if any(math.isfinite(value) for value in ys):
                    self.hp_stream_axes.relim()
                    self.hp_stream_axes.autoscale_view()
                self.hp_stream_axes.set_xlim(max(0, xs[-1] - 30), max(30, xs[-1]))
                self.hp_stream_canvas.draw_idle()
            actual = ((len(self.hp_stream_times) - 1) /
                      (self.hp_stream_times[-1] - self.hp_stream_times[0])
                      if len(self.hp_stream_times) > 1 and
                      self.hp_stream_times[-1] > self.hp_stream_times[0] else 0)
            detail = (f"{self.hp_stream_count} reads; requested {self.hp_stream_rate_hz:g} Hz; "
                      f"achieved {actual:.1f} GPIB reads/s")
            self.hp_stream_status_var.set(detail)
            self.update_activity("hp_stream", detail=f"HP meter stream: {detail}")
        if schedule and self.hp_meter_busy == "stream":
            self.hp_stream_poll_id = self.after(100, self._poll_hp_stream)

    def finish_hp_stream(self, error=None):
        if self.hp_stream_poll_id is not None:
            self.after_cancel(self.hp_stream_poll_id)
            self.hp_stream_poll_id = None
        self._poll_hp_stream(schedule=False)
        self.hp_meter_busy = None
        self.refresh_hp_connection_buttons()
        self.hp_stream_stop = None
        self.hp_stream_start_button.configure(state="normal")
        self.hp_stream_stop_button.configure(state="disabled")
        detail = f"HP meter stream stopped after {self.hp_stream_count} readings"
        if error:
            detail += f": {error}"
        self.hp_stream_status_var.set(detail)
        self.finish_activity("hp_stream", detail)
        if error:
            messagebox.showerror("HP meter stream failed", error, parent=self)


    def confirm_unsafe_voltage(self, name, voltage):
        if voltage in self._approved_unsafe_voltages:
            return True
        accepted = self._ask_on_main_thread(
            "Voltage outside 0–5 V",
            f"{name} is about to receive {voltage:g} V.\n\n"
            "Disconnect the DSO-X probe (the former Arduino sampler input) from the voltage-board signal "
            "and check the heater overcurrent limit before continuing.\n\n"
            "Apply this voltage?",
        )
        if accepted:
            self._approved_unsafe_voltages.add(voltage)
        return accepted

    def confirm_over_safe_current(self, name, voltage, safe):
        """Warn before a heater exceeds the safe current density."""
        if (name, voltage) in self._approved_over_safe:
            return True
        broken = self.controller.voltage_limits(name)[1]
        accepted = self._ask_on_main_thread(
            "Heater current above the safe limit",
            f"{name} is about to receive {voltage:g} V, above its {SAFE_CURRENT_DENSITY:g} mA/µm² "
            f"safe current density ({safe:.2f} V).\n\n"
            f"The hard limit is {broken:.2f} V ({BREAK_CURRENT_DENSITY:g} mA/µm²).\n\n"
            "Apply this voltage?",
            icon=messagebox.WARNING,
        )
        if accepted:
            self._approved_over_safe.add((name, voltage))
        return accepted

    def confirm_voltage_sweep(self, voltages, parent=None, names=()):
        """Check a planned sweep against heater limits and the 0–5 V range up front."""
        # The break limit is never overridable, so refuse the whole sweep before it starts.
        for name in names:
            for voltage in voltages:
                self.controller.check_current_density(name, voltage)
        over_safe = {(name, voltage) for name in names for voltage in voltages
                     if self.controller.check_current_density(name, voltage) is not None
                     and (name, voltage) not in self._approved_over_safe}
        if over_safe:
            lines = "\n".join(
                f"{name}: safe up to {self.controller.voltage_limits(name)[0]:.2f} V, "
                f"scan reaches {max(abs(v) for n, v in over_safe if n == name):g} V"
                for name in sorted({name for name, _ in over_safe}))
            if not messagebox.askyesno(
                "Heater current above the safe limit",
                f"This sweep exceeds the {SAFE_CURRENT_DENSITY:g} mA/µm² safe current density:\n\n"
                f"{lines}\n\nApprove these voltages?",
                icon=messagebox.WARNING, parent=parent or self,
            ):
                raise ValueError("Voltages above the safe current density were not confirmed")
            self._approved_over_safe.update(over_safe)
        unsafe = {voltage for voltage in voltages
                  if not 0 <= voltage <= 5 and voltage not in self._approved_unsafe_voltages}
        if not unsafe:
            return
        if not messagebox.askyesno(
            "Voltage sweep outside 0–5 V",
            f"This scan will apply voltages from {min(voltages):g} to {max(voltages):g} V.\n\n"
            "Disconnect the DSO-X probe (the former Arduino sampler input) from the voltage-board signal "
            "and check the heater overcurrent limit before continuing.\n\n"
            "Approve these scan voltages?",
            parent=parent or self,
        ):
            raise ValueError("Voltage sweep was not confirmed")
        self._approved_unsafe_voltages.update(unsafe)

    def connect_board(self):
        try:
            self.controller.configure_connection(self.port_var.get(), self.baud_var.get())
            self.controller.connect()
            self.controller.apply_calibrated_states(self.network.states)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Board connection failed", str(error), parent=self)
            return
        self.zero_volt_switches.clear()
        self.show_calibrated_voltages()
        self.update_hardware_status(f"Connected: {self.controller.settings['port']}")

    def disconnect_board(self):
        self.controller.disconnect()
        self.update_hardware_status("Disconnected")

    def connect_power_meter(self):
        try:
            if self.power_meter.connected:
                raise RuntimeError("Disconnect the DSO-X before changing its connection settings")
            self.power_meter.configure(
                self.scope_resource_var.get(), self.scope_channel_var.get(), self.scope_duration_var.get(),
                self.scope_points_var.get(), self.scope_scale_var.get(), self.scope_offset_var.get(),
                self.scope_unit_var.get(), self.scope_ceiling_var.get(),
            )
            self.power_meter.connect()
            self.bnc_reference = None
            self._approved_unsafe_voltages.clear()
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("DSO-X connection failed", str(error), parent=self)
            return
        self.power_reading_var.set(f"DSO-X connected on channel {self.power_meter.settings['channel']}")
        self.refresh_global_detector_status()

    def disconnect_power_meter(self):
        if self.scope_live_window is not None:
            self.close_scope_live_plotter()
        elif self.scope_live_stop is not None:
            self.scope_live_stop.set()
        self.power_meter.disconnect()
        self.bnc_reference = None
        self._approved_unsafe_voltages.clear()
        self.power_reading_var.set("DSO-X disconnected")
        self.refresh_global_detector_status()

    def configure_arduino_monitor_sampling(self):
        duration = float(self.arduino_monitor_duration_var.get())
        if not math.isfinite(duration) or not 0 < duration <= 10:
            raise ValueError("Arduino capture span must be greater than 0 and at most 10 seconds")
        self.arduino_monitor.configure_sampling(
            duration, self.arduino_monitor_scale_var.get(), self.arduino_monitor_offset_var.get(),
            self.arduino_monitor_unit_var.get())

    def connect_arduino_monitor(self):
        try:
            if self.arduino_monitor.connected:
                raise RuntimeError("Disconnect the Arduino before changing its serial settings")
            duration = float(self.arduino_monitor_duration_var.get())
            if not math.isfinite(duration) or not 0 < duration <= 10:
                raise ValueError("Arduino capture span must be greater than 0 and at most 10 seconds")
            self.arduino_monitor.configure(
                self.arduino_monitor_port_var.get(), self.arduino_monitor_baud_var.get(), duration,
                self.arduino_monitor_scale_var.get(), self.arduino_monitor_offset_var.get(),
                self.arduino_monitor_unit_var.get(), "raw", 128, 0, RANGE_TRACKING_OFF)
            self.arduino_monitor.connect()
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Arduino connection failed", str(error), parent=self)
            return
        self.arduino_monitor_status_var.set(
            f"Connected: {self.arduino_monitor.settings['port']} at "
            f"{self.arduino_monitor.settings['baud']} baud")

    def disconnect_arduino_monitor(self):
        if self.arduino_live_window is not None:
            self.close_arduino_live_plotter()
        elif self.arduino_live_stop is not None:
            self.arduino_live_stop.set()
        self.arduino_monitor.disconnect()
        self.arduino_monitor_status_var.set("Arduino comparison disconnected")

    def open_scope_live_plotter(self):
        """Open one live waveform window and begin acquiring immediately."""
        if self.scope_live_window is not None:
            try:
                self.scope_live_window.deiconify()
                self.scope_live_window.lift()
                self.scope_live_window.focus_force()
                return
            except tk.TclError:
                self.scope_live_window = None
        if self.scope_live_thread is not None:
            if self.scope_live_thread.is_alive():
                messagebox.showinfo("DSO-X live plot", "The previous acquisition is still stopping.", parent=self)
                return
            self.scope_live_thread = None
            self.scope_live_stop = None
            self.scope_live_mode = None
        if not self.power_meter.connected:
            messagebox.showerror("DSO-X live plot", "Connect the DSO-X 2022A first.", parent=self)
            return
        if self.measurement_busy():
            messagebox.showerror("DSO-X live plot", "Wait for the current measurement to finish.", parent=self)
            return
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
            from matplotlib.figure import Figure
        except ImportError as error:
            messagebox.showerror("DSO-X live plot", f"Matplotlib is required: {error}", parent=self)
            return

        window = tk.Toplevel(self)
        window.title("DSO-X 2022A · live waveform")
        window.geometry("900x600")
        window.minsize(600, 400)
        self.scope_live_window = window
        controls = ttk.Frame(window, padding=(10, 8))
        controls.pack(fill="x")
        self.scope_live_status_var = tk.StringVar(value="Starting acquisition…")
        ttk.Label(controls, textvariable=self.scope_live_status_var).pack(side="left", fill="x", expand=True)
        self.scope_live_autoscale_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(controls, text="Autoscale Y", variable=self.scope_live_autoscale_var).pack(
            side="left", padx=8)
        self.scope_live_once_button = ttk.Button(controls, text="Capture once",
                                                 command=self.capture_scope_waveform_once)
        self.scope_live_once_button.pack(side="left", padx=(0, 6))
        self.scope_live_save_button = ttk.Button(controls, text="Save CSV…",
                                                 command=self.save_scope_live_waveform, state="disabled")
        self.scope_live_save_button.pack(side="left", padx=(0, 6))
        self.scope_live_start_button = ttk.Button(controls, text="Start", command=self.start_scope_live_plotter)
        self.scope_live_start_button.pack(side="left", padx=(0, 6))
        self.scope_live_stop_button = ttk.Button(controls, text="Stop", command=self.stop_scope_live_plotter)
        self.scope_live_stop_button.pack(side="left")

        figure = Figure(figsize=(8, 4.8), dpi=100)
        self.scope_live_figure = figure
        self.scope_live_axes = figure.add_subplot(111)
        self.scope_live_axes.set(xlabel="Time [s]", ylabel="Voltage [V]")
        self.scope_live_axes.grid(True, alpha=0.3)
        self.scope_live_line, = self.scope_live_axes.plot([], [], color=ACCENT, linewidth=1.2,
                                                         label="Waveform")
        self.scope_live_mean_line = self.scope_live_axes.axhline(0, color="#ffb86b", linewidth=1,
                                                                linestyle="--", label="Mean")
        self.scope_live_axes.legend(loc="upper right")
        self.scope_live_canvas = FigureCanvasTkAgg(figure, master=window)
        self.scope_live_canvas.get_tk_widget().pack(fill="both", expand=True)
        NavigationToolbar2Tk(self.scope_live_canvas, window).update()
        self.scope_live_last_arrival = None
        self.scope_live_last_waveform = None
        self.scope_live_mode = None
        window.protocol("WM_DELETE_WINDOW", self.close_scope_live_plotter)
        self.start_scope_live_plotter()

    def start_scope_live_plotter(self):
        window = self.scope_live_window
        if window is None or not self.power_meter.connected:
            return
        if self.scope_live_thread is not None and self.scope_live_thread.is_alive():
            return
        if self.measurement_busy():
            messagebox.showerror("DSO-X live plot", "Wait for the current measurement to finish.", parent=window)
            return
        try:
            self.power_meter.configure_acquisition(self.scope_duration_var.get(), self.scope_points_var.get())
        except (OSError, ValueError) as error:
            messagebox.showerror("DSO-X acquisition", str(error), parent=window)
            return
        self.scope_live_queue = Queue(maxsize=2)
        self.scope_live_stop = threading.Event()
        self.scope_live_mode = "live"
        self.scope_live_start_button.configure(state="disabled")
        self.scope_live_once_button.configure(state="disabled")
        self.scope_live_stop_button.configure(state="normal")
        self.scope_live_status_var.set("Acquiring waveform…")
        self.begin_activity("scope_live", "DSO-X live waveform")
        self.scope_live_thread = threading.Thread(
            target=self._scope_live_worker, args=(self.scope_live_stop, self.scope_live_queue, False), daemon=True)
        self.scope_live_thread.start()
        if self.scope_live_poll_id is None:
            self.scope_live_poll_id = self.after(50, self._poll_scope_live_plotter)

    def capture_scope_waveform_once(self):
        """Acquire the configured span once; no repeated trigger loop."""
        if self.scope_live_window is None or not self.power_meter.connected:
            return
        if self.scope_live_thread is not None and self.scope_live_thread.is_alive():
            messagebox.showinfo("DSO-X one-shot capture", "Stop the live acquisition first.",
                                parent=self.scope_live_window)
            return
        if self.measurement_busy():
            messagebox.showerror("DSO-X one-shot capture", "Wait for the current measurement to finish.",
                                 parent=self.scope_live_window)
            return
        try:
            self.power_meter.configure_acquisition(self.scope_duration_var.get(), self.scope_points_var.get())
        except (OSError, ValueError) as error:
            messagebox.showerror("DSO-X acquisition", str(error), parent=self.scope_live_window)
            return
        self.scope_live_queue = Queue(maxsize=2)
        self.scope_live_stop = threading.Event()
        self.scope_live_mode = "once"
        self.scope_live_start_button.configure(state="disabled")
        self.scope_live_once_button.configure(state="disabled")
        self.scope_live_stop_button.configure(state="normal")
        duration = self.power_meter.settings["duration"]
        self.scope_live_status_var.set(f"Capturing one {duration:g} s waveform…")
        self.begin_activity("scope_live", "DSO-X one-shot waveform")
        self.scope_live_thread = threading.Thread(
            target=self._scope_live_worker, args=(self.scope_live_stop, self.scope_live_queue, True), daemon=True)
        self.scope_live_thread.start()
        if self.scope_live_poll_id is None:
            self.scope_live_poll_id = self.after(50, self._poll_scope_live_plotter)

    def _scope_live_worker(self, stop, output, once=False):
        error = None
        try:
            while not stop.is_set():
                started = time.monotonic()
                times, volts = self.power_meter.read_waveform()
                finished = time.monotonic()
                item = ("waveform", times, volts, finished - started, finished)
                try:
                    output.put_nowait(item)
                except Full:
                    try:
                        output.get_nowait()
                    except Empty:
                        pass
                    try:
                        output.put_nowait(item)
                    except Full:
                        pass
                if once:
                    break
                if stop.wait(0.01):
                    break
        except Exception as failure:
            error = str(failure) or type(failure).__name__
        try:
            output.put_nowait(("done", error))
        except Full:
            try:
                output.get_nowait()
                output.put_nowait(("done", error))
            except (Empty, Full):
                pass

    def stop_scope_live_plotter(self):
        if self.scope_live_stop is not None:
            self.scope_live_stop.set()
            self.power_meter.cancel_pending_io()
            if self.scope_live_window is not None:
                self.scope_live_stop_button.configure(state="disabled")
                self.scope_live_status_var.set("Stopping after the current acquisition…")

    def _poll_scope_live_plotter(self):
        self.scope_live_poll_id = None
        if self.scope_live_window is None:
            return
        finished = False
        done_error = None
        latest = None
        while True:
            try:
                item = self.scope_live_queue.get_nowait()
            except Empty:
                break
            if item[0] == "done":
                finished = True
                done_error = item[1]
            else:
                latest = item
        if latest is not None:
            _kind, times, volts, acquisition_s, arrived = latest
            if times and volts:
                mean = sum(volts) / len(volts)
                self.scope_live_line.set_data(times, volts)
                self.scope_live_mean_line.set_ydata([mean, mean])
                self.scope_live_axes.set_xlim(min(times), max(times))
                if self.scope_live_autoscale_var.get():
                    low, high = min(volts), max(volts)
                    margin = max((high - low) * 0.08, 1e-6)
                    self.scope_live_axes.set_ylim(low - margin, high + margin)
                refresh = (1 / (arrived - self.scope_live_last_arrival)
                           if self.scope_live_last_arrival is not None and arrived > self.scope_live_last_arrival
                           else None)
                self.scope_live_last_arrival = arrived
                self.scope_live_last_waveform = (list(times), list(volts))
                self.scope_live_save_button.configure(state="normal")
                rate = "" if refresh is None else f" · {refresh:.1f} waveforms/s"
                channel = self.power_meter.settings["channel"]
                self.scope_live_status_var.set(
                    f"CH{channel} · mean {mean:.5g} V · min {min(volts):.5g} V · max {max(volts):.5g} V · "
                    f"{len(volts)} points · {acquisition_s * 1000:.0f} ms/read{rate}")
                self.scope_live_canvas.draw_idle()
        if finished:
            self._finish_scope_live_plotter(done_error)
            return
        self.scope_live_poll_id = self.after(50, self._poll_scope_live_plotter)

    def _finish_scope_live_plotter(self, error=None):
        self.scope_live_stop = None
        self.scope_live_thread = None
        mode, self.scope_live_mode = self.scope_live_mode, None
        self.finish_activity("scope_live", "DSO-X live plot stopped")
        if self.scope_live_window is None:
            return
        self.scope_live_start_button.configure(state="normal" if self.power_meter.connected else "disabled")
        self.scope_live_once_button.configure(state="normal" if self.power_meter.connected else "disabled")
        self.scope_live_stop_button.configure(state="disabled")
        if error:
            self.scope_live_status_var.set(f"Stopped: {error}")
        elif mode == "once" and self.scope_live_last_waveform is not None:
            self.scope_live_status_var.set(self.scope_live_status_var.get() + " · one-shot capture complete")
        elif not self.scope_live_status_var.get().startswith("CH"):
            self.scope_live_status_var.set("Stopped")

    def save_scope_live_waveform(self):
        """Save the latest displayed waveform without another acquisition."""
        if self.scope_live_last_waveform is None or self.scope_live_window is None:
            return
        channel = self.power_meter.settings["channel"]
        path = filedialog.asksaveasfilename(
            parent=self.scope_live_window, title="Save DSO-X waveform",
            defaultextension=".csv", filetypes=(("CSV files", "*.csv"), ("All files", "*.*")),
            initialfile=f"dsox_ch{channel}_waveform.csv")
        if not path:
            return
        times, volts = self.scope_live_last_waveform
        try:
            with open(path, "w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(("time_s", "voltage_v"))
                writer.writerows(zip(times, volts))
        except OSError as error:
            messagebox.showerror("Save DSO-X waveform", str(error), parent=self.scope_live_window)
            return
        self.scope_live_status_var.set(
            f"Saved {len(volts)} points from CH{channel} to {path}")

    def close_scope_live_plotter(self):
        window, self.scope_live_window = self.scope_live_window, None
        if self.scope_live_stop is not None:
            self.scope_live_stop.set()
            self.power_meter.cancel_pending_io()
        if self.scope_live_poll_id is not None:
            try:
                self.after_cancel(self.scope_live_poll_id)
            except tk.TclError:
                pass
            self.scope_live_poll_id = None
        if self.scope_live_thread is None or not self.scope_live_thread.is_alive():
            self.scope_live_stop = None
            self.scope_live_thread = None
            self.scope_live_mode = None
        self.finish_activity("scope_live", "DSO-X live plot closed")
        figure, self.scope_live_figure = self.scope_live_figure, None
        if figure is not None:
            figure.clear()
        self.scope_live_canvas = None
        self.scope_live_axes = None
        self.scope_live_line = None
        self.scope_live_mean_line = None
        self.scope_live_last_waveform = None
        self.scope_live_last_arrival = None
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass

    def open_arduino_live_plotter(self):
        """Open a plotter for the independent Arduino comparison input."""
        if self.arduino_live_window is not None:
            try:
                self.arduino_live_window.deiconify()
                self.arduino_live_window.lift()
                self.arduino_live_window.focus_force()
                return
            except tk.TclError:
                self.arduino_live_window = None
        if self.arduino_live_thread is not None:
            if self.arduino_live_thread.is_alive():
                messagebox.showinfo("Arduino live plot", "The previous acquisition is still stopping.", parent=self)
                return
            self.arduino_live_thread = None
            self.arduino_live_stop = None
            self.arduino_live_mode = None
        if not self.arduino_monitor.connected:
            messagebox.showerror("Arduino live plot", "Connect the Arduino comparison input first.", parent=self)
            return
        if self.measurement_busy():
            messagebox.showerror("Arduino live plot", "Wait for the current measurement to finish.", parent=self)
            return
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
            from matplotlib.figure import Figure
        except ImportError as error:
            messagebox.showerror("Arduino live plot", f"Matplotlib is required: {error}", parent=self)
            return

        window = tk.Toplevel(self)
        window.title("Arduino ADC · live waveform")
        window.geometry("900x600")
        window.minsize(600, 400)
        self.arduino_live_window = window
        controls = ttk.Frame(window, padding=(10, 8))
        controls.pack(fill="x")
        self.arduino_live_status_var = tk.StringVar(value="Starting acquisition…")
        ttk.Label(controls, textvariable=self.arduino_live_status_var).pack(side="left", fill="x", expand=True)
        self.arduino_live_autoscale_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(controls, text="Autoscale Y", variable=self.arduino_live_autoscale_var).pack(
            side="left", padx=8)
        self.arduino_live_once_button = ttk.Button(
            controls, text="Capture once", command=self.capture_arduino_waveform_once)
        self.arduino_live_once_button.pack(side="left", padx=(0, 6))
        self.arduino_live_save_button = ttk.Button(
            controls, text="Save CSV…", command=self.save_arduino_live_waveform, state="disabled")
        self.arduino_live_save_button.pack(side="left", padx=(0, 6))
        self.arduino_live_start_button = ttk.Button(
            controls, text="Start", command=self.start_arduino_live_plotter)
        self.arduino_live_start_button.pack(side="left", padx=(0, 6))
        self.arduino_live_stop_button = ttk.Button(
            controls, text="Stop", command=self.stop_arduino_live_plotter)
        self.arduino_live_stop_button.pack(side="left")

        figure = Figure(figsize=(8, 4.8), dpi=100)
        self.arduino_live_figure = figure
        self.arduino_live_axes = figure.add_subplot(111)
        unit = self.arduino_monitor.settings["unit"]
        self.arduino_live_axes.set(xlabel="Time [s]", ylabel=f"Arduino reading [{unit}]")
        self.arduino_live_axes.grid(True, alpha=0.3)
        self.arduino_live_line, = self.arduino_live_axes.plot(
            [], [], color=ACCENT, linewidth=1.0, label="ADC waveform")
        self.arduino_live_mean_line = self.arduino_live_axes.axhline(
            0, color="#ffb86b", linewidth=1, linestyle="--", label="Mean")
        self.arduino_live_axes.legend(loc="upper right")
        self.arduino_live_canvas = FigureCanvasTkAgg(figure, master=window)
        self.arduino_live_canvas.get_tk_widget().pack(fill="both", expand=True)
        NavigationToolbar2Tk(self.arduino_live_canvas, window).update()
        self.arduino_live_last_arrival = None
        self.arduino_live_last_waveform = None
        self.arduino_live_mode = None
        window.protocol("WM_DELETE_WINDOW", self.close_arduino_live_plotter)
        self.start_arduino_live_plotter()

    def start_arduino_live_plotter(self):
        if self.arduino_live_window is None or not self.arduino_monitor.connected:
            return
        if self.arduino_live_thread is not None and self.arduino_live_thread.is_alive():
            return
        if self.measurement_busy():
            messagebox.showerror("Arduino live plot", "Wait for the current measurement to finish.",
                                 parent=self.arduino_live_window)
            return
        try:
            self.configure_arduino_monitor_sampling()
        except (OSError, ValueError) as error:
            messagebox.showerror("Arduino acquisition", str(error), parent=self.arduino_live_window)
            return
        self._launch_arduino_live_worker(False)

    def capture_arduino_waveform_once(self):
        if self.arduino_live_window is None or not self.arduino_monitor.connected:
            return
        if self.arduino_live_thread is not None and self.arduino_live_thread.is_alive():
            messagebox.showinfo("Arduino one-shot capture", "Stop the live acquisition first.",
                                parent=self.arduino_live_window)
            return
        if self.measurement_busy():
            messagebox.showerror("Arduino one-shot capture", "Wait for the current measurement to finish.",
                                 parent=self.arduino_live_window)
            return
        try:
            self.configure_arduino_monitor_sampling()
        except (OSError, ValueError) as error:
            messagebox.showerror("Arduino acquisition", str(error), parent=self.arduino_live_window)
            return
        self._launch_arduino_live_worker(True)

    def _launch_arduino_live_worker(self, once):
        self.arduino_live_queue = Queue(maxsize=2)
        self.arduino_live_stop = threading.Event()
        self.arduino_live_mode = "once" if once else "live"
        self.arduino_live_start_button.configure(state="disabled")
        self.arduino_live_once_button.configure(state="disabled")
        self.arduino_live_stop_button.configure(state="normal")
        duration = self.arduino_monitor.settings["duration"]
        self.arduino_live_status_var.set(
            f"Capturing one {duration:g} s waveform…" if once else "Acquiring Arduino waveform…")
        self.begin_activity("arduino_live", "Arduino one-shot waveform" if once else "Arduino live waveform")
        self.arduino_live_thread = threading.Thread(
            target=self._arduino_live_worker,
            args=(self.arduino_live_stop, self.arduino_live_queue, once), daemon=True)
        self.arduino_live_thread.start()
        if self.arduino_live_poll_id is None:
            self.arduino_live_poll_id = self.after(50, self._poll_arduino_live_plotter)

    def _read_arduino_monitor_waveform(self, stop):
        duration = self.arduino_monitor.settings["duration"]
        frames = []
        timing = {}
        started = time.monotonic()
        self.arduino_monitor.start_stream()
        try:
            while not stop.is_set():
                remaining = duration - (time.monotonic() - started)
                if remaining <= 0:
                    break
                part, timing = self.arduino_monitor.read_timed_samples(
                    min(0.1, remaining), reset_buffer=False)
                frames.extend(part)
        finally:
            self.arduino_monitor.stop_stream()
        if stop.is_set():
            return None
        if not frames:
            raise RuntimeError("The Arduino returned no ADC samples; check its sketch and baud rate")
        raw = [float(frame[0]) for frame in frames]
        scale = self.arduino_monitor.settings["scale"]
        offset = self.arduino_monitor.settings["offset"]
        values = [sample * scale + offset for sample in raw]
        elapsed = time.monotonic() - started
        period = timing.get("sample_period_s")
        if not period or period <= 0:
            period = elapsed / len(raw)
        times = [index * period for index in range(len(raw))]
        return times, raw, values, period, elapsed

    def _arduino_live_worker(self, stop, output, once=False):
        error = None
        try:
            while not stop.is_set():
                waveform = self._read_arduino_monitor_waveform(stop)
                if waveform is None:
                    break
                item = ("waveform", *waveform, time.monotonic())
                try:
                    output.put_nowait(item)
                except Full:
                    try:
                        output.get_nowait()
                    except Empty:
                        pass
                    try:
                        output.put_nowait(item)
                    except Full:
                        pass
                if once or stop.wait(0.01):
                    break
        except Exception as failure:
            error = str(failure) or type(failure).__name__
        try:
            output.put_nowait(("done", error))
        except Full:
            try:
                output.get_nowait()
                output.put_nowait(("done", error))
            except (Empty, Full):
                pass

    def stop_arduino_live_plotter(self):
        if self.arduino_live_stop is not None:
            self.arduino_live_stop.set()
            if self.arduino_live_window is not None:
                self.arduino_live_stop_button.configure(state="disabled")
                self.arduino_live_status_var.set("Stopping after the current serial chunk…")

    def _poll_arduino_live_plotter(self):
        self.arduino_live_poll_id = None
        if self.arduino_live_window is None:
            return
        finished = False
        done_error = None
        latest = None
        while True:
            try:
                item = self.arduino_live_queue.get_nowait()
            except Empty:
                break
            if item[0] == "done":
                finished = True
                done_error = item[1]
            else:
                latest = item
        if latest is not None:
            _kind, times, raw, values, period, acquisition_s, arrived = latest
            mean = sum(values) / len(values)
            sigma = math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))
            stride = max(1, math.ceil(len(values) / 50_000))
            plot_times, plot_values = times[::stride], values[::stride]
            self.arduino_live_line.set_data(plot_times, plot_values)
            self.arduino_live_mean_line.set_ydata([mean, mean])
            self.arduino_live_axes.set_xlim(0, max(times[-1], period))
            if self.arduino_live_autoscale_var.get():
                low, high = min(values), max(values)
                margin = max((high - low) * 0.08, max(abs(low), abs(high), 1) * 1e-6)
                self.arduino_live_axes.set_ylim(low - margin, high + margin)
            unit = self.arduino_monitor.settings["unit"]
            self.arduino_live_axes.set_ylabel(f"Arduino reading [{unit}]")
            refresh = (1 / (arrived - self.arduino_live_last_arrival)
                       if self.arduino_live_last_arrival is not None
                       and arrived > self.arduino_live_last_arrival else None)
            self.arduino_live_last_arrival = arrived
            self.arduino_live_last_waveform = (list(times), list(raw), list(values), unit)
            self.arduino_live_save_button.configure(state="normal")
            refresh_text = "" if refresh is None else f" · {refresh:.1f} waveforms/s"
            rate = 1 / period if period > 0 else 0
            self.arduino_live_status_var.set(
                f"mean {mean:.6g} {unit} · σ {sigma:.4g} {unit} · "
                f"min {min(values):.6g} {unit} · max {max(values):.6g} {unit} · "
                f"{len(values)} samples · {rate:.0f} Sa/s · "
                f"{acquisition_s:.3f} s/read{refresh_text}")
            self.arduino_live_canvas.draw_idle()
        if finished:
            self._finish_arduino_live_plotter(done_error)
            return
        self.arduino_live_poll_id = self.after(50, self._poll_arduino_live_plotter)

    def _finish_arduino_live_plotter(self, error=None):
        self.arduino_live_stop = None
        self.arduino_live_thread = None
        mode, self.arduino_live_mode = self.arduino_live_mode, None
        self.finish_activity("arduino_live", "Arduino live plot stopped")
        if self.arduino_live_window is None:
            return
        state = "normal" if self.arduino_monitor.connected else "disabled"
        self.arduino_live_start_button.configure(state=state)
        self.arduino_live_once_button.configure(state=state)
        self.arduino_live_stop_button.configure(state="disabled")
        if error:
            self.arduino_live_status_var.set(f"Stopped: {error}")
        elif mode == "once" and self.arduino_live_last_waveform is not None:
            self.arduino_live_status_var.set(self.arduino_live_status_var.get() + " · one-shot capture complete")
        elif not self.arduino_live_status_var.get().startswith("mean"):
            self.arduino_live_status_var.set("Stopped")

    def save_arduino_live_waveform(self):
        if self.arduino_live_last_waveform is None or self.arduino_live_window is None:
            return
        path = filedialog.asksaveasfilename(
            parent=self.arduino_live_window, title="Save Arduino waveform",
            defaultextension=".csv", filetypes=(("CSV files", "*.csv"), ("All files", "*.*")),
            initialfile="arduino_adc_waveform.csv")
        if not path:
            return
        times, raw, values, unit = self.arduino_live_last_waveform
        try:
            with open(path, "w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(("time_s", "raw_adc_div8", "converted_value", "unit"))
                writer.writerows((time_s, raw_value, value, unit)
                                 for time_s, raw_value, value in zip(times, raw, values))
        except OSError as error:
            messagebox.showerror("Save Arduino waveform", str(error), parent=self.arduino_live_window)
            return
        self.arduino_live_status_var.set(f"Saved {len(values)} samples to {path}")

    def close_arduino_live_plotter(self):
        window, self.arduino_live_window = self.arduino_live_window, None
        if self.arduino_live_stop is not None:
            self.arduino_live_stop.set()
        if self.arduino_live_poll_id is not None:
            try:
                self.after_cancel(self.arduino_live_poll_id)
            except tk.TclError:
                pass
            self.arduino_live_poll_id = None
        if self.arduino_live_thread is None or not self.arduino_live_thread.is_alive():
            self.arduino_live_stop = None
            self.arduino_live_thread = None
            self.arduino_live_mode = None
        self.finish_activity("arduino_live", "Arduino live plot closed")
        figure, self.arduino_live_figure = self.arduino_live_figure, None
        if figure is not None:
            figure.clear()
        self.arduino_live_canvas = None
        self.arduino_live_axes = None
        self.arduino_live_line = None
        self.arduino_live_mean_line = None
        self.arduino_live_last_waveform = None
        self.arduino_live_last_arrival = None
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass

    def osa_switch_channel_map(self):
        return {str(output): variable.get() for output, variable in self.osa_switch_channel_vars.items()}

    def save_osa_output_switch_settings(self):
        try:
            self.osa_output_switch.configure(
                self.osa_switch_resource_var.get(), self.osa_switch_settle_var.get(), self.osa_switch_channel_map(),
            )
        except Exception as error:
            # Changing the resource or dry-run mode reconnects, which can raise PyVISA errors.
            messagebox.showerror("OSA output switch", str(error), parent=self)
            return False
        return True

    def set_device_status(self, key, text, ok=None):
        self.device_status_labels[key].configure(
            text=text, foreground="#9baec6" if ok is None else DEVICE_OK_COLOR if ok else DEVICE_FAIL_COLOR)
        if key == "osa":
            self.osa_connected = bool(ok)
        if hasattr(self, "global_detector_status"):
            self.refresh_global_detector_status()

    def prepare_board(self):
        if self.controller.connected:
            return None
        self.controller.configure_connection(self.port_var.get(), self.baud_var.get())

        def connect():
            # As the Connect button: the saved voltages, then the calibrated states.
            self.controller.connect()
            self.controller.apply_calibrated_states(self.network.states)
            return self.controller.settings["port"]

        def done():
            self.zero_volt_switches.clear()
            self.show_calibrated_voltages()
            self.update_hardware_status("Connected")

        return connect, done

    def prepare_arduino(self):
        if self.power_meter.connected:
            return None
        self.power_meter.configure(
            self.scope_resource_var.get(), self.scope_channel_var.get(), self.scope_duration_var.get(),
            self.scope_points_var.get(), self.scope_scale_var.get(), self.scope_offset_var.get(),
            self.scope_unit_var.get(), self.scope_ceiling_var.get())

        def connect():
            self.power_meter.connect()
            return self.power_meter.settings["resource"]

        def done():
            self.bnc_reference = None
            self.power_reading_var.set(f"DSO-X connected on channel {self.power_meter.settings['channel']}")

        return connect, done

    def prepare_arduino_monitor(self):
        if self.arduino_monitor.connected:
            return None
        duration = float(self.arduino_monitor_duration_var.get())
        if not math.isfinite(duration) or not 0 < duration <= 10:
            raise ValueError("Arduino capture span must be greater than 0 and at most 10 seconds")
        self.arduino_monitor.configure(
            self.arduino_monitor_port_var.get(), self.arduino_monitor_baud_var.get(), duration,
            self.arduino_monitor_scale_var.get(), self.arduino_monitor_offset_var.get(),
            self.arduino_monitor_unit_var.get(), "raw", 128, 0, RANGE_TRACKING_OFF)

        def connect():
            self.arduino_monitor.connect()
            return (f"{self.arduino_monitor.settings['port']} at "
                    f"{self.arduino_monitor.settings['baud']} baud")

        def done():
            self.arduino_monitor_status_var.set(
                f"Connected: {self.arduino_monitor.settings['port']} at "
                f"{self.arduino_monitor.settings['baud']} baud")

        return connect, done

    def prepare_hp(self):
        if self.hp_meter_session is not None or self.hp_meter_busy:
            return None
        options = self.hp_meter_options()
        opened = []

        def connect():
            opened.append(self.open_hp_meter(options))
            return options["resource"]

        return connect, lambda: self.finish_hp_connect(opened[0], options, None)

    def prepare_jdsu(self):
        switch = self.osa_output_switch
        if switch.connected:
            return None

        def connect():
            switch.connect()
            return switch.settings["resource"]

        def done():
            self.osa_switch_status_var.set(f"OSA output switch connected: {switch.settings['resource']}")
            self.refresh_osa_switch_controls()

        return connect, done

    def prepare_newport(self):
        if self.newport_controller.connected or self.newport_panel.busy:
            return None
        resource = self.newport_panel.resource_var.get().strip()

        def connect():
            identity = self.newport_controller.connect(resource)
            self.newport_controller.read_states()
            return f"{identity} · {resource}"

        def done():
            self.newport_panel.refresh_view(f"Connected · {self.newport_controller.resource}")
            self.draw()

        return connect, done

    def prepare_osa(self):
        host, port = self.osa_host_var.get().strip(), int(self.osa_port_var.get())

        def connect():
            # The OSA is queried per trace; this only checks that it answers.
            socket.create_connection((host, port), timeout=3).close()
            return f"{host}:{port} answers"

        return connect, lambda: None

    def refresh_device_overview(self):
        """Follow connections made or dropped with each page's own buttons."""
        self.after(1000, self.refresh_device_overview)
        if getattr(self, "_connecting_devices", False):
            return
        for key, _ in DEVICES:
            if key == "osa":
                continue
            text = self.device_status_labels[key].cget("text")
            connected = self.device_connected_now(key)
            if connected and not text.startswith("connected"):
                self.set_device_status(key, "connected", True)
            elif not connected and text.startswith("connected"):
                self.set_device_status(key, "disconnected")
        self.refresh_osa_switch_controls()
        self.refresh_global_detector_status()

    def device_connected_now(self, key):
        return {"board": self.controller.connected, "arduino": self.power_meter.connected,
                "arduino_monitor": self.arduino_monitor.connected,
                "hp": self.hp_meter_session is not None, "jdsu": self.osa_output_switch.connected,
                "newport": self.newport_controller.connected}.get(key, False)

    def auto_connect_devices(self):
        """Connect every instrument in one background thread; one that fails is skipped and reported."""
        if self.measurement_busy() or getattr(self, "_connecting_devices", False):
            return
        jobs, failures = [], []
        for key, label in DEVICES:
            # Settings are read on the Tk thread; a bad one only skips its own device.
            try:
                job = getattr(self, f"prepare_{key}")()
            except Exception as error:
                self.set_device_status(key, f"not connected: {error}", False)
                failures.append((label, str(error)))
                continue
            if job is not None:
                self.set_device_status(key, "connecting…")
                jobs.append((key, *job))
            elif self.device_connected_now(key):
                self.set_device_status(key, "connected", True)
        if not jobs:
            self.report_device_failures(failures)
            return
        self._connecting_devices = True
        self.connect_all_button.configure(state="disabled")
        self.begin_activity("devices", "Connecting devices…", len(jobs))

        def worker():
            # One at a time: several of them share the GPIB bus.
            for index, (key, connect, done) in enumerate(jobs):
                self.after(0, lambda label=dict(DEVICES)[key], index=index: self.update_activity(
                    "devices", index, detail=f"Connecting {label}…"))
                try:
                    detail, error = connect(), None
                except Exception as failure:
                    detail, error = None, str(failure) or type(failure).__name__
                self.after(0, lambda key=key, done=done, detail=detail, error=error:
                           self.device_connected(key, done, detail, error, failures))
            self.after(0, lambda: self.finish_device_connections(failures))

        threading.Thread(target=worker, daemon=True).start()

    def device_connected(self, key, done, detail, error, failures):
        label = dict(DEVICES)[key]
        if error is None:
            try:
                done()
            except Exception as failure:
                error = str(failure)
        if error is None:
            self.set_device_status(key, f"connected · {detail}", True)
        else:
            self.set_device_status(key, f"not connected: {error}", False)
            failures.append((label, error))

    def finish_device_connections(self, failures):
        self._connecting_devices = False
        # Routed only now: the other devices share the GPIB bus while connecting.
        if self.osa_output_switch.connected and self.osa_output_switch.routed_output is None:
            self.route_shown_osa_output()
        self.refresh_osa_switch_controls()
        self.connect_all_button.configure(state="normal")
        self.finish_activity("devices", "Devices connected" if not failures else
                             f"{len(failures)} device(s) not connected: "
                             + ", ".join(label for label, _ in failures))
        self.report_device_failures(failures)

    def report_device_failures(self, failures):
        if failures:
            messagebox.showwarning(
                "Some devices are not connected",
                "These devices did not connect and were skipped:\n\n"
                + "\n".join(f"• {label}: {error}" for label, error in failures)
                + "\n\nEverything else works without them. Check them in Hardware, then press Connect all.",
                parent=self)

    def connect_osa_output_switch(self):
        if self.measurement_busy() or self._jdsu_manual_busy:
            self.osa_switch_status_var.set("Wait for the current measurement or JDSU command to finish.")
            return
        if not self.save_osa_output_switch_settings():
            return
        self._jdsu_manual_busy = True
        self.refresh_osa_switch_controls()
        try:
            self.osa_output_switch.connect()
        except Exception as error:
            # PyVISA raises its own error types for GPIB faults.
            self._jdsu_manual_busy = False
            self.refresh_osa_switch_controls()
            self.set_device_status("jdsu", f"not connected: {error}", False)
            messagebox.showerror("OSA output switch", str(error), parent=self)
            return
        self._jdsu_manual_busy = False
        self.refresh_osa_switch_controls()
        self.set_device_status("jdsu", f"connected · {self.osa_output_switch.settings['resource']}", True)
        self.osa_switch_status_var.set(
            f"OSA output switch connected: {self.osa_output_switch.settings['resource']}. "
            "Measurement routines choose their output automatically.")
        self.route_shown_osa_output()

    def route_shown_osa_output(self):
        """After connecting, route the output the pickers already show.

        ``connect()`` forgets the physical route, so without this the idle OSA
        sampler has no verified output and the live header never updates.
        """
        try:
            output = int(self.osa_switch_output_var.get())
        except (TypeError, ValueError):
            return
        if self.measurement_busy():
            return
        self.route_osa_output(output)

    def disconnect_osa_output_switch(self):
        if self.measurement_busy() or self._jdsu_manual_busy:
            self.osa_switch_status_var.set("Wait for the current measurement or JDSU command to finish.")
            return
        self.osa_output_switch.disconnect()
        self.osa_switch_status_var.set("OSA output switch disconnected")
        self.set_device_status("jdsu", "disconnected")
        self.refresh_osa_switch_controls()

    def refresh_osa_switch_controls(self):
        """Keep the dedicated JDSU controls consistent with connection and busy state."""
        if not hasattr(self, "osa_switch_connect_button"):
            return
        connected = self.osa_output_switch.connected
        busy = bool(self._jdsu_manual_busy or self.measurement_busy()
                    or getattr(self, "_connecting_devices", False))
        self.osa_switch_connect_button.configure(state="normal" if not connected and not busy else "disabled")
        self.osa_switch_disconnect_button.configure(state="normal" if connected and not busy else "disabled")
        manual_state = "normal" if connected and not busy else "disabled"
        self.osa_switch_manual_channel_box.configure(state="readonly" if connected and not busy else "disabled")
        self.osa_switch_manual_select_button.configure(state=manual_state)
        self.osa_switch_manual_read_button.configure(state=manual_state)

    def _sync_manual_jdsu_output(self, channel):
        """Reflect a direct physical selection in the logical output controls when mapped."""
        output = self.osa_output_switch.output_for_channel(channel)
        self.osa_switch_manual_channel_var.set(str(channel))
        self._syncing_osa_output = True
        try:
            if output is None:
                self.osa_output_var.set("None")
            else:
                self.osa_output_var.set(str(output))
                self.osa_switch_output_var.set(str(output))
        finally:
            self._syncing_osa_output = False
        self.draw()
        return output

    def _finish_manual_jdsu_command(self, channel, error, action):
        self._jdsu_manual_busy = False
        self.refresh_osa_switch_controls()
        if error is not None:
            self.osa_switch_status_var.set(f"JDSU {action} failed: {error}")
            messagebox.showerror("JDSU output switch", str(error), parent=self)
            return
        output = self._sync_manual_jdsu_output(channel)
        mapped = "unmapped" if output is None else f"mapped to Benes output {output}"
        self.osa_switch_status_var.set(f"JDSU physical port {channel} selected ({mapped}).")

    def _run_manual_jdsu_command(self, action, command):
        if self.measurement_busy() or self._jdsu_manual_busy:
            self.osa_switch_status_var.set("Wait for the current measurement or JDSU command to finish.")
            return
        if not self.osa_output_switch.connected:
            self.osa_switch_status_var.set("Connect the OSA output switch first.")
            return
        self._jdsu_manual_busy = True
        self.refresh_osa_switch_controls()
        self.osa_switch_status_var.set(f"JDSU {action}…")

        def worker():
            try:
                channel, error = command(), None
            except Exception as failure:
                channel, error = None, str(failure) or type(failure).__name__
            self.after(0, lambda: self._finish_manual_jdsu_command(channel, error, action))

        threading.Thread(target=worker, daemon=True).start()

    def select_manual_jdsu_channel(self):
        try:
            channel = int(self.osa_switch_manual_channel_var.get())
            if channel not in JDSU_CHANNELS:
                raise ValueError
        except (TypeError, ValueError):
            messagebox.showerror("JDSU output switch", "Choose a JDSU port from 1 to 16.", parent=self)
            return
        self._run_manual_jdsu_command(
            f"switching to physical port {channel}", lambda: self.osa_output_switch.select_channel(channel))

    def read_manual_jdsu_channel(self):
        self._run_manual_jdsu_command("reading current physical port", self.osa_output_switch.current_channel)

    def osa_output_chosen(self, variable):
        """Mirror an OSA output choice to the other picker and route the JDSU to it."""
        if self._syncing_osa_output:
            return
        value = variable.get()
        if value == "None":
            return
        other = self.osa_switch_output_var if variable is self.osa_output_var else self.osa_output_var
        self._syncing_osa_output = True
        try:
            other.set(value)
        finally:
            self._syncing_osa_output = False
        self.route_osa_output(int(value))

    def route_osa_output(self, output):
        switch = self.osa_output_switch
        if not switch.connected or switch.routed_output == output:
            return
        try:
            channel = switch.channel_for(output)
        except ValueError as error:
            self.osa_switch_status_var.set(str(error))
            return
        self._osa_output_route_serial += 1
        self.osa_switch_status_var.set(f"Routing output {output} (fiber {fiber_number(output)}) "
                                       f"to the OSA via JDSU channel {channel}...")

        def routed():
            self.osa_switch_manual_channel_var.set(str(channel))
            self.osa_switch_status_var.set(
                f"OSA sampling output {output} (fiber {fiber_number(output)}) via JDSU channel {channel}")
            self.request_idle_osa_continuous()

        def route():
            try:
                switch.select_output(output)
            except Exception as error:
                self.after(0, lambda error=error: self.osa_switch_status_var.set(f"OSA output switch failed: {error}"))
            else:
                self.after(0, routed)

        threading.Thread(target=route, daemon=True).start()

    def show_osa_output_switch_setup(self):
        """Keep GPIB details and the fiber patching out of the normal measurement workflow."""
        dialog = tk.Toplevel(self)
        dialog.title("OSA output switch setup")
        dialog.configure(bg=BG)
        dialog.transient(self)
        dialog.grab_set()
        self.fit_dialog_to_screen(dialog, preferred_width=560, preferred_height=620)
        body = ttk.Frame(dialog, padding=20)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="JDSU SC optical switch", foreground=ACCENT,
                  font=("Segoe UI", 12, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(body, text="Each Benes output fiber enters one JDSU channel; the switch common port "
                             "feeds the OSA. The switch must use its SC command set with CR+LF termination.",
                  foreground="#9baec6", wraplength=480).grid(row=1, column=0, columnspan=3,
                                                               sticky="w", pady=(3, 14))
        ttk.Label(body, text="VISA resource").grid(row=2, column=0, sticky="w", pady=4)
        resource_box = ttk.Combobox(body, textvariable=self.osa_switch_resource_var, width=22)
        resource_box.grid(row=2, column=1, sticky="w", padx=(12, 0), pady=4)

        def list_resources():
            try:
                resources = self.osa_output_switch.list_resources()
            except Exception as error:
                messagebox.showerror("VISA resources", str(error), parent=dialog)
                return
            resource_box.configure(values=resources)
            if not resources:
                messagebox.showinfo("VISA resources", "No VISA resources found", parent=dialog)

        ttk.Button(body, text="List", command=list_resources).grid(row=2, column=2, sticky="w", padx=(6, 0))
        ttk.Label(body, text="Extra settle [s]").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Combobox(body, textvariable=self.osa_switch_settle_var,
                     values=("0", "0.25", "0.5", "1", "3"), width=8).grid(
            row=3, column=1, sticky="w", padx=(12, 0), pady=4)

        mapping = ttk.LabelFrame(body, text="Output fiber → JDSU channel", padding=(14, 8))
        mapping.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(16, 0))
        channels = ("—",) + tuple(map(str, JDSU_CHANNELS))
        for row, output in enumerate(OUTPUTS):
            ttk.Label(mapping, text=f"Output {output} · Fiber {fiber_number(output)}").grid(
                row=row, column=0, sticky="w", pady=3)
            ttk.Combobox(mapping, textvariable=self.osa_switch_channel_vars[output], values=channels,
                         state="readonly", width=6).grid(row=row, column=1, sticky="w", padx=(14, 0), pady=3)
        ttk.Label(mapping, text="Each channel can be used once; an output set to — is skipped by automatic OSA scans.",
                  foreground="#9baec6", wraplength=440).grid(row=len(OUTPUTS), column=0, columnspan=2,
                                                              sticky="w", pady=(8, 0))

        timing_status = tk.StringVar(value="Times CLOSE, settled status, and channel readback across all six outputs.")
        ttk.Label(body, textvariable=timing_status, wraplength=480, foreground="#9baec6").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(12, 0))

        def time_sweep():
            if self.measurement_busy():
                timing_status.set("Wait for the current measurement to finish.")
                return
            if not self.save_osa_output_switch_settings():
                return
            switch = self.osa_output_switch
            if not switch.connected:
                timing_status.set("Connect the physical JDSU switch first.")
                return
            timing_button.configure(state="disabled")
            for button in action_buttons:
                button.configure(state="disabled")
            timing_status.set("Timing two complete sweeps (12 channel changes)...")

            def measure():
                try:
                    timing = switch.sweep_timing(repeats=2)
                except Exception as error:
                    message = f"JDSU sweep timing failed: {error}"
                else:
                    by_port = ", ".join(f"{port}: {seconds:.3f} s"
                                        for port, seconds in timing["per_output_median_s"].items())
                    message = (f"12 changes: min {timing['minimum_s']:.3f} s, "
                               f"median {timing['median_s']:.3f} s, max {timing['maximum_s']:.3f} s; "
                               f"total {timing['total_s']:.2f} s. Per-output median: {by_port}. "
                               "Optical settling is not measured.")

                def show_result():
                    if dialog.winfo_exists():
                        timing_status.set(message)
                        timing_button.configure(state="normal")
                        for button in action_buttons:
                            button.configure(state="normal")

                self.after(0, show_result)

            threading.Thread(target=measure, daemon=True).start()

        timing_button = ttk.Button(body, text="Time JDSU output sweep", command=time_sweep)
        timing_button.grid(row=7, column=0, columnspan=3, sticky="w", pady=(8, 0))

        def save_and_close():
            if self.save_osa_output_switch_settings():
                dialog.destroy()

        def connect_and_close():
            self.connect_osa_output_switch()
            if self.osa_output_switch.connected:
                dialog.destroy()

        buttons = ttk.Frame(body)
        buttons.grid(row=8, column=0, columnspan=3, sticky="e", pady=(18, 0))
        action_buttons = []
        for label, command in (("Disconnect", self.disconnect_osa_output_switch),
                               ("Cancel", dialog.destroy), ("Save", save_and_close),
                               ("Connect", connect_and_close)):
            button = ttk.Button(buttons, text=label, command=command,
                                **({"style": "Accent.TButton"} if label == "Connect" else {}))
            button.pack(side="left", padx=(0, 8) if label != "Connect" else 0)
            action_buttons.append(button)

    def read_current_power(self):
        if self.bnc_reference is None or self.hp_meter_session is None:
            self.power_reading_var.set("Current power: — dBm (connect HP and set BNC reference in Routing)")
            return
        if self.hp_meter_busy:
            self.power_reading_var.set("Current power: — dBm (wait for the HP measurement to finish)")
            return
        reference = self.bnc_reference
        hp = self.hp_meter_session
        self.begin_activity("power_read", "Reading DSO-X waveform...")
        self.read_power_button.configure(state="disabled")

        def acquire():
            try:
                for _ in range(3):
                    range_before = hp.read_range_dbm(reference.channel)
                    reading = self.power_meter.read_current_power(
                        ceiling_override=self.power_meter.full_scale + 1,
                        range_tracking_mode=RANGE_TRACKING_OFF, ignore_jumps=True)
                    range_after = hp.read_range_dbm(reference.channel)
                    if range_before == range_after:
                        break
                else:
                    raise RuntimeError("HP range changed during every DSO-X acquisition")
            except Exception as error:
                self.after(0, lambda error=error: self.power_read_failed(str(error)))
            else:
                self.after(0, lambda: self.show_current_power(reading, range_before))

        threading.Thread(target=acquire, daemon=True).start()

    def power_read_failed(self, error):
        self.finish_activity("power_read", "DSO-X power read failed")
        self.read_power_button.configure(state="normal")
        messagebox.showerror("DSO-X power read failed", error, parent=self)

    def show_current_power(self, reading, range_dbm):
        self.finish_activity("power_read", "DSO-X power reading complete")
        self.read_power_button.configure(state="normal")
        dbm = self.bnc_reference.dbm_at(reading.raw_mean, range_dbm)
        self.power_reading_var.set(
            f"Current power: {'below detector floor' if dbm is None else f'{dbm:.2f} dBm'} "
            f"(DSO-X mean {reading.raw_mean:.5g} V, HP range {range_dbm:+d} dBm, "
            f"{reading.sample_count} clean samples"
            + (f", {reading.rejected_count} rejected, {reading.jump_count} jumps" if reading.rejected_count else "")
            + (f", {reading.range_changes} range change(s), offset {reading.range_steps:+d} decade(s)"
               if reading.range_changes else "")
            + (f", ~{reading.sample_rate_hz:,.0f} raw samples/s" if reading.sample_rate_hz else "")
            + ")"
        )

    def apply_calibration(self):
        """Drive the current states from the in-place model when it is on, else from the calibration table."""
        model = self.active_in_place_model() if hasattr(self, "active_in_place_model") else None
        try:
            if model is None:
                self.controller.apply_calibrated_states(self.network.states)
            else:
                voltages = model.predict_voltages(self.heater_circuit(), self.network.states)
                for name, voltage in voltages.items():
                    self.controller.drive_voltage(name, voltage)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Calibration command failed", str(error), parent=self)
            return
        self.zero_volt_switches.clear()
        if model is None:
            self.show_calibrated_voltages()
            return
        for name, voltage in voltages.items():
            self.voltage_vars[name].set(f"{voltage:.2f}")
        self.update_hardware_status("In-place model applied through the shared-ground circuit")

    def show_calibrated_voltages(self):
        for name in self.network.switches:
            state = "cross" if self.network.states[name] else "straight"
            voltage = self.controller.settings["calibration"][name][state]
            if voltage is not None:
                self.voltage_vars[name].set(f"{voltage:.2f}")

    def update_hardware_status(self, detail=""):
        prefix = "Board connected" if self.controller.connected else "Board disconnected"
        if self.controller.load_error:
            prefix = self.controller.load_error
        self.hardware_status.configure(text=f"{prefix}{' · ' + detail if detail else ''}")
