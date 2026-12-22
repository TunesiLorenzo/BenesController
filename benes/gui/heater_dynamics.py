"""Heater dynamics tab: aggressor toggle transients and the shared-ground (electrical) jump.

An aggressor heater changes the light at the detector in two ways. Its current
lifts the ground it shares with the other heaters of its stage, which at once
lowers their power (electrical, within the edge latency). Its heat then spreads
over tens to hundreds of milliseconds (thermal). The toggle test measures both
as averaged edges; the prediction computes the electrical part from the heater
circuit and the MZI calibration fits so the two can be told apart.

The tab can run in its own window. Its settings live in Tk variables created
once, so detaching or re-attaching rebuilds only the widgets.
"""

import json
import math
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from dataclasses import asdict

from benes.gui.theme import ACCENT, BG
from benes.gui.widgets import ScrollableFrame
from benes.hardware.osa_output_switch import OUTPUTS
from benes.measurements.electrical_jump import (DEFAULT_FAST_WINDOW_MS, draw_prediction, export_prediction,
                                                latest_fits, predict_jump, predict_scan, read_scan,
                                                write_prediction)
from benes.measurements.impulse_response import (draw_impulse, export_impulse_figure,
                                                 notched_impulse_result, run_impulse_response,
                                                 save_impulse_response, summarize_impulse)
from benes.measurements.light_check import DEFAULT_PAIRS as LIGHT_CHECK_PAIRS
from benes.measurements.light_check import create_folder as create_light_check_folder
from benes.measurements.light_check import plan_light_check, run_light_check
from benes.measurements.measurement_control import CalibrationStopped, check_stop, select_output, wait
from benes.measurements.mzi_probing import DEFAULT_MIN_LEAK_ORDER, plan_crosstalk, stage_distance
from benes.measurements.thermal_coupling import (DISTANCE_LABELS, create_folder, draw_coupling,
                                                 choose_fixed_range, confirm_fixed_range, find_quadrature,
                                                 kappa_by_distance, opposite_quadrature_endpoints,
                                                 probe_voltages, run_thermal_coupling, state_voltages)
from benes.measurements.toggle_transient import (DEFAULT_NOTCH_HZ, DEFAULT_NOTCH_WIDTH_HZ, draw_toggle,
                                                 export_figure, notched_result, plan_levels,
                                                 light_path_folder, plan_random_light_paths,
                                                 run_toggle_transient, save_toggle_transient,
                                                 scan_folder, summarize, switch_folder_name,
                                                 validate_detector_baseline,
                                                 write_light_path_plan, write_light_path_scan_settings,
                                                 write_scan_summary)
from benes.paths import app_dir

CALIBRATION_SUBFOLDER = "calibration"


def remaining_time_text(seconds):
    """Compact, rounded-up duration for live measurement estimates."""
    seconds = max(0, math.ceil(float(seconds)))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {seconds:02d} s"
    return f"{seconds} s"


