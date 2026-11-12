"""Hardware tab: voltage board, optical meters, JDSU switch and voltage prompts."""

from collections import deque
import math
from pathlib import Path
import socket
from queue import Empty, Full, Queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from benes.core.heater_setup import BREAK_CURRENT_DENSITY, SAFE_CURRENT_DENSITY
from benes.gui.theme import ACCENT, BG
from benes.hardware import osa
from benes.hardware.hp8152a import RANGES_DBM, validate_stream_rate
from benes.hardware.osa_output_switch import JDSU_CHANNELS, OUTPUTS, fiber_number
from benes.hardware.power_meter import RANGE_TRACKING_LABELS, RANGE_TRACKING_OFF
from benes.measurements.toggle_transient import (DEFAULT_NOTCH_HZ, DEFAULT_NOTCH_WIDTH_HZ, draw_toggle,
                                                 export_figure, notched_result, plan_levels,
                                                 run_toggle_transient, save_toggle_transient,
                                                 scan_folder, summarize, switch_folder_name,
                                                 write_scan_summary)
from benes.paths import app_dir


# (key, label) of every instrument tried by "Connect all", in connection order.
DEVICES = (("board", "Voltage board"), ("arduino", "Arduino meter"), ("hp", "HP 8152A"),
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
        meter_page = ttk.Frame(hardware_tabs)
        hp_page = ttk.Frame(hardware_tabs)
        self.newport_tab = ttk.Frame(hardware_tabs)
        hardware_tabs.add(voltage_page, text="Voltage board")
        hardware_tabs.add(osa_page, text="OSA & output switch")
        hardware_tabs.add(meter_page, text="Arduino meter")
        hardware_tabs.add(hp_page, text="HP 8152A meter")
        hardware_tabs.add(self.newport_tab, text="Newport lasers")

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

        osa_router = ttk.LabelFrame(osa_page, text="OSA output switch", padding=(18, 12))
        osa_router.pack(fill="x", pady=(12, 0))
        ttk.Label(osa_router, text="Measurement routines select and verify the JDSU channel automatically.",
                  foreground="#9baec6").grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.osa_port_read_button = ttk.Button(osa_router)
        self.osa_all_outputs_button = ttk.Button(osa_router)
        ttk.Button(osa_router, text="Selector setup…", command=self.show_osa_output_switch_setup).grid(
            row=1, column=0, sticky="w", pady=(10, 0))
        ttk.Label(osa_router, textvariable=self.osa_switch_status_var, wraplength=650).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))

        arduino = ttk.LabelFrame(meter_page, text="Arduino power meter", padding=(18, 12))
        arduino.pack(fill="x")
        ttk.Label(arduino, text="Port").grid(row=0, column=0, sticky="w")
        ttk.Entry(arduino, textvariable=self.arduino_port_var, width=10).grid(row=0, column=1, sticky="w", padx=(4, 12))
        ttk.Label(arduino, text="Baud").grid(row=0, column=2, sticky="w")
        ttk.Entry(arduino, textvariable=self.arduino_baud_var, width=9).grid(row=0, column=3, sticky="w", padx=(4, 12))
        ttk.Label(arduino, text="Average [s]").grid(row=0, column=4, sticky="w")
        ttk.Entry(arduino, textvariable=self.arduino_duration_var, width=7).grid(row=0, column=5, sticky="w", padx=(4, 12))
        ttk.Button(arduino, text="Connect", command=self.connect_power_meter).grid(row=0, column=6, sticky="w")
        ttk.Button(arduino, text="Disconnect", command=self.disconnect_power_meter).grid(row=0, column=7, sticky="w", padx=6)
        ttk.Label(arduino, text="Power = ADC ×").grid(row=1, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_scale_var, width=8).grid(row=1, column=1, sticky="w", padx=(4, 4), pady=(10, 0))
        ttk.Label(arduino, text="+").grid(row=1, column=2, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_offset_var, width=8).grid(row=1, column=3, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(arduino, text="Unit").grid(row=1, column=4, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_unit_var, width=14).grid(row=1, column=5, sticky="w", padx=(4, 12), pady=(10, 0))
        self.read_power_button = ttk.Button(arduino)
        ttk.Label(arduino, text="Stream").grid(row=2, column=0, sticky="w", pady=(10, 0))
        ttk.Combobox(arduino, textvariable=self.arduino_stream_var, values=("raw", "legacy", "dual"),
                     state="readonly", width=10).grid(row=2, column=1, sticky="w", pady=(10, 0))
        ttk.Label(arduino, text="Ceiling [ADC]").grid(row=2, column=2, sticky="w", pady=(10, 0))
        ttk.Entry(arduino, textvariable=self.arduino_ceiling_var, width=9).grid(
            row=2, column=3, sticky="w", padx=(4, 12), pady=(10, 0))
        ttk.Label(arduino, text="Raw: optical A0 + jump flag; dual: older framed A0/A1; legacy: A0 only").grid(
            row=2, column=4, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Label(arduino, text="Jump guard [ms]").grid(row=3, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(arduino, textvariable=self.arduino_jump_guard_var, width=10).grid(
            row=3, column=1, sticky="w", pady=(8, 0))
        ttk.Label(arduino, text="Autorange correction").grid(row=3, column=2, sticky="w", pady=(8, 0))
        ttk.Combobox(arduino, textvariable=self.arduino_range_tracking_var,
                     values=tuple(RANGE_TRACKING_LABELS.values()), state="readonly", width=28).grid(
            row=3, column=3, columnspan=2, sticky="w", padx=(4, 12), pady=(8, 0))
        ttk.Label(arduino, text="HP 8152A BNC: use a fixed meter range if possible. With autorange, a confirmed 10 dB step is scaled to the starting range.",
                  wraplength=520).grid(row=3, column=5, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Label(arduino, text="The Arduino jump flag is a hint; only a matching decade-sized change in stable samples is corrected.",
                  wraplength=520).grid(row=4, column=0, columnspan=8, sticky="w", pady=(8, 0))
        ttk.Label(arduino, text="The selected power-meter reading is shown in yellow at the top of every tab.",
                  foreground="#9baec6").grid(row=5, column=0, columnspan=8, sticky="w", pady=(12, 0))

        self.build_toggle_transient(meter_page)
        self.build_hp_meter_page(hp_page)

    def build_toggle_transient(self, page):
        """Toggle heaters as a square wave while streaming the Arduino, and average the edges."""
        box = ttk.LabelFrame(page, text="Heater toggle transient", padding=(18, 12))
        box.pack(fill="both", expand=True, pady=(12, 0))
        controls = ttk.Frame(box)
        controls.pack(side="left", fill="y")
        self.toggle_output_var = tk.StringVar(value="Keep current")
        self.toggle_low_var = tk.StringVar(value="0")
        self.toggle_high_var = tk.StringVar(value="")
        self.toggle_half_ms_var = tk.StringVar(value="50")
        self.toggle_cycles_var = tk.StringVar(value="200")
        # One period of the ~41.7 Hz vibration line, so every edge lands at a random vibration phase.
        self.toggle_jitter_ms_var = tk.StringVar(value="24")
        self.toggle_notch_var = tk.BooleanVar(value=False)
        self.toggle_notch_hz_var = tk.StringVar(value=", ".join(f"{value:g}" for value in DEFAULT_NOTCH_HZ))
        self.toggle_latency_ms_var = tk.StringVar(value="1.0")
        self.toggle_self_tau_ms_var = tk.StringVar(value="0.5")
        self.toggle_xt_tau_ms_var = tk.StringVar(value="1.0")
        self.toggle_last_result = None
        self.toggle_status_var = tk.StringVar(
            value="Streams the raw Arduino while the selected switches toggle together, then averages every edge.")
        self.toggle_stop = None
        self.toggle_test_running = False
        ttk.Label(controls, text="Output (JDSU)").grid(row=0, column=0, sticky="w")
        ttk.Combobox(controls, textvariable=self.toggle_output_var, state="readonly", width=12,
                     values=("Keep current",) + tuple(map(str, OUTPUTS))).grid(row=0, column=1, sticky="w", pady=2)
        ttk.Label(controls, text="Switches to toggle").grid(row=1, column=0, sticky="nw", pady=(6, 0))
        self.toggle_switch_list = tk.Listbox(controls, selectmode="extended", exportselection=False,
                                             height=8, width=12)
        for name in self.network.switches:
            self.toggle_switch_list.insert("end", name)
        self.toggle_switch_list.grid(row=1, column=1, sticky="w", pady=(6, 0))
        for row, (label, variable) in enumerate((("Low [V]", self.toggle_low_var),
                                                 ("High [V] (blank = bar cal.)", self.toggle_high_var),
                                                 ("Half-period [ms]", self.toggle_half_ms_var),
                                                 ("Cycles", self.toggle_cycles_var),
                                                 ("Random extra delay [ms]", self.toggle_jitter_ms_var),
                                                 ("Marker: edge latency [ms]", self.toggle_latency_ms_var),
                                                 ("Marker: self-heating τ [ms]", self.toggle_self_tau_ms_var),
                                                 ("Marker: crosstalk τ [ms]", self.toggle_xt_tau_ms_var)), start=2):
            ttk.Label(controls, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(controls, textvariable=variable, width=10).grid(row=row, column=1, sticky="w", pady=2)
        for variable in (self.toggle_latency_ms_var, self.toggle_self_tau_ms_var, self.toggle_xt_tau_ms_var):
            variable.trace_add("write", lambda *_: self.plot_toggle_transient(self.toggle_last_result))
        ttk.Checkbutton(controls, text="Notch vibration [Hz]", variable=self.toggle_notch_var,
                        command=lambda: self.plot_toggle_transient(self.toggle_last_result)).grid(
            row=10, column=0, sticky="w", pady=2)
        notch_entry = ttk.Entry(controls, textvariable=self.toggle_notch_hz_var, width=16)
        notch_entry.grid(row=10, column=1, sticky="w", pady=2)
        notch_entry.bind("<Return>", lambda _event: self.plot_toggle_transient(self.toggle_last_result))
        notch_entry.bind("<FocusOut>", lambda _event: self.plot_toggle_transient(self.toggle_last_result))
        buttons = ttk.Frame(controls)
        buttons.grid(row=11, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.toggle_start_button = ttk.Button(buttons, text="Toggle together", style="Accent.TButton",
                                              command=lambda: self.start_toggle_transient(scan=False))
        self.toggle_start_button.pack(side="left")
        self.toggle_scan_button = ttk.Button(buttons, text="Aggressor scan (each alone)",
                                             command=lambda: self.start_toggle_transient(scan=True))
        self.toggle_scan_button.pack(side="left", padx=(6, 0))
        self.toggle_stop_button = ttk.Button(buttons, text="Stop", state="disabled",
                                             command=self.stop_toggle_transient)
        self.toggle_stop_button.pack(side="left", padx=6)
        ttk.Label(controls, textvariable=self.toggle_status_var, wraplength=260, foreground="#9baec6").grid(
            row=12, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(controls, text="Use a fixed HP range. t = 0 is the PC write; USB and board latency add "
                                 "about 1 ms of delay and jitter before the real edge. Markers are expectations "
                                 "drawn on the plot, not fits. Each level lasts the half-period plus a random 0…delay, so "
                                 "vibration locked to the toggle averages out (≥ 24 ms covers the 41.7 Hz line). "
                                 "The notch only affects plots: saved traces stay raw, and scans also get an "
                                 "overlay_notch.png. Data and figures go to the dataset's aggressor_toggle folder "
                                 "(Results/Toggle_transient without a dataset).",
                  wraplength=260, foreground="#9baec6").grid(row=13, column=0, columnspan=2, sticky="w", pady=(6, 0))

        self.toggle_canvas = None
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
            from matplotlib.figure import Figure
        except ImportError:
            ttk.Label(box, text="Install matplotlib to plot the edges; results are still saved.").pack(side="left")
            return
        figure = Figure(figsize=(11, 4), dpi=100)
        self.toggle_axes = figure.subplots(1, 3)
        figure.tight_layout()
        self.toggle_canvas = FigureCanvasTkAgg(figure, master=box)
        self.toggle_canvas.get_tk_widget().pack(side="left", fill="both", expand=True, padx=(12, 0))

    def toggle_dataset_root(self):
        """The initialized dataset folder from the Dataset tab, or None."""
        variable = getattr(self, "dataset_folder_var", None)
        value = variable.get().strip() if variable is not None else ""
        return Path(value) if value and (Path(value) / "benes_dataset.json").is_file() else None

    def start_toggle_transient(self, scan=False):
        """Toggle the selected switches together, or (scan) each one alone in turn."""
        try:
            if self.measurement_busy() or self.toggle_test_running:
                raise RuntimeError("Wait for the current measurement to finish")
            if not self.controller.connected:
                raise RuntimeError("Connect the voltage board first")
            if not self.power_meter.connected or self.power_meter.settings["stream_format"] != "raw":
                raise RuntimeError("Connect the Arduino with the raw optical stream first")
            names = [self.toggle_switch_list.get(index) for index in self.toggle_switch_list.curselection()]
            lows, highs = plan_levels(names, self.toggle_low_var.get(), self.toggle_high_var.get(),
                                      self.controller.settings["calibration"])
            half_s = float(self.toggle_half_ms_var.get()) / 1000
            cycles = int(self.toggle_cycles_var.get())
            jitter_s = float(self.toggle_jitter_ms_var.get() or 0) / 1000
            if not math.isfinite(jitter_s) or not 0 <= jitter_s <= 5:
                raise ValueError("Random extra delay must be between 0 and 5000 ms")
            notch = self.toggle_notch()
            markers = self.toggle_markers_ms()
            if markers is not None:
                latency, _self_tau, crosstalk_tau = markers
                needed_ms = latency + 5 * crosstalk_tau
                if half_s * 1000 < needed_ms and not messagebox.askyesno(
                        "Short half-period",
                        f"A {crosstalk_tau:g} ms crosstalk needs about {needed_ms:g} ms after each write "
                        f"(latency + 5τ) to settle, but each level lasts {half_s * 1000:g} ms. The slow part "
                        "will be cut off and the next edge's baseline will still be moving.\n\nRun anyway?",
                        parent=self):
                    return
            output = self.toggle_output_var.get()
            output = None if output == "Keep current" else int(output)
            if output is not None and not self.osa_output_switch.connected:
                raise RuntimeError("Connect the JDSU output switch, or choose Keep current")
            self.confirm_voltage_sweep(sorted(set(lows.values()) | set(highs.values())), names=names)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Toggle transient", str(error), parent=self)
            return
        groups = [[name] for name in names] if scan else [names]
        dataset_root = self.toggle_dataset_root()
        context = {
            "output": output if output is not None else self.osa_output_switch.routed_output,
            "switch_states": {name: ("cross" if crossed else "bar") for name, crossed in self.network.states.items()},
            "applied_voltages": dict(self.controller.applied_voltages),
            "markers_ms": None if markers is None else dict(zip(("latency", "self_tau", "crosstalk_tau"), markers)),
            "mode": "aggressor_scan" if scan else "toggle_together",
            "jitter_ms": jitter_s * 1000,
        }
        self.toggle_test_running = True
        self.toggle_stop = threading.Event()
        for button in (self.toggle_start_button, self.toggle_scan_button):
            button.configure(state="disabled")
        self.toggle_stop_button.configure(state="normal")
        run_s = half_s * (2 * cycles + 1) + cycles * jitter_s
        total_s = run_s * len(groups)
        self.toggle_status_var.set(f"{'Scanning' if scan else 'Toggling'} {', '.join(names)} for {total_s:.1f} s...")
        self.begin_activity("toggle_transient", "Heater toggle transient...", total=total_s)
        stop = self.toggle_stop

        def worker():
            folder = error = None
            results, rows = [], []
            try:
                if output is not None:
                    self.osa_output_switch.select_output(output)
                kind = "aggressor_scan" if scan else "toggle_" + "-".join(map(switch_folder_name, names))
                folder = scan_folder(dataset_root, app_dir() / "Results", kind, context["output"])
                for number, group in enumerate(groups):
                    if stop.is_set():
                        break
                    label = "+".join(group)
                    done_before = number * run_s

                    def progress(elapsed, samples, label=label, done_before=done_before):
                        self.after(0, lambda: self.update_activity(
                            "toggle_transient", done=done_before + elapsed,
                            detail=f"Toggle {label}: {elapsed:.1f}/{run_s:.1f} s, {samples:,} samples"))

                    target = folder / switch_folder_name(label) if scan else folder
                    row = {"aggressor": label, "low_v": lows[group[0]], "high_v": highs[group[0]],
                           "folder": target.name}
                    try:
                        result = run_toggle_transient(
                            self.power_meter, self.controller, {name: lows[name] for name in group},
                            {name: highs[name] for name in group}, half_s, cycles, stop=stop, progress=progress,
                            jitter_s=jitter_s)
                    except Exception as failure:
                        if not scan:
                            raise
                        row["error"] = str(failure)
                        rows.append(row)
                        continue
                    save_toggle_transient(result, target, {**context, "aggressors": group})
                    title = (f"Aggressor {label} · output {context['output']} · "
                             f"{lows[group[0]]:g}↔{highs[group[0]]:g} V · half-period {half_s * 1000:g} ms")
                    if jitter_s:
                        title += f" + 0…{jitter_s * 1000:g} ms random"
                    export_figure(result, target / "toggle_edges.png", markers, title)
                    if notch is not None:
                        filtered = notched_result(result, *notch)
                        applied = ", ".join(f"{value:g}" for value in filtered["notch"]["freqs_hz"]) or "none"
                        export_figure(filtered, target / "toggle_edges_notch.png", markers,
                                      f"{title} · notch {applied} Hz")
                    row.update(summarize(result), rising_edges=result["rising"]["count"],
                               falling_edges=result["falling"]["count"], jump_flags=len(result["jump_indices"]))
                    rows.append(row)
                    results.append((label, result))
                if scan:
                    write_scan_summary(folder, rows, markers, notch=notch)
            except Exception as failure:
                error = str(failure)
            self.after(0, lambda: self.finish_toggle_transient(results, rows, folder, error, dataset_root))

        threading.Thread(target=worker, daemon=True).start()

    def stop_toggle_transient(self):
        if self.toggle_stop is not None:
            self.toggle_stop.set()
            self.toggle_stop_button.configure(state="disabled")
            self.toggle_status_var.set("Stopping; the switches return to their previous voltages...")

    def finish_toggle_transient(self, results, rows, folder, error, dataset_root=None):
        self.toggle_test_running = False
        self.toggle_stop = None
        for button in (self.toggle_start_button, self.toggle_scan_button):
            button.configure(state="normal")
        self.toggle_stop_button.configure(state="disabled")
        failed = [row for row in rows if row.get("error")]
        if error or not results:
            message = error or "; ".join(f"{row['aggressor']}: {row['error']}" for row in failed) or "Stopped"
            self.finish_activity("toggle_transient", "Heater toggle transient failed")
            self.toggle_status_var.set(f"Failed: {message}" + (f". Partial results: {folder}" if folder else ""))
            if error or failed:
                messagebox.showerror("Toggle transient", message, parent=self)
            return
        label, result = results[-1]
        period_us = result["sample_period_s"] * 1e6
        detail = (f"{len(results)} run(s); last ({label}): {len(result['values']):,} samples at {period_us:.1f} µs, "
                  f"{result['rising']['count']} rising / {result['falling']['count']} falling edges")
        jumps = sum(row.get("jump_flags") or 0 for row in rows)
        if jumps:
            detail += f"; {jumps} jump flags (HP range changes?)"
        if failed:
            detail += f"; failed: {', '.join(row['aggressor'] for row in failed)}"
        where = "dataset" if dataset_root is not None else "Results (no initialized dataset)"
        self.toggle_status_var.set(f"{detail}. Saved to {where}: {folder}")
        self.finish_activity("toggle_transient", f"Heater toggle transient: {detail}")
        self.toggle_last_result = result
        self.toggle_last_label = label
        self.plot_toggle_transient(result)

    def toggle_markers_ms(self):
        """(latency, self-heating τ, crosstalk τ) in ms, or None while a field is not a valid number."""
        try:
            values = tuple(float(variable.get()) for variable in (
                self.toggle_latency_ms_var, self.toggle_self_tau_ms_var, self.toggle_xt_tau_ms_var))
        except ValueError:
            return None
        return values if all(math.isfinite(value) and value >= 0 for value in values) else None

    def toggle_notch(self):
        """(frequencies, width) when the notch box is ticked; raises ValueError on a bad list."""
        if not self.toggle_notch_var.get():
            return None
        text = self.toggle_notch_hz_var.get().replace(";", ",")
        freqs = tuple(float(part) for part in text.replace(" ", ",").split(",") if part.strip())
        if not freqs or not all(math.isfinite(value) and value > 0 for value in freqs):
            raise ValueError("Notch frequencies must be positive numbers, e.g. 41.75, 83.5, 167")
        return freqs, DEFAULT_NOTCH_WIDTH_HZ

    def plot_toggle_transient(self, result):
        if self.toggle_canvas is None or result is None:
            return
        title = getattr(self, "toggle_last_label", None)
        try:
            notch = self.toggle_notch()
        except ValueError:
            notch = None
        if notch is not None:
            result = notched_result(result, *notch)
            applied = ", ".join(f"{value:g}" for value in result["notch"]["freqs_hz"]) or "none"
            title = f"{title or ''} · notch {applied} Hz".strip(" ·")
            if result["notch"]["skipped_hz"]:
                title += f" (skipped {', '.join(f'{value:g}' for value in result['notch']['skipped_hz'])}: toggle harmonic)"
        draw_toggle(self.toggle_axes, result, self.toggle_markers_ms(), colors={"rise": ACCENT}, title=title)
        self.toggle_canvas.figure.tight_layout()
        self.toggle_canvas.draw_idle()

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
            "Disconnect the Arduino sampler from the voltage-board signal "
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
            "Disconnect the Arduino sampler from the voltage-board signal "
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
                raise RuntimeError("Disconnect the Arduino power meter before changing its connection settings")
            self.power_meter.configure(
                self.arduino_port_var.get(), self.arduino_baud_var.get(), self.arduino_duration_var.get(),
                self.arduino_scale_var.get(), self.arduino_offset_var.get(), self.arduino_unit_var.get(),
                self.arduino_stream_var.get(), self.arduino_ceiling_var.get(),
                self.arduino_jump_guard_var.get(),
                next(mode for mode, label in RANGE_TRACKING_LABELS.items()
                     if label == self.arduino_range_tracking_var.get()),
            )
            self.power_meter.connect()
            self.bnc_reference = None
            self._approved_unsafe_voltages.clear()
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Arduino connection failed", str(error), parent=self)
            return
        self.power_reading_var.set(f"Arduino connected on {self.power_meter.settings['port']}")
        self.refresh_global_detector_status()

    def disconnect_power_meter(self):
        self.power_meter.disconnect()
        self.bnc_reference = None
        self._approved_unsafe_voltages.clear()
        self.power_reading_var.set("Arduino disconnected")
        self.refresh_global_detector_status()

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
            self.arduino_port_var.get(), self.arduino_baud_var.get(), self.arduino_duration_var.get(),
            self.arduino_scale_var.get(), self.arduino_offset_var.get(), self.arduino_unit_var.get(),
            self.arduino_stream_var.get(), self.arduino_ceiling_var.get(),
            self.arduino_jump_guard_var.get(),
            next(mode for mode, label in RANGE_TRACKING_LABELS.items()
                 if label == self.arduino_range_tracking_var.get()))

        def connect():
            self.power_meter.connect()
            return self.power_meter.settings["port"]

        def done():
            self.bnc_reference = None
            self.power_reading_var.set(f"Arduino connected on {self.power_meter.settings['port']}")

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
        self.refresh_global_detector_status()

    def device_connected_now(self, key):
        return {"board": self.controller.connected, "arduino": self.power_meter.connected,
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
        if not self.save_osa_output_switch_settings():
            return
        try:
            self.osa_output_switch.connect()
        except Exception as error:
            # PyVISA raises its own error types for GPIB faults.
            messagebox.showerror("OSA output switch", str(error), parent=self)
            return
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
        self.osa_output_switch.disconnect()
        self.osa_switch_status_var.set("OSA output switch disconnected")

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
        self.begin_activity("power_read", "Reading Arduino power...")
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
                    raise RuntimeError("HP range changed during every Arduino sample")
            except Exception as error:
                self.after(0, lambda error=error: self.power_read_failed(str(error)))
            else:
                self.after(0, lambda: self.show_current_power(reading, range_before))

        threading.Thread(target=acquire, daemon=True).start()

    def power_read_failed(self, error):
        self.finish_activity("power_read", "Arduino power read failed")
        self.read_power_button.configure(state="normal")
        messagebox.showerror("Arduino power read failed", error, parent=self)

    def show_current_power(self, reading, range_dbm):
        self.finish_activity("power_read", "Arduino power reading complete")
        self.read_power_button.configure(state="normal")
        dbm = self.bnc_reference.dbm_at(reading.raw_mean, range_dbm)
        self.power_reading_var.set(
            f"Current power: {'below ADC floor' if dbm is None else f'{dbm:.2f} dBm'} "
            f"(ADC mean {reading.raw_mean:.2f}, HP range {range_dbm:+d} dBm, "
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
