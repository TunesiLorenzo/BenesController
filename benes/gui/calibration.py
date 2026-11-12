"""MZI calibration tab: detection settings, reachability plan, sweeps and OSA state checks.

Two detection methods share every sweep: the OSA with a WDM line on every
input, or a power meter with the Newport lasers lit one at a time. The plan
of which input and output reveal each MZI updates as the settings change.
"""

import math
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from benes.gui.theme import (ACCENT, BG, CAL_STATUS, CHECK_SHORT, OSA_COLOR, PANEL, PLOT_MIN_SIZE,
                             TEXT, VERDICT_ORDER, WDM_COLORS, WIRE, ZERO_VOLT_COLOR)
from benes.gui.widgets import VerticalScrolledFrame
from benes.hardware import osa
from benes.hardware.laser_bank import LaserBank
from benes.hardware.hp8152a import specified_power_uncertainty_mw
from benes.hardware.osa_output_switch import OUTPUTS, fiber_number
from benes.measurements.calibration_analysis import CalibrationAnalysisError, find_calibration_files
from benes.measurements.calibration_scan import scan_voltages
from benes.measurements.crosstalk_results import PLOT_X_POWER, PLOT_X_VOLTAGE, plot_x_values
from benes.measurements.arduino_hp_range import (ArduinoHPRangeSweep, BNC_CLIP_ADC, FLOOR_MIN_ADC,
                                                 DEFAULT_RANGE_SETTLE_S)
from benes.measurements.laser_calibration import (DEFAULT_PASS_DB, CalibrationStopped,
                                                  check_alignment, check_calibrated_states,
                                                  create_calibration_folder, reference_states, reset_all,
                                                  save_state_checks, strongest_input, wavelengths_from_assignment)
from benes.measurements.mzi_characterization import (OSALineDetector, PowerMeterDetector, dbm_to_mw,
                                                     mw_to_dbm, run_calibration, save_calibration)
from benes.measurements.mzi_probing import plan_calibration
from benes.measurements.pm_calibration import (DEFAULT_MAX_ROUNDS, DEFAULT_TOLERANCE_V, PMCalibrationRun,
                                               load_pm_checkpoint, run_pm_calibration, save_pm_calibration,
                                               save_pm_checkpoint)
from benes.measurements.pm_convergence import ConvergenceHistory, draw_convergence
from benes.measurements.power_route_check import (plan_route_checks, run_power_route_check,
                                                   save_power_route_check)
from benes.measurements.calibration_compare import AGREE_RAD, compare_runs, load_run, table_rows, write_comparison
from benes.measurements.recalibrate import recalibrate
from benes.measurements.wdm_comb import INPUTS
from benes.paths import app_dir

LASER_DETECTION_RANGE_NM = (1550.0, 1560.0)
DETECT_OSA = "OSA · all lasers on"
DETECT_POWER_METER = "Power meter · one laser at a time"
PATHS_PRIMARY = "Primary"
PATHS_ALTERNATIVE = "Alternative"
METER_HP = "HP 8152A"
METER_ARDUINO_HP = "Arduino + HP BNC"
# Reads the HP 8152A like METER_HP; calibration optimizes one shared routing table.
METER_NEW = "Power Meter (New)"
METER_VIA_JDSU = "JDSU common (any output)"