class HeaterDynamicsMixin:
    """Mixed into ``BenesApp``; relies on the state it sets up."""

    # ------------------------------------------------------------------ tab and window

    def build_heater_dynamics_tab(self):
        self.init_toggle_state()
        self.init_impulse_state()
        self.init_electrical_state()
        self.init_coupling_state()
        self.heater_dynamics_window = None
        self.heater_dynamics_content = None
        self.place_heater_dynamics(self.heater_dynamics_tab, detached=False)

    def place_heater_dynamics(self, parent, detached):
        """Build the whole panel inside ``parent``."""
        content = ttk.Frame(parent)
        content.pack(fill="both", expand=True, padx=18, pady=(12, 12))
        self.heater_dynamics_content = content
        header = ttk.Frame(content)
        header.pack(fill="x")
        ttk.Label(header, text="Aggressor heaters: electrical ground jump and heat", font=("Segoe UI", 12, "bold")).pack(
            side="left")
        ttk.Button(header, text="Attach to main window" if detached else "Open in own window",
                   command=self.attach_heater_dynamics if detached else self.detach_heater_dynamics).pack(side="right")
        self.build_toggle_transient(content)
        self.build_impulse_response(content)
        self.build_electrical_jump(content)
        self.build_thermal_coupling(content)

    def heater_dynamics_busy(self):
        return self.toggle_test_running or self.coupling_running

    def detach_heater_dynamics(self):
        if self.heater_dynamics_window is not None:
            self.heater_dynamics_window.lift()
            return
        if self.heater_dynamics_busy():
            messagebox.showinfo("Heater dynamics", "Wait for the toggle test to finish", parent=self)
            return
        self.heater_dynamics_content.destroy()
        placeholder = ttk.Frame(self.heater_dynamics_tab)
        placeholder.pack(fill="both", expand=True, padx=18, pady=18)
        ttk.Label(placeholder, text="Heater dynamics is open in its own window.").pack(anchor="w")
        ttk.Button(placeholder, text="Bring it back here", command=self.attach_heater_dynamics).pack(
            anchor="w", pady=(8, 0))
        self.heater_dynamics_placeholder = placeholder
        window = tk.Toplevel(self)
        window.title("Heater dynamics")
        window.configure(bg=BG)
        window.geometry(f"{min(1400, self.winfo_screenwidth() - 80)}x{min(980, self.winfo_screenheight() - 120)}")
        window.minsize(620, 400)
        scroller = ScrollableFrame(window, background=BG)
        scroller.pack(fill="both", expand=True)
        self.heater_dynamics_window = window
        self.place_heater_dynamics(scroller.inner, detached=True)
        window.protocol("WM_DELETE_WINDOW", self.attach_heater_dynamics)

    def attach_heater_dynamics(self):
        if self.heater_dynamics_window is None:
            return
        if self.heater_dynamics_busy():
            messagebox.showinfo("Heater dynamics", "Wait for the toggle test to finish", parent=self.heater_dynamics_window)
            return
        self.heater_dynamics_window.destroy()
        self.heater_dynamics_window = None
        self.heater_dynamics_placeholder.destroy()
        self.place_heater_dynamics(self.heater_dynamics_tab, detached=False)

    def heater_dynamics_parent(self):
        """The window that holds the panel, for dialogs."""
        return self.heater_dynamics_window or self

    # ------------------------------------------------------------------ toggle test

    def init_toggle_state(self):
        """Settings of the toggle test; they outlive the widgets, which are rebuilt on detach."""
        self.toggle_output_var = tk.StringVar(value="Keep current")
        self.toggle_low_var = tk.StringVar(value="0")
        self.toggle_high_var = tk.StringVar(value="")
        self.toggle_half_ms_var = tk.StringVar(value="50")
        self.toggle_cycles_var = tk.StringVar(value="200")
        self.path_scan_folder_var = tk.StringVar(value=str(app_dir() / "Results" / "Light_path_scan"))
        # Empty follows the chosen half-period, which is already the user's
        # estimate of how long the heater response needs to settle.
        self.path_restore_ms_var = tk.StringVar(value="")
        # One period of the ~41.7 Hz vibration line, so every edge lands at a random vibration phase.
        self.toggle_jitter_ms_var = tk.StringVar(value="24")
        self.toggle_notch_var = tk.BooleanVar(value=False)
        self.toggle_notch_hz_var = tk.StringVar(value=", ".join(f"{value:g}" for value in DEFAULT_NOTCH_HZ))
        self.toggle_latency_ms_var = tk.StringVar(value="1.0")
        self.toggle_self_tau_ms_var = tk.StringVar(value="0.5")
        self.toggle_xt_tau_ms_var = tk.StringVar(value="1.0")
        self.toggle_last_result = None
        self.toggle_status_var = tk.StringVar(
            value="Captures the DSO-X waveform while the selected switches toggle, then averages every edge.")
        self.toggle_stop = None
        self.toggle_test_running = False
        for variable in (self.toggle_latency_ms_var, self.toggle_self_tau_ms_var, self.toggle_xt_tau_ms_var):
            variable.trace_add("write", lambda *_: self.plot_toggle_transient(self.toggle_last_result))
        self.toggle_selected_names = ()
        self.toggle_canvas = None
        self.toggle_switch_list = None
        # Hide the MZIs that route the detected light: toggling them switches it, not crosstalk.
        self.toggle_off_path_var = tk.BooleanVar(value=True)
        self.toggle_path_var = tk.StringVar()
        for variable in (self.toggle_off_path_var, self.toggle_output_var):
            variable.trace_add("write", lambda *_: self.refresh_toggle_switch_list())

    def init_impulse_state(self):
        """Settings for an automatically routed aggressor-to-victim impulse probe."""
        names = tuple(self.network.switches)
        self.impulse_aggressor_var = tk.StringVar(value=names[1] if len(names) > 1 else names[0])
        self.impulse_victim_var = tk.StringVar(value=names[0])
        self.impulse_pair_plan_var = tk.StringVar(value="Choose an aggressor and victim.")
        self.impulse_settle_ms_var = tk.StringVar(value="300")
        self.impulse_width_ms_var = tk.StringVar(value="5")
        self.impulse_recovery_ms_var = tk.StringVar(value="200")
        self.impulse_repeats_var = tk.StringVar(value="100")
        self.impulse_baseline_repeats_var = tk.StringVar(value="50")
        self.impulse_jitter_ms_var = tk.StringVar(value="24")
        self.impulse_status_var = tk.StringVar(
            value="Uses the output, selected aggressors, low/high levels and optional notch above.")
        self.impulse_last_result = None
        self.impulse_last_baseline = None
        self.impulse_canvas = None
        for variable in (self.impulse_aggressor_var, self.impulse_victim_var):
            variable.trace_add("write", lambda *_: self.refresh_impulse_pair_plan())

    def remember_toggle_selection(self):
        self.toggle_selected_names = tuple(self.toggle_switch_list.get(index)
                                           for index in self.toggle_switch_list.curselection())

    def toggle_light_path(self):
        """(output, input, MZIs) of the light reaching the toggle output, 1-based, or None when unknown."""
        output = self.toggle_output_var.get()
        output = self.osa_output_switch.routed_output if output == "Keep current" else int(output)
        if output is None:
            return None
        source = self.network.mapping().index(int(output) - 1)
        return int(output), source + 1, tuple(name for name, _ in self.network.trace(source).states)

    def refresh_toggle_switch_list(self):
        """List the switches to toggle; with the filter on, only those off the lit path."""
        listbox = getattr(self, "toggle_switch_list", None)
        if listbox is None or not listbox.winfo_exists():
            return
        light = self.toggle_light_path()
        if light is None:
            self.toggle_path_var.set("Output unknown: choose one above or route the JDSU. All switches listed.")
            hidden = ()
        else:
            output, source, path = light
            hidden = path if self.toggle_off_path_var.get() else ()
            self.toggle_path_var.set(f"Light to output {output}: input {source} → {' → '.join(path)}"
                                     + (" (hidden)" if hidden else ""))
        shown = [name for name in self.network.switches if name not in hidden]
        if list(listbox.get(0, "end")) != shown:
            listbox.delete(0, "end")
            for name in shown:
                listbox.insert("end", name)
        listbox.selection_clear(0, "end")
        for index, name in enumerate(shown):
            if name in self.toggle_selected_names:
                listbox.selection_set(index)

    def build_toggle_transient(self, page):
        """Drive square toggles and average the optical response."""
        box = ttk.LabelFrame(page, text="Heater toggle transient", padding=(18, 12))
        box.pack(fill="both", expand=True, pady=(12, 0))
        controls = ttk.Frame(box)
        controls.pack(side="left", fill="y")
        ttk.Label(controls, text="Output (JDSU)").grid(row=0, column=0, sticky="w")
        ttk.Combobox(controls, textvariable=self.toggle_output_var, state="readonly", width=12,
                     values=("Keep current",) + tuple(map(str, OUTPUTS))).grid(row=0, column=1, sticky="w", pady=2)
        label = ttk.Frame(controls)
        label.grid(row=1, column=0, sticky="nw", pady=(6, 0))
        ttk.Label(label, text="Switches to toggle").pack(anchor="w")
        ttk.Checkbutton(label, text="Only off the light path", variable=self.toggle_off_path_var).pack(
            anchor="w", pady=(4, 0))
        ttk.Label(label, textvariable=self.toggle_path_var, wraplength=150, foreground="#9baec6").pack(
            anchor="w", pady=(4, 0))
        self.toggle_switch_list = tk.Listbox(controls, selectmode="extended", exportselection=False,
                                             height=8, width=12)
        self.toggle_switch_list.bind("<<ListboxSelect>>", lambda _event: self.remember_toggle_selection())
        self.toggle_switch_list.grid(row=1, column=1, sticky="nw", pady=(6, 0))
        self.refresh_toggle_switch_list()
        for row, (label, variable) in enumerate((("Low [V]", self.toggle_low_var),
                                                 ("High [V] (blank = bar cal.)", self.toggle_high_var),
                                                 ("Half-period [ms]", self.toggle_half_ms_var),
                                                 ("Cycles", self.toggle_cycles_var),
                                                 ("Random extra delay [ms] (together)", self.toggle_jitter_ms_var),
                                                 ("Marker: edge latency [ms]", self.toggle_latency_ms_var),
                                                 ("Marker: self-heating τ [ms]", self.toggle_self_tau_ms_var),
                                                 ("Marker: crosstalk τ [ms]", self.toggle_xt_tau_ms_var),
                                                 ("DSO-X max mean [V]", self.hp_bnc_high_adc_var)), start=2):
            ttk.Label(controls, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(controls, textvariable=variable, width=10).grid(row=row, column=1, sticky="w", pady=2)
        ttk.Checkbutton(controls, text="Notch vibration [Hz]", variable=self.toggle_notch_var,
                        command=lambda: self.plot_toggle_transient(self.toggle_last_result)).grid(
            row=12, column=0, sticky="w", pady=2)
        notch_entry = ttk.Entry(controls, textvariable=self.toggle_notch_hz_var, width=16)
        notch_entry.grid(row=12, column=1, sticky="w", pady=2)
        notch_entry.bind("<Return>", lambda _event: self.plot_toggle_transient(self.toggle_last_result))
        notch_entry.bind("<FocusOut>", lambda _event: self.plot_toggle_transient(self.toggle_last_result))
        buttons = ttk.Frame(controls)
        buttons.grid(row=13, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.toggle_start_button = ttk.Button(buttons, text="Toggle together", style="Accent.TButton",
                                              command=lambda: self.start_toggle_transient(scan=False))
        self.toggle_start_button.pack(side="left")
        self.toggle_scan_button = ttk.Button(buttons, text="Aggressor scan (each alone)",
                                             command=lambda: self.start_toggle_transient(scan=True))
        self.toggle_scan_button.pack(side="left", padx=(6, 0))
        self.toggle_stop_button = ttk.Button(buttons, text="Stop", state="disabled",
                                             command=self.stop_toggle_transient)
        self.toggle_stop_button.pack(side="left", padx=6)
        ttk.Label(controls, text="Light-path scan save folder").grid(row=14, column=0, sticky="w", pady=(8, 2))
        path_folder = ttk.Frame(controls)
        path_folder.grid(row=14, column=1, sticky="w", pady=(8, 2))
        ttk.Entry(path_folder, textvariable=self.path_scan_folder_var, width=20).pack(side="left")
        ttk.Button(path_folder, text="Browse…", command=self.choose_path_scan_folder).pack(side="left", padx=(4, 0))
        ttk.Label(controls, text="Path restore [ms] (blank = half-period)").grid(
            row=15, column=0, sticky="w", pady=2)
        ttk.Entry(controls, textvariable=self.path_restore_ms_var, width=10).grid(
            row=15, column=1, sticky="w", pady=2)
        self.path_scan_button = ttk.Button(controls, text="Random light-path scan",
                                           command=self.start_random_light_path_scan)
        self.path_scan_button.grid(row=16, column=0, columnspan=2, sticky="w", pady=(4, 0))
        if self.toggle_test_running:
            for button in (self.toggle_start_button, self.toggle_scan_button, self.path_scan_button):
                button.configure(state="disabled")
            self.toggle_stop_button.configure(state="normal" if self.toggle_stop is not None else "disabled")
        ttk.Label(controls, textvariable=self.toggle_status_var, wraplength=260, foreground="#9baec6").grid(
            row=17, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(controls, text="Aggressor scan square-toggles each selected switch alone between Low and High. "
                                 "Random light-path scan measures 18 paths: for every input it randomly chooses "
                                 "one output from each final-stage pair (1/2, 3/4, 5/6), applies the calibrated "
                                 "path states, holds every off-path MZI at 0 V, then square-toggles those MZIs "
                                 "one at a time. Before every aggressor it restores the complete path and waits "
                                 "Path restore; blank uses one Half-period. Random delay applies only to Toggle together. "
                                 "Uses DSO-X captures with a fixed HP range. USB and board latency add "
                                 "delay and jitter before voltage changes. Markers are expectations "
                                 "drawn on square-toggle plots, not fits. "
                                 "The notch only affects plots: saved traces stay raw, and scans also get an "
                                 "overlay_notch.png. Each random path gets a date-time-inputX-outputY folder "
                                 "under the save folder selected above.",
                  wraplength=260, foreground="#9baec6").grid(row=18, column=0, columnspan=2, sticky="w", pady=(6, 0))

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
        self.plot_toggle_transient(self.toggle_last_result)

    def build_impulse_response(self, page):
        """Auto-route a victim at quadrature, then pulse one isolated aggressor."""
        box = ttk.LabelFrame(page, text="Heater impulse response", padding=(18, 12))
        box.pack(fill="both", expand=True, pady=(12, 0))
        controls = ttk.Frame(box)
        controls.pack(side="left", fill="y")
        names = tuple(self.network.switches)
        for row, (label, variable) in enumerate((("Aggressor", self.impulse_aggressor_var),
                                                  ("Victim", self.impulse_victim_var))):
            ttk.Label(controls, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Combobox(controls, textvariable=variable, values=names, state="readonly", width=10).grid(
                row=row, column=1, sticky="w", pady=2)
        ttk.Label(controls, textvariable=self.impulse_pair_plan_var, wraplength=280,
                  foreground="#9baec6").grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 6))
        for row, (label, variable) in enumerate((
                ("Quadrature settle [ms]", self.impulse_settle_ms_var),
                ("Pulse width [ms]", self.impulse_width_ms_var),
                ("Recovery [ms]", self.impulse_recovery_ms_var),
                ("Repeats", self.impulse_repeats_var),
                ("Baseline periods", self.impulse_baseline_repeats_var),
                ("Random extra delay [ms]", self.impulse_jitter_ms_var)), start=3):
            ttk.Label(controls, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(controls, textvariable=variable, width=10).grid(row=row, column=1, sticky="w", pady=2)
        buttons = ttk.Frame(controls)
        buttons.grid(row=9, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.impulse_start_button = ttk.Button(buttons, text="Auto-bias & launch", style="Accent.TButton",
                                               command=self.start_impulse_response)
        self.impulse_start_button.pack(side="left")
        self.impulse_stop_button = ttk.Button(buttons, text="Stop", state="disabled",
                                              command=self.stop_impulse_response)
        self.impulse_stop_button.pack(side="left", padx=6)
        if self.toggle_test_running:
            self.impulse_start_button.configure(state="disabled")
            self.impulse_stop_button.configure(state="normal" if self.toggle_stop is not None else "disabled")
        ttk.Label(controls, textvariable=self.impulse_status_var, wraplength=280,
                  foreground="#9baec6").grid(row=10, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(controls, text=(
            "Automatically chooses an isolated optical probe, selects its JDSU output and Newport input, and "
            "measures the victim's bright/dark midpoint and local slope. The aggressor pulses from its lower to "
            "higher calibrated voltage while the victim remains at quadrature. The HP range is fixed automatically. "
            "The Arduino A0 trace is aligned at pulse-on, baseline-subtracted and averaged. "
            "Recovery should cover the complete thermal tail (about 5 tau). "
            "Afterward, baseline periods repeat the same timing and PC writes while holding the aggressor low, "
            "giving a directly comparable noise/vibration trace. Set baseline periods to 0 to skip it. "
            "The physical edge follows t = 0 by the USB/board latency. The previous heaters, lasers and HP settings "
            "are restored. Raw and averaged CSV, settings JSON and a PNG are saved in aggressor_toggle."),
            wraplength=280, foreground="#9baec6").grid(
                row=11, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.refresh_impulse_pair_plan()

        self.impulse_canvas = None
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
            from matplotlib.figure import Figure
        except ImportError:
            ttk.Label(box, text="Install matplotlib to plot the impulse; results are still saved.").pack(side="left")
            return
        figure = Figure(figsize=(11, 4), dpi=100)
        self.impulse_axes = figure.subplots(1, 3)
        figure.tight_layout()
        self.impulse_canvas = FigureCanvasTkAgg(figure, master=box)
        self.impulse_canvas.get_tk_widget().pack(side="left", fill="both", expand=True, padx=(12, 0))
        self.plot_impulse_response(self.impulse_last_result)

    def impulse_pair_plan(self):
        """Return the single isolated probe group for the selected aggressor/victim."""
        aggressor = self.impulse_aggressor_var.get()
        victim = self.impulse_victim_var.get()
        if aggressor == victim:
            raise ValueError("Aggressor and victim must be different MZIs")
        everything = tuple(range(self.network.size))
        plan = plan_crosstalk(
            self.network, [victim], [aggressor], everything, everything,
            known=self.calibrated_switches(), min_leak_order=DEFAULT_MIN_LEAK_ORDER)
        for group in plan.groups:
            if aggressor in group.aggressors:
                return group
        reason = plan.uncovered.get((aggressor, victim), "no isolated probe was found")
        raise ValueError(f"{aggressor} -> {victim} is not measurable: {reason}")

    def refresh_impulse_pair_plan(self):
        """Preview the automatically selected optical route without touching hardware."""
        variable = getattr(self, "impulse_pair_plan_var", None)
        if variable is None:
            return
        try:
            group = self.impulse_pair_plan()
            order = group.leak_order(self.impulse_aggressor_var.get())
            distance = stage_distance(self.network, self.impulse_aggressor_var.get(), group.probe.name)
            variable.set(f"{group.probe.describe()} | stage distance {distance}, leak order {order}")
        except (KeyError, TypeError, ValueError) as error:
            variable.set(str(error))

    def toggle_dataset_root(self):
        """The initialized dataset folder from the Dataset tab, or None."""
        variable = getattr(self, "dataset_folder_var", None)
        value = variable.get().strip() if variable is not None else ""
        return Path(value) if value and (Path(value) / "benes_dataset.json").is_file() else None

    def dynamics_detector_high(self):
        """Upper useful DSO-X voltage for selecting the HP analog-output range."""
        try:
            value = float(self.hp_bnc_high_adc_var.get())
        except (AttributeError, TypeError, ValueError):
            raise ValueError("Enter a valid DSO-X max mean voltage in Heater dynamics") from None
        ceiling = float(self.power_meter.ceiling)
        if not math.isfinite(value) or not 0 < value < ceiling:
            raise ValueError(f"DSO-X upper voltage must be between 0 and the {ceiling:g} V ceiling")
        return value

    def choose_path_scan_folder(self):
        """Choose the parent directory that will receive one folder per light path."""
        current = Path(self.path_scan_folder_var.get().strip() or app_dir() / "Results")
        initial = current if current.is_dir() else current.parent
        folder = filedialog.askdirectory(parent=self.heater_dynamics_parent(),
                                         title="Random light-path scan save folder",
                                         initialdir=initial)
        if folder:
            self.path_scan_folder_var.set(folder)

    def start_toggle_transient(self, scan=False):
        """Toggle selected heaters while one routed input illuminates the DSO-X detector."""
        try:
            if self.measurement_busy() or self.toggle_test_running:
                raise RuntimeError("Wait for the current measurement to finish")
            if not self.controller.connected:
                raise RuntimeError("Connect the voltage board first")
            if not self.power_meter.connected or self.power_meter.settings["stream_format"] != "raw":
                raise RuntimeError("Connect the DSO-X 2022A waveform detector first")
            if not self.osa_output_switch.connected:
                raise RuntimeError("Connect the JDSU output switch first")
            if not self.newport_controller.connected:
                raise RuntimeError("Connect the Newport laser controller first")
            self.laser_bank.configure({port: variable.get() for port, variable in self.laser_slot_vars.items()},
                                      self.laser_settle_var.get())
            names = [self.toggle_switch_list.get(index) for index in self.toggle_switch_list.curselection()]
            lows, highs = plan_levels(names, self.toggle_low_var.get(), self.toggle_high_var.get(),
                                      self.controller.settings["calibration"])
            cycles = int(self.toggle_cycles_var.get())
            if not 1 <= cycles <= 10000:
                raise ValueError("Cycles must be between 1 and 10000")
            half_s = float(self.toggle_half_ms_var.get()) / 1000
            if scan:
                jitter_s = 0.0
            else:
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
                        parent=self.heater_dynamics_parent()):
                    return
            requested_output = self.toggle_output_var.get()
            output = (self.osa_output_switch.routed_output if requested_output == "Keep current"
                      else int(requested_output))
            if output is None:
                raise RuntimeError("Choose a JDSU output; there is no current routed output")
            try:
                source = self.network.mapping().index(output - 1)
            except ValueError as error:
                raise RuntimeError(f"No input reaches output {output} in the selected switch states") from error
            self.confirm_voltage_sweep(sorted(set(lows.values()) | set(highs.values())), names=names)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Toggle transient", str(error), parent=self.heater_dynamics_parent())
            return
        groups = [[name] for name in names] if scan else [names]
        dataset_root = self.toggle_dataset_root()
        context = {
            "input": source + 1,
            "output": output,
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
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="disabled")
        if hasattr(self, "impulse_start_button"):
            self.impulse_start_button.configure(state="disabled")
        self.toggle_stop_button.configure(state="normal")
        run_times = [half_s * (2 * cycles + 1) + cycles * jitter_s for _ in groups]
        total_s = sum(run_times)
        self.toggle_status_var.set(f"{'Scanning' if scan else 'Toggling'} {', '.join(names)} for {total_s:.1f} s...")
        self.begin_activity("toggle_transient", "Heater toggle transient...", total=total_s)
        stop = self.toggle_stop

        def worker():
            folder = error = None
            results, rows = [], []
            lasers_started = False
            previous_output = self.osa_output_switch.routed_output
            try:
                # Establish one unambiguous optical path before acquiring.  begin()
                # snapshots the rack and turns every mapped laser off; light_only()
                # then enables just the input routed to the selected JDSU output.
                lasers_started = True
                self.laser_bank.begin()
                self.osa_output_switch.select_output(output)
                self.laser_bank.light_only(source)
                kind = "aggressor_scan" if scan else "toggle_" + "-".join(map(switch_folder_name, names))
                folder = scan_folder(dataset_root, app_dir() / "Results", kind, context["output"])
                for number, group in enumerate(groups):
                    if stop.is_set():
                        break
                    label = "+".join(group)
                    run_s = run_times[number]
                    done_before = sum(run_times[:number])

                    def progress(elapsed, samples, label=label, done_before=done_before):
                        self.after(0, lambda: self.update_activity(
                            "toggle_transient", done=done_before + elapsed,
                            detail=f"Toggle {label}: {elapsed:.1f}/{run_s:.1f} s, {samples:,} samples"))

                    target = folder / switch_folder_name(label) if scan else folder
                    row = {"aggressor": label, "low_v": lows[group[0]], "high_v": highs[group[0]],
                           "folder": target.name}
                    try:
                        if scan:
                            name = group[0]
                            result = run_toggle_transient(
                                self.power_meter, self.controller, {name: lows[name]}, {name: highs[name]},
                                half_s, cycles, stop=stop, progress=progress)
                        else:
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
                             f"{lows[group[0]]:g}↔{highs[group[0]]:g} V · "
                             f"half-period {half_s * 1000:g} ms")
                    if not scan and jitter_s:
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
                    unit = results[-1][1].get("signal_unit", "ADC") if results else "ADC"
                    write_scan_summary(folder, rows, markers, notch=notch, signal_unit=unit, waveform="square")
            except Exception as failure:
                error = str(failure)
            finally:
                restore_errors = []
                if lasers_started:
                    try:
                        self.laser_bank.finish()
                    except Exception as failure:
                        restore_errors.append(f"lasers: {failure}")
                if previous_output is not None and previous_output != output:
                    try:
                        self.osa_output_switch.select_output(previous_output)
                    except Exception as failure:
                        restore_errors.append(f"JDSU output: {failure}")
                if restore_errors:
                    restored = "Could not restore the optical path: " + "; ".join(restore_errors)
                    error = f"{error}; {restored}" if error else restored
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
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="normal")
        if hasattr(self, "impulse_start_button"):
            self.impulse_start_button.configure(state="normal")
        self.toggle_stop_button.configure(state="disabled")
        failed = [row for row in rows if row.get("error")]
        if error or not results:
            message = error or "; ".join(f"{row['aggressor']}: {row['error']}" for row in failed) or "Stopped"
            self.finish_activity("toggle_transient", "Heater toggle transient failed")
            self.toggle_status_var.set(f"Failed: {message}" + (f". Partial results: {folder}" if folder else ""))
            if error or failed:
                messagebox.showerror("Toggle transient", message, parent=self.heater_dynamics_parent())
            return
        label, result = results[-1]
        period_us = result["sample_period_s"] * 1e6
        event_label = "ramps" if result.get("waveform") == "triangle" else "edges"
        detail = (f"{len(results)} run(s); last ({label}): {len(result['values']):,} samples at {period_us:.1f} µs, "
                  f"{result['rising']['count']} rising / {result['falling']['count']} falling {event_label}")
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
        self.load_scan_into_prediction(folder)

    def start_random_light_path_scan(self):
        """Measure every off-path MZI on 18 random input/output light paths."""
        try:
            if self.measurement_busy() or self.toggle_test_running:
                raise RuntimeError("Wait for the current measurement to finish")
            if not self.controller.connected:
                raise RuntimeError("Connect the voltage board first")
            if not self.power_meter.connected or self.power_meter.settings["stream_format"] != "raw":
                raise RuntimeError("Connect the DSO-X 2022A waveform detector first")
            if not self.osa_output_switch.connected:
                raise RuntimeError("Connect the JDSU output switch first")
            if not self.newport_controller.connected:
                raise RuntimeError("Connect the Newport laser controller first")
            laser_slots = {port: variable.get() for port, variable in self.laser_slot_vars.items()}
            self.laser_bank.configure(laser_slots, self.laser_settle_var.get())
            parent_text = self.path_scan_folder_var.get().strip()
            if not parent_text:
                raise ValueError("Choose the light-path scan save folder")
            parent = Path(parent_text).expanduser()
            parent.mkdir(parents=True, exist_ok=True)
            if not parent.is_dir():
                raise ValueError("The light-path scan save destination is not a folder")
            plans = plan_random_light_paths(self.network)
            all_names = tuple(self.network.switches)
            lows, highs = plan_levels(all_names, self.toggle_low_var.get(), self.toggle_high_var.get(),
                                      self.controller.settings["calibration"])
            cycles = int(self.toggle_cycles_var.get())
            if not 1 <= cycles <= 10000:
                raise ValueError("Cycles must be between 1 and 10000")
            half_s = float(self.toggle_half_ms_var.get()) / 1000
            if not math.isfinite(half_s) or not 0.002 <= half_s <= 10:
                raise ValueError("Half-period must be between 2 ms and 10 s")
            restore_text = self.path_restore_ms_var.get().strip()
            restore_s = half_s if not restore_text else float(restore_text) / 1000
            if not math.isfinite(restore_s) or not 0 <= restore_s <= 600:
                raise ValueError("Path restore must be between 0 and 600000 ms")
            notch = self.toggle_notch()
            markers = self.toggle_markers_ms()
            detector_high = self.dynamics_detector_high()
            calibration = self.controller.settings["calibration"]
            for plan in plans:
                plan["voltages"] = {
                    name: (state_voltages(name, plan["states"][name], calibration)
                           if name in plan["states"] else 0.0)
                    for name in all_names
                }
                plan["aggressors"] = tuple(name for name in all_names if name not in plan["states"])
            levels = list(lows.values()) + list(highs.values())
            levels += [voltage for plan in plans for voltage in plan["voltages"].values()]
            self.confirm_voltage_sweep(sorted(set(levels)), names=all_names)
            plan_file = write_light_path_plan(parent, plans)
            total_runs = sum(len(plan["aggressors"]) for plan in plans)
            marker_settings = (None if markers is None else
                               dict(zip(("latency", "self_tau", "crosstalk_tau"), markers)))
            notch_settings = {
                "enabled": notch is not None,
                "frequencies_hz": [] if notch is None else list(notch[0]),
                "width_hz": None if notch is None else notch[1],
            }
            scan_settings = {
                "mode": "random_light_path_scan",
                "save_folder": str(parent.resolve()),
                "strategy": {
                    "inputs": list(range(1, self.network.size + 1)),
                    "paths_per_input": 3,
                    "output_pairs": [[1, 2], [3, 4], [5, 6]],
                    "output_choice": "one random output from each final-stage switch pair",
                    "route_choice": "one random physical route to each selected output",
                    "path_switches": "calibrated bar/cross voltage",
                    "off_path_switches": "0 V except the active aggressor",
                },
                "path_count": len(plans),
                "aggressor_run_count": total_runs,
                "waveform": "square",
                "requested_low_v": self.toggle_low_var.get(),
                "requested_high_v": self.toggle_high_var.get(),
                "resolved_low_v": lows,
                "resolved_high_v": highs,
                "half_period_ms": half_s * 1000,
                "cycles": cycles,
                "initial_low_periods": 1,
                "random_extra_delay_ms": 0.0,
                "path_restore_ms": restore_s * 1000,
                "path_restore_source": "half-period" if not restore_text else "explicit",
                "markers_ms": marker_settings,
                "notch": notch_settings,
                "detector": {
                    "name": "DSO-X 2022A",
                    "settings": dict(self.power_meter.settings),
                    "max_mean_v": detector_high,
                },
                "laser": {
                    "input_to_slot": {str(port): slot for port, slot in laser_slots.items()},
                    "settle_s": float(self.laser_settle_var.get()),
                },
                "voltage_calibration": calibration,
            }
            settings_file = write_light_path_scan_settings(plan_file, scan_settings)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Random light-path scan", str(error), parent=self.heater_dynamics_parent())
            return

        run_s = half_s * (2 * cycles + 1)
        total_s = total_runs * (run_s + restore_s)
        self.toggle_test_running = True
        self.toggle_stop = threading.Event()
        for button in (self.toggle_start_button, self.toggle_scan_button, self.path_scan_button):
            button.configure(state="disabled")
        if hasattr(self, "impulse_start_button"):
            self.impulse_start_button.configure(state="disabled")
        self.toggle_stop_button.configure(state="normal")
        self.toggle_status_var.set(
            f"Random light-path scan: 18 paths, {total_runs} off-path runs. "
            f"Path list saved as {plan_file.name}; settings as {settings_file.name}. "
            f"Estimated time remaining: {remaining_time_text(total_s)}")
        self.begin_activity("toggle_transient", "Random light-path scan...", total=total_s)
        stop = self.toggle_stop

        def worker():
            completed_paths = []
            last_result = None
            error = None
            lasers_started = False
            previous_output = self.osa_output_switch.routed_output
            previous_states = dict(self.network.states)
            previous_voltages = {
                name: self.controller.applied_voltages.get(name, self.controller.settings["voltage"][name])
                for name in self.network.switches
            }
            completed_s = 0.0
            completed_runs = 0
            scan_started = time.monotonic()

            def drive_path_paced(plan):
                """Apply a random route exactly like the manual route control.

                A complete 12-switch unpaced burst can overrun the voltage
                board's serial receive buffer.  Off-path switches are cleared
                first, then path switches are written one at a time through
                Board.send's normal pacing.
                """
                for name in plan["aggressors"]:
                    self.controller.drive_voltage(name, 0.0)
                for name in plan["switches"]:
                    self.controller.drive_voltage(name, plan["voltages"][name])

            def estimated_remaining(work_done):
                """Wall-clock estimate from completed and fractional aggressor runs."""
                if work_done <= 0:
                    return total_s
                elapsed = max(0.001, time.monotonic() - scan_started)
                return max(0.0, elapsed * (total_runs - work_done) / work_done)

            try:
                lasers_started = True
                self.laser_bank.begin()
                for path_number, plan in enumerate(plans, start=1):
                    if stop.is_set():
                        break
                    remaining = estimated_remaining(completed_runs)
                    self.after(0, lambda path_number=path_number, plan=plan, remaining=remaining:
                               self.toggle_status_var.set(
                                   f"Preparing path {path_number}/18: input {plan['input']} -> "
                                   f"output {plan['output']}. Estimated time remaining: "
                                   f"{remaining_time_text(remaining)}"))
                    source = plan["input"] - 1
                    output = plan["output"]
                    self.osa_output_switch.select_output(output)
                    # Establish the route in the dark.  The laser settling wait
                    # then also gives the static path heaters time to approach
                    # their operating point before the detector preflight.
                    drive_path_paced(plan)
                    full_states = {**dict.fromkeys(self.network.switches, True), **plan["states"]}
                    self.network.states = full_states
                    self.laser_bank.light_only(source)
                    baseline_v = validate_detector_baseline(
                        self.power_meter.read_current_power(duration_s=0.1), detector_high)
                    folder = light_path_folder(parent, plan["input"], output)
                    path_record = {
                        "mode": "random_light_path_scan",
                        "input": plan["input"],
                        "output": output,
                        "path_switches": list(plan["switches"]),
                        "path_states": {name: ("cross" if crossed else "bar")
                                        for name, crossed in plan["states"].items()},
                        "all_switch_states": {name: ("cross" if crossed else "bar")
                                              for name, crossed in full_states.items()},
                        "path_voltages": plan["voltages"],
                        "off_path_switches": list(plan["aggressors"]),
                        "aggressor_low_voltages": {name: lows[name] for name in plan["aggressors"]},
                        "aggressor_high_voltages": {name: highs[name] for name in plan["aggressors"]},
                        "detector_baseline_v": baseline_v,
                        "restore_delay_s": restore_s,
                        "light_path_plan": plan_file.name,
                        "scan_settings_file": settings_file.name,
                    }
                    (folder / "path.json").write_text(json.dumps(path_record, indent=2) + "\n", encoding="utf-8")
                    rows = []
                    path_results = []
                    for aggressor in plan["aggressors"]:
                        if stop.is_set():
                            break
                        # Make every run an independent "each alone" scan.  Reassert
                        # the complete optical path, force every off-path MZI back to
                        # 0 V, and let any response from the previous aggressor decay.
                        drive_path_paced(plan)
                        if restore_s:
                            self.after(0, lambda path_number=path_number, plan=plan, aggressor=aggressor:
                                       self.toggle_status_var.set(
                                           f"Restoring path {path_number}/18, input {plan['input']} -> "
                                           f"output {plan['output']}, before {aggressor}"))
                            wait(restore_s, stop, time.sleep)
                        completed_s += restore_s
                        self.after(0, lambda done=completed_s: self.update_activity(
                            "toggle_transient", done=done, detail="Path restored; starting isolated aggressor"))
                        done_before = completed_s
                        runs_before = completed_runs

                        def progress(elapsed, samples, aggressor=aggressor, done_before=done_before,
                                     runs_before=runs_before, path_number=path_number,
                                     input_port=plan["input"], output=output):
                            work_done = runs_before + min(1.0, max(0.0, elapsed / run_s))
                            remaining = estimated_remaining(work_done)
                            detail = (f"Path {path_number}/18, input {input_port} -> output {output}, "
                                      f"{aggressor}: {elapsed:.1f}/{run_s:.1f} s, {samples:,} samples")

                            def show_progress():
                                self.update_activity("toggle_transient", done=done_before + elapsed, detail=detail)
                                self.toggle_status_var.set(
                                    f"{detail}. Estimated time remaining: {remaining_time_text(remaining)}")

                            self.after(0, show_progress)

                        target = folder / switch_folder_name(aggressor)
                        row = {"aggressor": aggressor, "low_v": lows[aggressor],
                               "high_v": highs[aggressor], "folder": target.name}
                        try:
                            result = run_toggle_transient(
                                self.power_meter, self.controller, {aggressor: lows[aggressor]},
                                {aggressor: highs[aggressor]}, half_s, cycles, stop=stop, progress=progress)
                        except Exception as failure:
                            row["error"] = str(failure)
                            rows.append(row)
                            completed_s += run_s
                            completed_runs += 1
                            continue
                        finally:
                            # Do not rely only on the toggled channel's local restore:
                            # reassert the whole route so the next run starts from the
                            # exact saved path configuration even after a failed run.
                            drive_path_paced(plan)
                        context = {**path_record, "aggressors": [aggressor], "jitter_ms": 0.0,
                                   "markers_ms": (None if markers is None else
                                                  dict(zip(("latency", "self_tau", "crosstalk_tau"), markers))),
                                   "switch_states": path_record["all_switch_states"],
                                   "applied_voltages": plan["voltages"]}
                        save_toggle_transient(result, target, context)
                        title = (f"Input {plan['input']} -> output {output} | aggressor {aggressor} | "
                                 f"{lows[aggressor]:g}<->{highs[aggressor]:g} V | "
                                 f"half-period {half_s * 1000:g} ms")
                        export_figure(result, target / "toggle_edges.png", markers, title)
                        if notch is not None:
                            filtered = notched_result(result, *notch)
                            applied = ", ".join(f"{value:g}" for value in filtered["notch"]["freqs_hz"]) or "none"
                            export_figure(filtered, target / "toggle_edges_notch.png", markers,
                                          f"{title} | notch {applied} Hz")
                        row.update(summarize(result), rising_edges=result["rising"]["count"],
                                   falling_edges=result["falling"]["count"],
                                   jump_flags=len(result["jump_indices"]))
                        rows.append(row)
                        path_results.append((aggressor, result))
                        last_result = (f"input {plan['input']} -> output {output}: {aggressor}", result)
                        completed_s += run_s
                        completed_runs += 1
                    unit = path_results[-1][1].get("signal_unit", "ADC") if path_results else "ADC"
                    write_scan_summary(folder, rows, markers, notch=notch, signal_unit=unit, waveform="square")
                    if len(path_results) == len(plan["aggressors"]):
                        completed_paths.append(folder)
            except CalibrationStopped:
                pass
            except Exception as failure:
                error = str(failure)
            finally:
                restore_errors = []
                try:
                    for name, voltage in previous_voltages.items():
                        self.controller.drive_voltage(name, voltage)
                except Exception as failure:
                    restore_errors.append(f"switch voltages: {failure}")
                self.network.states = previous_states
                if lasers_started:
                    try:
                        self.laser_bank.finish()
                    except Exception as failure:
                        restore_errors.append(f"lasers: {failure}")
                if previous_output is not None and previous_output != self.osa_output_switch.routed_output:
                    try:
                        self.osa_output_switch.select_output(previous_output)
                    except Exception as failure:
                        restore_errors.append(f"JDSU output: {failure}")
                if restore_errors:
                    restored = "Could not restore the bench: " + "; ".join(restore_errors)
                    error = f"{error}; {restored}" if error else restored
            self.after(0, lambda: self.finish_random_light_path_scan(
                last_result, completed_paths, error, parent, total_runs))

        threading.Thread(target=worker, daemon=True).start()

    def finish_random_light_path_scan(self, last_result, completed_paths, error, parent, total_runs):
        """Restore the toggle controls and display the last random-path result."""
        self.toggle_test_running = False
        self.toggle_stop = None
        for button in (self.toggle_start_button, self.toggle_scan_button, self.path_scan_button):
            button.configure(state="normal")
        if hasattr(self, "impulse_start_button"):
            self.impulse_start_button.configure(state="normal")
        self.toggle_stop_button.configure(state="disabled")
        if error:
            self.finish_activity("toggle_transient", "Random light-path scan failed")
            self.toggle_status_var.set(f"Failed: {error}. Partial results: {parent}")
            messagebox.showerror("Random light-path scan", error, parent=self.heater_dynamics_parent())
            return
        if last_result is None:
            self.finish_activity("toggle_transient", "Random light-path scan stopped")
            self.toggle_status_var.set(f"Stopped. Partial results: {parent}")
            return
        label, result = last_result
        completed = len(completed_paths)
        state = "completed" if completed == 18 else "stopped"
        detail = f"{state}: {completed}/18 paths; planned {total_runs} off-path runs. Saved under {parent}"
        self.toggle_status_var.set(detail)
        self.finish_activity("toggle_transient", f"Random light-path scan {state}: {completed}/18 paths")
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
        markers = None if result.get("waveform") == "triangle" else self.toggle_markers_ms()
        draw_toggle(self.toggle_axes, result, markers, colors={"rise": ACCENT}, title=title)
        self.toggle_canvas.figure.tight_layout()
        self.toggle_canvas.draw_idle()

    # ------------------------------------------------------------------ impulse response

    def start_impulse_response(self):
        """Auto-route and bias a victim, then measure one aggressor's finite impulse."""
        try:
            if self.measurement_busy() or self.toggle_test_running:
                raise RuntimeError("Wait for the current measurement to finish")
            if not self.controller.connected:
                raise RuntimeError("Connect the voltage board first")
            if not self.power_meter.connected or self.power_meter.settings["stream_format"] != "raw":
                raise RuntimeError("Connect the Arduino with the raw optical stream first")
            if not self.osa_output_switch.connected:
                raise RuntimeError("Connect the JDSU output switch: the victim probe selects its own output")
            if not self.newport_controller.connected:
                raise RuntimeError("Connect the Newport laser controller: the victim probe lights its own input")
            if self.hp_meter_busy:
                raise RuntimeError("Stop the HP meter stream or test first: the impulse run fixes its range")
            hp_options = self.hp_meter_options()
            hp_channel = 1 if hp_options["channel"] == "A" else 2
            detector_high = self.dynamics_detector_high()
            self.laser_bank.configure({port: variable.get() for port, variable in self.laser_slot_vars.items()},
                                      self.laser_settle_var.get())
            group = self.impulse_pair_plan()
            probe = group.probe
            aggressor = self.impulse_aggressor_var.get()
            victim = self.impulse_victim_var.get()
            calibration = self.controller.settings["calibration"]
            background = probe_voltages(probe, calibration)
            bright_v = state_voltages(victim, probe.bright_crossed, calibration)
            dark_v = state_voltages(victim, not probe.bright_crossed, calibration)
            aggressor_states = (state_voltages(aggressor, True, calibration),
                                state_voltages(aggressor, False, calibration))
            low_v, high_v = min(aggressor_states), max(aggressor_states)
            if high_v <= low_v:
                raise ValueError(f"{aggressor} has identical calibrated cross and bar voltages")
            pulse_s = float(self.impulse_width_ms_var.get()) / 1000
            recovery_s = float(self.impulse_recovery_ms_var.get()) / 1000
            repeats = int(self.impulse_repeats_var.get())
            baseline_repeats = int(self.impulse_baseline_repeats_var.get())
            jitter_s = float(self.impulse_jitter_ms_var.get() or 0) / 1000
            settle_s = float(self.impulse_settle_ms_var.get()) / 1000
            # Validate all timing before changing an instrument.
            if not math.isfinite(pulse_s) or not 0.002 <= pulse_s <= 5:
                raise ValueError("Pulse width must be between 2 and 5000 ms")
            if not math.isfinite(recovery_s) or not 0.002 <= recovery_s <= 30:
                raise ValueError("Recovery must be between 2 and 30000 ms")
            if not 1 <= repeats <= 10000:
                raise ValueError("Repeats must be between 1 and 10000")
            if not 0 <= baseline_repeats <= 10000:
                raise ValueError("Baseline periods must be between 0 and 10000")
            if not math.isfinite(jitter_s) or not 0 <= jitter_s <= 5:
                raise ValueError("Random extra delay must be between 0 and 5000 ms")
            if not math.isfinite(settle_s) or not 0 <= settle_s <= 10:
                raise ValueError("Quadrature settle must be between 0 and 10000 ms")
            notch = self.toggle_notch()
            markers = self.toggle_markers_ms()
            levels = list(background.values()) + [bright_v, dark_v, low_v, high_v]
            self.confirm_voltage_sweep(levels, names=list(self.network.switches))
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Heater impulse", str(error), parent=self.heater_dynamics_parent())
            return

        dataset_root = self.toggle_dataset_root()
        self.toggle_test_running = True
        self.hp_meter_busy = "heater_impulse"
        self.refresh_hp_connection_buttons()
        self.toggle_stop = threading.Event()
        for button in (self.toggle_start_button, self.toggle_scan_button, self.impulse_start_button):
            button.configure(state="disabled")
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="disabled")
        self.impulse_stop_button.configure(state="normal")
        active_expected_s = (recovery_s + repeats * (pulse_s + recovery_s)
                             + max(0, repeats - 1) * jitter_s / 2)
        baseline_expected_s = (0 if not baseline_repeats else recovery_s
                               + baseline_repeats * (pulse_s + recovery_s)
                               + max(0, baseline_repeats - 1) * jitter_s / 2)
        expected_s = active_expected_s + baseline_expected_s
        label = f"{aggressor} -> {victim}"
        self.impulse_status_var.set(f"Preparing {label}: routing the probe and finding quadrature...")
        self.begin_activity("heater_impulse", f"Preparing impulse {label}...", total=expected_s)
        stop = self.toggle_stop

        def progress(elapsed, samples):
            self.after(0, lambda: self.update_activity(
                "heater_impulse", done=elapsed,
                detail=f"Impulse {label}: {elapsed:.1f}/{active_expected_s:.1f} s, {samples:,} samples"))

        def worker():
            folder = result = baseline = error = baseline_error = None
            release = hp = bias = fixed_range = None
            lasers_started = False
            previous_output = self.osa_output_switch.routed_output
            previous = {name: self.controller.applied_voltages.get(
                name, self.controller.settings["voltage"][name]) for name in self.network.switches}
            try:
                hp, release = self.acquire_hp_meter(hp_options, configure=False)
                lasers_started = True
                self.laser_bank.begin()
                select_output(self.osa_output_switch, probe.output)
                self.laser_bank.light_only(probe.input)
                for name, voltage in background.items():
                    self.controller.drive_voltage(name, voltage)

                def read_level():
                    check_stop(stop)
                    values = self.power_meter.capture_with_events(0.25, [], stop=stop)["values"]
                    if not values:
                        raise RuntimeError("The DSO-X returned no samples while finding quadrature")
                    return sum(values) / len(values)

                def drive_victim(voltage):
                    self.controller.drive_voltage(victim, round(voltage, 3))
                    wait(settle_s, stop, time.sleep)

                self.after(0, lambda: self.impulse_status_var.set(
                    f"{victim}: selecting a fixed HP range from the bright state..."))
                drive_victim(bright_v)
                fixed_range = choose_fixed_range(
                    hp, hp_channel, read_level, high_adc=detector_high,
                    pause=lambda seconds: wait(seconds, stop, time.sleep))
                self.after(0, lambda: self.impulse_status_var.set(
                    f"{victim}: HP {fixed_range:+d} dBm; measuring bright, dark and quadrature..."))
                bias = find_quadrature(
                    drive_victim, read_level, self.heater_circuit(), background, victim, bright_v, dark_v,
                    clip_adc=detector_high)
                confirm_fixed_range(hp, hp_channel, fixed_range)
                self.controller.drive_voltage(aggressor, low_v)
                drive_victim(bias.voltage)

                lows, highs = {aggressor: low_v}, {aggressor: high_v}
                configuration = {**background, aggressor: low_v, victim: bias.voltage}
                context = {
                    "mode": "quadrature_impulse",
                    "aggressors": [aggressor], "victim": victim,
                    "input": probe.input + 1, "output": probe.output + 1,
                    "probe": probe.describe(),
                    "probe_path": list(probe.bright_path(self.network)),
                    "stage_distance": stage_distance(self.network, aggressor, victim),
                    "leak_order": group.leak_order(aggressor),
                    "switch_states": {name: ("quadrature" if name == victim else
                                                       "pulse low" if name == aggressor else
                                                       "cross" if crossed else "bar")
                                      for name, crossed in probe.states(probe.bright_crossed).items()},
                    "applied_voltages": configuration,
                    "quadrature": asdict(bias),
                    "hp_range_dbm": fixed_range, "hp_channel": hp_channel,
                    "baseline_periods": baseline_repeats,
                    "latency_marker_ms": None if markers is None else markers[0],
                }
                kind = f"impulse_{switch_folder_name(aggressor)}_to_{switch_folder_name(victim)}"
                folder = scan_folder(dataset_root, app_dir() / "Results", kind, probe.output + 1)
                self.after(0, lambda: self.impulse_status_var.set(
                    f"{label}: victim at {bias.voltage:.3f} V ({bias.level_adc:.4g} V detector); pulsing..."))
                result = run_impulse_response(
                    self.power_meter, self.controller, lows, highs, pulse_s, recovery_s, repeats,
                    stop=stop, progress=progress, jitter_s=jitter_s)
                confirm_fixed_range(hp, hp_channel, fixed_range)
                save_impulse_response(result, folder, context)
                title = (f"Impulse {label} | input {probe.input + 1}, output {probe.output + 1} | "
                         f"victim quadrature {bias.voltage:.3f} V | {low_v:g}->{high_v:g} V | "
                         f"{pulse_s * 1000:g} ms pulse, {recovery_s * 1000:g} ms recovery")
                latency = None if markers is None else markers[0]
                if baseline_repeats and not stop.is_set():
                    baseline_folder = folder / "noise_baseline"

                    def baseline_progress(elapsed, samples):
                        self.after(0, lambda: self.update_activity(
                            "heater_impulse", done=active_expected_s + elapsed,
                            detail=(f"Noise baseline {label}: {elapsed:.1f}/{baseline_expected_s:.1f} s, "
                                    f"{samples:,} samples")))

                    try:
                        # Identical event timing and serial writes, but every level is low: no heater impulse.
                        baseline = run_impulse_response(
                            self.power_meter, self.controller, lows, lows, pulse_s, recovery_s, baseline_repeats,
                            stop=stop, progress=baseline_progress, jitter_s=jitter_s)
                        if not baseline.get("count"):
                            baseline = None
                            baseline_error = "No complete baseline period was captured"
                        else:
                            save_impulse_response(
                                baseline, baseline_folder,
                                {**context, "mode": "noise_baseline", "driven_run": ".."})
                            export_impulse_figure(
                                baseline, baseline_folder / "noise_baseline.png", latency,
                                f"Low-level noise baseline {label} | output {probe.output + 1}")
                            confirm_fixed_range(hp, hp_channel, fixed_range)
                    except Exception as failure:
                        baseline_error = str(failure)
                export_impulse_figure(
                    result, folder / "impulse_response.png", latency, title, baseline=baseline)
                if notch is not None:
                    filtered = notched_impulse_result(result, *notch)
                    filtered_baseline = (None if baseline is None else
                                         notched_impulse_result(baseline, *notch))
                    export_impulse_figure(filtered, folder / "impulse_response_notch.png", latency,
                                          title + " | notch " + ", ".join(f"{value:g}" for value in notch[0]) + " Hz",
                                          baseline=filtered_baseline)
            except CalibrationStopped:
                error = "Stopped"
            except Exception as failure:
                error = str(failure)
            finally:
                restore_errors = []
                for name, voltage in previous.items():
                    try:
                        self.controller.drive_voltage(name, voltage)
                    except Exception as failure:
                        restore_errors.append(f"{name}: {failure}")
                if lasers_started:
                    try:
                        self.laser_bank.finish()
                    except Exception as failure:
                        restore_errors.append(f"lasers: {failure}")
                if previous_output is not None and previous_output != probe.output + 1:
                    try:
                        self.osa_output_switch.select_output(previous_output)
                    except Exception as failure:
                        restore_errors.append(f"JDSU output: {failure}")
                if release is not None:
                    try:
                        release()
                    except Exception as failure:
                        restore_errors.append(f"HP settings: {failure}")
                if restore_errors:
                    restored = "Could not restore the bench: " + "; ".join(restore_errors)
                    error = f"{error}; {restored}" if error else restored
            self.after(0, lambda: self.finish_impulse_response(
                result, baseline, folder, error, baseline_error, dataset_root, label, bias, fixed_range))

        threading.Thread(target=worker, daemon=True).start()

    def stop_impulse_response(self):
        if self.toggle_stop is not None:
            self.toggle_stop.set()
            self.impulse_stop_button.configure(state="disabled")
            self.impulse_status_var.set("Stopping; the pulsed heaters will return to their previous voltages...")

    def finish_impulse_response(self, result, baseline, folder, error, baseline_error, dataset_root, label,
                                bias=None, fixed_range=None):
        self.toggle_test_running = False
        self.toggle_stop = None
        self.hp_meter_busy = None
        self.refresh_hp_connection_buttons()
        for button in (self.toggle_start_button, self.toggle_scan_button, self.impulse_start_button):
            button.configure(state="normal")
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="normal")
        self.impulse_stop_button.configure(state="disabled")
        if error or result is None or not result.get("count"):
            message = error or "Stopped before a complete pulse was captured"
            self.finish_activity("heater_impulse", "Heater impulse response failed")
            self.impulse_status_var.set(f"Failed: {message}" + (f". Partial results: {folder}" if folder else ""))
            if error:
                messagebox.showerror("Heater impulse", message, parent=self.heater_dynamics_parent())
            return
        summary = summarize_impulse(result)
        unit = result.get("signal_unit", "ADC")
        period_us = result["sample_period_s"] * 1e6
        detail = (f"{result['count']} pulse(s), {len(result['values']):,} samples at {period_us:.1f} us; "
                  f"peak {summary['peak_delta_adc']:.3g} {unit} at {summary['peak_time_ms']:.3g} ms")
        if bias is not None:
            detail += f"; victim quadrature {bias.voltage:.3f} V, slope {bias.slope_adc_per_mw:+.4g} {unit}/mW"
        if fixed_range is not None:
            detail += f"; HP range {fixed_range:+d} dBm"
        if baseline is not None:
            baseline_summary = summarize_impulse(baseline)
            detail += (f"; {baseline['count']} baseline period(s), largest aligned noise "
                       f"{abs(baseline_summary['peak_delta_adc']):.3g} {unit}")
        elif baseline_error:
            detail += f"; baseline unavailable: {baseline_error}"
        if result["jump_indices"]:
            detail += f"; {len(result['jump_indices'])} jump flags (HP range changes?)"
        where = "dataset" if dataset_root is not None else "Results (no initialized dataset)"
        self.impulse_status_var.set(f"{detail}. Saved to {where}: {folder}")
        self.finish_activity("heater_impulse", f"Heater impulse response: {detail}")
        self.impulse_last_result = result
        self.impulse_last_baseline = baseline
        self.impulse_last_label = label
        self.plot_impulse_response(result)

    def plot_impulse_response(self, result):
        if self.impulse_canvas is None or result is None:
            return
        title = getattr(self, "impulse_last_label", None)
        try:
            notch = self.toggle_notch()
        except ValueError:
            notch = None
        if notch is not None:
            result = notched_impulse_result(result, *notch)
            baseline = (None if self.impulse_last_baseline is None else
                        notched_impulse_result(self.impulse_last_baseline, *notch))
            title = f"{title or ''} | notch {', '.join(f'{value:g}' for value in notch[0])} Hz".strip(" |")
        else:
            baseline = self.impulse_last_baseline
        markers = self.toggle_markers_ms()
        latency = None if markers is None else markers[0]
        draw_impulse(self.impulse_axes, result, latency, title, color=ACCENT, baseline=baseline)
        self.impulse_canvas.figure.tight_layout()
        self.impulse_canvas.draw_idle()

    # ------------------------------------------------------------------ electrical jump

    def init_electrical_state(self):
        self.jump_source_var = tk.StringVar(value="Current configuration")
        self.jump_scan_var = tk.StringVar(value="")
        self.jump_fits_var = tk.StringVar(value="")
        self.jump_dark_var = tk.StringVar(value="0")
        self.jump_window_var = tk.StringVar(value="{:g}-{:g}".format(*DEFAULT_FAST_WINDOW_MS))
        self.jump_status_var = tk.StringVar(
            value="Predicts, from the heater circuit and the MZI calibration fits, how much the light at the "
                  "output changes the instant each aggressor switches on.")
        # (labels, predicted, fast, settled, unit, title) of the last prediction, redrawn after a rebuild.
        self.jump_last_plot = None
        self.jump_last_rows = []
        self.jump_canvas = None

    def build_electrical_jump(self, parent):
        box = ttk.LabelFrame(parent, text="Predicted electrical (shared-ground) jump", padding=(18, 12))
        box.pack(fill="both", expand=True, pady=(12, 0))
        controls = ttk.Frame(box)
        controls.pack(side="left", fill="y")
        ttk.Label(controls, text="Configuration").grid(row=0, column=0, sticky="w")
        ttk.Combobox(controls, textvariable=self.jump_source_var, state="readonly", width=24,
                     values=("Current configuration", "Saved aggressor scan")).grid(
            row=0, column=1, columnspan=2, sticky="w", pady=2)
        ttk.Label(controls, text="Scan folder").grid(row=1, column=0, sticky="w")
        ttk.Entry(controls, textvariable=self.jump_scan_var, width=26).grid(row=1, column=1, sticky="w", pady=2)
        ttk.Button(controls, text="…", width=3, command=self.choose_jump_scan).grid(row=1, column=2, sticky="w")
        ttk.Label(controls, text="Calibration fits").grid(row=2, column=0, sticky="w")
        ttk.Entry(controls, textvariable=self.jump_fits_var, width=26).grid(row=2, column=1, sticky="w", pady=2)
        ttk.Button(controls, text="…", width=3, command=self.choose_jump_fits).grid(row=2, column=2, sticky="w")
        ttk.Label(controls, text="Detector dark [ADC]").grid(row=3, column=0, sticky="w")
        ttk.Entry(controls, textvariable=self.jump_dark_var, width=8).grid(row=3, column=1, sticky="w", pady=2)
        ttk.Label(controls, text="Fast window [ms]").grid(row=4, column=0, sticky="w")
        ttk.Entry(controls, textvariable=self.jump_window_var, width=8).grid(row=4, column=1, sticky="w", pady=2)
        ttk.Button(controls, text="Predict", style="Accent.TButton", command=self.predict_electrical_jump).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Label(controls, textvariable=self.jump_status_var, wraplength=300, foreground="#9baec6").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Label(controls, text=(
            "Current configuration: the Routing states and the voltages now applied; the aggressors, levels and "
            "output are those of the toggle test above (every listed switch when none is selected), and the jump is "
            "relative to the light at the output.\n"
            "Saved aggressor scan: each aggressor with the states, voltages and output it was measured with; "
            "the jump is in ADC, from the level before the edges minus the dark reading, beside the measured "
            "step in the fast window (electrical, plus anything faster) and at the end of the half-period "
            "(electrical plus heat). Writes electrical_jump.csv/.png into the scan.\n"
            "Fits: the newest usable fit per MZI under the folder (blank = the dataset's calibration folder)."),
                  wraplength=300, foreground="#9baec6").grid(row=7, column=0, columnspan=3, sticky="w", pady=(6, 0))

        right = ttk.Frame(box)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        columns = ("aggressor", "path", "dp", "dphi", "predicted", "fast", "settled")
        self.jump_table = ttk.Treeview(right, columns=columns, show="headings", height=7)
        for column, heading, width in zip(columns, ("Aggressor", "Path heater (state, fit)", "ΔP [mW]", "Δφ [rad]",
                                                     "Predicted", "Measured fast", "Measured settled"),
                                          (80, 190, 80, 80, 90, 100, 110)):
            self.jump_table.heading(column, text=heading)
            self.jump_table.column(column, width=width, anchor="w" if column in ("aggressor", "path") else "e")
        self.jump_table.pack(fill="x")
        for row in self.jump_last_rows:
            self.jump_table.insert("", "end", values=row)
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
            from matplotlib.figure import Figure
        except ImportError:
            ttk.Label(right, text="Install matplotlib to plot the prediction.").pack(anchor="w")
            return
        figure = Figure(figsize=(9, 3.4), dpi=100)
        self.jump_axis = figure.subplots()
        self.jump_canvas = FigureCanvasTkAgg(figure, master=right)
        self.jump_canvas.get_tk_widget().pack(fill="both", expand=True, pady=(8, 0))
        self.redraw_electrical_jump()

    def choose_jump_scan(self):
        root = self.toggle_dataset_root()
        initial = (root / "aggressor_toggle") if root is not None else app_dir() / "Results"
        folder = filedialog.askdirectory(parent=self.heater_dynamics_parent(), title="Aggressor scan folder",
                                         initialdir=str(initial) if initial.exists() else None)
        if folder:
            self.jump_scan_var.set(folder)
            self.jump_source_var.set("Saved aggressor scan")

    def choose_jump_fits(self):
        folder = filedialog.askdirectory(parent=self.heater_dynamics_parent(),
                                         title="Folder with mzi_calibration.json runs")
        if folder:
            self.jump_fits_var.set(folder)

    def jump_fits_root(self):
        chosen = self.jump_fits_var.get().strip()
        if chosen:
            return Path(chosen)
        dataset = self.toggle_dataset_root()
        return dataset / CALIBRATION_SUBFOLDER if dataset is not None else app_dir() / "Results"

    def jump_fast_window(self):
        text = self.jump_window_var.get().replace("…", "-").replace(",", "-")
        try:
            start, stop = (float(part) for part in text.split("-") if part.strip())
        except ValueError:
            raise ValueError("Fast window must be two times in ms, e.g. 3-15") from None
        if not (math.isfinite(start) and math.isfinite(stop) and 0 <= start < stop):
            raise ValueError("Fast window must be two increasing times in ms, e.g. 3-15")
        return start, stop

    def predict_electrical_jump(self):
        try:
            circuit = self.heater_circuit()
            fits = latest_fits(self.jump_fits_root())
            if not fits:
                raise ValueError(f"No usable MZI calibration fit under {self.jump_fits_root()}")
            if self.jump_source_var.get() == "Saved aggressor scan":
                self.predict_saved_scan(circuit, fits)
            else:
                self.predict_current_configuration(circuit, fits)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Electrical jump", str(error), parent=self.heater_dynamics_parent())

    def predict_current_configuration(self, circuit, fits):
        names = [self.toggle_switch_list.get(index) for index in self.toggle_switch_list.curselection()]
        names = names or list(self.toggle_switch_list.get(0, "end"))
        lows, highs = plan_levels(names, self.toggle_low_var.get(), self.toggle_high_var.get(),
                                  self.controller.settings["calibration"])
        voltages = dict(self.controller.applied_voltages)
        missing = sorted(name for name in self.network.switches if voltages.get(name) is None)
        if missing:
            raise ValueError(f"{missing[0]} has no applied voltage; apply a configuration first")
        output = self.toggle_output_var.get()
        output = self.osa_output_switch.routed_output if output == "Keep current" else int(output)
        if output is None:
            raise ValueError("Choose the toggle test's output, or route one with the JDSU")
        states = dict(self.network.states)
        rows, labels, predicted = [], [], []
        for name in names:
            prediction = predict_jump(circuit, self.network, fits, states, voltages, int(output) - 1, name,
                                      lows[name], highs[name])
            change = prediction.relative_change
            labels.append(name)
            predicted.append(None if change is None else 100 * change)
            rows += self.jump_table_rows(prediction, fits, "—" if change is None else f"{100 * change:+.2f} %")
        title = f"Current configuration · output {output} (input {prediction.source + 1})"
        self.show_electrical_jump(rows, (labels, predicted, None, None, "% of output", title))
        self.jump_status_var.set(f"Predicted {len(names)} aggressor(s) at output {output}. Positive = brighter.")

    def predict_saved_scan(self, circuit, fits):
        folder = Path(self.jump_scan_var.get().strip())
        if not folder.is_dir():
            raise ValueError("Choose an aggressor scan folder")
        window = self.jump_fast_window()
        measured = read_scan(folder, window)
        if not measured:
            raise ValueError(f"No single-aggressor toggle with settings.json and averaged.csv in {folder}")
        try:
            dark = float(self.jump_dark_var.get() or 0)
        except ValueError:
            raise ValueError("Detector dark must be a number of ADC counts") from None
        results = predict_scan(circuit, self.network, fits, measured, dark)
        rows = []
        for item, prediction, predicted in results:
            rows += self.jump_table_rows(
                prediction, fits, "—" if predicted is None else f"{predicted:+.2f}",
                "" if item.fast_adc is None else f"{item.fast_adc:+.2f}",
                "" if item.settled_adc is None else f"{item.settled_adc:+.2f}")
        labels = [item.aggressor for item, _, _ in results]
        predicted = [value for _, _, value in results]
        fast = [item.fast_adc for item, _, _ in results]
        settled = [item.settled_adc for item, _, _ in results]
        output = results[0][1].output + 1
        plot = (labels, predicted, fast, settled, "ADC", f"{folder.name} · output {output}")
        self.show_electrical_jump(rows, plot)
        write_prediction(folder, results, fits)
        try:
            export_prediction(folder / "electrical_jump.png", *plot)
        except ImportError:
            pass
        self.jump_status_var.set(f"{len(results)} aggressor(s) from {folder.name}; fast step = mean of "
                                 f"{window[0]:g}–{window[1]:g} ms after the write. Saved electrical_jump.csv/.png "
                                 "in the scan folder.")

    @staticmethod
    def jump_table_rows(prediction, fits, predicted, fast="", settled=""):
        moved = prediction.moved
        if prediction.on_path:
            return [(prediction.aggressor, "on the lit path: switches the light itself", "", "", "—", fast, settled)]
        if not moved:
            return [(prediction.aggressor, "no lit-path heater shares its ground", "", "", predicted, fast, settled)]
        rows = []
        for index, shift in enumerate(moved):
            fit = fits.get(shift.name)
            state = "cross" if shift.crossed else "bar"
            path = f"{shift.name} ({state}, {fit.source[:15]})" if fit else f"{shift.name} ({state}, no fit)"
            first = index == 0
            rows.append((prediction.aggressor if first else "", path, f"{shift.delta_mw:+.2f}",
                         "" if shift.delta_rad is None else f"{shift.delta_rad:+.3f}",
                         predicted if first else "", fast if first else "", settled if first else ""))
        return rows

    def show_electrical_jump(self, rows, plot):
        self.jump_last_rows, self.jump_last_plot = rows, plot
        self.jump_table.delete(*self.jump_table.get_children())
        for row in rows:
            self.jump_table.insert("", "end", values=row)
        self.redraw_electrical_jump()

    def redraw_electrical_jump(self):
        if self.jump_canvas is None or self.jump_last_plot is None:
            return
        draw_prediction(self.jump_axis, *self.jump_last_plot, colors={"fast": ACCENT})
        self.jump_canvas.figure.tight_layout()
        self.jump_canvas.draw_idle()

    def load_scan_into_prediction(self, folder):
        """After a toggle run, point the prediction at its folder and run it when fits are available."""
        if folder is None:
            return
        self.jump_scan_var.set(str(folder))
        self.jump_source_var.set("Saved aggressor scan")
        try:
            fits = latest_fits(self.jump_fits_root())
            if fits:
                self.predict_saved_scan(self.heater_circuit(), fits)
        except (OSError, RuntimeError, ValueError) as error:
            self.jump_status_var.set(f"Prediction not drawn: {error}")

    # ------------------------------------------------------------------ thermal coupling (victim at quadrature)

    def init_coupling_state(self):
        self.coupling_adjacent_var = tk.BooleanVar(value=True)
        self.coupling_opposite_quadrature_var = tk.BooleanVar(value=True)
        self.coupling_leak_order_var = tk.StringVar(value=str(DEFAULT_MIN_LEAK_ORDER))
        self.coupling_half_ms_var = tk.StringVar(value="1000")
        self.coupling_cycles_var = tk.StringVar(value="40")
        self.coupling_settle_ms_var = tk.StringVar(value="300")
        self.coupling_plan_var = tk.StringVar(value="Select victims and aggressors, then Plan.")
        self.coupling_status_var = tk.StringVar(value="")
        self.coupling_summary_var = tk.StringVar(value="")
        self.coupling_selected = {"Victims": (), "Aggressors": ()}
        self.coupling_pairs = []
        self.coupling_running = False
        self.coupling_stop = None
        self.coupling_canvas = None
        self.coupling_lists = {}

    def build_thermal_coupling(self, parent):
        box = ttk.LabelFrame(parent, text="Thermal coupling κ (victim at quadrature)", padding=(18, 12))
        box.pack(fill="both", expand=True, pady=(12, 0))
        controls = ttk.Frame(box)
        controls.pack(side="left", fill="y")
        names = list(self.network.switches)
        for column, label in enumerate(("Victims", "Aggressors")):
            ttk.Label(controls, text=label).grid(row=0, column=column, sticky="w")
            listbox = tk.Listbox(controls, selectmode="extended", exportselection=False, height=12, width=10)
            for name in names:
                listbox.insert("end", name)
            for name in self.coupling_selected[label]:
                listbox.selection_set(names.index(name))
            listbox.bind("<<ListboxSelect>>", lambda _event, label=label: self.remember_coupling_selection(label))
            listbox.grid(row=1, column=column, sticky="nw", padx=(0, 8), pady=(2, 0))
            self.coupling_lists[label] = listbox
        options = ttk.Frame(controls)
        options.grid(row=0, column=2, rowspan=2, sticky="nw", padx=(8, 0))
        ttk.Checkbutton(options, text="Same or adjacent stage only", variable=self.coupling_adjacent_var).grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(options, text="Validate at opposite quadrature",
                        variable=self.coupling_opposite_quadrature_var).grid(
            row=1, column=0, columnspan=2, sticky="w")
        for row, (label, variable) in enumerate((("Min. leak order", self.coupling_leak_order_var),
                                                 ("Half-period [ms]", self.coupling_half_ms_var),
                                                 ("Cycles", self.coupling_cycles_var),
                                                 ("Bias settle [ms]", self.coupling_settle_ms_var)), start=2):
            ttk.Label(options, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(options, textvariable=variable, width=8).grid(row=row, column=1, sticky="w", pady=2)
        buttons = ttk.Frame(options)
        buttons.grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text="Plan", command=self.show_coupling_plan).pack(side="left")
        self.coupling_start_button = ttk.Button(buttons, text="Measure κ", style="Accent.TButton",
                                                command=self.start_thermal_coupling)
        self.coupling_start_button.pack(side="left", padx=(6, 0))
        self.coupling_complete_button = ttk.Button(buttons, text="Complete κ batch",
                                                   command=self.start_complete_thermal_coupling)
        self.coupling_complete_button.pack(side="left", padx=(6, 0))
        self.light_check_button = ttk.Button(buttons, text="Light check", command=self.start_light_check)
        self.light_check_button.pack(side="left", padx=(6, 0))
        self.coupling_stop_button = ttk.Button(buttons, text="Stop", command=self.stop_thermal_coupling,
                                               state="normal" if self.coupling_running else "disabled")
        self.coupling_stop_button.pack(side="left", padx=6)
        if self.coupling_running:
            for button in self.coupling_start_buttons():
                button.configure(state="disabled")
        ttk.Label(options, textvariable=self.coupling_plan_var, wraplength=300).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(options, textvariable=self.coupling_status_var, wraplength=300, foreground="#9baec6").grid(
            row=8, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(controls, wraplength=470, foreground="#9baec6", text=(
            "Each victim gets a probe (input, JDSU output, MZIs held at bar) whose detected light no aggressor "
            "can steer: aggressors fewer leaks away than the minimum are left out. The victim is biased at its "
            "mid level between the calibrated bright and dark voltages, and the slope there is measured per mW "
            "of its own heater power. Each aggressor then toggles between its calibrated cross and bar voltages "
            "while the DSO-X records the HP analog output. Steps are converted to victim heater power: the fast step is the "
            "shared-ground drop (compared with the circuit), the settled step adds the heat, and "
            "κ = (settled − circuit ground drop) / aggressor ΔP. When 5τ exceeds the half-period, κ uses the "
            "fitted asymptote (* in the table, hatched in the plot). Opposite-quadrature validation repeats "
            "each toggle on the adjacent half-fringe: raw ADC must reverse while equivalent power keeps its "
            "sign. Needs the voltage board, the DSO-X waveform detector on the HP BNC, "
            "the HP 8152A over GPIB (autorange is turned off: each probe gets one "
            "fixed range, checked around every toggle), the JDSU and the Newport lasers. Results go to "
            "aggressor_toggle/<time>_thermal_coupling. Complete κ batch selects every MZI as victim and "
            "aggressor, limits the plan to same/adjacent stages, and starts the full evaluation.")).grid(
                row=2, column=0, columnspan=3, sticky="w",
                                                              pady=(8, 0))
        right = ttk.Frame(box)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        columns = ("pair", "distance", "bias", "dagg", "fast", "kappa", "tau", "sign")
        self.coupling_table = ttk.Treeview(right, columns=columns, show="headings", height=7)
        for column, heading, width in zip(columns, ("Aggressor → victim", "Stages", "Quadrature",
                                                    "Aggressor ΔP", "Fast / circuit [mW]", "κ", "τ [ms]"),
                                          (130, 60, 150, 90, 130, 120, 70)):
            self.coupling_table.heading(column, text=heading)
            self.coupling_table.column(column, width=width, anchor="w" if column == "pair" else "e")
        self.coupling_table.heading("sign", text="2-Q sign")
        self.coupling_table.column("sign", width=90, anchor="e")
        self.coupling_table.pack(fill="x")
        ttk.Label(right, textvariable=self.coupling_summary_var, wraplength=700).pack(anchor="w", pady=(6, 0))
        for pair in self.coupling_pairs:
            self.add_coupling_row(pair)
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
            from matplotlib.figure import Figure
        except ImportError:
            return
        figure = Figure(figsize=(10, 3.6), dpi=100)
        self.coupling_axes = figure.subplots(1, 2, gridspec_kw={"width_ratios": (2, 1)})
        self.coupling_canvas = FigureCanvasTkAgg(figure, master=right)
        self.coupling_canvas.get_tk_widget().pack(fill="both", expand=True, pady=(8, 0))
        self.redraw_thermal_coupling()

    def remember_coupling_selection(self, label):
        listbox = self.coupling_lists[label]
        self.coupling_selected[label] = tuple(listbox.get(index) for index in listbox.curselection())

    def coupling_plan(self):
        victims, aggressors = self.coupling_selected["Victims"], self.coupling_selected["Aggressors"]
        if not victims or not aggressors:
            raise ValueError("Select at least one victim and one aggressor")
        try:
            order = int(self.coupling_leak_order_var.get())
        except ValueError:
            raise ValueError("Minimum leak order must be a whole number") from None
        if not 0 <= order <= 3:
            raise ValueError("Minimum leak order must be between 0 and 3")
        everything = tuple(range(self.network.size))
        return plan_crosstalk(self.network, victims, aggressors, everything, everything,
                              known=self.calibrated_switches(),
                              max_stage_distance=1 if self.coupling_adjacent_var.get() else None,
                              min_leak_order=order)

    @staticmethod
    def describe_coupling_plan(plan):
        text = f"{plan.pair_count} pair(s) with {len(plan.groups)} victim probe(s)."
        if plan.distant:
            text += f" {len(plan.distant)} pair(s) more than one stage apart left out."
        if plan.uncovered:
            reasons = sorted(set(plan.uncovered.values()))
            text += f" {len(plan.uncovered)} not measurable: " + "; ".join(reasons[:3])
            if len(reasons) > 3:
                text += "; …"
        return text

    def coupling_half_seconds(self):
        try:
            half_s = float(self.coupling_half_ms_var.get()) / 1000
        except ValueError:
            raise ValueError("Half-period must be a number of ms") from None
        if not 0.05 <= half_s <= 10:
            raise ValueError("Half-period must be between 50 and 10000 ms")
        return half_s

    def coupling_cycles(self):
        try:
            cycles = int(self.coupling_cycles_var.get())
        except ValueError:
            raise ValueError("Cycles must be a whole number") from None
        if not 2 <= cycles <= 2000:
            raise ValueError("Cycles must be between 2 and 2000")
        return cycles

    def show_coupling_plan(self):
        try:
            plan = self.coupling_plan()
            repeats = 2 if self.coupling_opposite_quadrature_var.get() else 1
            minutes = repeats * plan.pair_count * (2 * self.coupling_cycles() + 1) * self.coupling_half_seconds() / 60
        except ValueError as error:
            messagebox.showerror("Thermal coupling", str(error), parent=self.heater_dynamics_parent())
            return
        self.coupling_plan_var.set(f"{self.describe_coupling_plan(plan)} About {minutes:.0f} min of toggling.")

    def start_complete_thermal_coupling(self):
        """Select every MZI and run the complete same/adjacent-stage κ evaluation."""
        names = tuple(self.network.switches)
        self.coupling_selected = {"Victims": names, "Aggressors": names}
        self.coupling_adjacent_var.set(True)
        for listbox in self.coupling_lists.values():
            listbox.selection_clear(0, "end")
            listbox.selection_set(0, "end")
        self.show_coupling_plan()
        self.start_thermal_coupling()

    def start_thermal_coupling(self):
        try:
            if self.measurement_busy() or self.coupling_running:
                raise RuntimeError("Wait for the current measurement to finish")
            if not self.controller.connected:
                raise RuntimeError("Connect the voltage board first")
            if not self.power_meter.connected or self.power_meter.settings["stream_format"] != "raw":
                raise RuntimeError("Connect the DSO-X 2022A waveform detector first")
            if not self.osa_output_switch.connected:
                raise RuntimeError("Connect the JDSU output switch: each probe reads its own output")
            if not self.newport_controller.connected:
                raise RuntimeError("Connect the Newport laser controller: each probe lights its own input")
            if self.hp_meter_busy:
                raise RuntimeError("Stop the HP meter stream or test first: the κ run fixes the HP range over GPIB")
            hp_options = self.hp_meter_options()
            hp_channel = 1 if hp_options["channel"] == "A" else 2
            detector_high = self.dynamics_detector_high()
            self.laser_bank.configure({port: variable.get() for port, variable in self.laser_slot_vars.items()},
                                      self.laser_settle_var.get())
            plan = self.coupling_plan()
            if not plan.groups:
                raise ValueError("No selected pair is measurable. " + self.describe_coupling_plan(plan))
            half_s = self.coupling_half_seconds()
            cycles = self.coupling_cycles()
            try:
                settle_s = float(self.coupling_settle_ms_var.get()) / 1000
            except ValueError:
                raise ValueError("Bias settle must be a number of ms") from None
            if not 0 <= settle_s <= 10:
                raise ValueError("Bias settle must be between 0 and 10000 ms")
            window = self.jump_fast_window()
            circuit = self.heater_circuit()
            verify_opposite = self.coupling_opposite_quadrature_var.get()
            calibration = self.controller.settings["calibration"]
            markers = self.toggle_markers_ms()
            edge_ms = markers[0] if markers is not None else 1.0
            names = sorted({group.probe.name for group in plan.groups}
                           | {name for group in plan.groups for name in group.aggressors})
            levels = sorted({calibration[name][key] for name in names for key in ("cross", "straight")
                             if calibration[name][key] is not None})
            if verify_opposite:
                for group in plan.groups:
                    probe, victim = group.probe, group.probe.name
                    try:
                        background = probe_voltages(probe, calibration)
                        bright_v = state_voltages(victim, probe.bright_crossed, calibration)
                        dark_v = state_voltages(victim, not probe.bright_crossed, calibration)
                        levels.extend(opposite_quadrature_endpoints(
                            circuit, background, victim, bright_v, dark_v))
                    except (RuntimeError, ValueError):
                        # The primary run remains useful; its validation is recorded as unavailable.
                        pass
            self.confirm_voltage_sweep(levels or [0.0], names=names)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Thermal coupling", str(error), parent=self.heater_dynamics_parent())
            return
        folder = create_folder(self.toggle_dataset_root(), app_dir() / "Results")
        self.coupling_pairs = []
        self.coupling_table.delete(*self.coupling_table.get_children())
        self.coupling_running = True
        self.toggle_test_running = True
        self.hp_meter_busy = "thermal_coupling"
        self.refresh_hp_connection_buttons()
        self.coupling_stop = stop = threading.Event()
        for button in self.coupling_start_buttons():
            button.configure(state="disabled")
        self.coupling_stop_button.configure(state="normal")
        for button in (self.toggle_start_button, self.toggle_scan_button):
            button.configure(state="disabled")
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="disabled")
        self.coupling_plan_var.set(self.describe_coupling_plan(plan))
        repeats = 2 if verify_opposite else 1
        total_s = repeats * plan.pair_count * (2 * cycles + 1) * half_s
        self.begin_activity("thermal_coupling", f"Thermal coupling: {plan.pair_count} pairs", total=plan.pair_count)
        self.remember_bench("thermal_coupling")
        self.coupling_status_var.set(f"Measuring {plan.pair_count} pair(s), about {total_s / 60:.0f} min "
                                     "of toggling...")

        def on_status(text):
            self.after(0, lambda: self.coupling_status_var.set(text))

        def on_pair(pair):
            self.after(0, lambda: self.coupling_pair_done(pair))

        def on_progress(done, total, elapsed):
            self.after(0, lambda: self.update_activity(
                "thermal_coupling", done=done, detail=f"Thermal coupling: pair {done + 1}/{total}, {elapsed:.0f} s"))

        def worker():
            error = None
            failures = {}
            release = None
            try:
                # The run turns HP autorange off and holds one fixed range per probe; release()
                # puts back the saved HP settings (autorange included).
                hp, release = self.acquire_hp_meter(hp_options, configure=False)
                _, failures = run_thermal_coupling(
                    self.controller, self.network, circuit, plan, self.power_meter, self.laser_bank,
                    lambda output: select_output(self.osa_output_switch, output), folder,
                    half_period_s=half_s, cycles=cycles, settle_s=settle_s, fast_window_ms=window,
                    edge_ms=edge_ms, verify_opposite_quadrature=verify_opposite,
                    calibration_root=self.jump_fits_root(), hp=hp, hp_channel=hp_channel, stop=stop,
                    detector_high=detector_high,
                    on_status=on_status, on_pair=on_pair, on_progress=on_progress)
            except CalibrationStopped:
                error = "Stopped"
            except Exception as failure:
                error = str(failure)
            finally:
                if release is not None:
                    try:
                        release()
                    except Exception as failure:
                        error = error or f"Could not restore the HP 8152A settings: {failure}"
            self.after(0, lambda: self.finish_thermal_coupling(folder, failures, error))

        threading.Thread(target=worker, daemon=True).start()

    def coupling_start_buttons(self):
        return (self.coupling_start_button, self.coupling_complete_button, self.light_check_button)

    def coupling_preconditions(self):
        """Raise unless the bench is free and every instrument a κ-style run needs is connected."""
        if self.measurement_busy() or self.coupling_running:
            raise RuntimeError("Wait for the current measurement to finish")
        if not self.controller.connected:
            raise RuntimeError("Connect the voltage board first")
        if not self.power_meter.connected or self.power_meter.settings["stream_format"] != "raw":
            raise RuntimeError("Connect the DSO-X 2022A waveform detector first")
        if not self.osa_output_switch.connected:
            raise RuntimeError("Connect the JDSU output switch: each probe reads its own output")
        if not self.newport_controller.connected:
            raise RuntimeError("Connect the Newport laser controller: each probe lights its own input")
        if self.hp_meter_busy:
            raise RuntimeError("Stop the HP meter stream or test first: the run fixes the HP range over GPIB")

    def start_light_check(self):
        """Park each victim at bright, then dark, and toggle its aggressor on two probe routes."""
        try:
            self.coupling_preconditions()
            hp_options = self.hp_meter_options()
            hp_channel = 1 if hp_options["channel"] == "A" else 2
            detector_high = self.dynamics_detector_high()
            self.laser_bank.configure({port: variable.get() for port, variable in self.laser_slot_vars.items()},
                                      self.laser_settle_var.get())
            plan, skipped = plan_light_check(self.network, LIGHT_CHECK_PAIRS, known=self.calibrated_switches())
            if not plan:
                raise ValueError("No light-check route is measurable: " + "; ".join(skipped.values()))
            half_s = self.coupling_half_seconds()
            cycles = self.coupling_cycles()
            try:
                settle_s = float(self.coupling_settle_ms_var.get()) / 1000
            except ValueError:
                raise ValueError("Bias settle must be a number of ms") from None
            calibration = self.controller.settings["calibration"]
            names = sorted({item.victim for item in plan} | {item.aggressor for item in plan})
            levels = sorted({calibration[name][key] for name in names for key in ("cross", "straight")
                             if calibration[name][key] is not None})
            self.confirm_voltage_sweep(levels or [0.0], names=names)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Light check", str(error), parent=self.heater_dynamics_parent())
            return
        folder = create_light_check_folder(self.toggle_dataset_root(), app_dir() / "Results")
        self.coupling_running = True
        self.toggle_test_running = True
        self.hp_meter_busy = "light_check"
        self.refresh_hp_connection_buttons()
        self.coupling_stop = stop = threading.Event()
        for button in self.coupling_start_buttons():
            button.configure(state="disabled")
        self.coupling_stop_button.configure(state="normal")
        for button in (self.toggle_start_button, self.toggle_scan_button):
            button.configure(state="disabled")
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="disabled")
        total_s = len(plan) * 2 * (2 * cycles + 1) * half_s
        self.begin_activity("light_check", f"Light check: {len(plan)} routes", total=len(plan))
        self.remember_bench("light_check")
        pairs = ", ".join(f"{aggressor}→{victim}" for victim, aggressor in LIGHT_CHECK_PAIRS)
        self.coupling_plan_var.set(f"Light check: {len(plan)} route(s) for {pairs}.")
        self.coupling_status_var.set(f"Victim parked at bright and dark, about {total_s / 60:.0f} min of toggling...")

        def on_status(text):
            self.after(0, lambda: self.coupling_status_var.set(text))

        def worker():
            error, steps, failures, release = None, [], {}, None
            try:
                hp, release = self.acquire_hp_meter(hp_options, configure=False)
                steps, failures = run_light_check(
                    self.controller, self.network, plan, self.power_meter, self.laser_bank,
                    lambda output: select_output(self.osa_output_switch, output), folder,
                    half_period_s=half_s, cycles=cycles, settle_s=settle_s, hp=hp, hp_channel=hp_channel,
                    detector_high=detector_high,
                    stop=stop, on_status=on_status)
            except CalibrationStopped:
                error = "Stopped"
            except Exception as failure:
                error = str(failure)
            finally:
                if release is not None:
                    try:
                        release()
                    except Exception as failure:
                        error = error or f"Could not restore the HP 8152A settings: {failure}"
            self.after(0, lambda: self.finish_light_check(folder, steps, failures, error))

        threading.Thread(target=worker, daemon=True).start()

    def finish_light_check(self, folder, steps, failures, error):
        self.coupling_running = False
        self.toggle_test_running = False
        self.hp_meter_busy = None
        self.refresh_hp_connection_buttons()
        self.coupling_stop = None
        for button in self.coupling_start_buttons():
            button.configure(state="normal")
        self.coupling_stop_button.configure(state="disabled")
        for button in (self.toggle_start_button, self.toggle_scan_button):
            button.configure(state="normal")
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="normal")
        self.power_down_after("light_check")

        def pct(value):
            return "—" if value is None else f"{value:+.2f} %"

        lines = [f"{step.aggressor}→{step.victim} in {step.route.split(',')[0]}: bright {pct(step.bright_change_pct)}"
                 f", dark {pct(step.dark_change_pct_of_bright)}" for step in steps]
        detail = f"{len(steps)} route(s) measured" + (f", {len(failures)} skipped" if failures else "")
        self.coupling_summary_var.set("  ·  ".join(lines))
        if error:
            self.finish_activity("light_check", f"Light check: {error}")
            self.coupling_status_var.set(f"{error}. {detail}. Results: {folder}")
            if error != "Stopped":
                messagebox.showerror("Light check", error, parent=self.heater_dynamics_parent())
            return
        self.finish_activity("light_check", f"Light check: {detail}")
        self.coupling_status_var.set(f"{detail}. Results: {folder}")

    def stop_thermal_coupling(self):
        if self.coupling_stop is not None:
            self.coupling_stop.set()
            self.coupling_stop_button.configure(state="disabled")
            self.coupling_status_var.set("Stopping; the heaters return to their previous voltages...")

    def coupling_pair_done(self, pair):
        self.coupling_pairs.append(pair)
        self.add_coupling_row(pair)
        self.redraw_thermal_coupling()

    def add_coupling_row(self, pair):
        def number(value):
            return "—" if value is None else f"{value:+.2f}"

        best, best_se, source = pair.best_kappa
        if best is None:
            kappa = "—"
        else:
            kappa = f"{100 * best:+.2f} %"
            if best_se is not None:
                kappa += f" ± {100 * best_se:.2f}"
            if source == "combined":
                kappa += " (both q.)"
            if not pair.settled:
                kappa += " *"
            if pair.optical_leak:
                kappa += " OPTICAL"
        sign_check = {"pass": "pass", "fail_sign": "FAIL sign", "fail_same_slope": "FAIL slope",
                      "inconclusive": "inconclusive", "not_run": "not run"}.get(pair.quadrature_check)
        if sign_check is None:
            sign_check = "unavailable" if pair.quadrature_check.startswith("unavailable") else pair.quadrature_check
        self.coupling_table.insert("", "end", values=(
            f"{pair.aggressor} → {pair.victim}", pair.stage_distance,
            f"{pair.bias.voltage:.3f} V, {pair.bias.slope_adc_per_mw:+.1f}/mW",
            f"{pair.aggressor_delta_mw:+.1f} mW", f"{number(pair.fast_mw)} / {number(pair.victim_delta_mw)}",
            kappa, "—" if pair.tau_ms is None else f"{pair.tau_ms:.0f}", sign_check))

    def redraw_thermal_coupling(self):
        parts = []
        for distance, (kappa, se, count) in kappa_by_distance(self.coupling_pairs).items():
            text = f"{DISTANCE_LABELS[distance]}: κ = {100 * kappa:.2f}"
            if se:
                text += f" ± {100 * se:.2f}"
            parts.append(text + f" % ({count} pair{'s' if count > 1 else ''})")
        self.coupling_summary_var.set("  ·  ".join(parts))
        if self.coupling_canvas is None or not self.coupling_pairs:
            return
        draw_coupling(self.coupling_axes, self.coupling_pairs, colors={1: ACCENT})
        self.coupling_canvas.figure.tight_layout()
        self.coupling_canvas.draw_idle()

    def finish_thermal_coupling(self, folder, failures, error):
        self.coupling_running = False
        self.toggle_test_running = False
        self.hp_meter_busy = None
        self.refresh_hp_connection_buttons()
        self.coupling_stop = None
        for button in self.coupling_start_buttons():
            button.configure(state="normal")
        self.coupling_stop_button.configure(state="disabled")
        for button in (self.toggle_start_button, self.toggle_scan_button):
            button.configure(state="normal")
        if hasattr(self, "path_scan_button"):
            self.path_scan_button.configure(state="normal")
        self.power_down_after("thermal_coupling")
        detail = f"{len(self.coupling_pairs)} pair(s) measured"
        if failures:
            detail += f", {len(failures)} skipped (reasons in thermal_coupling.json)"
        if error:
            self.finish_activity("thermal_coupling", f"Thermal coupling: {error}")
            self.coupling_status_var.set(f"{error}. {detail}. Results: {folder}")
            if error != "Stopped":
                messagebox.showerror("Thermal coupling", error, parent=self.heater_dynamics_parent())
            return
        self.finish_activity("thermal_coupling", f"Thermal coupling: {detail}")
        self.coupling_status_var.set(f"{detail}. Results: {folder}")