class CalibrationMixin:
    """Mixed into ``BenesApp``; relies on the state it sets up."""

    def build_calibration_tab(self):
        """Detection settings, calibration and state-check controls beside the live view."""
        controls_column = ttk.Frame(self.calibration_tab, padding=(18, 18, 8, 18))
        controls_column.pack(side="left", fill="y")
        control_scroll = VerticalScrolledFrame(controls_column)
        control_scroll.pack(fill="both", expand=True)
        controls = ttk.Frame(control_scroll.content, padding=(0, 0, 12, 0))
        controls.pack(anchor="nw", fill="x")
        # Both columns scroll on their own, so the tab itself never needs a second scrollbar.
        results_scroll = VerticalScrolledFrame(self.calibration_tab)
        results_scroll.pack(side="left", fill="both", expand=True)
        results = ttk.Frame(results_scroll.content, padding=(8, 18, 18, 18))
        results.pack(fill="both", expand=True)

        ttk.Label(controls, text="MZI CALIBRATION", foreground=ACCENT,
                  font=("Segoe UI", 10, "bold")).pack(anchor="w")
        ttk.Label(controls, wraplength=330, text=(
            "Choose OSA or power-meter calibration below. Power Meter (New) starts from arbitrary MZI "
            "states and jointly minimizes routing leakage for the complete cross/bar table, then verifies routing "
            "before saving. The other methods use the probe plan shown below.")).pack(anchor="w", pady=(4, 10))

        self.build_detection_frame(controls)

        lasers = ttk.LabelFrame(controls, text="WDM lines (OSA method)", padding=10)
        lasers.pack(fill="x", pady=(12, 0))
        self.cal_laser_labels = []
        for port in INPUTS:
            label = ttk.Label(lasers)
            label.grid(row=(port - 1) % 3, column=(port - 1) // 3, sticky="w", padx=(0, 18), pady=1)
            self.cal_laser_labels.append(label)
        self.cal_detect_lasers_button = ttk.Button(
            lasers, text="Detect six lasers (1550–1560 nm)", command=self.start_laser_channel_detection)
        self.cal_detect_lasers_button.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(lasers, text="Edit wavelengths…", command=lambda: self.notebook.select(
            self.tab_page(self.dataset_tab))).grid(row=4, column=0, columnspan=2, sticky="w", pady=(5, 0))

        sweep = ttk.LabelFrame(controls, text="Sweep", padding=10)
        sweep.pack(fill="x", pady=(12, 0))
        self.cal_fields = {}
        for row, (label, default) in enumerate((("Lower limit [V]", "0"), ("Upper limit [V]", "5"),
                                                 ("Step [V]", "0.1"), ("Settle [ms]", "50"),
                                                 ("Pass margin [dB]", f"{DEFAULT_PASS_DB:g}"))):
            ttk.Label(sweep, text=label).grid(row=row, column=0, sticky="w", pady=2)
            variable = tk.StringVar(value=default)
            ttk.Entry(sweep, textvariable=variable, width=9).grid(row=row, column=1, sticky="w", padx=(10, 0), pady=2)
            self.cal_fields[label] = variable
        ttk.Label(sweep, foreground="#9baec6", wraplength=320, text=(
            "Each point waits the settle time; the OSA then takes one sweep started after it (Single "
            "acquisition) or waits for two fresh sweeps (Continuous). The pass margin "
            "grades the OSA state checks.")).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))

        calibrate = ttk.LabelFrame(controls, text="Calibrate", padding=10)
        calibrate.pack(fill="x", pady=(12, 0))
        self.cal_plan_var = tk.StringVar()
        ttk.Label(calibrate, textvariable=self.cal_plan_var, wraplength=320).grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.cal_switch_var = tk.StringVar(value=next(iter(self.network.switches)))
        ttk.Label(calibrate, text="MZI").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.cal_switch_box = ttk.Combobox(calibrate, textvariable=self.cal_switch_var,
                                           values=tuple(self.network.switches), state="readonly", width=8)
        self.cal_switch_box.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=(8, 0))
        self.cal_switch_box.bind("<<ComboboxSelected>>", lambda event: self.show_selected_probe())
        self.cal_probe_var = tk.StringVar()
        ttk.Label(calibrate, textvariable=self.cal_probe_var, foreground="#9baec6", wraplength=320).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.cal_save_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(calibrate, text="Save the voltages found", variable=self.cal_save_var).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.cal_single_button = ttk.Button(calibrate, text="Sweep selected MZI", command=self.start_single_calibration)
        self.cal_single_button.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.cal_verify_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(calibrate, text="Then check all-cross and all-bar (OSA)", variable=self.cal_verify_var).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(calibrate, text="Probe paths").grid(row=6, column=0, sticky="w", pady=(6, 0))
        self.cal_paths_var = tk.StringVar(value=PATHS_PRIMARY)
        paths_box = ttk.Combobox(calibrate, textvariable=self.cal_paths_var, values=(PATHS_PRIMARY, PATHS_ALTERNATIVE),
                                 state="readonly", width=12)
        paths_box.grid(row=6, column=1, sticky="w", padx=(10, 0), pady=(6, 0))
        paths_box.bind("<<ComboboxSelected>>", lambda event: self.update_calibration_plan())
        ttk.Label(calibrate, foreground="#9baec6", wraplength=320, text=(
            "Alternative probes each MZI through another laser and output fiber and does not save its "
            "voltages; compare it with a primary run below.")).grid(row=7, column=0, columnspan=2, sticky="w")
        self.cal_all_button = ttk.Button(calibrate, text="Calibrate all visible MZIs", style="Accent.TButton",
                                         command=self.start_complete_calibration)
        self.cal_all_button.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.cal_resume_button = ttk.Button(calibrate, text="Resume Power Meter (New) run...",
                                            command=self.resume_pm_new_calibration)
        self.cal_resume_button.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.cal_reextract_button = ttk.Button(calibrate, text="Re-extract saved calibration…",
                                               command=self.reextract_saved_calibration)
        self.cal_reextract_button.grid(row=10, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.cal_compare_button = ttk.Button(calibrate, text="Compare two calibrations…",
                                             command=self.compare_saved_calibrations)
        self.cal_compare_button.grid(row=11, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        checks = ttk.LabelFrame(controls, text="State checks", padding=10)
        checks.pack(fill="x", pady=(12, 0))
        ttk.Label(checks, text="OSA · all lasers on", foreground="#9baec6").pack(anchor="w")
        self.cal_alignment_button = ttk.Button(checks, text="Alignment check (all 0 V)",
                                               command=self.start_alignment_check)
        self.cal_alignment_button.pack(fill="x")
        self.cal_routed_button = ttk.Button(checks, text="Check routed states", command=self.start_routed_check)
        self.cal_routed_button.pack(fill="x", pady=(6, 0))
        ttk.Label(checks, foreground="#9baec6", wraplength=320, text=(
            "Routed states applies the Routing tab's switch states with their saved voltages and leaves them "
            "applied.")).pack(anchor="w", pady=(6, 0))
        ttk.Separator(checks).pack(fill="x", pady=(10, 8))
        self.cal_power_route_button = ttk.Button(
            checks, text="Check all routes with power meter", command=self.start_power_route_check)
        self.cal_power_route_button.pack(fill="x")
        ttk.Label(checks, foreground="#9baec6", wraplength=320, text=(
            "One Newport laser at a time; 36 input-to-output routes and six JDSU output readings "
            "per route. Uses saved cross/bar voltages on the path and 0 V elsewhere. "
            "Select Power meter on JDSU common in Detection first.")).pack(anchor="w", pady=(6, 0))

        self.cal_comment_var = tk.StringVar()
        ttk.Label(controls, text="Comment").pack(anchor="w", pady=(12, 0))
        ttk.Entry(controls, textvariable=self.cal_comment_var).pack(fill="x")
        self.cal_stop_button = ttk.Button(controls, text="Stop", command=self.stop_mzi_calibration, state="disabled")
        self.cal_stop_button.pack(fill="x", pady=(10, 0))
        ttk.Label(controls, text="For a rehearsal without hardware use a dry-run voltage board (and OSA "
                                 "Simulate for the OSA method): a simulated chip answers.",
                  foreground="#9baec6", wraplength=330).pack(anchor="w", pady=(10, 0))
        self.cal_status_var = tk.StringVar(value="Choose a detection method, then calibrate.")
        ttk.Label(controls, textvariable=self.cal_status_var, wraplength=330).pack(anchor="w", pady=(8, 4))

        # Live view: expected light in each input's colour, MZI status colours, detector ring on the read output.
        self.cal_canvas = tk.Canvas(results, bg=BG, highlightthickness=0, height=260)
        self.cal_canvas.pack(fill="x")
        self.cal_canvas.bind("<Configure>", lambda event: self.draw_calibration_diagram())
        legend = ttk.Frame(results)
        legend.pack(fill="x", pady=(2, 8))
        # Four entries per row so the legend does not widen the tab.
        for index, status in enumerate(("pending", "saved", "active", "calibrated", "partial", "inverted", "hidden")):
            color, text = CAL_STATUS[status]
            ttk.Label(legend, text=f"■ {text}", foreground=color).grid(
                row=index // 4, column=index % 4, sticky="w", padx=(0, 12))
        ttk.Label(legend, text="Solid: lit path · dashes: the other state",
                  foreground="#9baec6").grid(row=1, column=3, columnspan=2, sticky="w")

        views = ttk.Notebook(results)
        views.pack(fill="both", expand=True)
        table_page, matrix_page, overlay_page, sweep_page, power_route_page, convergence_page = (
            ttk.Frame(views) for _ in range(6))
        views.add(table_page, text="MZIs")
        views.add(convergence_page, text="Convergence")
        views.add(sweep_page, text="Sweeps")
        views.add(matrix_page, text="Output matrix")
        views.add(overlay_page, text="OSA overlay")
        views.add(power_route_page, text="Power routes")
        self.cal_views = views
        self.cal_matrix_page = matrix_page
        self.cal_overlay_page = overlay_page
        self.cal_sweep_page = sweep_page
        self.cal_power_route_page = power_route_page
        self.cal_convergence_page = convergence_page
        self.cal_convergence = None
        self.cal_convergence_hint = ttk.Label(
            convergence_page, text="A Power Meter (New) run plots its routing leakage converging here.")
        self.cal_convergence_hint.place(relx=0.5, rely=0.5, anchor="center")
        style = ttk.Style(self)
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT, rowheight=24)
        style.configure("Treeview.Heading", background="#263650", foreground=TEXT, font=("Segoe UI", 9, "bold"))
        # Modest starting widths; the columns stretch to fill a wider window.
        columns = (("mzi", "MZI", 50), ("status", "Status", 90), ("probe", "Probe", 170),
                   ("cross", "Cross [V]", 70), ("bar", "Bar [V]", 70), ("extinction", "Extinction [dB]", 100),
                   ("check", "State checks", 120))
        self.cal_table = ttk.Treeview(table_page, columns=[name for name, _, _ in columns], show="headings",
                                      height=8)
        for name, heading, width in columns:
            self.cal_table.heading(name, text=heading)
            self.cal_table.column(name, width=width, anchor="w" if name == "probe" else "center")
        for status, (color, _) in CAL_STATUS.items():
            self.cal_table.tag_configure(status, foreground=color)
        self.cal_table.pack(fill="both", expand=True)
        self.cal_table.bind("<<TreeviewSelect>>", self.select_calibration_row)

        ttk.Label(matrix_page, foreground="#9baec6", wraplength=600, text=(
            "Peak power [dBm] of each input's line at each output for the last OSA readout. ● marks the line "
            "expected at that output; the row colour is the strongest line.")).pack(anchor="w", pady=(6, 4))
        self.cal_matrix_title = tk.StringVar(value="No readout yet")
        ttk.Label(matrix_page, textvariable=self.cal_matrix_title, font=("Segoe UI", 10, "bold")).pack(anchor="w")
        matrix_columns = ["output"] + [f"in{port}" for port in INPUTS] + ["strongest"]
        self.cal_matrix = ttk.Treeview(matrix_page, columns=matrix_columns, show="headings", height=6)
        for name in matrix_columns:
            heading = ("Output" if name == "output" else "Strongest" if name == "strongest"
                       else f"In {name[2:]}")
            self.cal_matrix.heading(name, text=heading)
            self.cal_matrix.column(name, width=80, anchor="center")
        for port in INPUTS:
            self.cal_matrix.tag_configure(f"input{port}", foreground=WDM_COLORS[port - 1])
        self.cal_matrix.pack(fill="both", expand=True)

        self.cal_power_route_summary = tk.StringVar(value="Run the power meter route check to inspect all 36 paths.")
        ttk.Label(power_route_page, textvariable=self.cal_power_route_summary,
                  wraplength=850).pack(anchor="w", pady=(4, 8))
        route_columns = ("input", "target", "strongest", "margin", "verdict", "suspects") + \
                        tuple(f"out{port}" for port in OUTPUTS)
        route_table_frame = ttk.Frame(power_route_page)
        route_table_frame.pack(fill="both", expand=True)
        self.cal_power_route_table = ttk.Treeview(route_table_frame, columns=route_columns,
                                                   show="headings", height=12)
        route_headings = {"input": "Input", "target": "Target", "strongest": "Strongest",
                          "margin": "Margin [dB]", "verdict": "Result", "suspects": "Possible switch"}
        for column in route_columns:
            self.cal_power_route_table.heading(column, text=route_headings.get(column, column.upper() + " [dBm]"))
            self.cal_power_route_table.column(column, width=120 if column == "suspects" else 86,
                                              anchor="center")
        for verdict, color in (("pass", ACCENT), ("misroute", "#ff6b6b"),
                               ("ambiguous", "#ffa94d"), ("no_signal", "#9baec6")):
            self.cal_power_route_table.tag_configure(verdict, foreground=color)
        self.cal_power_route_table.pack(side="top", fill="both", expand=True)
        route_scroll = ttk.Scrollbar(route_table_frame, orient="horizontal",
                                     command=self.cal_power_route_table.xview)
        route_scroll.pack(side="bottom", fill="x")
        self.cal_power_route_table.configure(xscrollcommand=route_scroll.set)
        self.cal_power_route_table.bind("<<TreeviewSelect>>", self.select_power_route_result)
        self.cal_power_route_results = {}
        self.cal_power_route_preview = False
        self.cal_power_route_suspects = set()
        self.cal_power_route_plan = ()

        self.cal_overlay_plots = ttk.Notebook(overlay_page)
        self.cal_overlay_plots.pack(fill="both", expand=True)
        self.cal_overlay_items = {}
        self.cal_overlay_hint = ttk.Label(overlay_page, text="State-check OSA curves appear here, overlaid by output.")
        self.cal_overlay_hint.place(relx=0.5, rely=0.5, anchor="center")

        sweep_bar = ttk.Frame(sweep_page)
        sweep_bar.pack(side="top", fill="x", pady=(4, 4))
        ttk.Label(sweep_bar, text="X axis").pack(side="left")
        self.cal_x_axis_var = tk.StringVar(value="Voltage [V]")
        cal_x_box = ttk.Combobox(sweep_bar, textvariable=self.cal_x_axis_var,
                                 values=("Voltage [V]", "Heater power [mW]"), state="readonly", width=18)
        cal_x_box.pack(side="left", padx=(8, 10))
        cal_x_box.bind("<<ComboboxSelected>>", lambda event: self.replot_calibration_x_axis())
        ttk.Label(sweep_bar, text="Heater power uses R heater and R total from MZI / pin mapping.",
                  foreground="#9baec6").pack(side="left")
        self.cal_plots = ttk.Notebook(sweep_page)
        self.cal_plots.pack(fill="both", expand=True)
        self.cal_plot_items = {}
        self.cal_plot_hint = ttk.Label(sweep_page, text="Sweep plots appear here, one tab per MZI.")
        self.cal_plot_hint.place(relx=0.5, rely=0.5, anchor="center")

        progress = ttk.Frame(results)
        progress.pack(fill="x", pady=(8, 0))
        self.cal_mzi_progress_var = tk.StringVar(value="MZIs completed: 0/0")
        self.cal_sweep_progress_var = tk.StringVar(value="Sweep points completed: 0/0")
        ttk.Label(progress, textvariable=self.cal_mzi_progress_var).grid(row=0, column=0, sticky="w")
        self.cal_mzi_progress = ttk.Progressbar(progress, maximum=1)
        self.cal_mzi_progress.grid(row=0, column=1, sticky="ew", padx=(12, 0))
        ttk.Label(progress, textvariable=self.cal_sweep_progress_var).grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.cal_sweep_progress = ttk.Progressbar(progress, maximum=1)
        self.cal_sweep_progress.grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=(4, 0))
        progress.columnconfigure(1, weight=1)

        self.cal_rows = {}
        self.cal_plan = None
        self.cal_view = {"states": reference_states(self.network), "probe": None, "reading": None,
                         "dominant": {}, "note": "All MZIs parked at 0 V; logical states unverified."}
        self.reset_calibration_rows()
        for variable in (self.detection_method_var, self.detection_position_var, self.detection_meter_var):
            variable.trace_add("write", lambda *_: self.update_calibration_plan())
        self.update_calibration_lasers()

    def build_detection_frame(self, parent):
        frame = ttk.LabelFrame(parent, text="Detection", padding=10)
        frame.pack(fill="x")
        meter = ttk.Frame(frame)
        meter.grid(row=0, column=0, columnspan=4, sticky="ew")
        ttk.Label(frame, text="Choose OSA or Power meter in the shared header above the tabs.",
                  foreground="#9baec6").grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(meter, text="Meter").grid(row=0, column=0, sticky="w")
        ttk.Combobox(meter, textvariable=self.detection_meter_var,
                     values=(METER_HP, METER_ARDUINO_HP, METER_NEW),
                     state="readonly", width=20).grid(row=0, column=1, sticky="w", padx=(10, 0))
        ttk.Label(meter, text="Meter on").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(meter, textvariable=self.detection_position_var,
                     values=(METER_VIA_JDSU,) + tuple(f"Output {output}" for output in OUTPUTS),
                     state="readonly", width=24).grid(row=1, column=1, sticky="w", padx=(10, 0), pady=(4, 0))
        ttk.Label(meter, text="Newport slot per input (bays are reversed: slot 1 feeds input 6)",
                  foreground="#9baec6", wraplength=320).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 2))
        slots = ttk.Frame(meter)
        slots.grid(row=3, column=0, columnspan=2, sticky="w")
        for index, port in enumerate(INPUTS):
            ttk.Label(slots, text=f"In {port}", foreground=WDM_COLORS[port - 1]).grid(
                row=index // 3, column=2 * (index % 3), sticky="w", padx=(0, 4), pady=1)
            ttk.Combobox(slots, textvariable=self.laser_slot_vars[port], values=tuple(map(str, range(1, 17))),
                         state="readonly", width=3).grid(row=index // 3, column=2 * (index % 3) + 1,
                                                         sticky="w", padx=(0, 12), pady=1)
        ttk.Label(meter, text="Laser settle [s]").grid(row=4, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(meter, textvariable=self.laser_settle_var, width=8).grid(row=4, column=1, sticky="w",
                                                                         padx=(10, 0), pady=(6, 0))
        limits = ttk.Frame(meter)
        limits.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(limits, text="HP BNC low mean ADC").pack(side="left")
        ttk.Entry(limits, textvariable=self.hp_bnc_low_adc_var, width=6).pack(side="left", padx=(6, 14))
        ttk.Label(limits, text="high mean ADC").pack(side="left")
        ttk.Entry(limits, textvariable=self.hp_bnc_high_adc_var, width=6).pack(side="left", padx=(6, 0))
        ttk.Label(meter, foreground="#9baec6", wraplength=320, text=(
            "Connect the Newport controller in its tab; the TECs must be on. Each probe lights its input "
            "only, and the lasers return to their previous states afterwards. Arduino + HP BNC uses "
            "Arduino A0 measures each voltage. If its ADC mean is outside the limits, the heater is held, "
            "GPIB changes the fixed HP range, waits for settling, and Arduino measures that voltage "
            f"again. Keep the high limit below {BNC_CLIP_ADC:g}, where the HP BNC output clips. "
            "Individual ADC samples are integers; their mean can be decimal. HP settings are in "
            "Thermal crosstalk; Arduino settings are in Hardware.")).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))
        new = ttk.Frame(meter)
        new.grid(row=7, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.pm_new_rounds_var = tk.StringVar(value=str(DEFAULT_MAX_ROUNDS))
        self.pm_new_tolerance_var = tk.StringVar(value=f"{DEFAULT_TOLERANCE_V:g}")
        ttk.Label(new, text="Power Meter (New): max rounds").grid(row=0, column=0, sticky="w")
        ttk.Entry(new, textvariable=self.pm_new_rounds_var, width=5).grid(row=0, column=1, sticky="w", padx=(6, 0))
        ttk.Label(new, text="converged at [V]").grid(row=1, column=0, sticky="w", pady=(2, 0))
        ttk.Entry(new, textvariable=self.pm_new_tolerance_var, width=5).grid(row=1, column=1, sticky="w",
                                                                            padx=(6, 0), pady=(2, 0))
        ttk.Label(new, foreground="#9baec6", wraplength=320, text=(
            "Power Meter (New) calibrates the complete shared cross/bar table with one fixed input laser "
            "on at a time. It measures background noise, finds initial fringe candidates, then jointly "
            "minimizes wrong-output power across routing configurations. It saves all 24 voltages together "
            "after convergence, cross/bar checks, all 36 routes and withheld configurations pass. "
            "0 V has no assumed logical state. The pass margin grades routing checks. Selected-MZI sweeps, "
            "probe paths and OSA state checks do not apply.")).grid(
                row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

        def show_meter(*_):
            if self.detection_method_var.get() == DETECT_POWER_METER:
                meter.grid()
            else:
                meter.grid_remove()

        self.detection_method_var.trace_add("write", show_meter)
        show_meter()

    def power_meter_method(self):
        return self.detection_method_var.get() == DETECT_POWER_METER

    def pm_new_method(self):
        return self.power_meter_method() and self.detection_meter_var.get() == METER_NEW

    def detection_ports(self):
        """0-based (inputs, outputs) the chosen detection can light and read."""
        if not self.power_meter_method():
            return tuple(sorted(self.calibration_wavelengths())), tuple(range(self.network.size))
        position = self.detection_position_var.get()
        outputs = (tuple(range(self.network.size)) if position == METER_VIA_JDSU
                   else (int(position.split()[-1]) - 1,))
        return tuple(range(self.network.size)), outputs

    def detection_summary(self):
        if not self.power_meter_method():
            return f"{DETECT_OSA}, lines on inputs {', '.join(str(row + 1) for row in self.detection_ports()[0]) or '—'}"
        return (f"{self.detection_meter_var.get()} on {self.detection_position_var.get()}, "
                "one Newport laser at a time")

    def calibrated_switches(self):
        calibration = self.controller.settings["calibration"]
        return {name for name in self.network.switches if calibration[name]["straight"] is not None}

    def update_calibration_plan(self):
        """Work out which MZIs the current detection can see, and through which probe."""
        if not hasattr(self, "cal_rows") or self.mzi_calibration_running:
            return
        inputs, outputs = self.detection_ports()
        self.cal_plan = plan_calibration(self.network, inputs=inputs, outputs=outputs,
                                         known=self.calibrated_switches(), alternative=self.alternative_paths())
        self.cal_single_button.configure(state="disabled" if self.pm_new_method() else "normal")
        self.cal_all_button.configure(text="Calibrate complete cross/bar table" if self.pm_new_method()
                                      else "Calibrate all visible MZIs")
        if self.pm_new_method():
            self.cal_plan_var.set(
                "Joint table calibration: measure sources, initialize all switches, minimize wrong-output "
                "power, then verify the complete table before saving.")
            for name, row in self.cal_rows.items():
                row["probe"] = "shared routing table; multiple inputs and configurations"
                if row["status"] == "hidden":
                    row["status"] = "pending"
                self.show_calibration_row(name)
            self.show_selected_probe()
            return
        for name, row in self.cal_rows.items():
            probe = self.cal_plan.probe_for(name)
            row["probe"] = (probe.describe() if probe is not None else
                            f"not visible: {self.cal_plan.unreachable.get(name, '')}")
            if row["status"] in ("pending", "hidden"):
                row["status"] = "pending" if probe is not None else "hidden"
            self.show_calibration_row(name)
        visible = len(self.cal_plan.steps)
        text = f"{visible}/{len(self.network.switches)} MZIs visible with {self.detection_summary()}."
        if self.cal_plan.unreachable:
            text += " Not visible: " + ", ".join(self.cal_plan.unreachable) + " (see the MZIs table)."
        if any(probe.biased for probe in self.cal_plan.steps):
            text += " Some probes hold calibrated MZIs at bar, so Calibrate all orders them."
        self.cal_plan_var.set(text)
        self.show_selected_probe()

    def show_selected_probe(self):
        self.cal_power_route_preview = False
        self.cal_power_route_suspects = set()
        name = self.cal_switch_var.get()
        probe = None if self.cal_plan is None else self.cal_plan.probe_for(name)
        if self.pm_new_method():
            self.cal_probe_var.set("Use Calibrate complete cross/bar table. All switches are optimized together.")
        elif probe is not None:
            self.cal_probe_var.set(f"Probe: {probe.describe()}.")
        elif self.cal_plan is not None:
            self.cal_probe_var.set(f"{name} is not visible: {self.cal_plan.unreachable.get(name, '')}.")
        self.draw_calibration_diagram()

    def calibration_wavelengths(self):
        """{0-based input: nm} from the WDM tab fields, as typed."""
        return {row: wavelength for row, wavelength, _ in self.wdm_routes()}

    def update_calibration_lasers(self):
        wavelengths = self.calibration_wavelengths()
        for row, label in enumerate(self.cal_laser_labels):
            wavelength = wavelengths.get(row)
            label.configure(text=f"In {row + 1} · " + ("no line" if wavelength is None else f"{wavelength:g} nm"),
                            foreground="#71829a" if wavelength is None else WDM_COLORS[row])
        self.update_calibration_plan()

    def start_laser_channel_detection(self):
        """Read the OSA comb and fill the six input wavelengths by wavelength order."""
        try:
            if self.mzi_calibration_running:
                raise RuntimeError("Wait for the MZI calibration to finish")
            if self.osa_button.instate(["disabled"]):
                raise RuntimeError("Wait for the current OSA trace read to finish")
            read = self.osa_reader()
            self.require_osa_lasers()
            self.calibration_plot_support()
        except (ImportError, RuntimeError, ValueError) as error:
            messagebox.showerror("Laser-channel detection unavailable", str(error), parent=self)
            return

        self.set_osa_reading(True)
        self.claim_osa_lasers(True)
        self.begin_activity("laser_detection", "Detecting laser channels from OSA outputs...")
        self.cal_detect_lasers_button.configure(state="disabled")
        self.cal_status_var.set("Reading OSA outputs for six laser channels in 1550–1560 nm...")

        def acquire():
            traces = []
            lasers_started = False
            wavelengths = None
            error = None
            try:
                self.light_osa_lasers()
                lasers_started = True
                switch = self.osa_output_switch
                if switch.connected and len(switch.mapped_outputs()) == len(INPUTS):
                    wavelengths = self.detect_laser_channels_from_outputs(read, traces)
                else:
                    wave, power = read()
                    wave, power = osa.trim_spurious_tail(wave, power)
                    traces.append(("OSA trace", wave, power))
                    wavelengths = osa.find_laser_wavelengths(
                        wave, power, count=len(INPUTS), wavelength_range_nm=LASER_DETECTION_RANGE_NM)
            except Exception as failure:
                error = str(failure)
            finally:
                if lasers_started:
                    try:
                        self.finish_osa_lasers()
                    except Exception as failure:
                        error = error or str(failure)
            self.after(0, lambda: self.finish_laser_channel_detection(
                wavelengths=wavelengths, traces=traces, error=error))

        threading.Thread(target=acquire, daemon=True).start()

    def detect_laser_channels_from_outputs(self, read, traces):
        """Read all mapped outputs and detect one dominant wavelength per output."""
        switch = self.osa_output_switch
        outputs = switch.mapped_outputs()
        peaks = []
        for index, output in enumerate(outputs, start=1):
            self.after(0, lambda o=output, i=index: self.cal_status_var.set(
                f"Reading OSA output {o} ({i}/{len(outputs)})..."))
            if hasattr(self, "update_activity"):
                self.after(0, lambda o=output, i=index: self.update_activity(
                    "laser_detection", i - 1, total=len(outputs) + 1,
                    detail=f"Detecting lasers: reading output {o} ({i}/{len(outputs)})"))
            switch.select_output(output)
            wave, power = read(output)
            wave, power = osa.trim_spurious_tail(wave, power)
            traces.append((f"Out {output} (fiber {fiber_number(output)})", wave, power))
            if hasattr(self, "update_activity"):
                self.after(0, lambda o=output, i=index: self.update_activity(
                    "laser_detection", i, detail=f"Detected spectrum at output {o} ({i}/{len(outputs)})"))
            peaks.extend(osa.find_laser_wavelengths(
                wave, power, count=1, wavelength_range_nm=LASER_DETECTION_RANGE_NM))
        try:
            return osa.distinct_laser_wavelengths(
                peaks, count=len(INPUTS), wavelength_range_nm=LASER_DETECTION_RANGE_NM)
        except ValueError:
            # A line may be strongest at more than one output. A full comb in
            # any readout can still provide the six wavelength positions.
            for _, wave, power in traces:
                try:
                    return osa.find_laser_wavelengths(
                        wave, power, count=len(INPUTS), wavelength_range_nm=LASER_DETECTION_RANGE_NM)
                except ValueError:
                    continue
            raise

    def finish_laser_channel_detection(self, wavelengths=None, traces=None, error=None):
        self.finish_activity("laser_detection", "Laser detection failed" if error else "Laser detection complete")
        self.set_osa_reading(False)
        self.claim_osa_lasers(False)
        self.cal_detect_lasers_button.configure(state="normal")
        if traces:
            self.show_laser_detection_overlay(traces, wavelengths or ())
        if error is not None:
            self.cal_status_var.set("Could not detect six laser channels from the OSA outputs.")
            messagebox.showerror("Laser-channel detection failed", error, parent=self)
            return
        assignment = {str(port): wavelength for port, wavelength in zip(INPUTS, wavelengths)}
        try:
            self.set_wdm_assignment(assignment)
            self.save_wdm_plan(quiet=True)
        except (OSError, ValueError) as error:
            messagebox.showerror("Could not save wavelength plan", str(error), parent=self)
            return
        self.cal_status_var.set("Detected six 1550–1560 nm channels; inspect their curves in the OSA overlay tab.")

    def select_calibration_row(self, _event=None):
        selection = self.cal_table.selection()
        if selection and not self.mzi_calibration_running:
            self.cal_switch_var.set(selection[0])
            self.show_selected_probe()

    def reset_calibration_rows(self):
        """Show each MZI's saved voltages; clears this session's sweep and check results."""
        for name in self.network.switches:
            calibration = self.controller.settings["calibration"][name]
            saved = calibration["straight"] is not None and calibration["cross"] is not None
            self.cal_rows[name] = {"status": "saved" if saved else "pending", "probe": "", "cross": calibration["cross"],
                                   "bar": calibration["straight"], "extinction": None, "checks": []}
            self.show_calibration_row(name)

    def show_calibration_row(self, name):
        row = self.cal_rows[name]
        number = lambda value, digits=2: "—" if value is None or math.isinf(value) else f"{value:.{digits}f}"
        checks = " · ".join(f"{label} {verdict}" + ("" if margin is None else f" {margin:.1f}")
                            for label, verdict, margin in row["checks"])
        values = (name, CAL_STATUS[row["status"]][1], row["probe"], number(row["cross"]), number(row["bar"]),
                  "> 60" if row["extinction"] is not None and math.isinf(row["extinction"])
                  else number(row["extinction"], 1), checks)
        if self.cal_table.exists(name):
            self.cal_table.item(name, values=values, tags=(row["status"],))
        else:
            self.cal_table.insert("", "end", iid=name, values=values, tags=(row["status"],))

    def calibration_settings(self):
        """Voltages, settle time [s] and pass margin [dB] from the Sweep fields."""
        fields = self.cal_fields
        voltages = scan_voltages(*(float(fields[key].get()) for key in
                                   ("Lower limit [V]", "Upper limit [V]", "Step [V]")))
        settle_ms = float(fields["Settle [ms]"].get())
        if not 0 <= settle_ms <= 10000:
            raise ValueError("Settling time must be between 0 and 10000 ms")
        pass_db = float(fields["Pass margin [dB]"].get())
        if not 0 < pass_db <= 60:
            raise ValueError("The pass margin must be between 0 and 60 dB")
        return voltages, settle_ms / 1000, pass_db

    def reextract_saved_calibration(self):
        """Pick cross/bar again from a saved run's sweeps with the current extraction, then offer to apply."""
        if self.measurement_busy():
            messagebox.showinfo("Measurement running", "Wait for the current measurement to finish.", parent=self)
            return
        folder = filedialog.askdirectory(parent=self, title="Saved MZI calibration folder",
                                         initialdir=app_dir() / "Results")
        if not folder:
            return
        files = find_calibration_files(folder)
        try:
            if len(files) != 1:
                raise CalibrationAnalysisError(f"Expected one mzi_calibration.json under {folder}, "
                                               f"found {len(files)}")
            results = recalibrate(files[0])
        except (OSError, CalibrationAnalysisError) as error:
            messagebox.showerror("Re-extraction failed", str(error), parent=self)
            return
        current = self.controller.settings["calibration"]
        window = tk.Toplevel(self)
        window.title(f"Re-extract {files[0].parent.name}")
        self.fit_dialog_to_screen(window, preferred_width=720, preferred_height=420)
        columns = (("mzi", "MZI"), ("cross_now", "Cross now [V]"), ("cross_new", "Cross new [V]"),
                   ("bar_now", "Bar now [V]"), ("bar_new", "Bar new [V]"), ("method", "Placed by"))
        table = ttk.Treeview(window, columns=[key for key, _ in columns], show="headings", height=len(results))
        for key, heading in columns:
            table.heading(key, text=heading)
            table.column(key, width=150 if key == "method" else 100, anchor="center")
        fmt = lambda value: "—" if value is None else f"{value:.2f}"
        changed = []
        for result in results:
            now = current[result.name]
            differs = result.cross is not None and (result.cross, result.bar) != (now["cross"], now["straight"])
            if differs:
                changed.append(result)
            table.insert("", "end", values=(result.name + (" *" if differs else ""), fmt(now["cross"]),
                                            fmt(result.cross), fmt(now["straight"]), fmt(result.bar),
                                            result.method))
        table.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        ttk.Label(window, wraplength=680, text=(
            "* differs from the voltages in use. \"measured\": the brightest and darkest "
            "optical readings in the saved sweep set the voltages. "
            "Apply saves the new voltages and "
            "re-sends the Routing tab's switch states.")).pack(anchor="w", padx=10)

        def apply():
            try:
                for result in changed:
                    self.controller.set_calibration(result.name, result.bar, result.cross)
                if self.controller.connected:
                    self.apply_calibration()
                else:
                    self.show_calibrated_voltages()
            except (OSError, RuntimeError, ValueError) as error:
                messagebox.showerror("Re-extraction not applied", str(error), parent=window)
                return
            self.update_hardware_status(f"Re-extracted calibration applied to {len(changed)} MZI(s)")
            window.destroy()

        buttons = ttk.Frame(window)
        buttons.pack(fill="x", padx=10, pady=10)
        ttk.Button(buttons, text="Close", command=window.destroy).pack(side="right")
        ttk.Button(buttons, text=f"Apply {len(changed)} change(s)", style="Accent.TButton", command=apply,
                   state="normal" if changed else "disabled").pack(side="right", padx=(0, 8))

    def compare_saved_calibrations(self):
        """Pick two saved calibrations and compare each MZI's cross and bar, by voltage and by phase."""
        folders = []
        for title in ("First calibration (e.g. primary paths)", "Second calibration (e.g. alternative paths)"):
            folder = filedialog.askdirectory(parent=self, title=title, initialdir=app_dir() / "Results")
            if not folder:
                return
            folders.append(folder)
        try:
            first, second = (load_run(folder) for folder in folders)
            step_v = max(first.step_v, second.step_v)
            rows = table_rows(compare_runs(first, second), step_v)
            saved = write_comparison(second.folder / "calibration_comparison.csv", first, second, rows)
        except (OSError, CalibrationAnalysisError) as error:
            messagebox.showerror("Comparison failed", str(error), parent=self)
            return
        window = tk.Toplevel(self)
        window.title(f"Compare {first.folder.name} with {second.folder.name}")
        self.fit_dialog_to_screen(window, preferred_width=1100, preferred_height=440)
        columns = (("mzi", "MZI", 60), ("first_path", "First path", 110), ("second_path", "Second path", 110),
                   ("cross", "Cross [V]", 110), ("cross_phase", "Δφ cross [rad]", 100), ("cross_verdict", "Cross", 130),
                   ("bar", "Bar [V]", 110), ("bar_phase", "Δφ bar [rad]", 100), ("bar_verdict", "Bar", 130),
                   ("p_pi", "Pπ [V²]", 110))
        table = ttk.Treeview(window, columns=[key for key, *_ in columns], show="headings", height=len(rows))
        for key, heading, width in columns:
            table.heading(key, text=heading)
            table.column(key, width=width, anchor="center")
        pair = lambda row, key: f"{row[key + '_first_v'] or '—'} / {row[key + '_second_v'] or '—'}"
        for row in rows:
            table.insert("", "end", values=(
                row["mzi"], row["first_path"], row["second_path"],
                pair(row, "cross"), row["cross_phase_rad"] or "—", row["cross_verdict"],
                pair(row, "bar"), row["bar_phase_rad"] or "—", row["bar_verdict"],
                f"{row['p_pi_first_v2'] or '—'} / {row['p_pi_second_v2'] or '—'}"))
        table.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        differ = sum(row[f"{state}_verdict"].startswith("differ") for row in rows for state in ("cross", "bar"))
        ttk.Label(window, wraplength=1060, text=(
            f"{differ} of {2 * len(rows)} states differ. Δφ is the heater phase between the two voltages, from the "
            f"fitted fringe: within {AGREE_RAD:g} rad (under about −20 dB leakage) they set the same state, even a fringe "
            f"period apart. Within one step ({step_v:g} V) they agree outright. Pπ is the V² for a π phase and should "
            f"not depend on the path. Saved {saved}.")).pack(anchor="w", padx=10)
        ttk.Button(window, text="Close", command=window.destroy).pack(side="right", padx=10, pady=10)

    def measurement_busy(self):
        return (self.mzi_calibration_running or self.crosstalk_running or self.wdm_running or
                self.dataset_batch_running or getattr(self, "route_optimizer_running", False)
                or getattr(self, "toggle_test_running", False))

    def calibration_hardware(self):
        """Validate the OSA instruments and wavelength plan; return (read_spectrum, wavelengths, half window, simulated)."""
        if self.measurement_busy():
            raise RuntimeError("Wait for the current measurement to finish")
        if self.osa_button.instate(["disabled"]):
            raise RuntimeError("Wait for the current OSA read to finish")
        if not self.controller.connected:
            raise RuntimeError("Connect the voltage board first (Hardware)")
        self.require_jdsu()
        self.require_osa_lasers()
        try:
            self.save_wdm_plan(quiet=True)
        except OSError as error:
            raise ValueError(f"Could not save the wavelength plan: {error}") from error
        wavelengths = wavelengths_from_assignment(self.wdm_plan.assignment)
        if not wavelengths:
            raise ValueError("Assign a comb wavelength to each laser input in the WDM comb tab")
        half_window = self.wdm_plan.settings["half_window_nm"]
        return self.osa_reader(), wavelengths, half_window, False

    def require_osa_lasers(self):
        """The OSA method reads all six lasers at once, so ``light_osa_lasers`` must be able to turn them on."""
        if not self.newport_controller.connected:
            raise RuntimeError("Connect the Newport laser controller in Hardware → Newport lasers first")
        if self.newport_panel.busy:
            raise RuntimeError("Wait for the Newport command to finish")
        self.laser_bank.configure({port: variable.get() for port, variable in self.laser_slot_vars.items()},
                                  self.laser_settle_var.get())

    def light_osa_lasers(self):
        """On the worker: snapshot laser states, then light every WDM input."""
        self.laser_bank.begin()
        try:
            switched = self.laser_bank.light_all()
        except Exception:
            try:
                self.laser_bank.finish()
            except Exception:
                pass
            raise
        if switched:
            status = f"Turned on the laser(s) for input {', '.join(map(str, switched))}."
            self.after(0, lambda: (self.cal_status_var.set(status), self.newport_panel.refresh_view(status)))

    def finish_osa_lasers(self):
        """On the worker: restore the laser states that preceded one OSA job."""
        self.laser_bank.finish()

    def claim_osa_lasers(self, claim):
        """On the Tk thread, keep manual Newport controls out of an OSA job."""
        self.newport_panel.busy = claim
        if not claim:
            try:
                self.newport_controller.read_states()
            except Exception:
                pass
        self.newport_panel.render()

    def require_jdsu(self):
        switch = self.osa_output_switch
        if not switch.connected:
            raise RuntimeError("Connect the OSA output switch first")
        for output in OUTPUTS:
            switch.channel_for(output)

    def detection_setup(self):
        """Validate the chosen detection on the Tk thread.

        Returns a dict whose ``open()`` runs on the worker thread and gives
        (detector, close); also the ports, unit and a context record.
        """
        for name in self.network.switches:
            if self.controller.settings["mapping"].get(name) is None:
                raise ValueError(f"Assign a voltage-board pin to {name} first")
        if not self.power_meter_method():
            read, wavelengths, half_window, simulate = self.calibration_hardware()
            switch = self.osa_output_switch
            return {"open": lambda: (OSALineDetector(switch, read, wavelengths, half_window), lambda: None),
                    "simulate": simulate, "unit": "mW", "osa": (read, wavelengths, half_window),
                    "inputs": tuple(sorted(wavelengths)), "outputs": tuple(range(self.network.size)),
                    "context": {"detection": DETECT_OSA,
                                "laser_wavelengths_nm": {str(row + 1): value for row, value in wavelengths.items()},
                                "line_half_window_nm": half_window, "simulated": simulate,
                                "osa_sweeps_per_reading": self.wdm_plan.settings["osa_sweeps"],
                                "jdsu_channel_map": dict(switch.settings["channel_map"])}}

        if self.measurement_busy():
            raise RuntimeError("Wait for the current measurement to finish")
        if not self.controller.connected:
            raise RuntimeError("Connect the voltage board first (Hardware)")
        simulate = False
        self.laser_bank.configure({port: variable.get() for port, variable in self.laser_slot_vars.items()},
                                  self.laser_settle_var.get())
        slots = dict(self.laser_bank.settings["slots"])
        inputs, outputs = self.detection_ports()
        via_jdsu = len(outputs) > 1
        switch = self.osa_output_switch if via_jdsu else None
        if via_jdsu:
            self.require_jdsu()
        meter_name = self.detection_meter_var.get()
        context = {"detection": DETECT_POWER_METER, "meter": meter_name,
                   "meter_position": self.detection_position_var.get(), "simulated": simulate,
                   "newport_slot_per_input": {str(port): slot for port, slot in slots.items()},
                   "laser_settle_s": self.laser_bank.settings["settle_s"]}
        if via_jdsu:
            context["jdsu_channel_map"] = dict(switch.settings["channel_map"])
        fixed = None if via_jdsu else outputs[0]

        def detector(read_power, lasers, unit, label, begin_curve=None, end_curve=None,
                     rescan_points=None, finish_curve_points=None):
            return PowerMeterDetector(read_power, lasers, unit, switch, fixed, label,
                                      begin_curve=begin_curve, end_curve=end_curve,
                                      rescan_points=rescan_points,
                                      finish_curve_points=finish_curve_points)

        if not self.newport_controller.connected:
            raise RuntimeError("Connect the Newport laser controller in Hardware → Newport lasers first")
        if self.newport_panel.busy:
            raise RuntimeError("Wait for the Newport command to finish")
        if meter_name == METER_NEW and not via_jdsu:
            raise ValueError("Power Meter (New) reads every output: set Meter on to the JDSU common port")
        if meter_name in (METER_HP, METER_NEW):
            if self.hp_meter_busy:
                raise RuntimeError("Stop the HP meter stream or test first")
            options = self.hp_meter_options()
            context["hp_meter"] = options
            context["hp_power_readout"] = "linear_watts" if meter_name == METER_NEW else "dbm"

            def open_hp():
                release = None
                try:
                    meter, release = self.acquire_hp_meter(options)
                    read = meter.read_mw_or_none if meter_name == METER_NEW else lambda: dbm_to_mw(meter.read_dbm_or_none())
                    reader = detector(read, self.laser_bank, "mW", meter_name)
                    if meter_name == METER_NEW:
                        reader.allow_negative_readings = True
                        reader.head_id, reader.power_uncertainty, reader.metadata_error = "", None, ""
                        try:
                            channel = getattr(meter, "channel", None)
                            if channel not in (1, 2):
                                channel = 1 if options["channel"] == "A" else 2
                            reader.head_id = str(meter.read_head_id(channel) or "")
                            reader.power_uncertainty = specified_power_uncertainty_mw(
                                reader.head_id, options["wavelength_nm"])
                        except Exception as failure:
                            reader.head_id, reader.power_uncertainty = "", None
                            reader.metadata_error = str(failure)
                        context.update(hp_head_id=reader.head_id,
                                       hp_power_uncertainty_mw=reader.power_uncertainty,
                                       hp_head_metadata_error=reader.metadata_error)
                    return reader, release
                except BaseException:
                    if release is not None:
                        release()
                    raise

            return {"open": open_hp, "simulate": False, "unit": "mW", "osa": None, "hp": True,
                    "inputs": inputs, "outputs": outputs, "context": context}
        meter = self.power_meter
        if not meter.connected:
            raise RuntimeError("Connect the Arduino meter in Hardware first")
        if self.read_power_button.instate(["disabled"]):
            raise RuntimeError("Wait for the current Arduino reading to finish")
        context["arduino_settings"] = dict(meter.settings)

        if meter_name == METER_ARDUINO_HP:
            if meter.settings["stream_format"] != "raw":
                raise ValueError("Arduino + HP BNC requires the raw Arduino optical stream")
            if self.bnc_reference is None:
                raise ValueError("Set the BNC dBm reference in the Routing tab before Arduino + HP BNC calibration")
            if self.hp_meter_busy:
                raise RuntimeError("Stop the HP meter stream or test first")
            low_adc = float(self.hp_bnc_low_adc_var.get())
            high_adc = float(self.hp_bnc_high_adc_var.get())
            if not (math.isfinite(low_adc) and math.isfinite(high_adc) and
                    0 < low_adc < high_adc < meter.full_scale and high_adc > 10 * low_adc):
                raise ValueError("HP BNC ADC limits need 0 < low < high < full scale and high > 10 × low")
            if high_adc >= BNC_CLIP_ADC:
                raise ValueError(f"HP BNC high limit must be below {BNC_CLIP_ADC:g} ADC counts, "
                                 "where the HP analog output clips")
            options = self.hp_meter_options()
            channel = 1 if options["channel"] == "A" else 2
            reference = self.bnc_reference
            if (reference.resource, reference.channel) != (options["resource"], channel):
                raise ValueError("Reconnect the HP meter and set a new BNC dBm reference for this channel")
            context["hp_bnc"] = {"hp_meter": options, "low_adc": low_adc,
                                 "high_adc": high_adc,
                                 "range_settle_s": DEFAULT_RANGE_SETTLE_S,
                                 "recovery_method": "adaptive_fixed_range",
                                 "bnc_reference": reference.record()}

            def open_arduino_hp():
                hp = None
                release = None
                try:
                    hp, release = self.acquire_hp_meter(options, configure=False)
                    range_reader = ArduinoHPRangeSweep(
                        meter, hp, channel,
                        None if options["range"] == "Auto" else int(options["range"]),
                        low_adc=low_adc, high_adc=high_adc, bnc_reference=reference)
                    context["hp_bnc"]["reference_range_dbm"] = range_reader.reference_range_dbm
                    context["hp_bnc"]["point_ranges"] = range_reader.history
                    return (detector(range_reader.read, self.laser_bank, "mW",
                                     METER_ARDUINO_HP, begin_curve=range_reader.begin_curve,
                                     finish_curve_points=range_reader.finish_curve_points), release)
                except Exception:
                    if release is not None:
                        release()
                    raise

            return {"open": open_arduino_hp, "simulate": False, "unit": "mW",
                    "osa": None, "hp": True, "inputs": inputs, "outputs": outputs,
                    "context": context}

        raise ValueError(f"Unknown meter: {meter_name}")

    def claim_detection(self, setup, claim):
        """Keep the Newport panel and HP meter away from a running measurement."""
        if setup["simulate"]:
            return
        if setup["osa"] is not None:
            self.claim_osa_lasers(claim)
            return
        self.newport_panel.busy = claim
        self.newport_panel.render()
        if setup.get("hp"):
            self.hp_meter_busy = "measurement" if claim else None
            self.refresh_hp_connection_buttons()

    def start_power_route_check(self):
        """Exercise one calibrated path for every input/output pair."""
        try:
            if self.mzi_calibration_running:
                raise RuntimeError("Wait for the current calibration or check to finish")
            if not self.power_meter_method() or self.detection_position_var.get() != METER_VIA_JDSU:
                raise ValueError("Select Power meter on JDSU common in Detection first")
            setup = self.detection_setup()
            settle_ms = float(self.cal_fields["Settle [ms]"].get())
            pass_db = float(self.cal_fields["Pass margin [dB]"].get())
            if not math.isfinite(settle_ms) or not 0 <= settle_ms <= 10000:
                raise ValueError("Settling time must be between 0 and 10000 ms")
            if not math.isfinite(pass_db) or not 0 < pass_db <= 60:
                raise ValueError("Pass margin must be between 0 and 60 dB")
            settle_s = settle_ms / 1000
            calibration = self.controller.settings["calibration"]
            missing = [name for name in self.network.switches
                       if calibration[name]["cross"] is None or calibration[name]["straight"] is None]
            if missing:
                raise ValueError("Save cross and bar voltages for every MZI first: " + ", ".join(missing))
            plan = plan_route_checks(self.network)
            for name in self.network.switches:
                self.confirm_voltage_sweep(
                    [calibration[name]["cross"], calibration[name]["straight"]], names=[name])
        except (OSError, RuntimeError, ValueError, tk.TclError) as error:
            messagebox.showerror("Power route check unavailable", str(error), parent=self)
            return

        self.cal_power_route_preview = False
        self.cal_power_route_suspects = set()
        self.cal_power_route_plan = plan
        self.cal_power_route_results.clear()
        for row in self.cal_power_route_table.get_children():
            self.cal_power_route_table.delete(row)
        self.cal_power_route_summary.set("Checking 36 paths; six outputs are read for each path.")
        self.cal_views.select(self.cal_power_route_page)
        self.mzi_calibration_running = True
        self.calibration_stop_event = stop_event = threading.Event()
        self.cal_mzi_total = len(plan)
        self.cal_mzi_finished = 0
        self.cal_sweep_total = self.network.size
        self.cal_mzi_progress.configure(maximum=len(plan), value=0)
        self.cal_mzi_progress_var.set(f"Routes completed: 0/{len(plan)}")
        self.cal_sweep_progress.configure(maximum=self.network.size, value=0)
        self.cal_sweep_progress_var.set(f"Output readings: 0/{self.network.size}")
        self.begin_activity("calibration", "Checking calibrated power routes...",
                            len(plan) * self.network.size + 1)
        self.set_calibration_controls(True)
        self.claim_detection(setup, True)
        self.cal_status_var.set("Checking calibrated cross/bar paths with one laser at a time...")
        context = {
            "kind": "power_route_sanity",
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "comment": self.cal_comment_var.get().strip(),
            "pass_margin_db": pass_db,
            "settle_s": settle_s,
            "minimum_laser_change_settle_s": 5.0,
            "jdsu_extra_settle_s": 0.0,
            "detection": setup["context"],
            "calibration": {name: dict(value) for name, value in calibration.items()},
            "jdsu_channel_map": dict(self.osa_output_switch.settings["channel_map"]),
        }
        dataset_text = self.dataset_folder_var.get().strip()
        dataset_root = Path(dataset_text) if dataset_text and (Path(dataset_text) / "benes_dataset.json").is_file() else None
        results = []

        def on_output(source, target, output, power, route_index, total):
            self.after(0, lambda: self.power_route_output_read(
                source, target, output, route_index, total))

        def on_route(result, index, total):
            self.after(0, lambda: self.power_route_result_read(result, index, total))

        def on_timing(timing):
            context["jdsu_sweep_timing"] = {
                key: timing[key] for key in ("count", "total_s", "minimum_s", "median_s", "maximum_s",
                                           "per_output_median_s")
            }
            self.after(0, lambda: self.cal_power_route_summary.set(
                f"JDSU readback: median {timing['median_s']:.3f} s/output, "
                f"max {timing['maximum_s']:.3f} s/output. Checking routes..."))

        def worker():
            error = save_error = None
            stopped = False
            folder = None
            detector = close = None
            try:
                detector, close = setup["open"]()
                run_power_route_check(
                    self.controller, detector.lasers, self.osa_output_switch, detector.read_power,
                    self.network, settle_s, pass_db, on_route=on_route, on_output=on_output,
                    on_timing=on_timing, stop_event=stop_event, plan=plan, results=results)
            except CalibrationStopped:
                stopped = True
            except Exception as failure:
                error = str(failure)
            finally:
                if close is not None:
                    try:
                        close()
                    except Exception as failure:
                        error = error or str(failure)
            if results:
                try:
                    folder = create_calibration_folder(app_dir(), "power_route_sanity", dataset_root)
                    save_power_route_check(folder, {**context, "status": "stopped" if stopped else
                                                    "failed" if error else "complete", "error": error}, results)
                except Exception as failure:
                    save_error = str(failure)
            self.after(0, lambda: self.finish_power_route_check(
                setup, results, error, stopped, folder, save_error))

        threading.Thread(target=worker, daemon=True).start()

    def power_route_output_read(self, source, target, output, route_index, total):
        self.update_activity("calibration", (route_index - 1) * self.network.size + output + 1,
                             detail=f"Input {source + 1} to output {target + 1}: reading output {output + 1}")
        self.cal_sweep_progress.configure(value=output + 1)
        self.cal_sweep_progress_var.set(f"Output readings: {output + 1}/{self.network.size}")
        route = self.cal_power_route_plan[route_index - 1][2]
        states = dict.fromkeys(self.network.switches, True)
        states.update(route.states)
        self.cal_view.update(states=states, probe=None, reading=output, lit={source},
                             dominant={}, note=f"Input {source + 1} → target output {target + 1}: "
                                               f"reading output {output + 1}.")
        self.draw_calibration_diagram()

    def power_route_result_read(self, result, index, total):
        self.cal_power_route_results[(result.source, result.target)] = result
        powers = [mw_to_dbm(power) for power in result.powers_mw]
        def display(power):
            return "—" if power is None else f"{power:.1f}"
        suspects = ", ".join(result.suspects) if result.suspects else (
            "path" if result.verdict != "pass" else "")
        key = f"{result.source}-{result.target}"
        values = (result.source + 1, result.target + 1,
                  "—" if result.strongest is None else result.strongest + 1,
                  display(result.margin_db), result.verdict, suspects,
                  *(display(power) for power in powers))
        if self.cal_power_route_table.exists(key):
            self.cal_power_route_table.item(key, values=values, tags=(result.verdict.replace(" ", "_"),))
        else:
            self.cal_power_route_table.insert("", "end", iid=key, values=values,
                                               tags=(result.verdict.replace(" ", "_"),))
        self.cal_mzi_finished = index
        self.cal_mzi_progress.configure(value=index)
        self.cal_mzi_progress_var.set(f"Routes completed: {index}/{total}")
        failures = sum(item.verdict != "pass" for item in self.cal_power_route_results.values())
        self.cal_power_route_summary.set(f"{index}/{total} paths checked · {failures} need inspection")

    def select_power_route_result(self, event=None):
        selection = self.cal_power_route_table.selection()
        if not selection:
            return
        source, target = map(int, selection[0].split("-"))
        result = self.cal_power_route_results.get((source, target))
        if result is None:
            return
        states = dict.fromkeys(self.network.switches, True)
        states.update(result.route.states)
        self.cal_power_route_preview = True
        self.cal_power_route_suspects = (
            set(result.suspects or (name for name, _ in result.route.states))
            if result.verdict != "pass" else set())
        location = "no measurable output" if result.strongest is None else f"strongest at output {result.strongest + 1}"
        note = (f"Input {source + 1} → target output {target + 1}: {result.verdict}; {location}. "
                + ("Red outlines mark possible switches on this failed path."
                   if self.cal_power_route_suspects else ""))
        self.cal_view.update(states=states, probe=None, reading=target,
                             lit={source},
                             dominant={} if result.strongest is None else {result.strongest: source},
                             note=note)
        self.cal_status_var.set(note)
        self.draw_calibration_diagram()

    def finish_power_route_check(self, setup, results, error, stopped, folder, save_error):
        self.claim_detection(setup, False)
        self.finish_mzi_job(error, stopped, folder, save_error, leaves_zero=True)
        finish_status = self.cal_status_var.get()
        self.cal_views.select(self.cal_power_route_page)
        for index, result in enumerate(results, start=1):
            if (result.source, result.target) not in self.cal_power_route_results:
                self.power_route_result_read(result, index, len(results))
        failed = [result for result in results if result.verdict != "pass"]
        passed = len(results) - len(failed)
        self.cal_power_route_summary.set(
            f"{passed}/{len(results)} paths pass the power margin; "
            f"{len(failed)} need inspection." + (f" Results: {folder}" if folder else ""))
        if results:
            selected = failed[0] if failed else results[0]
            key = f"{selected.source}-{selected.target}"
            self.cal_power_route_table.selection_set(key)
            self.cal_power_route_table.see(key)
            self.select_power_route_result()
        if not error and not stopped and not save_error:
            self.cal_status_var.set(self.cal_power_route_summary.get())
        else:
            self.cal_status_var.set(finish_status)

    def start_alignment_check(self):
        try:
            read, wavelengths, half_window, simulate = self.calibration_hardware()
            _, settle_s, pass_db = self.calibration_settings()
            self.calibration_plot_support()
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Alignment check unavailable", str(error), parent=self)
            return

        def job(hooks):
            check = check_alignment(self.controller, self.osa_output_switch, read, self.network, wavelengths,
                                    half_window, settle_s, hooks["on_output"], hooks["stop_event"])
            hooks["on_check"](check)
            hooks["checks"].append(check)

        self.run_mzi_job("alignment", "Alignment check: reading all outputs with every MZI at 0 V...", job,
                         wavelengths, half_window, simulate, pass_db, settle_s)

    def start_routed_check(self):
        states = dict(self.network.states)
        try:
            read, wavelengths, half_window, simulate = self.calibration_hardware()
            _, settle_s, pass_db = self.calibration_settings()
            calibration = self.controller.settings["calibration"]
            missing = [name for name in self.network.switches
                       if calibration[name]["cross" if states[name] else "straight"] is None]
            if missing:
                raise ValueError(f"Calibrate {', '.join(missing)} first; their routed state has no saved voltage")
            self.calibration_plot_support()
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("State check unavailable", str(error), parent=self)
            return

        def job(hooks):
            check = check_calibrated_states(self.controller, self.osa_output_switch, read, self.network, states,
                                            wavelengths, half_window, "Routed states", settle_s,
                                            hooks["on_output"], hooks["stop_event"])
            hooks["on_check"](check)
            hooks["checks"].append(check)

        self.cal_view["states"] = states
        self.run_mzi_job("routed_check", "Checking the routed states on every output...", job,
                         wavelengths, half_window, simulate, pass_db, settle_s, leaves_zero=False)

    def start_single_calibration(self):
        if self.pm_new_method():
            self.start_complete_calibration()
            return
        name = self.cal_switch_var.get()
        self.start_calibration([name], f"single_{name.replace('.', '_')}", self.cal_save_var.get(), verify=False)

    def start_complete_calibration(self):
        self.start_calibration(list(self.network.switches), "complete", True, self.cal_verify_var.get())

    def alternative_paths(self):
        return self.cal_paths_var.get() == PATHS_ALTERNATIVE

    def start_calibration(self, names, kind, save, verify):
        if self.pm_new_method():
            self.start_pm_new_calibration(names, kind, save)
            return
        # Only the run over every MZI turns the bench off at its end; the lasers stay on between routines.
        complete = kind == "complete"
        alternative = self.alternative_paths()
        if alternative:
            # A consistency run: its voltages are compared, not used.
            kind, save, verify = f"{kind}_alternative", False, False
        try:
            if self.mzi_calibration_running:
                raise RuntimeError("A calibration is already running")
            setup = self.detection_setup()
            voltages, settle_s, pass_db = self.calibration_settings()
            # A single sweep keeps the other MZIs' saved voltages; a full run re-plans as it goes.
            plan = plan_calibration(self.network, names, setup["inputs"], setup["outputs"],
                                    known=self.calibrated_switches(), alternative=alternative)
            if not plan.steps:
                hidden = "; ".join(f"{name}: {reason}" for name, reason in plan.unreachable.items())
                raise ValueError(f"No selected MZI is visible with this detection. {hidden}")
            dataset_root = self.calibration_dataset_root()
            self.confirm_voltage_sweep(voltages, names=[probe.name for probe in plan.steps])
            self.calibration_plot_support()
        except (ImportError, OSError, RuntimeError, ValueError, tk.TclError) as error:
            messagebox.showerror("MZI calibration unavailable", str(error), parent=self)
            return
        verify = verify and setup["osa"] is not None and not plan.unreachable
        self.cal_power_route_preview = False
        self.cal_power_route_suspects = set()
        context = {
            "kind": kind, **setup["context"],
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "comment": self.cal_comment_var.get().strip(), "unit": setup["unit"], "saved_voltages": save,
            "probe_paths": PATHS_ALTERNATIVE if alternative else PATHS_PRIMARY,
            "voltages_v": list(voltages), "settle_s": settle_s,
            "background": "MZIs off the probe cross at 0 V, or held at a calibrated bar where the plan says",
            "not_visible": plan.unreachable,
            "switch_pins": dict(self.controller.settings["mapping"]),
            "calibration_before": {name: dict(value) for name, value in self.controller.settings["calibration"].items()},
        }
        self.mzi_calibration_running = True
        self.calibration_stop_event = stop_event = threading.Event()
        self.cal_pass_db = pass_db
        self.cal_job_verdicts = {}
        self.cal_mzi_total = len(plan.steps)
        self.cal_mzi_finished = 0
        self.cal_sweep_total = len(voltages)
        self.cal_unit = setup["unit"]
        self.cal_arduino_log = "arduino_settings" in setup["context"] and setup["unit"] != "mW"
        self.cal_arduino_linthresh = max(abs(setup["context"].get("arduino_settings", {}).get("scale", 1.0)), 1e-12)
        self.cal_reference_lines = setup["osa"] is not None
        self.cal_hp_bnc_overlay = ("hp_bnc" in setup["context"] and
                                   (setup["context"].get("hp_bnc") or {}).get("recovery_method") != "adaptive_fixed_range")
        self.cal_hp_bnc_context = setup["context"].get("hp_bnc")
        self.begin_activity("calibration", f"Calibrating {len(plan.steps)} MZI(s)...",
                            len(plan.steps) * len(voltages) + 1)
        self.cal_mzi_progress.configure(maximum=len(plan.steps), value=0)
        self.cal_mzi_progress_var.set(f"MZIs completed: 0/{len(plan.steps)}")
        self.cal_sweep_progress.configure(maximum=len(voltages), value=0)
        self.cal_sweep_progress_var.set(f"Sweep points completed: 0/{len(voltages)}")
        if complete:
            self.remember_bench("calibration")
        self.set_calibration_controls(True)
        self.claim_detection(setup, True)
        for name in names:
            self.cal_rows[name]["checks"] = []
        self.cal_status_var.set(f"Calibrating with {self.detection_summary()}...")
        after = lambda function: lambda *args: self.after(0, lambda: function(*args))
        results, checks = {}, []

        def worker():
            error, stopped, folder, save_error = None, False, None, None
            try:
                if setup["osa"] is not None:
                    self.light_osa_lasers()
                detector, close = setup["open"]()
                try:
                    run_calibration(self.controller, detector, self.network, plan.steps, voltages, settle_s, save,
                                    results=results, on_step=after(self.calibration_probe_started),
                                    on_point=after(self.calibration_point),
                                    on_result=after(lambda result: self.calibration_switch_done(result, save)),
                                    stop_event=stop_event)
                finally:
                    close()
                if verify:
                    read, wavelengths, half_window = setup["osa"]
                    for label, crossed in (("All cross (calibrated)", True), ("All bar (calibrated)", False)):
                        check = check_calibrated_states(
                            self.controller, self.osa_output_switch, read, self.network,
                            dict.fromkeys(self.network.switches, crossed), wavelengths, half_window, label,
                            settle_s, after(self.calibration_output_read), stop_event)
                        checks.append(check)
                        self.after(0, lambda check=check: self.calibration_check_done(check))
            except CalibrationStopped:
                stopped = True
            except Exception as failure:
                error = str(failure)
            finally:
                if verify:
                    # The checks leave the calibrated states applied.
                    try:
                        reset_all(self.controller, self.network)
                    except Exception as failure:
                        error = error or str(failure)
                if setup["osa"] is not None:
                    try:
                        self.finish_osa_lasers()
                    except Exception as failure:
                        error = error or str(failure)
            if results or checks:
                status = "stopped" if stopped else "failed" if error else "complete"
                try:
                    folder = create_calibration_folder(app_dir(), kind, dataset_root)
                    record = {**context, "status": status, "error": error}
                    save_calibration(folder, record, results)
                    if checks:
                        save_state_checks(folder, record, checks, pass_db)
                except Exception as failure:
                    save_error = str(failure)
            self.after(0, lambda: self.finish_calibration(setup, error, stopped, folder, save_error, complete))

        threading.Thread(target=worker, daemon=True).start()

    def resume_pm_new_calibration(self):
        """Continue an interrupted Power Meter (New) run from its checkpoint."""
        path = filedialog.askopenfilename(parent=self, title="Power Meter (New) checkpoint",
                                          filetypes=[("Calibration checkpoint", "pm_checkpoint.json")])
        if not path:
            return
        try:
            context, run = load_pm_checkpoint(path)
            names = context["names"]
            pending = bool(getattr(run, "pending_commit", False))
            if (context.get("kind") != "complete_pm_new" or run.saved
                    or (run.converged or len(run.changes) >= max(context["max_rounds"],
                                                                 int(self.pm_new_rounds_var.get()))) and not pending):
                raise ValueError("This checkpoint has no remaining calibration rounds")
            if not self.pm_new_method():
                raise ValueError("Select Power Meter (New) in Detection before resuming")
            self.start_pm_new_calibration(names, "complete", True, resume=(Path(path), context, run))
        except (OSError, KeyError, TypeError, ValueError) as error:
            messagebox.showerror("Cannot resume calibration", str(error), parent=self)

    def start_pm_new_calibration(self, names, kind, save, resume=None):
        """Optimize one full shared table; save only after complete verification."""
        names, kind, save, complete = list(self.network.switches), "complete", True, True
        try:
            if self.mzi_calibration_running:
                raise RuntimeError("A calibration is already running")
            setup = self.detection_setup()
            wavelengths = {str(source): value for source, value in self.calibration_wavelengths().items()
                           if math.isfinite(value) and value > 0}
            if resume is None:
                voltages, settle_s, pass_db = self.calibration_settings()
                rounds = int(self.pm_new_rounds_var.get())
                tolerance = float(self.pm_new_tolerance_var.get())
            else:
                _, saved_context, saved_run = resume
                voltages = saved_context["voltages_v"]
                settle_s = saved_context["settle_s"]
                pass_db = saved_context["label_margin_db"]
                # A resume may extend the round budget from the GUI field.
                rounds = max(saved_context["max_rounds"], int(self.pm_new_rounds_var.get()))
                saved_context["max_rounds"] = rounds
                tolerance = saved_context["tolerance_v"]
                if saved_context.get("method") != "joint_table_v3":
                    raise ValueError("This checkpoint uses the previous power-meter calibration method; start a new run")
                if saved_context.get("fixed_input_wavelengths_nm", {}) != wavelengths:
                    raise ValueError("Input wavelength mapping changed since this run")
                if set(saved_context["names"]) != set(self.network.switches):
                    raise ValueError("The checkpoint does not match this MZI network")
                if saved_context["switch_pins"] != self.controller.settings["mapping"]:
                    raise ValueError("Voltage-board pin mapping changed since this run")
                if saved_context.get("hp_power_readout") != setup["context"].get("hp_power_readout"):
                    raise ValueError("HP meter readout semantics changed since this checkpoint; start a new calibration run")
                for key in ("detection", "meter", "meter_position", "newport_slot_per_input",
                            "jdsu_channel_map", "hp_meter"):
                    if saved_context.get(key) != setup["context"].get(key):
                        raise ValueError(f"Detection setting changed since this run: {key}")
                if saved_context.get("inputs") != list(setup["inputs"]) or saved_context.get("outputs") != list(setup["outputs"]):
                    raise ValueError("Available input or output ports changed since this run")
            if not 2 <= rounds <= 10:
                raise ValueError("Use 2 to 10 rounds for complete table convergence")
            if not math.isfinite(tolerance) or tolerance < 0.01:
                raise ValueError("The convergence tolerance must be at least the board resolution (0.01 V)")
            if len(voltages) < 3:
                raise ValueError("Joint table calibration needs at least three sweep voltages")
            dataset_root = self.calibration_dataset_root() if resume is None else None
            # The optimizer may request any hardware-resolved voltage inside
            # the interval. Approve the whole interval before starting a worker.
            planned = self.pm_new_voltage_plan(voltages)
            self.confirm_voltage_sweep(planned, names=names)
            self.calibration_plot_support()
        except (ImportError, OSError, RuntimeError, ValueError, tk.TclError) as error:
            messagebox.showerror("MZI calibration unavailable", str(error), parent=self)
            return
        kind = f"{kind}_pm_new"
        calibration = self.controller.settings["calibration"]
        start = ({name: {"cross": value["cross"], "bar": value["straight"]} for name, value in calibration.items()
                  if value["cross"] is not None and value["straight"] is not None} if resume is None else None)
        self.cal_power_route_preview = False
        self.cal_power_route_suspects = set()
        context = saved_context if resume is not None else {
            "kind": kind, "method": "joint_table_v3", **setup["context"],
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "comment": self.cal_comment_var.get().strip(), "unit": "fraction", "save_requested": save,
            "fixed_input_wavelengths_nm": wavelengths,
            "voltages_v": list(voltages), "settle_s": settle_s, "max_rounds": rounds,
            "tolerance_v": tolerance, "label_margin_db": pass_db, "label_tests": complete,
            "background": "joint optimization across complete routing configurations; "
                          "0 V has no assumed logical state",
            "switch_pins": dict(self.controller.settings["mapping"]),
            "names": list(names), "inputs": list(setup["inputs"]), "outputs": list(setup["outputs"]),
            "calibration_before": {name: dict(value) for name, value in calibration.items()},
        }
        try:
            folder = create_calibration_folder(app_dir(), kind, dataset_root) if resume is None else resume[0].parent
            checkpoint = folder / "pm_checkpoint.json"
            run = PMCalibrationRun() if resume is None else saved_run
            if resume is None:
                save_pm_checkpoint(checkpoint, context, run)
        except OSError as error:
            messagebox.showerror("MZI calibration unavailable", str(error), parent=self)
            return
        self.mzi_calibration_running = True
        self.calibration_stop_event = stop_event = threading.Event()
        self.cal_pass_db = pass_db
        self.cal_job_verdicts = {}
        self.cal_pm_failures = {}
        self.cal_pm_raw_profile = None
        self.cal_pm_raw_readings = {}
        self.cal_mzi_total = rounds * len(names)
        self.cal_mzi_finished = sum(len(sweeps) for sweeps in run.rounds)
        self.cal_sweep_total = len(voltages)
        self.cal_unit = "fraction"
        self.cal_arduino_log = False
        self.cal_reference_lines = False
        self.cal_hp_bnc_overlay = False
        self.cal_hp_bnc_context = None
        self.begin_activity("calibration", "Calibrating the complete shared cross/bar table...",
                            self.cal_mzi_total * len(voltages) + 1)
        self.cal_mzi_progress.configure(maximum=self.cal_mzi_total, value=self.cal_mzi_finished)
        self.cal_mzi_progress_var.set(f"Sweeps completed: {self.cal_mzi_finished}/{self.cal_mzi_total}")
        self.cal_sweep_progress.configure(maximum=len(voltages), value=0)
        self.cal_sweep_progress_var.set(f"Sweep points completed: 0/{len(voltages)}")
        if complete:
            self.remember_bench("calibration")
        self.set_calibration_controls(True)
        self.claim_detection(setup, True)
        for name in names:
            self.cal_rows[name]["checks"] = []
        if resume is not None:
            for name, result in run.results.items():
                row = self.cal_rows[name]
                saved_result = (run.saved and calibration[name]["cross"] == result.cross.voltage and
                                calibration[name]["straight"] == result.bar.voltage)
                row.update(status="calibrated" if saved_result else "pending", cross=result.cross.voltage,
                           bar=result.bar.voltage, extinction=result.extinction_db)
                self.show_calibration_row(name)
        self.start_pm_convergence(names, tolerance)
        self.cal_status_var.set(f"Power Meter (New): up to {rounds} round(s) with {self.detection_summary()}...")
        after = lambda function: lambda *args: self.after(0, lambda: function(*args))

        def worker():
            error, stopped, save_error = None, False, None
            try:
                detector, close = setup["open"]()
                try:
                    for key in ("hp_head_id", "hp_power_uncertainty_mw", "hp_head_metadata_error"):
                        if key in setup["context"]:
                            context[key] = setup["context"][key]
                    run_pm_calibration(
                        self.controller, detector, self.network, voltages, settle_s, start=start, names=list(names),
                        max_rounds=rounds, tolerance_v=tolerance, label_margin_db=pass_db,
                        label_tests=complete, save=save, run=run,
                        input_wavelengths_nm={int(source): value for source, value in wavelengths.items()},
                        on_round=after(self.pm_new_round_started), on_step=after(self.calibration_probe_started),
                        on_point=after(self.calibration_point),
                        on_progress=after(self.pm_new_progress), on_failure=after(self.pm_new_failure),
                        on_result=after(lambda result: self.calibration_switch_done(result, False)),
                        on_label_test=after(self.pm_new_label_test), on_labels=after(self.pm_new_labels),
                        on_snapshot=after(self.pm_new_snapshot), stop_event=stop_event,
                        on_checkpoint=lambda current: save_pm_checkpoint(checkpoint, context, current))
                finally:
                    close()
            except CalibrationStopped:
                stopped = True
            except Exception as failure:
                error = str(failure)
            status = "stopped" if stopped else "failed" if error else "complete"
            try:
                save_pm_calibration(folder, {**context, "status": status, "error": error}, run)
            except Exception as failure:
                save_error = str(failure)
            note = self.pm_new_summary(run)
            self.after(0, lambda: (self.pm_new_finished(run), self.save_pm_convergence(folder),
                                   self.cal_view.update(note=note),
                                   self.finish_calibration(setup, error, stopped, folder, save_error, complete)))

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def pm_new_voltage_plan(voltages):
        """Every reachable 0.01 V setting, including the zero-volt cleanup."""
        values = tuple(float(value) for value in voltages)
        if not values or not all(math.isfinite(value) and value >= 0 for value in values):
            raise ValueError("Joint table calibration requires finite, nonnegative sweep voltages")
        lower, upper = math.ceil(min(values) * 100 - 1e-8), math.floor(max(values) * 100 + 1e-8)
        if upper - lower < 2:
            raise ValueError("Use a voltage interval containing at least three distinct 0.01 V settings")
        return tuple(sorted({0.0, *(value / 100 for value in range(lower, upper + 1))}))

    def pm_new_summary(self, run):
        if not run.rounds:
            return "Power Meter (New): no search finished; voltages not saved"
        text = (f"Power Meter (New): {len(run.rounds)} round(s), "
                + ("converged" if run.converged else "not converged")
                + (f", last change {run.changes[-1]:.2f} V" if run.changes and math.isfinite(run.changes[-1]) else ""))
        if run.labels:
            last = run.labels[-1]
            text += ("; labels resolved" if last.resolved
                     else f"; labels unresolved ({last.remaining} assignment(s))")
            if last.suspects:
                text += f"; possibly part-way: {', '.join(last.suspects)}"
        missing = [name for name in self.network.switches if name not in run.estimates]
        if missing:
            text += f"; no voltages for {', '.join(missing)}"
        text += "; routing verified" if run.verified else "; routing NOT verified"
        text += "; voltages saved" if run.saved else "; voltages NOT saved"
        failed = sum(not check.get("passed", False) for check in run.checks)
        if failed:
            text += f"; {failed} failed verification check(s)"
        if run.warnings:
            text += f"; {len(run.warnings)} warning(s) in pm_calibration.json"
        failures = getattr(self, "cal_pm_failures", {})
        if failures:
            text += "; failed: " + "; ".join(f"{name}: {message}" for name, message in list(failures.items())[:2])
        elif run.warnings:
            _, name, message = run.warnings[0]
            text += f"; first warning: {name}: {message}"
        return text

    def pm_new_progress(self, event):
        """Expose real source/output reads and the current joint-calibration phase."""
        name = event.get("name")
        phase = event.get("phase", "discovery")
        source, output, voltage = event.get("input"), event.get("output"), event.get("voltage")
        phase_text = {"laser": "waiting for laser", "background": "applying routing configuration",
                      "discovery": "discovering response", "refine": "refining null",
                      "offset": "measuring detector background", "initialization": "initializing fringe candidates",
                      "joint_refine": "minimizing wrong-output power", "verification": "verifying cross/bar and routes",
                      "validation": "checking withheld routing configurations", "restart": "restarting table optimization",
                      "raw_read": "reading raw power"}.get(phase, phase)
        detail = f"{name or 'Calibration'}: {phase_text}"
        if source is not None:
            detail += f" · In {source + 1}"
        if voltage is not None:
            detail += f" at {voltage:.2f} V"
        if event.get("candidate") is not None:
            detail += f" · candidate {event['candidate']}"
            if event.get("candidates") is not None:
                detail += f"/{event['candidates']}"
        if output is not None:
            detail += f" · Out {output + 1}"
        if phase == "raw_read":
            power, status = event.get("power_mw"), event.get("status", "valid")
            valid = (status == "valid" and power is not None and math.isfinite(power) and power >= 0)
            cell = (f"{mw_to_dbm(power):.1f}" if valid and power > 0 else "0 mW" if valid else
                    f"{power:.4g} mW" if status == "zero_offset" and power is not None and math.isfinite(power) else
                    "reading…" if status == "reading" else "retrying" if status == "retry" else
                    "< range" if status == "under_range" else "invalid")
            detail += f": {cell}" + (" dBm" if valid and power > 0 else "")
            if event.get("attempt") is not None:
                detail += f" (attempt {event['attempt']}"
                if event.get("total_attempts") is not None:
                    detail += f"/{event['total_attempts']}"
                detail += ")"
            key = (name, source, voltage, event.get("context"), event.get("profile_id"))
            if getattr(self, "cal_pm_raw_profile", None) != key:
                self.cal_pm_raw_profile = key
                self.cal_pm_raw_readings = {}
            if source is not None and output is not None:
                self.cal_pm_raw_readings[output] = cell
                self.cal_matrix.delete(*self.cal_matrix.get_children())
                self.cal_matrix_title.set(
                    f"{name}: raw discovery/readout, In {source + 1}" +
                    (f", {voltage:.2f} V" if voltage is not None else "") +
                    " (partial; no normalized objective)")
                for port in range(self.network.size):
                    cells = ["—"] * self.network.size
                    cells[source] = self.cal_pm_raw_readings.get(port, "pending")
                    self.cal_matrix.insert("", "end", values=[f"Out {port + 1}", *cells, "—"])
        elif phase in ("discovery", "refine", "initialization", "joint_refine", "verification", "validation"):
            # A new profile can revisit an identical voltage after a background
            # change. Never mix its partial readings with an earlier profile.
            self.cal_pm_raw_profile = None
            self.cal_pm_raw_readings = {}
        self.cal_status_var.set(detail)
        self.cal_sweep_progress_var.set(detail)
        self.update_activity("calibration", detail=detail)
        if name:
            if source is not None and name in self.cal_rows:
                self.cal_rows[name]["probe"] = (f"In {source + 1}" +
                    (f" → Out {output + 1}" if output is not None else "") + f" ({phase_text})")
                self.show_calibration_row(name)
            plot = self.cal_plot_items.get(name)
            label = None if plot is None else plot.get("progress_label")
            if label is not None:
                label.configure(text=detail + ". Raw output readings are in Output matrix.", foreground=TEXT)
        self.cal_view.update(reading=output, lit={source} if source is not None else set(), note=detail)
        self.draw_calibration_diagram()

    def pm_new_failure(self, name, message):
        """Keep an unsuccessful search visible when the next MZI starts."""
        if not hasattr(self, "cal_pm_failures"):
            self.cal_pm_failures = {}
        self.cal_pm_failures[name] = message
        if name in self.cal_rows:
            row = self.cal_rows[name]
            row["status"] = "failed"
            row["checks"] = [entry for entry in row["checks"] if entry[0] != "failure"] + [
                ("failure", message, None)]
            self.show_calibration_row(name)
        detail = f"{name}: calibration failed: {message}"
        self.cal_status_var.set(detail)
        self.cal_sweep_progress_var.set(detail)
        self.update_activity("calibration", detail=detail)
        self.cal_view["note"] = detail
        plot = self.cal_plot_items.get(name)
        label = None if plot is None else plot.get("progress_label")
        if label is not None:
            label.configure(text=detail, foreground=CAL_STATUS["failed"][0])
        self.draw_calibration_diagram()

    def pm_new_finished(self, run):
        """Show final labels and distinguish provisional values from persisted calibration."""
        for name, result in run.results.items():
            row = self.cal_rows[name]
            failed = name in getattr(self, "cal_pm_failures", {})
            row.update(status="calibrated" if run.saved else "failed" if failed else "pending", cross=result.cross.voltage,
                       bar=result.bar.voltage, extinction=result.extinction_db)
            row["checks"] = [entry for entry in row["checks"] if entry[0] not in ("null", "routing", "storage")]
            row["checks"].extend((("routing", "verified" if run.verified else "unverified", None),
                                  ("storage", "saved" if run.saved else "not saved", None)))
            self.show_calibration_row(name)
            plot = self.cal_plot_items.get(name)
            if plot is not None:
                plot["result"] = result
                plot["points"] = list(result.points)
                plot["state_points"] = (run.minima.get(name, {}).get("states", {})
                                        if hasattr(run, "minima") else {})
                self.draw_calibration_sweep(name)

    def start_pm_convergence(self, names, tolerance):
        """Fresh live convergence figure for one run (a resume starts a new history)."""
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
        from matplotlib.figure import Figure

        if self.cal_convergence is not None:
            self.cal_convergence["frame"].destroy()
        self.cal_convergence_hint.place_forget()
        frame = ttk.Frame(self.cal_convergence_page)
        frame.pack(fill="both", expand=True)
        figure = Figure(figsize=(10, 7))
        canvas = FigureCanvasTkAgg(figure, master=frame)
        toolbar = NavigationToolbar2Tk(canvas, frame)
        toolbar.update()
        canvas.get_tk_widget().configure(**PLOT_MIN_SIZE)
        canvas.get_tk_widget().pack(fill="both", expand=True)
        self.cal_convergence = {"frame": frame, "figure": figure, "canvas": canvas,
                                "history": ConvergenceHistory(names, tolerance)}
        draw_convergence(figure, self.cal_convergence["history"])
        canvas.draw_idle()
        self.cal_views.select(self.cal_convergence_page)

    def pm_new_snapshot(self, snapshot):
        view = self.cal_convergence
        if view is None:
            return
        view["history"].record(snapshot)
        draw_convergence(view["figure"], view["history"])
        view["canvas"].draw_idle()

    def save_pm_convergence(self, folder):
        view = self.cal_convergence
        if view is None:
            return
        try:
            view["figure"].savefig(Path(folder) / "pm_convergence.png", dpi=150)
        except OSError as error:
            self.cal_status_var.set(f"Could not save pm_convergence.png: {error}")

    def pm_new_round_started(self, number, total):
        self.cal_status_var.set(f"Power Meter (New): round {number}/{total}...")
        self.update_activity("calibration", detail=f"Power Meter (New): round {number}/{total}")

    def pm_new_label_test(self, test, number):
        """Show a permutation test: the 6 × 6 dBm matrix, ● where the current labels expect each input."""
        self.cal_matrix.delete(*self.cal_matrix.get_children())
        self.cal_matrix_title.set(f"Permutation test {number}")
        size = self.network.size
        for output in range(size):
            cells = []
            for source in range(size):
                power = mw_to_dbm(test.powers[source][output])
                cell = "—" if power is None else f"{power:.1f}"
                cells.append(f"● {cell}" if test.expected[source] == output else cell)
            readable = [(test.powers[source][output], source) for source in range(size)
                        if test.powers[source][output] is not None]
            strongest = max(readable)[1] if readable else None
            self.cal_matrix.insert("", "end", values=[f"Out {output + 1}", *cells,
                                                      "—" if strongest is None else f"In {strongest + 1}"],
                                   tags=() if strongest is None else (f"input{strongest + 1}",))
        wrong = [source for source in range(size) if test.clean(source) and test.brightest[source] != test.expected[source]]
        unclear = [source for source in range(size) if not test.clean(source)]
        note = (f"Permutation test {number}: {size - len(wrong) - len(unclear)}/{size} inputs where expected"
                + (f"; elsewhere: {', '.join(f'In {source + 1}' for source in wrong)}" if wrong else "")
                + (f"; unclear: {', '.join(f'In {source + 1}' for source in unclear)}" if unclear else ""))
        self.cal_view.update(states=dict(test.states), probe=None, reading=None, lit=set(range(size)),
                             dominant={test.brightest[source]: source for source in range(size)
                                       if test.brightest[source] is not None}, note=note)
        self.cal_status_var.set(note)
        if self.cal_views.select() != str(self.cal_convergence_page):
            self.cal_views.select(self.cal_matrix_page)
        self.draw_calibration_diagram()

    def pm_new_labels(self, result, round_number):
        if not result.resolved:
            self.cal_status_var.set(f"Round {round_number}: cross/bar labels remain unresolved; voltages not saved")
            return
        for name in result.swapped:
            row = self.cal_rows[name]
            row["cross"], row["bar"] = row["bar"], row["cross"]
            row["checks"] = [entry for entry in row["checks"] if entry[0] != "labels"] + [("labels", "swapped", None)]
            self.show_calibration_row(name)
        for name in result.suspects:
            row = self.cal_rows[name]
            row["status"] = "partial"
            row["checks"] = [entry for entry in row["checks"] if entry[0] != "labels"] + [("labels", "part-way?", None)]
            self.show_calibration_row(name)
        text = (f"Round {round_number} labels: {len(result.tests)} test(s), "
                + (f"swapped {', '.join(result.swapped)}" if result.swapped else "no swaps")
                + ("" if result.consistent else f", {result.mismatches} reading(s) fit no assignment")
                + (f", unclear inputs point at {', '.join(result.suspects)}" if result.suspects else ""))
        self.cal_view["note"] = text
        self.cal_status_var.set(text)
        self.draw_calibration_diagram()

    def finish_calibration(self, setup, error, stopped, folder, save_error, complete=False):
        self.claim_detection(setup, False)
        self.finish_mzi_job(error, stopped, folder, save_error, leaves_zero=True, power_down=complete)
        self.update_calibration_plan()

    def calibration_plot_support(self):
        """Raise ImportError early when matplotlib is missing, like the other scans."""
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg  # noqa: F401
        from matplotlib.figure import Figure  # noqa: F401

    def calibration_dataset_root(self):
        value = self.dataset_folder_var.get().strip()
        if not value or not (Path(value) / "benes_dataset.json").is_file():
            raise ValueError("Choose an initialized dataset folder in the Dataset tab before sweeping MZIs")
        return Path(value)

    def stop_mzi_calibration(self):
        if self.calibration_stop_event is not None:
            self.calibration_stop_event.set()
            self.cal_status_var.set(
                "Stopping after the current measurement; every MZI will return to 0 V...")

    def set_calibration_controls(self, running):
        state = "disabled" if running else "normal"
        for button in (self.cal_single_button, self.cal_all_button, self.cal_resume_button, self.cal_alignment_button,
                       self.cal_routed_button, self.cal_power_route_button, self.cal_reextract_button,
                       self.cal_compare_button):
            button.configure(state=state)
        if not running and self.pm_new_method():
            self.cal_single_button.configure(state="disabled")
        self.cal_stop_button.configure(state="normal" if running else "disabled")
        for tab in (self.route_tab, self.hardware_tab, self.crosstalk_tab, self.dataset_tab):
            self.set_tab_state(tab, state)
        self.set_osa_reading(running)

    def run_mzi_job(self, kind, message, job, wavelengths, half_window, simulate, pass_db, settle_s,
                    leaves_zero=True):
        """Run an OSA state check on a worker thread, then save its results.

        ``job(hooks)`` fills ``hooks["checks"]`` and reports progress through
        the hook callbacks.
        """
        self.cal_power_route_preview = False
        self.cal_power_route_suspects = set()
        context = {
            "kind": kind,
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "comment": self.cal_comment_var.get().strip(),
            "laser_wavelengths_nm": {str(row + 1): wavelength for row, wavelength in wavelengths.items()},
            "line_half_window_nm": half_window,
            "settle_s": settle_s,
            "simulated": simulate,
            "switch_pins": dict(self.controller.settings["mapping"]),
            "calibration": {name: dict(value) for name, value in self.controller.settings["calibration"].items()},
            "jdsu_channel_map": dict(self.osa_output_switch.settings["channel_map"]),
        }
        self.mzi_calibration_running = True
        self.calibration_stop_event = stop_event = threading.Event()
        self.cal_pass_db = pass_db
        self.cal_job_verdicts = {}
        self.cal_mzi_total = self.cal_mzi_finished = self.cal_sweep_total = 0
        self.begin_activity("calibration", message)
        self.cal_mzi_progress.configure(maximum=1, value=0)
        self.cal_mzi_progress_var.set("MZIs completed: 0/0")
        self.cal_sweep_progress.configure(maximum=1, value=0)
        self.cal_sweep_progress_var.set("Sweep points completed: 0/0")
        dataset_root = (Path(self.dataset_folder_var.get().strip())
                        if self.dataset_folder_var.get().strip() else None)
        if dataset_root is not None and not (dataset_root / "benes_dataset.json").is_file():
            dataset_root = None
        self.set_calibration_controls(True)
        self.claim_osa_lasers(True)
        self.cal_status_var.set(message)
        hooks = {
            "stop_event": stop_event, "checks": [],
            "on_output": lambda readout, index, total: self.after(
                0, lambda: self.calibration_output_read(readout, index, total)),
            "on_check": lambda check: self.after(0, lambda: self.calibration_check_done(check)),
        }

        def worker():
            error, stopped, folder, save_error = None, False, None, None
            try:
                self.light_osa_lasers()
                job(hooks)
            except CalibrationStopped:
                stopped = True
            except Exception as error_value:
                error = str(error_value)
            finally:
                try:
                    self.finish_osa_lasers()
                except Exception as failure:
                    error = error or str(failure)
            if hooks["checks"]:
                status = "stopped" if stopped else "failed" if error else "complete"
                try:
                    folder = create_calibration_folder(app_dir(), kind, dataset_root)
                    save_state_checks(folder, {**context, "status": status, "error": error}, hooks["checks"], pass_db)
                except Exception as error_value:
                    save_error = str(error_value)
            self.after(0, lambda: self.finish_mzi_job(error, stopped, folder, save_error, leaves_zero))

        threading.Thread(target=worker, daemon=True).start()

    def finish_mzi_job(self, error, stopped, folder, save_error, leaves_zero, power_down=False):
        self.mzi_calibration_running = False
        self.finish_activity("calibration", "Calibration failed" if error or save_error else
                             "Calibration stopped" if stopped else "Calibration complete")
        self.calibration_stop_event = None
        self.set_calibration_controls(False)
        self.claim_osa_lasers(False)
        probe = self.cal_view["probe"]
        if probe is not None and self.cal_rows[probe.name]["status"] == "active":
            row = self.cal_rows[probe.name]
            row["status"] = "failed" if error else "saved" if None not in (row["cross"], row["bar"]) else "pending"
            self.show_calibration_row(probe.name)
        self.cal_view.update(probe=None, reading=None, lit=None)
        if leaves_zero:
            # The routine has sent 0 V to every MZI. Reference states are only
            # diagram placeholders; an uncalibrated 0 V state is unknown.
            self.network.states = reference_states(self.network)
            self.zero_volt_switches = set(self.network.switches)
            for name in self.network.switches:
                self.voltage_vars[name].set("0.00")
            self.cal_view["states"] = reference_states(self.network)
        else:
            self.zero_volt_switches.clear()
            self.show_calibrated_voltages()
        if power_down:
            self.power_down_after("calibration")
        routed = self.osa_output_switch.routed_output
        if routed is not None:
            self.osa_output_var.set(str(routed))
        self.refresh(keep_selection=True)
        self.draw_calibration_diagram()
        saved = "" if folder is None else f" Results: {folder}"
        if save_error:
            saved = f" Saving the results failed: {save_error}"
        if error:
            self.cal_status_var.set(f"Calibration failed: {error}.{saved}")
            messagebox.showerror("Calibration failed", error, parent=self)
        elif stopped:
            self.cal_status_var.set(f"Calibration stopped; every MZI is back at 0 V.{saved}")
        else:
            self.cal_status_var.set(f"{self.cal_view['note'].rstrip('.')}.{saved}")
        if save_error:
            messagebox.showerror("Calibration results not saved", save_error, parent=self)

    def calibration_output_read(self, readout, index, total):
        self.update_activity("calibration", detail=f"Calibration: reading output {readout.output + 1} "
                             f"({index}/{total})")
        self.cal_view["reading"] = readout.output
        self.cal_view["dominant"][readout.output] = strongest_input(readout.lines)
        self.cal_status_var.set(f"Read output {readout.output + 1} ({index}/{total}).")
        self.draw_calibration_diagram()

    def calibration_check_done(self, check):
        self.update_activity("calibration", detail=f"Calibration: checking {check.label}...")
        pass_db = self.cal_pass_db
        short = CHECK_SHORT.get(check.label, check.label)
        for name, item in check.switches.items():
            verdict = item.verdict(pass_db)
            row = self.cal_rows[name]
            row["checks"] = [entry for entry in row["checks"] if entry[0] != short] + [(short, verdict, item.margin_db)]
            # Several checks in one run combine to their worst verdict.
            verdicts = self.cal_job_verdicts.setdefault(name, [])
            verdicts.append(verdict)
            row["status"] = min(verdicts, key=VERDICT_ORDER.index)
            self.show_calibration_row(name)
        self.cal_view.update(states=dict(check.states), probe=None, reading=None, lit=None,
                             dominant={output: strongest_input(lines) for output, lines in check.matrix.items()})
        passed = sum(item.verdict(pass_db) == "ok" for item in check.switches.values())
        errors = check.routing_errors()
        note = f"{check.label}: {passed}/{len(check.switches)} MZIs pass the {pass_db:g} dB margin"
        note += (". Misrouted lines: " + ", ".join(
            f"In {source + 1}→{'—' if measured is None else f'Out {measured + 1}'} (expected Out {expected + 1})"
            for source, expected, measured in errors) if errors else "; every line leaves where expected.")
        self.cal_view["note"] = note
        self.cal_status_var.set(note)
        self.show_calibration_matrix(check)
        self.show_calibration_overlay(check)
        self.cal_views.select(self.cal_overlay_page)
        self.draw_calibration_diagram()

    def show_calibration_overlay(self, check):
        """Overlay the measured spectrum from every OSA output in a state check."""
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
        from matplotlib.figure import Figure

        self.cal_overlay_hint.place_forget()
        old = self.cal_overlay_items.pop(check.label, None)
        if old is not None:
            old.destroy()
        tab = ttk.Frame(self.cal_overlay_plots)
        self.cal_overlay_plots.add(tab, text=CHECK_SHORT.get(check.label, check.label))
        self.cal_overlay_plots.select(tab)
        figure = Figure(figsize=(8, 4.8))
        axis = figure.add_subplot(111)
        for readout in check.readouts:
            axis.plot(readout.wave, readout.power, linewidth=1.2,
                      color=WDM_COLORS[readout.output],
                      label=f"Out {readout.output + 1} (fiber {fiber_number(readout.output + 1)})")
        for source, wavelength in sorted(self.calibration_wavelengths().items()):
            expected = check.expected[source]
            axis.axvline(wavelength, linewidth=1, linestyle=":", alpha=0.85,
                         color=WDM_COLORS[source],
                         label=f"In {source + 1}: {wavelength:g} nm → Out {expected + 1}")
        axis.set(title=f"{check.label}: measured OSA spectra by output",
                 xlabel="Wavelength [nm]", ylabel="Power [dBm]")
        axis.grid(True, alpha=0.35)
        axis.legend(loc="upper left", bbox_to_anchor=(1.01, 1), fontsize=8)
        figure.subplots_adjust(left=0.09, right=0.69, bottom=0.13, top=0.90)
        canvas = FigureCanvasTkAgg(figure, master=tab)
        toolbar = NavigationToolbar2Tk(canvas, tab)
        toolbar.update()
        canvas.get_tk_widget().configure(**PLOT_MIN_SIZE)
        canvas.get_tk_widget().pack(fill="both", expand=True)
        canvas.draw_idle()
        self.cal_overlay_items[check.label] = tab

    def show_laser_detection_overlay(self, traces, wavelengths):
        """Show the actual OSA curves used to identify the six laser channels."""
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
        from matplotlib.figure import Figure

        self.cal_overlay_hint.place_forget()
        label = "Laser detection"
        old = self.cal_overlay_items.pop(label, None)
        if old is not None:
            old.destroy()
        tab = ttk.Frame(self.cal_overlay_plots)
        self.cal_overlay_plots.add(tab, text=label)
        self.cal_overlay_plots.select(tab)
        figure = Figure(figsize=(8, 4.8))
        axis = figure.add_subplot(111)
        for index, (name, wave, power) in enumerate(traces):
            axis.plot(wave, power, linewidth=1.2,
                      color=WDM_COLORS[index] if len(traces) > 1 else OSA_COLOR,
                      label=name)
        for index, wavelength in enumerate(wavelengths):
            axis.axvline(wavelength, linewidth=1, linestyle=":", color=WDM_COLORS[index],
                         label=f"In {index + 1}: {wavelength:g} nm")
        axis.set(title="Detected laser channels: measured OSA output spectra",
                 xlabel="Wavelength [nm]", ylabel="Power [dBm]")
        axis.grid(True, alpha=0.35)
        axis.legend(loc="upper left", bbox_to_anchor=(1.01, 1), fontsize=8)
        figure.subplots_adjust(left=0.09, right=0.69, bottom=0.13, top=0.90)
        canvas = FigureCanvasTkAgg(figure, master=tab)
        toolbar = NavigationToolbar2Tk(canvas, tab)
        toolbar.update()
        canvas.get_tk_widget().configure(**PLOT_MIN_SIZE)
        canvas.get_tk_widget().pack(fill="both", expand=True)
        canvas.draw_idle()
        self.cal_overlay_items[label] = tab
        self.cal_views.select(self.cal_overlay_page)

    def show_calibration_matrix(self, check):
        self.cal_matrix.delete(*self.cal_matrix.get_children())
        self.cal_matrix_title.set(check.label)
        for output, lines in sorted(check.matrix.items()):
            expected = check.expected.index(output)
            strongest = strongest_input(lines)
            cells = []
            for source in range(self.network.size):
                power = lines.get(source)
                cell = "—" if power is None else f"{power:.1f}"
                cells.append(f"● {cell}" if source == expected else cell)
            self.cal_matrix.insert("", "end", values=[f"Out {output + 1}", *cells,
                                                      "—" if strongest is None else f"In {strongest + 1}"],
                                   tags=() if strongest is None else (f"input{strongest + 1}",))

    def calibration_probe_started(self, probe, index, total):
        self.update_activity("calibration", detail=f"Calibrating {probe.name} ({index}/{total})...")
        self.cal_sweep_progress.configure(value=0)
        self.cal_sweep_progress_var.set(f"{probe.name} sweep points completed: 0/{self.cal_sweep_total}")
        row = self.cal_rows[probe.name]
        adaptive = self.cal_unit == "fraction"
        if adaptive:
            getattr(self, "cal_pm_failures", {}).pop(probe.name, None)
            row["checks"] = [entry for entry in row["checks"] if entry[0] != "failure"]
            self.cal_sweep_progress_var.set(f"{probe.name}: measuring routing configurations; loss not ready")
        row.update(status="active", probe=probe.describe())
        self.cal_job_verdicts.pop(probe.name, None)
        self.show_calibration_row(probe.name)
        self.cal_view.update(probe=probe, reading=probe.output, states=probe.states(probe.bright_crossed),
                             lit=None if self.cal_reference_lines else {probe.input})
        self.cal_view["note"] = (f"{probe.name}: optimizing the shared routing table; no complete objective yet."
                                 if adaptive else f"{probe.name}: {probe.describe()}.")
        self.cal_status_var.set(self.cal_view["note"])
        self.add_calibration_plot(probe)
        self.cal_views.select(self.cal_sweep_page)
        self.draw_calibration_diagram()

    def plotted_power(self, power):
        """Convert linear optical power to dBm for the calibration plots."""
        if self.cal_unit == "mW" and not getattr(self, "cal_arduino_log", False):
            value = mw_to_dbm(power)
        else:
            value = power
        return float("nan") if value is None else value

    def calibration_point(self, name, index, total, point):
        plot = self.cal_plot_items.get(name)
        adaptive = self.cal_unit == "fraction"
        rescan = plot is not None and index <= len(plot["points"])
        verb = "Minimizing leakage for" if adaptive else "Rescanning" if rescan else "Calibrating"
        progress = total if rescan else index
        self.update_activity("calibration", self.cal_mzi_finished * self.cal_sweep_total + progress,
                             detail=f"{verb} {name}: point {index}/{total} at {point.voltage:.2f} V")
        self.cal_sweep_progress.configure(maximum=total, value=progress)
        phase = "adaptive evaluation" if adaptive else "rescan" if rescan else "sweep"
        self.cal_sweep_progress_var.set(f"{name} {phase} point {index}/{total}")
        unit = "dBm" if self.cal_unit == "mW" and not self.cal_arduino_log else self.cal_unit
        power_text = ("outside Arduino measuring window" if point.power is None and
                      getattr(self, "cal_hp_bnc_context", None) is not None else
                      f"{self.plotted_power(point.power):.4g} {unit}")
        point_status = (f"{name}: {'rescan ' if rescan else ''}{index}/{total} at {point.voltage:.2f} V · "
                        + power_text)
        self.cal_status_var.set(point_status)
        if plot is None:
            return
        if adaptive and plot.get("progress_label") is not None:
            plot["progress_label"].configure(text=point_status + ". Complete normalized objective.", foreground=TEXT)
        if rescan and plot["reconstructed_line"] is not None:
            if not plot["reconstructed_points"]:
                plot["reconstructed_points"] = list(plot["points"])
            plot["reconstructed_points"][index - 1] = point
        elif rescan:
            plot["points"][index - 1] = point
        else:
            plot["points"].append(point)
        self.draw_calibration_sweep(name)

    def calibration_switch_done(self, result, saved):
        self.cal_mzi_finished += 1
        self.update_activity("calibration", self.cal_mzi_finished * self.cal_sweep_total,
                             detail=f"Calibration: {self.cal_mzi_finished}/{self.cal_mzi_total} MZIs complete")
        self.cal_mzi_progress.configure(value=self.cal_mzi_finished)
        self.cal_mzi_progress_var.set(f"{'Sweeps' if self.pm_new_method() else 'MZIs'} completed: "
                                      f"{self.cal_mzi_finished}/{self.cal_mzi_total}")
        name = result.name
        row = self.cal_rows[name]
        adaptive = result.unit == "fraction"
        row.update(status="pending" if adaptive and not saved else "calibrated" if saved else
                   "saved" if row["cross"] is not None else "pending", extinction=result.extinction_db)
        if adaptive or saved:
            row.update(cross=result.cross.voltage, bar=result.bar.voltage)
        if adaptive:
            row["checks"] = [entry for entry in row["checks"] if entry[0] != "null"] + [
                ("null", "shared table provisional; not saved" if not saved else "verified", None)]
        self.show_calibration_row(name)
        self.cal_view["note"] = (f"{name}: cross {result.cross.voltage:.2f} V, bar {result.bar.voltage:.2f} V, "
                                 + ("extinction > 60 dB" if math.isinf(result.extinction_db)
                                    else f"extinction {result.extinction_db:.1f} dB")
                                 + ("" if saved else " (not saved)"))
        plot = self.cal_plot_items.get(name)
        if plot is not None:
            if adaptive:
                label = plot.get("progress_label")
                if label is not None:
                    label.configure(text=self.cal_view["note"], foreground=TEXT)
            if adaptive:
                plot["points"] = list(result.points)
            if plot["reconstructed_line"] is not None:
                plot["reconstructed_points"] = list(result.points)
            plot["result"] = result
            self.draw_calibration_sweep(name)
        self.draw_calibration_diagram()

    def calibration_x(self, name, voltages):
        """X values and label for an MZI's sweep voltages under the Sweeps tab's axis mode."""
        mode = PLOT_X_POWER if self.cal_x_axis_var.get().startswith("Heater power") else PLOT_X_VOLTAGE
        return plot_x_values(voltages, self.controller.heater_resistance(name), mode,
                             self.controller.total_resistance(name))

    def draw_calibration_sweep(self, name):
        """Set every line of an MZI's sweep plot from its points, against volts or heater power."""
        plot = self.cal_plot_items.get(name)
        if plot is None:
            return
        points = plot["points"]
        xs, label = self.calibration_x(name, [item.voltage for item in points])
        plot["power_line"].set_data(xs, [self.plotted_power(item.power) for item in points])
        state_points = plot.get("state_points") or {}
        for state, line in plot.get("state_lines", {}).items():
            records = state_points.get(state, {}).get("points", [])
            line.set_data(self.calibration_x(name, [record["voltage_v"] for record in records])[0],
                          [record["objective"] for record in records])
        gpib_line = plot.get("gpib_line")
        if gpib_line is not None:
            records = ((self.cal_hp_bnc_context or {}).get("point_ranges") or {}).get(name, [])
            gpib_line.set_data(
                [x for x, record in zip(xs, records)
                 if record.get("measurement_source") == "HP GPIB autorange"],
                [self.plotted_power(point.power) for point, record in zip(points, records)
                 if record.get("measurement_source") == "HP GPIB autorange"])
        floor_line = plot.get("floor_line")
        if floor_line is not None:
            hp_bnc = self.cal_hp_bnc_context or {}
            records = (hp_bnc.get("point_ranges") or {}).get(name, [])
            reference = hp_bnc.get("bnc_reference") or {}
            floor_x, floor_y = [], []
            if len(records) == len(points) and reference.get("adc", 0) > 0:
                for x, point, record in zip(xs, points, records):
                    if point.power is None and record.get("range_limit") == "low":
                        floor_x.append(x)
                        floor_y.append(reference["dbm"] + 10 * math.log10(FLOOR_MIN_ADC / reference["adc"])
                                       + record["range_dbm"] - reference["range_dbm"])
            floor_line.set_data(floor_x, floor_y)
        if plot["reference_line"] is not None:
            plot["reference_line"].set_data(xs, [self.plotted_power(item.reference) for item in points])
            plot["contrast_line"].set_data(xs, [float("nan") if item.contrast_db is None else item.contrast_db
                                                for item in points])
        if plot["reconstructed_line"] is not None and plot["reconstructed_points"]:
            reconstructed = plot["reconstructed_points"]
            plot["reconstructed_line"].set_data(
                self.calibration_x(name, [item.voltage for item in reconstructed])[0],
                [self.plotted_power(item.power) for item in reconstructed])
        for marker in plot["markers"]:
            marker.remove()
        plot["markers"] = []
        result = plot["result"]
        if result is not None:
            for axis in plot["axes"]:
                for found, color, text in ((result.cross, ACCENT, "Cross"), (result.bar, "#e0a100", "Bar")):
                    plot["markers"].append(axis.axvline(
                        self.calibration_x(name, [found.voltage])[0][0], color=color, linestyle="--",
                        linewidth=1.2, label=f"{text} {found.voltage:.2f} V" +
                        (" (shared table)" if result.unit == "fraction" else "")))
            plot["axes"][-1].legend(loc="best", fontsize=8)
        plot["axes"][-1].set_xlabel(label)
        for axis in plot["axes"]:
            axis.relim()
            axis.autoscale_view()
        plot["canvas"].draw_idle()

    def replot_calibration_x_axis(self):
        for name in self.cal_plot_items:
            self.draw_calibration_sweep(name)

    def add_calibration_plot(self, probe):
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
        from matplotlib.figure import Figure

        self.cal_plot_hint.place_forget()
        old = self.cal_plot_items.pop(probe.name, None)
        if old is not None:
            old["tab"].destroy()
        tab = ttk.Frame(self.cal_plots)
        self.cal_plots.add(tab, text=probe.name)
        self.cal_plots.select(tab)
        progress_label = None
        if self.cal_unit == "fraction":
            progress_label = ttk.Label(
                tab, text="Optimizing the shared routing table. Raw readings appear in Output matrix; "
                          "curves show measured wrong-output loss across routing configurations.",
                wraplength=800, foreground=TEXT)
            progress_label.pack(fill="x", padx=8, pady=(6, 2))
        figure = Figure(figsize=(7, 4.6))
        unit = "dBm" if self.cal_unit == "mW" and not self.cal_arduino_log else self.cal_unit
        if self.cal_reference_lines:
            lines_axis = figure.add_subplot(211)
            contrast_axis = figure.add_subplot(212, sharex=lines_axis)
            axes = (lines_axis, contrast_axis)
        else:
            lines_axis = figure.add_subplot(111)
            axes = (lines_axis,)
        state = "cross" if probe.bright_crossed else "bar"
        power_line, = lines_axis.plot([], [], marker=".", linewidth=1.4, color=WDM_COLORS[probe.input],
                                      label=("Measured routing loss" if
                                             self.cal_unit == "fraction" else
                                             "Initial HP range" if self.cal_hp_bnc_overlay else
                                             f"In {probe.input + 1} (arrives if {state})"))
        state_lines = {}
        if self.cal_unit == "fraction":
            for logical, color in (("bar", "#e0a100"), ("cross", ACCENT)):
                state_lines[logical], = lines_axis.plot(
                    [], [], marker=".", linewidth=1.4, color=color, linestyle=":",
                    label=f"{logical.capitalize()} routing loss")
        floor_line = gpib_line = None
        if self.cal_hp_bnc_context is not None:
            floor_line, = lines_axis.plot([], [], marker="v", linestyle="None", color="#d97706",
                                          label="Below Arduino ADC floor (limit shown)")
            gpib_line, = lines_axis.plot([], [], marker="s", linestyle="None", color="#3b82f6",
                                         label="HP GPIB autorange")
        reconstructed_line = None
        if self.cal_hp_bnc_overlay:
            reconstructed_line, = lines_axis.plot([], [], marker=".", linewidth=1.4,
                                                   color="#d97706", linestyle="--",
                                                   label="After range adjustment")
        reference_line = contrast_line = None
        if self.cal_reference_lines:
            other = "bar" if probe.bright_crossed else "cross"
            reference_line, = lines_axis.plot([], [], marker=".", linewidth=1.4, color=WDM_COLORS[probe.other_input],
                                              label=f"In {probe.other_input + 1} (arrives if {other})")
            contrast_line, = contrast_axis.plot([], [], marker=".", linewidth=1.4, color="#315b78")
            contrast_axis.axhline(0, color="#9baec6", linewidth=0.8)
            contrast_axis.set(ylabel=f"In {probe.input + 1} − In {probe.other_input + 1} [dB]")
            contrast_axis.grid(True)
        axes[-1].set_xlabel(self.calibration_x(probe.name, [])[1])
        if self.cal_arduino_log:
            # Symmetric log keeps zero and any offset-corrected negative readings visible.
            lines_axis.set_yscale("symlog", base=10, linthresh=self.cal_arduino_linthresh)
        lines_axis.set(ylabel="Wrong-output loss [fraction]" if self.cal_unit == "fraction" else f"Power [{unit}]",
                       title=(f"{probe.name}: shared routing-table refinement" if self.cal_unit == "fraction" else
                              f"{probe.name}: output {probe.output + 1} (fiber {fiber_number(probe.output + 1)})"))
        lines_axis.legend(loc="best", fontsize=8)
        lines_axis.grid(True)
        figure.tight_layout()
        canvas = FigureCanvasTkAgg(figure, master=tab)
        toolbar = NavigationToolbar2Tk(canvas, tab)
        toolbar.update()
        canvas.get_tk_widget().configure(**PLOT_MIN_SIZE)
        canvas.get_tk_widget().pack(fill="both", expand=True)
        self.cal_plot_items[probe.name] = {"tab": tab, "canvas": canvas, "axes": axes, "power_line": power_line,
                                           "progress_label": progress_label,
                                           "state_lines": state_lines, "state_points": {},
                                           "floor_line": floor_line,
                                           "gpib_line": gpib_line,
                                           "reconstructed_line": reconstructed_line, "reconstructed_points": [],
                                           "reference_line": reference_line, "contrast_line": contrast_line,
                                           "points": [], "result": None, "markers": []}

    def draw_calibration_diagram(self):
        """Draw the network with each lit input's path in its colour and each MZI's status."""
        c = getattr(self, "cal_canvas", None)
        if c is None or not hasattr(self, "cal_rows"):
            return
        c.delete("all")
        width, height = c.winfo_width(), c.winfo_height()
        if width < 420 or height < 220:
            return
        view = self.cal_view
        states = view["states"]
        probe = view["probe"]
        if (probe is None and not self.pm_new_method() and not self.mzi_calibration_running and self.cal_plan is not None
                and not getattr(self, "cal_power_route_preview", False)):
            # Preview the selected MZI's probe.
            probe = self.cal_plan.probe_for(self.cal_switch_var.get())
            if probe is not None:
                states = probe.states(probe.bright_crossed)
        font = ("Segoe UI", 8)
        left_x, right_x = 96, width - 104
        first_stage, last_stage = left_x + 60, right_x - 70
        xs = [first_stage + i * (last_stage - first_stage) / 4 for i in range(5)]
        ys = [42 + i * (height - 84) / 5 for i in range(6)]
        half = 16
        for stage, pairs in enumerate(self.network.pairs):
            x = xs[stage]
            c.create_text(x, 12, text=f"STAGE {stage + 1}", fill="#9baec6", font=("Segoe UI", 8, "bold"))
            for row, y in enumerate(ys):
                if stage == 0:
                    c.create_line(left_x + 14, y, x - half, y, fill=WIRE, width=2)
                next_x = xs[stage + 1] - half if stage < 4 else right_x - 14
                c.create_line(x + half, y, next_x, ys[self.network.links[stage][row]], fill=WIRE, width=2)
                if (stage, row) not in self.network.at:
                    c.create_line(x - half, y, x + half, y, fill=WIRE, width=2)

        osa_method = not self.power_meter_method()
        wavelengths = self.calibration_wavelengths()
        lit = view.get("lit")
        if lit is None:
            lit = set(wavelengths) if osa_method else ({probe.input} if probe is not None else set())
        routes = {row: self.network.trace(row, states) for row in lit}
        if probe is not None:
            # Where the probed MZI's lines would go in its other state.
            other = {**states, probe.name: not states[probe.name]}
            for row, route in routes.items():
                if any(name == probe.name for name, _ in route.states):
                    c.create_line(*self.route_points(self.network.trace(row, other), left_x + 14, right_x - 14,
                                                     xs, ys, half),
                                  fill=WDM_COLORS[row], width=2, dash=(6, 4), joinstyle="round", capstyle="round")
        for row, route in routes.items():
            c.create_line(*self.route_points(route, left_x + 14, right_x - 14, xs, ys, half),
                          fill=WDM_COLORS[row], width=3, joinstyle="round", capstyle="round")

        biased = set(probe.biased) if probe is not None else set()
        for stage, pairs in enumerate(self.network.pairs):
            x = xs[stage]
            for index, (a, b) in enumerate(pairs):
                name = f"S{stage + 1}.{index + 1}"
                status = self.cal_rows[name]["status"]
                color = CAL_STATUS[status][0]
                active = probe is not None and probe.name == name
                suspect = name in getattr(self, "cal_power_route_suspects", ())
                c.create_rectangle(x - half, ys[a] - 7, x + half, ys[b] + 7,
                                   fill="#2b2a1c" if active else PANEL,
                                   outline="#ff6b6b" if suspect else ZERO_VOLT_COLOR if active else color,
                                   width=3 if suspect or active or status not in ("pending", "saved") else 2)
                for start, end in ((a, b), (b, a)) if states[name] else ((a, a), (b, b)):
                    c.create_line(x - half, ys[start], x + half, ys[end], fill="#a4bad4", width=1.5)
                c.create_text(x, ys[a] - 16, text=name + (" =" if name in biased else ""),
                              fill=ZERO_VOLT_COLOR if active else color, font=("Segoe UI", 8, "bold"))
                margins = [margin for _, _, margin in self.cal_rows[name]["checks"] if margin is not None]
                if margins:
                    c.create_text(x, ys[b] + 16, text=f"{min(margins):.0f} dB", fill=color, font=font)

        watched = None if probe is None else probe.output
        slots = self.laser_bank.settings["slots"]
        for row, y in enumerate(ys):
            if osa_method:
                wavelength = wavelengths.get(row)
                text = f"In {row + 1}\n" + ("no laser" if wavelength is None else f"{wavelength:g} nm")
            else:
                text = f"In {row + 1}\nslot {slots[row + 1]}"
            on = row in lit
            color = WDM_COLORS[row] if on else WIRE
            c.create_oval(left_x - 13, y - 13, left_x + 13, y + 13, fill=PANEL, outline=color, width=3 if on else 1.5)
            c.create_text(left_x, y, text=str(row + 1), fill=TEXT, font=("Segoe UI", 9, "bold"))
            c.create_text(left_x - 20, y, anchor="e", font=font, fill=color if on else "#71829a", text=text)
            dominant = view["dominant"].get(row)
            c.create_oval(right_x - 13, y - 13, right_x + 13, y + 13, outline=WIRE, width=1.5,
                          fill=PANEL if dominant is None else WDM_COLORS[dominant])
            c.create_text(right_x, y, text=str(row + 1), fill=TEXT if dominant is None else BG,
                          font=("Segoe UI", 9, "bold"))
            label = f"Out {row + 1}" + ("" if dominant is None else f"\nmeas. In {dominant + 1}")
            c.create_text(right_x + 20, y, anchor="w", text=label, fill="#9baec6", font=font)
            for radius, ring, ring_color in ((18, view["reading"], OSA_COLOR), (23, watched, ZERO_VOLT_COLOR)):
                if ring == row:
                    c.create_oval(right_x - radius, y - radius, right_x + radius, y + radius,
                                  outline=ring_color, width=2.5)
        c.create_text(width / 2, height - 10, text=view["note"], fill="#9baec6", font=font)
