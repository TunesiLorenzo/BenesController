"""Tkinter front end of the GDS 2D electro-thermal simulator.

Workflow: load a GDS, give its layers thermal roles, click each heater's two
contacts, draw the lumped drive circuit (pads and resistors) on the layout,
give every drive pad a waveform, then run the transient.
"""

from __future__ import annotations

import dataclasses
import json
import threading
import time
import tkinter as tk
import warnings
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import numpy as np

from benes.gui.theme import ACCENT, BG, PANEL, TEXT, WIRE, apply_theme
from benes.gui.widgets import VerticalScrolledFrame
from benes.thermal.model import (
    DEFAULT_ROLE_MATERIAL,
    MATERIAL_PRESETS,
    PAD_KINDS,
    ROLE_HELP,
    ROLES,
    ArmProbe,
    CircuitNetwork,
    Heater,
    HeaterSolution,
    LayerSetting,
    LayoutGeometry,
    Material,
    NetworkResult,
    Pad,
    Resistor,
    SimulationCancelled,
    ThermalGrid,
    Waveform,
    graded_axis,
    build_thermal_grid,
    extract_heater,
    load_gds,
    network_domain,
    heater_polygon_at,
    simulate_network,
    handle_layer_thicknesses,
    suggest_contacts,
    thermal_grid_shape,
)
from benes.core.network import BenesNetwork
from benes.thermal.layout_view import LayoutView
from benes.thermal.live import StepResponse, compute_step_response
from benes.thermal.optics import (DEFAULT_EXTINCTION_DB, MziPhase, OpticalResult, detected_dbm, load_calibration,
                                  parse_bandwidths, equivalent_drive_mw, port_powers,
                                  mw_to_dbm, optical_outputs)
from benes.thermal.optics import parse_input_dbm as _parse_inputs
from benes.thermal.optics import parse_routes, route_states
from benes.thermal.optics import calibration_from_dict, calibration_to_dict
from benes.thermal.project import (DEFAULT_SETTINGS, Project, default_setting, default_slabs, key_text,
                                   parse_bounds)

# Notebook tabs that are not yet mapped have a 1x1 px canvas; constrained layout
# then warns harmlessly until the tab is shown at its real size.
warnings.filterwarnings("ignore", message="constrained_layout not applied because axes sizes collapsed")

ROLE_COLORS = {"Heater": "#ff9f43", "Routing": "#c8b26a", "Passive": "#3fb7a5", "Trench": "#b197fc",
               "Ignore": "#6c7a90"}
MAP_TOP, MAP_HANDLE = "Map: top sheet", "Map: handle top"
SCALE_LOG, SCALE_LINEAR = "Colour: log ΔT", "Colour: linear T"
LOG_DECADES = 4   # the log map spans peak ΔT down to 1e-4 of it


def _map_norm(scale, ambient_c, peak_c):
    """Colour normalisation and colour-bar label of a temperature map.

    A linear scale makes the few-micron hot core the only visible feature; the log scale of the
    rise above ambient also shows the diffusion halo and the slow handle heating.
    """
    from matplotlib.colors import LogNorm, Normalize

    rise = max(peak_c - ambient_c, 1e-6)
    if scale == SCALE_LOG:
        return (LogNorm(vmin=rise * 10.0 ** -LOG_DECADES, vmax=rise, clip=True),
                f"ΔT above {ambient_c:g} °C (K, log)")
    return Normalize(vmin=ambient_c, vmax=ambient_c + rise), "Temperature (°C)"


def _map_data(scale, frame, ambient_c):
    """The values a map shows: the rise above ambient on the log scale (kept positive), else T."""
    return np.maximum(frame - ambient_c, 1e-30) if scale == SCALE_LOG else frame
PAD_COLORS = {"Drive": "#ff6b6b", "Ground": "#4dabf7", "Node": "#c0c8d4"}
HOT_COLOR, COLD_COLOR = "#ff6b6b", "#4dabf7"
FOCUS_PAD_UM = 300.0
LARGE_LAYER = 20_000
SMALL_IGNORED_LAYER = 3_000

WAVEFORM_LABELS = {
    "off": "Off (0 V)",
    "constant": "Constant voltage",
    "step": "Step",
    "square": "Square wave",
    "temperature": "Temperature target (open loop)",
}


def _style_matplotlib():
    import matplotlib

    matplotlib.rcParams.update({
        "figure.facecolor": BG, "axes.facecolor": PANEL, "savefig.facecolor": BG,
        "text.color": TEXT, "axes.labelcolor": TEXT, "axes.edgecolor": WIRE,
        "xtick.color": TEXT, "ytick.color": TEXT, "axes.titlecolor": TEXT,
        "grid.color": WIRE, "legend.facecolor": PANEL, "legend.edgecolor": WIRE,
        "legend.labelcolor": TEXT, "font.size": 9,
    })


def _plain(text) -> str:
    """Escape '$' so matplotlib never reads a GDS or user name as math text."""
    return str(text).replace("$", r"\$")


def _extinction(text) -> float | None:
    """None keeps each MZI's fitted extinction ratio; a number applies to every MZI."""
    text = str(text).strip()
    if text.lower() in ("", "fitted", "fit", "calibration"):
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError("Extinction ratio must be a number in dB, or 'fitted'") from exc
    if not np.isfinite(value) or value <= 0:
        raise ValueError("Extinction ratio must be a positive number of dB, or 'fitted'")
    return value


def _hz(value: float) -> str:
    return f"{value / 1e3:g} kHz" if value >= 1e3 else f"{value:g} Hz"


def _dbm(value: float) -> str:
    return f"{value:8.2f}" if np.isfinite(value) else "    -inf"


def _number(variable: tk.StringVar, label: str) -> float:
    try:
        value = float(variable.get())
    except ValueError as exc:
        raise ValueError(f"{label} must be a number") from exc
    if not np.isfinite(value):
        raise ValueError(f"{label} must be finite")
    return value


class ThermalSimulatorApp(tk.Tk):
    """Independent desktop application; it does not initialise controller hardware."""

    def __init__(self):
        super().__init__()
        self.title("GDS 2D electro-thermal simulator")
        self.geometry("1440x880")
        self.minsize(1000, 640)
        try:
            self.state("zoomed")  # Windows: fill the screen without hiding under the taskbar
        except tk.TclError:
            pass
        self.configure(background=BG)
        apply_theme(self)
        style = ttk.Style(self)
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT, rowheight=22)
        style.configure("Treeview.Heading", background=BG, foreground=TEXT, relief="flat")
        style.map("Treeview", background=[("selected", WIRE)], foreground=[("selected", TEXT)])
        style.map("Treeview.Heading", background=[("active", PANEL)])

        self.project = Project()
        self.layout: LayoutGeometry | None = None
        self.cell_names: tuple[str, ...] = ()
        self.solutions: dict[str, HeaterSolution] = {}
        self.result: NetworkResult | None = None
        self.result_grid: ThermalGrid | None = None
        self.result_circuit: CircuitNetwork | None = None
        self.result_heaters: list[Heater] = []
        self.pick_mode: str | None = None
        self.pick_memory: dict = {}
        self._hover_key = None
        self._drag = None
        self._base_focus = None
        self._running = False
        self._cancel = threading.Event()
        self._animation_after = None
        self._temperature_image = None
        self._live_image = None
        self._live_pending = False
        self.result_handle = None
        self.optical: OpticalResult | None = None
        self.calibration: dict[str, MziPhase] = {}
        self._setup_dir: Path | None = None
        self._optical_text = None
        self._optical_markers = ()
        self._electrical_text = None
        self._time_markers = ()
        self._electrical_markers = ()

        self._build_menu()
        self._build_ui()
        self._build_plots()
        self.bind("<Escape>", lambda _event: self.cancel_pick())
        self.refresh_all()
        self._set_status("Load a GDS file to begin")

    # ------------------------------------------------------------------ UI
    def _build_menu(self):
        menu = tk.Menu(self)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Load GDS...", command=self.load_dialog)
        file_menu.add_separator()
        file_menu.add_command(label="Open simulator setup...", command=self.open_setup)
        file_menu.add_command(label="Save simulator setup...", command=self.save_setup)
        file_menu.add_separator()
        file_menu.add_command(label="Export results...", command=self.export_results)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.destroy)
        menu.add_cascade(label="File", menu=file_menu)
        self.configure(menu=menu)

    @staticmethod
    def _section(parent, title):
        box = ttk.LabelFrame(parent, text=title, padding=8)
        box.pack(fill="x", pady=(0, 8))
        return box

    @staticmethod
    def _buttons(parent, *items):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(5, 0))
        for number, (text, command) in enumerate(items):
            ttk.Button(row, text=text, command=command).pack(
                side="left", expand=True, fill="x", padx=(0 if number == 0 else 4, 0))
        return row

    @staticmethod
    def _tree(parent, columns, height=5, selectmode="browse"):
        tree = ttk.Treeview(parent, columns=[c[0] for c in columns[1:]], show="tree headings",
                            height=height, selectmode=selectmode)
        for number, (key, title, width) in enumerate(columns):
            column = "#0" if number == 0 else key
            tree.heading(column, text=title)
            tree.column(column, width=width, stretch=number == 0)
        tree.pack(fill="x")
        return tree

    @staticmethod
    def _entry_row(parent, label: str, initial) -> tk.StringVar:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=label).pack(side="left")
        variable = tk.StringVar(value=str(initial))
        ttk.Entry(row, textvariable=variable, width=12).pack(side="right")
        return variable

    def _build_ui(self):
        # The status bar is packed first so the body can never push it off the window.
        status = ttk.Frame(self, padding=(10, 5))
        status.pack(fill="x", side="bottom")
        self.status_var = tk.StringVar()
        ttk.Label(status, textvariable=self.status_var).pack(side="left", fill="x", expand=True)
        self.summary_var = tk.StringVar()
        ttk.Label(status, textvariable=self.summary_var, foreground=ACCENT).pack(side="right")

        # A plain grid, not a Panedwindow: a scrolled column only requests its width after the
        # first layout pass, so a pane would start collapsed to 1 px and hide every control.
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        scroller = VerticalScrolledFrame(body)
        scroller.grid(row=0, column=0, sticky="ns")
        controls = scroller.content
        controls.configure(padding=10)
        self.views = ttk.Notebook(body)
        self.views.grid(row=0, column=1, sticky="nsew")

        box = self._section(controls, "1. Layout and setup")
        self._buttons(box, ("Load GDS...", self.load_dialog))
        self._buttons(box, ("Open setup...", self.open_setup), ("Save setup...", self.save_setup))
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        ttk.Label(row, text="Cell").pack(side="left")
        self.cell_var = tk.StringVar()
        self.cell_combo = ttk.Combobox(row, textvariable=self.cell_var, state="readonly")
        self.cell_combo.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.cell_combo.bind("<<ComboboxSelected>>", lambda _event: self.change_cell())
        self.file_label = ttk.Label(box, text="No GDS loaded", wraplength=350)
        self.file_label.pack(anchor="w", pady=(5, 0))

        box = self._section(controls, "2. Layer roles (thermal stack)")
        self.layer_tree = self._tree(box, (("layer", "Layer", 80), ("role", "Role", 60), ("material", "Material", 105),
                                           ("rs", "Rs Ω/sq", 55), ("t", "t µm", 40)), height=6)
        self.layer_tree.bind("<Double-1>", lambda _event: self.edit_layer())
        self._buttons(box, ("Edit role/material...", self.edit_layer))
        self.background_button = ttk.Button(box, command=self.edit_background)
        self.background_button.pack(fill="x", pady=(5, 0))
        self.show_ignored = tk.BooleanVar(value=True)
        ttk.Checkbutton(box, text="Draw small ignored layers", variable=self.show_ignored,
                        command=self.draw_layout).pack(anchor="w", pady=(4, 0))

        box = self._section(controls, "3. Heaters")
        self.heater_tree = self._tree(box, (("name", "Heater", 80), ("r", "R (Ω)", 70), ("a", "A", 90),
                                            ("b", "B", 90)), height=5)
        self.heater_tree.bind("<Double-1>", lambda _event: self.rename_heater())
        self._buttons(box, ("Add heaters (click each)", self.start_heater_pick),
                      ("Manual contacts", self.start_manual_heater_pick))
        self._buttons(box, ("Rename...", self.rename_heater), ("Remove", self.remove_heater),
                      ("Zoom", self.zoom_heater))
        self.electrical_grid = self._entry_row(box, "Heater mesh (µm, or auto)", DEFAULT_SETTINGS["electrical_grid_um"])
        self.contact_um = self._entry_row(box, "Contact diameter (µm)", DEFAULT_SETTINGS["contact_um"])
        ttk.Label(box, wraplength=350, text="Click a heater: its contacts go on its routing overlaps, or its "
                  "ends without routing. Drag a contact to move it. Only the heater is meshed electrically."
                  ).pack(anchor="w")

        box = self._section(controls, "4. Lumped circuit (drawn on the layout)")
        ttk.Label(box, text="Pads: Drive = voltage channel, Ground = 0 V, Node = junction").pack(anchor="w")
        self.pad_tree = self._tree(box, (("name", "Pad", 70), ("kind", "Kind", 55), ("drive", "Waveform", 190)),
                                   height=6, selectmode="extended")
        self.pad_tree.bind("<Double-1>", lambda _event: self.edit_pad())
        self._buttons(box, ("Add pad (click)", self.start_pad_pick), ("Edit...", self.edit_pad),
                      ("Remove", self.remove_pads))
        self._buttons(box, ("Set waveform of selected...", self.edit_selected_waveforms))
        self._buttons(box, ("Switch states from calibration...", self.set_switch_states))
        ttk.Label(box, text="Resistors").pack(anchor="w", pady=(8, 0))
        self.resistor_tree = self._tree(box, (("name", "Name", 95), ("a", "Node A", 80), ("b", "Node B", 80),
                                              ("ohm", "Ω", 60)), height=6, selectmode="extended")
        self.resistor_tree.bind("<Double-1>", lambda _event: self.edit_resistor())
        self.show_resistor_labels = tk.BooleanVar(value=True)
        ttk.Checkbutton(box, text="Show resistor values on the layout", variable=self.show_resistor_labels,
                        command=self.draw_overlay).pack(anchor="w", pady=(4, 0))
        self._buttons(box, ("Add (click 2 nodes)", self.start_resistor_pick), ("Edit...", self.edit_resistor),
                      ("Remove", self.remove_resistors))

        box = self._section(controls, "5. Thermal boundary and transient")
        settings = DEFAULT_SETTINGS
        self.domain_label = ttk.Label(box, text="", wraplength=350)
        self.domain_label.pack(anchor="w")
        self._buttons(box, ("Draw boundary (2 corners)", self.start_domain_pick), ("Clear", self.clear_domain))
        self.thermal_grid = self._entry_row(box, "Thermal grid (µm)", settings["thermal_grid_um"])
        self.margin_um = self._entry_row(box, "Margin if no boundary (µm)", settings["margin_um"])
        self.total_us = self._entry_row(box, "Total time (µs)", settings["total_us"])
        self.step_us = self._entry_row(box, "Time step (µs)", settings["step_us"])
        self.ambient_c = self._entry_row(box, "Ambient (°C)", settings["ambient_c"])
        self.substrate_h = self._entry_row(box, "Substrate h (W/m² K)", settings["substrate_h"])
        self.frame_count = self._entry_row(box, "Map frames kept", settings["frames"])
        for variable in (self.thermal_grid, self.margin_um):
            variable.trace_add("write", self._schedule_box_redraw)
        self.start_steady = tk.BooleanVar(value=settings["start_steady"])
        ttk.Checkbutton(box, text="Start from the steady state of the t = 0 drive",
                        variable=self.start_steady).pack(anchor="w", pady=(4, 0))
        ttk.Label(box, wraplength=350, text="Substrate h is the oxide under the heater level, ≈ k/t "
                  "(1.4 W/m K / 4.5 µm ≈ 3.1e5). Without the handle it leads straight to the ambient; with it, "
                  "into the top of the handle. Calibrate it against a measured heater response.").pack(anchor="w")
        ttk.Separator(box).pack(fill="x", pady=6)
        self.handle_enabled = tk.BooleanVar(value=settings["handle_enabled"])
        ttk.Checkbutton(box, text="Silicon handle under the oxide (slow, long-range heat)",
                        variable=self.handle_enabled, command=self._schedule_box_redraw).pack(anchor="w")
        self.handle_button = ttk.Button(box, command=self.edit_handle)
        self.handle_button.pack(fill="x", pady=(4, 0))
        self.handle_grid = self._entry_row(box, "Handle grid (µm)", settings["handle_grid_um"])
        self.handle_margin = self._entry_row(box, "Handle margin around the box (µm)", settings["handle_margin_um"])
        self.mount_h = self._entry_row(box, "Mount h, handle bottom (W/m² K)", settings["mount_h"])
        self.trench_depth = self._entry_row(box, "Trench depth into the handle (µm)", settings["trench_depth_um"])
        self.mount_stack = tk.BooleanVar(value=settings["mount_stack_enabled"])
        ttk.Checkbutton(box, text="Real mount: handle over the whole die, die attach and holder below",
                        variable=self.mount_stack, command=self._schedule_box_redraw).pack(anchor="w", pady=(4, 0))
        self.die_bounds = self._entry_row(box, "Die outline x0, y0, x1, y1 (GDS)",
                                          "" if settings["die_bounds"] is None else settings["die_bounds"])
        self.handle_growth = self._entry_row(box, "Handle cell growth outside the margin", settings["handle_growth"])
        self.holder_margin = self._entry_row(box, "Holder beyond the die (µm)", settings["holder_margin_um"])
        self._buttons(box, ("Die attach / holder...", self.edit_slabs))
        for variable in (self.handle_grid, self.handle_margin, self.die_bounds, self.handle_growth, self.holder_margin):
            variable.trace_add("write", self._schedule_box_redraw)
        ttk.Label(box, wraplength=350, text="The handle is meshed in sublayers (5, 10, 20 … µm) on its own coarse "
                  "grid, wider than the thermal box by the margin; its sides are insulated. Mount h couples its "
                  "bottom to the ambient (0 = insulated). Trench layers cut into it to the given depth. With the "
                  "real mount the handle covers the die (cells growing outside the margin), the die attach and the "
                  "holder sit below it, and mount h joins the holder bottom to the regulated Peltier face.").pack(anchor="w")

        box = self._section(controls, "6. MZI arm probes")
        self.probe_tree = self._tree(box, (("name", "MZI", 110), ("device", "Heater", 80)), height=6,
                                     selectmode="extended")
        self.probe_tree.bind("<<TreeviewSelect>>", lambda _event: self.draw_overlay())
        self._buttons(box, ("Select all", self.select_all_probes), ("Clear", self.clear_probes))
        ttk.Label(box, wraplength=350,
                  text="Select rows here, or click either silicon arm on the layout. The two arms are 64 um apart; "
                       "the heated arm is underneath its metal heater.").pack(anchor="w", pady=(5, 0))
        self.load_benes_arm_probes()

        box = self._section(controls, "7. Optical outputs (MZI phase model)")
        self.optical_enabled = tk.BooleanVar(value=settings["optical_enabled"])
        ttk.Checkbutton(box, text="Compute the port powers after each run", variable=self.optical_enabled
                        ).pack(anchor="w")
        self.optical_inputs = self._entry_row(box, "Inputs In1 … In6 (dBm, off = dark)", settings["optical_inputs_dbm"])
        self.optical_x_pi = self._entry_row(box, "x_π without a fit (mW)", settings["optical_x_pi_mw"])
        self.optical_loss = self._entry_row(box, "Loss per MZI (dB)", settings["optical_loss_db"])
        self.optical_extinction = self._entry_row(box, "Extinction ratio (dB, or fitted)",
                                                  settings["optical_extinction_db"])
        self.optical_use_phase0 = tk.BooleanVar(value=settings["optical_use_phase0"])
        ttk.Checkbutton(box, text="Use the fitted phase at 0 V (else ideal cross)", variable=self.optical_use_phase0
                        ).pack(anchor="w", pady=(4, 0))
        self.detector_enabled = tk.BooleanVar(value=settings["detector_enabled"])
        ttk.Checkbutton(box, text="Photodiode head response (single pole)", variable=self.detector_enabled,
                        command=self.redraw_detector).pack(anchor="w", pady=(4, 0))
        self.detector_bandwidth = self._entry_row(box, "Head −3 dB (Hz, or range)", settings["detector_bandwidth_hz"])
        self._detector_after = None
        self.detector_bandwidth.trace_add("write", lambda *_args: self._schedule_detector())
        self.optical_calibration = tk.StringVar(value=settings["optical_calibration"])
        self.calibration_label = ttk.Label(box, text="", wraplength=350)
        self.calibration_label.pack(anchor="w", pady=(4, 0))
        self._buttons(box, ("Calibration folder...", self.pick_calibration), ("Clear", self.clear_calibration),
                      ("Recompute", lambda: self.compute_optics(select=True)))
        ttk.Button(box, text="Live switching (continuous)...", command=self.start_live_switching
                   ).pack(fill="x", pady=(5, 0))
        ttk.Label(box, wraplength=350, text="Each MZI's phase is phase0 + π·x / x_π, with x its hot − cold arm "
                  "rise divided by its own steady arm gain: the heater power in mW that would give the same "
                  "rise, which includes crosstalk from the other heaters. Probes for every MZI whose heater is "
                  "simulated are added automatically. Inputs are separate lasers: their powers add at the outputs. "
                  "Fits come from mzi_calibration.json files (x in heater mW, as the cold sweeps). The extinction "
                  f"ratio is the share left in the dark port at cross and at bar; 'fitted' takes each MZI's swept "
                  f"max/min ({DEFAULT_EXTINCTION_DB:g} dB without a fit). Input dBm is the power in the input "
                  "waveguide: grating-coupler losses are not modelled."
                  ).pack(anchor="w", pady=(4, 0))
        self._show_calibration()

        self.run_button = ttk.Button(controls, text="Run transient", style="Accent.TButton",
                                     command=self.run_simulation)
        self.run_button.pack(fill="x", pady=(0, 4))
        self.cancel_button = ttk.Button(controls, text="Cancel", command=self._cancel.set, state="disabled")
        self.cancel_button.pack(fill="x", pady=(0, 6))
        self.progress = ttk.Progressbar(controls, style="Activity.Horizontal.TProgressbar", maximum=100)
        self.progress.pack(fill="x")

    def _build_plots(self):
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
            from matplotlib.figure import Figure
        except ImportError as exc:
            messagebox.showerror("Missing dependency", "The simulator needs matplotlib.\n\n"
                                 "python -m pip install matplotlib", parent=self)
            raise RuntimeError("matplotlib is required") from exc
        _style_matplotlib()
        self.plot_pages, self.figures, self.canvases, self.toolbars = {}, {}, {}, {}
        for name in ("Layout", "Temperature", "Electrical", "Optical"):
            page = ttk.Frame(self.views)
            self.views.add(page, text=name)
            figure = Figure(figsize=(7, 5), dpi=100, layout="constrained")
            canvas = FigureCanvasTkAgg(figure, master=page)
            toolbar = NavigationToolbar2Tk(canvas, page, pack_toolbar=False)
            toolbar.pack(fill="x", side="bottom")
            canvas.get_tk_widget().pack(fill="both", expand=True)
            self.plot_pages[name], self.figures[name] = page, figure
            self.canvases[name], self.toolbars[name] = canvas, toolbar
        self.view = LayoutView(self.figures["Layout"], self.canvases["Layout"], self.toolbars["Layout"])
        self.view.on_click, self.view.on_hover = self.on_click, self.on_hover
        self.view.on_drag_start, self.view.on_drag_move = self.on_drag_start, self.on_drag_move
        self.view.on_drag_end = self.on_drag_end
        layout_bar = ttk.Frame(self.plot_pages["Layout"], padding=(8, 4))
        layout_bar.pack(fill="x", side="top", before=self.canvases["Layout"].get_tk_widget())
        ttk.Button(layout_bar, text="Fit layout", command=self.fit_layout).pack(side="left")
        ttk.Button(layout_bar, text="Fit circuit", command=self.fit_circuit).pack(side="left", padx=(6, 0))
        self.pick_label = ttk.Label(layout_bar, text="", foreground=ACCENT)
        self.pick_label.pack(side="left", padx=(12, 0))
        ttk.Label(layout_bar, text="Scroll: zoom   Right-drag: pan   Drag a pad or contact to move it   Esc: stop"
                  ).pack(side="right")

        self.time_var = tk.DoubleVar(value=0)
        self.scales = []
        for page in ("Temperature", "Electrical", "Optical"):
            timeline = ttk.Frame(self.plot_pages[page], padding=(8, 4))
            timeline.pack(fill="x", side="bottom", before=self.toolbars[page])
            if page == "Temperature":
                self.play_button = ttk.Button(timeline, text="Play", command=self.toggle_playback)
                self.play_button.pack(side="left")
                self.map_choice = tk.StringVar(value=MAP_TOP)
                self.map_combo = ttk.Combobox(timeline, textvariable=self.map_choice, values=(MAP_TOP,),
                                              state="readonly", width=16)
                self.map_combo.pack(side="left", padx=(8, 0))
                self.map_combo.bind("<<ComboboxSelected>>", lambda _event: self.draw_temperature())
                self.map_scale = tk.StringVar(value=SCALE_LOG)
                scale_combo = ttk.Combobox(timeline, textvariable=self.map_scale, values=(SCALE_LOG, SCALE_LINEAR),
                                           state="readonly", width=16)
                scale_combo.pack(side="left", padx=(8, 0))
                scale_combo.bind("<<ComboboxSelected>>", lambda _event: self.draw_temperature())
            scale = ttk.Scale(timeline, variable=self.time_var, from_=0, to=0, command=self.show_frame)
            scale.pack(fill="x", side="left", expand=True, padx=8)
            self.scales.append(scale)
            label = ttk.Label(timeline, width=34, anchor="e")
            label.pack(side="right")
            label.configure(textvariable=self._frame_label_var())
        self._blank("Layout", "Load a GDS file")
        self._blank("Temperature", "Run a transient")
        self._blank("Electrical", "Run a transient")
        self._blank("Optical", "Enable section 7 and run a transient")

    def _frame_label_var(self):
        if not hasattr(self, "frame_time_var"):
            self.frame_time_var = tk.StringVar(value="")
        return self.frame_time_var

    def _blank(self, name, text):
        if name == "Layout" and hasattr(self, "view"):
            self.view.clear()
        figure = self.figures[name]
        figure.clear()
        axis = figure.add_subplot(111)
        axis.text(0.5, 0.5, text, ha="center", va="center", transform=axis.transAxes)
        axis.set_axis_off()
        self.canvases[name].draw_idle()

    def _set_status(self, text):
        self.status_var.set(text)

    # ------------------------------------------------------------- loading
    def load_dialog(self):
        path = filedialog.askopenfilename(parent=self, title="Load GDS layout",
                                          filetypes=(("GDSII layout", "*.gds *.gdsii"), ("All files", "*.*")))
        if path:
            self.load_path(Path(path))

    def load_path(self, path: Path, cell: str | None = None, keep_project: bool = False) -> bool:
        self._set_status(f"Loading {path.name}...")
        self.update_idletasks()
        try:
            layout, names = load_gds(path, cell or None)
        except Exception as exc:
            messagebox.showerror("Cannot load GDS", str(exc), parent=self)
            self._set_status("GDS not loaded")
            return False
        self.layout, self.cell_names = layout, names
        if not keep_project:
            self.project = Project(layers=self.project.layers, background=self.project.background,
                                   settings=self.project.settings)
        self.project.gds_path, self.project.cell = str(path), layout.cell_name
        for layer in layout.layers:
            self.project.layers.setdefault(layer.key, LayerSetting("Ignore", None))
        self.cell_combo.configure(values=names)
        self.cell_var.set(layout.cell_name)
        self.file_label.configure(text=f"{path}  ·  unit {layout.unit_m:g} m")
        self.solutions.clear()
        self._clear_result()
        if hasattr(self, "view"):
            self.view.clear()  # a new layout: fit the view to it
        self.refresh_all()
        self.refresh_domain()
        self._set_status(f"Loaded {path.name}: {layout.cell_name}, {len(layout.layers)} layers")
        return True

    def change_cell(self):
        if self.project.gds_path and self.cell_var.get():
            self.load_path(Path(self.project.gds_path), self.cell_var.get(), keep_project=True)

    def open_setup(self):
        path = filedialog.askopenfilename(parent=self, title="Open simulator setup",
                                          filetypes=(("Simulator setup", "*.json"), ("All files", "*.*")))
        if path:
            self.open_setup_path(Path(path))

    def open_setup_path(self, path: Path) -> bool:
        try:
            project = Project.from_json(path.read_text(encoding="utf-8"))
        except Exception as exc:
            messagebox.showerror("Cannot open setup", str(exc), parent=self)
            return False
        gds = Path(project.gds_path)
        if not gds.is_absolute():
            gds = (path.parent / gds).resolve()
        if not gds.exists():
            picked = filedialog.askopenfilename(parent=self, title=f"Locate {gds.name}",
                                                filetypes=(("GDSII layout", "*.gds"), ("All files", "*.*")))
            if not picked:
                return False
            gds = Path(picked)
        self.project = project
        self._setup_dir = path.parent
        self._apply_settings(project.settings)
        if not self.load_path(gds, project.cell or None, keep_project=True):
            return False
        self.probe_tree.selection_set([p for p in project.probes if self.probe_tree.exists(p)])
        self.solve_heaters(quiet=True)
        self.fit_circuit()
        return True

    def save_setup(self):
        path = filedialog.asksaveasfilename(parent=self, title="Save simulator setup", defaultextension=".json",
                                            initialfile="thermal_setup.json",
                                            filetypes=(("Simulator setup", "*.json"), ("All files", "*.*")))
        if path:
            self.save_setup_path(Path(path))

    def save_setup_path(self, path: Path):
        self.project.settings = self._settings_dict(validate=False)
        self.project.probes = list(self.probe_tree.selection())
        self.project.calibration = calibration_to_dict(self.calibration)
        path.write_text(self.project.to_json(), encoding="utf-8")
        self._set_status(f"Saved {path}")

    def _settings_dict(self, validate=True):
        values = {
            "thermal_grid_um": self.thermal_grid.get(), "margin_um": self.margin_um.get(),
            "electrical_grid_um": self.electrical_grid.get(), "contact_um": self.contact_um.get(),
            "total_us": self.total_us.get(), "step_us": self.step_us.get(), "ambient_c": self.ambient_c.get(),
            "substrate_h": self.substrate_h.get(), "frames": self.frame_count.get(),
            "start_steady": bool(self.start_steady.get()),
            "domain": self.project.settings.get("domain"),
            "handle_enabled": bool(self.handle_enabled.get()),
            "handle_grid_um": self.handle_grid.get(), "handle_margin_um": self.handle_margin.get(),
            "mount_h": self.mount_h.get(), "trench_depth_um": self.trench_depth.get(),
            "mount_stack_enabled": bool(self.mount_stack.get()),
            "die_bounds": self.die_bounds.get().strip() or None,
            "handle_growth": self.handle_growth.get(), "holder_margin_um": self.holder_margin.get(),
            "optical_enabled": bool(self.optical_enabled.get()), "optical_inputs_dbm": self.optical_inputs.get(),
            "optical_extinction_db": self.optical_extinction.get(),
            "optical_calibration": self.optical_calibration.get(), "optical_x_pi_mw": self.optical_x_pi.get(),
            "optical_loss_db": self.optical_loss.get(), "optical_use_phase0": bool(self.optical_use_phase0.get()),
            "detector_enabled": bool(self.detector_enabled.get()),
            "detector_bandwidth_hz": self.detector_bandwidth.get(),
        }
        if validate:
            labels = {"thermal_grid_um": "Thermal grid", "margin_um": "Margin", "contact_um": "Contact diameter",
                      "total_us": "Total time", "step_us": "Time step", "ambient_c": "Ambient",
                      "substrate_h": "Substrate h", "frames": "Map frames", "handle_grid_um": "Handle grid",
                      "handle_margin_um": "Handle margin", "mount_h": "Mount h", "trench_depth_um": "Trench depth",
                      "handle_growth": "Handle cell growth", "holder_margin_um": "Holder margin",
                      "optical_x_pi_mw": "x_π", "optical_loss_db": "Loss per MZI"}
            for key, label in labels.items():
                values[key] = _number(tk.StringVar(value=values[key]), label)
            values["frames"] = int(values["frames"])
            parse_bounds(values["die_bounds"])
            if values["mount_stack_enabled"] and values["die_bounds"] is None:
                raise ValueError("The real mount needs the die outline (x0, y0, x1, y1)")
            if values["handle_growth"] < 1:
                raise ValueError("Handle cell growth must be at least 1")
            if values["optical_x_pi_mw"] <= 0:
                raise ValueError("x_π must be positive")
            parse_bandwidths(values["detector_bandwidth_hz"])
            if values["optical_enabled"]:
                _parse_inputs(values["optical_inputs_dbm"])
                _extinction(values["optical_extinction_db"])
        return values

    def _apply_settings(self, settings):
        merged = dict(DEFAULT_SETTINGS)
        merged.update(settings or {})
        for key, variable in (("thermal_grid_um", self.thermal_grid), ("margin_um", self.margin_um),
                              ("electrical_grid_um", self.electrical_grid), ("contact_um", self.contact_um),
                              ("total_us", self.total_us), ("step_us", self.step_us),
                              ("ambient_c", self.ambient_c), ("substrate_h", self.substrate_h),
                              ("frames", self.frame_count), ("handle_grid_um", self.handle_grid),
                              ("handle_margin_um", self.handle_margin), ("mount_h", self.mount_h),
                              ("trench_depth_um", self.trench_depth)):
            variable.set(str(merged[key]))
        self.start_steady.set(bool(merged["start_steady"]))
        self.handle_enabled.set(bool(merged["handle_enabled"]))
        self.mount_stack.set(bool(merged["mount_stack_enabled"]))
        self.die_bounds.set("" if merged["die_bounds"] is None else str(merged["die_bounds"]))
        self.handle_growth.set(str(merged["handle_growth"]))
        self.holder_margin.set(str(merged["holder_margin_um"]))
        for key, variable in (("optical_inputs_dbm", self.optical_inputs), ("optical_x_pi_mw", self.optical_x_pi),
                              ("optical_extinction_db", self.optical_extinction),
                              ("optical_loss_db", self.optical_loss), ("optical_calibration", self.optical_calibration),
                              ("detector_bandwidth_hz", self.detector_bandwidth)):
            variable.set(str(merged[key]))
        self.detector_enabled.set(bool(merged["detector_enabled"]))
        self.optical_enabled.set(bool(merged["optical_enabled"]))
        self.optical_use_phase0.set(bool(merged["optical_use_phase0"]))
        self.load_calibration_path(merged["optical_calibration"], quiet=True)
        self.refresh_domain()

    # -------------------------------------------------------------- tables
    def refresh_all(self):
        self.refresh_layers()
        self.refresh_heaters()
        self.refresh_pads()
        self.refresh_resistors()
        self.draw_layout()

    def refresh_layers(self):
        self.layer_tree.delete(*self.layer_tree.get_children())
        for key, setting in sorted(self.project.layers.items()):
            count = len(self.layout.layer(key).polygons) if self.layout and self.layout.has_layer(key) else 0
            m = setting.material
            values = (setting.role, "-" if m is None else m.name,
                      "-" if m is None or not np.isfinite(m.sheet_resistance) else f"{m.sheet_resistance:.4g}",
                      "-" if m is None else f"{m.thickness_um:g}")
            self.layer_tree.insert("", "end", iid=key_text(key), text=f"{key_text(key)} ({count})", values=values)
        b = self.project.background
        self.background_button.configure(
            text=f"Background film: {b.name}, {b.thickness_um:g} µm, k {b.thermal_conductivity:g} W/m K")
        h = self.project.handle
        self.handle_button.configure(
            text=f"Handle: {h.name}, {h.thickness_um:g} µm, k {h.thermal_conductivity:g} W/m K")

    def refresh_heaters(self):
        self.heater_tree.delete(*self.heater_tree.get_children())
        for heater in self.project.heaters:
            solution = self.solutions.get(heater.name)
            self.heater_tree.insert("", "end", iid=heater.name, text=heater.name, values=(
                "-" if solution is None else f"{solution.resistance_ohm:.5g}",
                f"{heater.point_a[0]:.1f}, {heater.point_a[1]:.1f}",
                f"{heater.point_b[0]:.1f}, {heater.point_b[1]:.1f}"))

    def refresh_pads(self):
        selected = self.pad_tree.selection()
        self.pad_tree.delete(*self.pad_tree.get_children())
        for pad in self.project.pads:
            drive = pad.waveform.describe() if pad.kind == "Drive" else ("0 V" if pad.kind == "Ground" else "-")
            if pad.kind == "Drive" and pad.waveform.kind == "temperature":
                drive += f" ({pad.heater})"
            self.pad_tree.insert("", "end", iid=pad.name, text=pad.name, values=(pad.kind, drive))
        self.pad_tree.selection_set([s for s in selected if self.pad_tree.exists(s)])

    def refresh_resistors(self):
        self.resistor_tree.delete(*self.resistor_tree.get_children())
        for resistor in self.project.resistors:
            self.resistor_tree.insert("", "end", iid=resistor.name, text=resistor.name, values=(
                resistor.node_a, resistor.node_b, f"{resistor.resistance_ohm:.5g}"))

    def load_benes_arm_probes(self):
        from benes.core.chip_geometry import MZIS

        # BenesLayout.gds is rotated 180 degrees from the analytical chip geometry.
        # Use GDS-aligned paths so the overlays lie on the silicon waveguides.
        self.arm_probes = {m.name: ArmProbe(m.name, m.gds_arm_path("hot"), m.gds_arm_path("cold"))
                           for m in MZIS}
        self.probe_devices = {m.name: m.device for m in MZIS}
        for name in self.arm_probes:
            self.probe_tree.insert("", "end", iid=name, text=name, values=(self.probe_devices[name],))

    def selected_probes(self):
        return tuple(self.arm_probes[name] for name in self.probe_tree.selection())

    def select_all_probes(self):
        self.probe_tree.selection_set(self.probe_tree.get_children())

    def clear_probes(self):
        self.probe_tree.selection_remove(self.probe_tree.selection())

    def probe_heater(self, name):
        """Name of the simulated heater on an MZI's hot arm (H3 or mzi3 for mzi3), or None."""
        device = self.probe_devices.get(name, "")
        heaters = {heater.name for heater in self.project.heaters}
        for candidate in ("H" + device.removeprefix("mzi"), device):
            if candidate in heaters:
                return candidate
        return None

    # ------------------------------------------------------------- optics
    def _calibration_path(self, text) -> Path | None:
        if not str(text).strip():
            return None
        path = Path(text)
        if not path.is_absolute() and self._setup_dir is not None and (self._setup_dir / path).exists():
            path = self._setup_dir / path
        return path

    def pick_calibration(self):
        folder = filedialog.askdirectory(parent=self, title="Folder with mzi_calibration.json (searched below too)")
        if folder:
            self.load_calibration_path(folder)

    def load_calibration_path(self, text, quiet=False) -> bool:
        """Load fits from a calibration folder; without one (or when it is missing on this PC),
        fall back to the fits embedded in the setup."""
        path = self._calibration_path(text)
        found = load_calibration(path) if path is not None and path.exists() else {}
        if path is not None and not found and not quiet:
            messagebox.showerror("No calibration", f"No trusted mzi_calibration.json fit (x in mW) under {path}",
                                 parent=self)
            return False
        embedded = calibration_from_dict(self.project.calibration) if not found else {}
        self.calibration = found or embedded
        if found:
            self.project.calibration = calibration_to_dict(found)
        if path is None or found:
            self.optical_calibration.set(str(text))
        self._show_calibration(path is not None and not found, embedded=bool(embedded))
        return bool(self.calibration)

    def clear_calibration(self):
        self.calibration = {}
        self.project.calibration = {}
        self.optical_calibration.set("")
        self._show_calibration()

    def _show_calibration(self, missing=False, embedded=False):
        if not hasattr(self, "calibration_label"):
            return
        if embedded:
            x_pi = [fit.x_pi_mw for fit in self.calibration.values()]
            sources = sorted({fit.source for fit in self.calibration.values()})
            where = f"folder {self.optical_calibration.get()} not on this PC; " if missing else ""
            text = (f"{where}{len(self.calibration)} MZI fits embedded in the setup, x_π {min(x_pi):.1f}–"
                    f"{max(x_pi):.1f} mW, from " + ", ".join(sources))
        elif missing:
            text = f"Calibration not found: {self.optical_calibration.get()}. Every MZI uses x_π above, phase 0."
        elif not self.calibration:
            text = "No calibration: every MZI uses x_π above and phase 0 (ideal cross at 0 V)."
        else:
            x_pi = [fit.x_pi_mw for fit in self.calibration.values()]
            sources = sorted({fit.source for fit in self.calibration.values()})
            text = (f"{len(self.calibration)} MZI fits, x_π {min(x_pi):.1f}–{max(x_pi):.1f} mW, from "
                    + ", ".join(sources))
        self.calibration_label.configure(text=text)

    def optical_models(self) -> dict[str, MziPhase]:
        x_pi = _number(self.optical_x_pi, "x_π")
        if x_pi <= 0:
            raise ValueError("x_π must be positive")
        extinction = _extinction(self.optical_extinction.get())
        models = {}
        for name in BenesNetwork().switches:
            fit = self.calibration.get(name)
            if fit is None:
                fit = MziPhase(x_pi, 0.0, DEFAULT_EXTINCTION_DB, "default")
            elif not self.optical_use_phase0.get():
                fit = dataclasses.replace(fit, phase0_rad=0.0)
            if extinction is not None or fit.extinction_db is None:
                fit = dataclasses.replace(fit, extinction_db=extinction or DEFAULT_EXTINCTION_DB)
            models[name] = fit
        return models

    def compute_optics(self, select=False, quiet=False):
        if self.result is None:
            if not quiet:
                messagebox.showinfo("No results", "Run a transient first.", parent=self)
            return
        try:
            inputs = _parse_inputs(self.optical_inputs.get())
            models = self.optical_models()
            loss = _number(self.optical_loss, "Loss per MZI")
            self.optical = optical_outputs(self.result, models, inputs, loss)
        except Exception as exc:
            self.optical = None
            if not quiet:
                messagebox.showerror("Optical model", str(exc), parent=self)
            self._blank("Optical", f"Optical model: {exc}")
            return
        self.draw_optical()
        if select:
            self.views.select(self.plot_pages["Optical"])

    # -------------------------------------------------------------- layers
    def edit_layer(self):
        selection = self.layer_tree.selection()
        if not selection:
            messagebox.showinfo("Select a layer", "Select a layer in the table first.", parent=self)
            return
        key = tuple(map(int, selection[0].split("/")))
        dialog = LayerDialog(self, key, self.project.layers.get(key, LayerSetting()))
        self.wait_window(dialog)
        if dialog.setting is not None:
            self.set_layer(key, dialog.setting)

    def set_layer(self, key, setting: LayerSetting):
        self.project.layers[key] = setting
        self._model_changed()
        self.refresh_layers()
        self.draw_layout()
        self.solve_heaters(quiet=True)

    def edit_background(self):
        dialog = LayerDialog(self, None, LayerSetting("Passive", self.project.background), background=True)
        self.wait_window(dialog)
        if dialog.setting is not None:
            self.project.background = dialog.setting.material
            self._model_changed(heaters=False)
            self.refresh_layers()

    def edit_handle(self):
        dialog = LayerDialog(self, None, LayerSetting("Passive", self.project.handle), background=True,
                             title="Silicon handle")
        self.wait_window(dialog)
        if dialog.setting is not None:
            self.project.handle = dialog.setting.material
            self._model_changed(heaters=False)
            self.refresh_layers()

    def edit_slabs(self):
        """Edit the die attach and holder materials (created with the defaults the first time)."""
        if not self.project.slabs:
            self.project.slabs = default_slabs()
        edited = []
        for number, slab in enumerate(self.project.slabs, start=1):
            where = "die only" if slab.die_only else "wider than the die"
            dialog = LayerDialog(self, None, LayerSetting("Passive", slab.material), background=True,
                                 title=f"Mount slab {number} of {len(self.project.slabs)} ({where})")
            self.wait_window(dialog)
            edited.append(slab if dialog.setting is None else dataclasses.replace(slab, material=dialog.setting.material))
        self.project.slabs = edited
        self._model_changed(heaters=False)

    def _model_changed(self, heaters=True):
        if heaters:
            self.solutions.clear()
            self.refresh_heaters()
        self._clear_result()

    # ------------------------------------------------------------- heaters
    def _require_layout(self):
        if self.layout is None:
            messagebox.showinfo("Load a layout", "Load a GDS file first.", parent=self)
            return False
        return True

    def _heater_settings(self):
        text = self.electrical_grid.get().strip().lower()
        grid = None if text in ("", "auto") else _number(self.electrical_grid, "Heater mesh")
        return grid, _number(self.contact_um, "Contact diameter")

    def solve_heater(self, heater: Heater) -> HeaterSolution:
        grid, contact = self._heater_settings()
        solution = extract_heater(self.layout, heater, self.project.layers, grid, contact)
        self.solutions[heater.name] = solution
        return solution

    def solve_heaters(self, quiet=False) -> bool:
        if self.layout is None:
            return False
        errors = []
        for heater in self.project.heaters:
            if heater.name in self.solutions:
                continue
            try:
                self.solve_heater(heater)
            except Exception as exc:
                errors.append(f"{heater.name}: {exc}")
        self.refresh_heaters()
        self.draw_overlay()
        if errors:
            if quiet:
                self._set_status(f"{len(errors)} heater(s) not solved: {errors[0]}")
            else:
                messagebox.showerror("Heater extraction failed", "\n".join(errors[:12]), parent=self)
            return False
        return True

    def start_heater_pick(self):
        if not self._require_layout():
            return
        if not any(s.role == "Heater" for s in self.project.layers.values()):
            messagebox.showinfo("Heater layer", "Give the heater layer the Heater role first (section 2).", parent=self)
            return
        self._start_pick("heater", "Click a heater to add it (Esc to finish)")

    def start_manual_heater_pick(self):
        if self.start_heater_check():
            self._start_pick("heater_a", "Click heater contact A (Esc cancels)")

    def start_heater_check(self):
        if not self._require_layout():
            return False
        if not any(s.role == "Heater" for s in self.project.layers.values()):
            messagebox.showinfo("Heater layer", "Give the heater layer the Heater role first (section 2).", parent=self)
            return False
        return True

    def _selected_heater(self):
        selection = self.heater_tree.selection()
        if not selection:
            messagebox.showinfo("Select a heater", "Select a heater in the table first.", parent=self)
            return None
        return next(h for h in self.project.heaters if h.name == selection[0])

    def rename_heater(self):
        heater = self._selected_heater()
        if heater is None:
            return
        name = _ask_string(self, "Rename heater", "Heater name", heater.name)
        if not name or name == heater.name:
            return
        if ":" in name or name in self._used_names():
            messagebox.showerror("Rename heater", f"{name!r} is already used or contains ':'.", parent=self)
            return
        renamed = dataclasses.replace(heater, name=name)
        mapping = {heater.node_a: renamed.node_a, heater.node_b: renamed.node_b}
        self.project.heaters = [renamed if h is heater else h for h in self.project.heaters]
        self.project.resistors = [dataclasses.replace(r, node_a=mapping.get(r.node_a, r.node_a),
                                                      node_b=mapping.get(r.node_b, r.node_b))
                                  for r in self.project.resistors]
        self.project.pads = [dataclasses.replace(p, heater=name if p.heater == heater.name else p.heater)
                             for p in self.project.pads]
        if heater.name in self.solutions:
            solution = self.solutions.pop(heater.name)
            solution.heater = renamed
            self.solutions[name] = solution
        self._clear_result()
        self.refresh_all()

    def remove_heater(self):
        heater = self._selected_heater()
        if heater is None:
            return
        used = [r.name for r in self.project.resistors
                if {heater.node_a, heater.node_b} & {r.node_a, r.node_b}]
        if used and not messagebox.askyesno(
                "Remove heater", f"{len(used)} resistor(s) connect to {heater.name}. Remove them too?", parent=self):
            return
        self.project.heaters.remove(heater)
        self.project.resistors = [r for r in self.project.resistors if r.name not in used]
        self.solutions.pop(heater.name, None)
        self._clear_result()
        self.refresh_all()

    def zoom_heater(self):
        heater = self._selected_heater()
        if heater is None or self.layout is None:
            return
        points = np.array((heater.point_a, heater.point_b))
        self._zoom_to(points.min(axis=0), points.max(axis=0), self.layout.um(40))

    # ----------------------------------------------------------- circuit
    def start_pad_pick(self):
        if self._require_layout():
            self._start_pick("pad", "Click where the pad goes (Esc to finish)")

    def start_resistor_pick(self):
        if not self._require_layout():
            return
        if len(self.project.node_names()) < 2:
            messagebox.showinfo("Need nodes", "Add pads or heaters first: a resistor joins two of their nodes.",
                                parent=self)
            return
        self._start_pick("res_a", "Click the first node of the resistor (Esc cancels)")

    def _selected_pads(self):
        names = set(self.pad_tree.selection())
        return [p for p in self.project.pads if p.name in names]

    def edit_pad(self):
        pads = self._selected_pads()
        if not pads:
            messagebox.showinfo("Select a pad", "Select a pad in the table first.", parent=self)
            return
        self._edit_pad(pads[0])

    def _edit_pad(self, pad: Pad | None, position=None):
        dialog = PadDialog(self, pad, position, [h.name for h in self.project.heaters],
                           taken=self._used_names(exclude=pad.name if pad else None))
        self.wait_window(dialog)
        if dialog.pad is not None:
            self.put_pad(pad, dialog.pad)

    def put_pad(self, old: Pad | None, new: Pad):
        if old is None:
            self.project.pads.append(new)
        else:
            self.project.pads[self.project.pads.index(old)] = new
            if new.name != old.name:
                self.project.resistors = [dataclasses.replace(
                    r, node_a=new.name if r.node_a == old.name else r.node_a,
                    node_b=new.name if r.node_b == old.name else r.node_b) for r in self.project.resistors]
        self._clear_result()
        self.refresh_pads()
        self.refresh_resistors()
        self.draw_overlay()

    def edit_selected_waveforms(self):
        pads = [p for p in self._selected_pads() if p.kind == "Drive"]
        if not pads:
            messagebox.showinfo("Select drive pads", "Select one or more Drive pads first.", parent=self)
            return
        dialog = WaveformDialog(self, pads[0].waveform, f"Waveform of {len(pads)} drive pad(s)")
        self.wait_window(dialog)
        if dialog.waveform is None:
            return
        if dialog.waveform.kind == "temperature" and any(not p.heater for p in pads):
            messagebox.showerror("Temperature target", "Set the controlled heater of each pad first (Edit...).",
                                 parent=self)
            return
        self.set_waveforms({p.name for p in pads}, dialog.waveform)

    def switch_pad(self, switch) -> Pad | None:
        """Drive pad of a switch's heater: the pad controlling H<n> (or mzi<n>), else the pad named V<n>."""
        device = self.probe_devices.get(switch, "")
        number = device.removeprefix("mzi")
        drives = [pad for pad in self.project.pads if pad.kind == "Drive"]
        for pad in drives:
            if pad.heater and pad.heater in ("H" + number, device):
                return pad
        return next((pad for pad in drives if pad.name == "V" + number), None)

    def set_switch_states(self):
        """Put each switch's drive pad at its calibrated cross / bar voltage, optionally stepping one."""
        has_voltages = any(fit.cross_voltage_v is not None or fit.bar_voltage_v is not None
                           for fit in self.calibration.values())
        if not has_voltages:
            if not messagebox.askokcancel(
                    "No calibration voltages", "The calibrated cross / bar voltages come from mzi_calibration.json "
                    "(e.g. benes/ThermalData/mzi_cold_calibrations). Pick the calibration folder now?", parent=self):
                return
            self.pick_calibration()
            if not any(fit.cross_voltage_v is not None for fit in self.calibration.values()):
                return
        rows = [(name, self.switch_pad(name), self.calibration.get(name)) for name in BenesNetwork().switches]
        if not any(pad for _, pad, _ in rows):
            messagebox.showinfo("No drive pads", "No Drive pad controls an MZI heater (section 4).", parent=self)
            return
        try:
            delay_us = 0.1 * _number(self.total_us, "Total time")
        except ValueError:
            delay_us = 100.0
        dialog = SwitchStateDialog(self, rows, f"{delay_us:.4g}")
        self.wait_window(dialog)
        if dialog.result is None:
            return
        waveforms, inputs, summary = dialog.result
        self.project.pads = [dataclasses.replace(p, waveform=waveforms[p.name]) if p.name in waveforms else p
                             for p in self.project.pads]
        if inputs is not None:
            self.optical_inputs.set(inputs)
        self._clear_result()
        self.refresh_pads()
        self._set_status(summary)

    def set_waveforms(self, names, waveform: Waveform):
        self.project.pads = [dataclasses.replace(p, waveform=waveform) if p.name in names else p
                             for p in self.project.pads]
        self._clear_result()
        self.refresh_pads()

    def remove_pads(self):
        pads = self._selected_pads()
        if not pads:
            return
        names = {p.name for p in pads}
        used = [r.name for r in self.project.resistors if r.node_a in names or r.node_b in names]
        if used and not messagebox.askyesno(
                "Remove pads", f"{len(used)} resistor(s) connect to these pads. Remove them too?", parent=self):
            return
        self.project.pads = [p for p in self.project.pads if p.name not in names]
        self.project.resistors = [r for r in self.project.resistors if r.name not in used]
        self._clear_result()
        self.refresh_pads()
        self.refresh_resistors()
        self.draw_overlay()

    def _used_names(self, exclude=None):
        names = {p.name for p in self.project.pads} | {r.name for r in self.project.resistors}
        names |= {h.name for h in self.project.heaters}
        names |= set(self.project.node_names())
        names.discard(exclude)
        return names

    def edit_resistor(self):
        selection = self.resistor_tree.selection()
        if not selection:
            messagebox.showinfo("Select a resistor", "Select a resistor in the table first.", parent=self)
            return
        resistor = next(r for r in self.project.resistors if r.name == selection[0])
        self._edit_resistor(resistor)

    def _edit_resistor(self, resistor: Resistor | None, node_a=None, node_b=None):
        default = resistor or Resistor(self._next_name("R"), node_a or "", node_b or "", 10.0)
        dialog = ResistorDialog(self, default, self.project.node_names(),
                                taken={r.name for r in self.project.resistors} - {default.name if resistor else ""})
        self.wait_window(dialog)
        if dialog.resistor is not None:
            self.put_resistor(resistor, dialog.resistor)

    def put_resistor(self, old: Resistor | None, new: Resistor):
        if old is None:
            self.project.resistors.append(new)
        else:
            self.project.resistors[self.project.resistors.index(old)] = new
        self._clear_result()
        self.refresh_resistors()
        self.draw_overlay()

    def remove_resistors(self):
        names = set(self.resistor_tree.selection())
        if names:
            self.project.resistors = [r for r in self.project.resistors if r.name not in names]
            self._clear_result()
            self.refresh_resistors()
            self.draw_overlay()

    def _next_name(self, prefix):
        used = self._used_names()
        number = 1
        while f"{prefix}{number}" in used:
            number += 1
        return f"{prefix}{number}"

    def start_domain_pick(self):
        if self._require_layout():
            self._start_pick("domain_a", "Click the first corner of the thermal boundary (Esc cancels)")

    def set_domain(self, box):
        if box is not None:
            x0, y0, x1, y1 = map(float, box)
            box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            if box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
                raise ValueError("The thermal boundary needs a non-zero width and height")
        self.project.settings["domain"] = box
        self._clear_result()
        self.refresh_domain()
        self.draw_overlay()

    def clear_domain(self):
        self.set_domain(None)

    def computational_box(self):
        """The thermal mesh the next run uses: ``(x0, y0, x1, y1, drawn, shape)``, or None if unknown.

        ``drawn`` is True for a drawn boundary, False for the automatic box (heaters, selected
        probes and the margin). The box is rounded up to whole grid cells; ``shape`` is
        (rows, columns), or None when the thermal grid entry is not a positive number.
        """
        if self.layout is None:
            return None
        domain = self.project.settings.get("domain")
        if domain:
            bounds, drawn = tuple(domain), True
        else:
            solutions = [self.solutions.get(h.name) for h in self.project.heaters]
            if not solutions or any(s is None for s in solutions):
                return None
            try:
                margin = self.layout.um(float(self.margin_um.get()))
            except ValueError:
                return None
            bounds, drawn = network_domain(solutions, self.selected_probes(), margin), False
        x0, y0, x1, y1 = map(float, bounds)
        try:
            step = self.layout.um(float(self.thermal_grid.get()))
        except ValueError:
            step = 0.0
        if not step > 0:
            return x0, y0, x1, y1, drawn, None
        rows, cols = thermal_grid_shape(bounds, step)
        return x0, y0, x0 + cols * step, y0 + rows * step, drawn, (rows, cols)

    def refresh_domain(self):
        box = self.computational_box()
        if box is None:
            text = ("No boundary drawn: the mesh covers the heaters and selected probes plus the margin "
                    "(shown once the heaters are solved).")
        else:
            x0, y0, x1, y1, drawn, shape = box
            text = ("Boundary" if drawn else "Automatic box (heaters + selected probes + margin)")
            text += f": x {x0:.1f} … {x1:.1f}, y {y0:.1f} … {y1:.1f}  ({x1 - x0:.0f} × {y1 - y0:.0f} GDS units)"
            if shape is not None:
                text += f", {shape[1]} × {shape[0]} = {shape[0] * shape[1]:,} cells"
            handle = self.handle_box(box)
            if handle is not None:
                hx0, hy0, hx1, hy1, (layers, rows, cols) = handle
                text += (f"\nHandle: {hx1 - hx0:.0f} × {hy1 - hy0:.0f} GDS units, "
                         f"{cols} × {rows} × {layers} sublayers = {layers * rows * cols:,} cells")
        self.domain_label.configure(text=text)

    def handle_box(self, box=None):
        """The handle mesh around the computational box: ``(x0, y0, x1, y1, (layers, rows, cols))``."""
        if not self.handle_enabled.get():
            return None
        box = box or self.computational_box()
        if box is None:
            return None
        try:
            step = self.layout.um(float(self.handle_grid.get()))
            margin = self.layout.um(float(self.handle_margin.get()))
            layers = len(handle_layer_thicknesses(self.project.handle.thickness_um))
        except ValueError:
            return None
        if not step > 0 or margin < 0:
            return None
        x0, y0, x1, y1 = box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin
        if self.mount_stack.get():
            try:
                die = parse_bounds(self.die_bounds.get().strip() or None)
                growth = float(self.handle_growth.get())
                outer = self.layout.um(float(self.holder_margin.get())) if any(
                    not slab.die_only for slab in self.project.slabs) else 0.0
                layers += sum(1 if slab.first_layer_um is None else
                              len(handle_layer_thicknesses(slab.material.thickness_um, slab.first_layer_um))
                              for slab in self.project.slabs)
            except ValueError:
                return None
            if die is not None and growth >= 1:
                x0, y0, x1, y1 = max(x0, die[0]), max(y0, die[1]), min(x1, die[2]), min(y1, die[3])
                xs, wx = graded_axis(x0, x1, step, die[0] - outer, die[2] + outer, growth, (die[0], die[2]))
                ys, wy = graded_axis(y0, y1, step, die[1] - outer, die[3] + outer, growth, (die[1], die[3]))
                return (xs[0] - wx[0] / 2, ys[0] - wy[0] / 2, xs[-1] + wx[-1] / 2, ys[-1] + wy[-1] / 2,
                        (layers, len(ys), len(xs)))
        rows, cols = thermal_grid_shape((x0, y0, x1, y1), step)
        return x0, y0, x0 + cols * step, y0 + rows * step, (layers, rows, cols)

    def _schedule_box_redraw(self, *_args):
        """Margin, grid or probe edits move the box; redraw once typing pauses."""
        if getattr(self, "_box_redraw", None):
            self.after_cancel(self._box_redraw)
        self._box_redraw = self.after(250, self._redraw_box)

    def _redraw_box(self):
        self._box_redraw = None
        self.refresh_domain()
        self.draw_overlay()

    # ------------------------------------------------------------- picking
    @property
    def layout_axis(self):
        return self.view.axis

    def _start_pick(self, mode, text):
        self.view.release_toolbar()
        self.pick_mode = mode
        self.pick_label.configure(text=text)
        self.views.select(self.plot_pages["Layout"])
        self._set_status(text)
        self._hover_key = None
        self.view.draw_hover(None)

    def cancel_pick(self):
        self.pick_mode = None
        self.pick_memory.clear()
        self.pick_label.configure(text="")
        self._hover_key = None
        self.view.draw_hover(None)
        self.draw_overlay()

    def nearest_node(self, x_pixel, y_pixel, pixels=14):
        if self.view.axis is None:
            return None
        best, best_distance = None, pixels
        for node in self.project.node_names():
            position = self.project.node_position(node)
            if position is None:
                continue
            x, y = self.view.pixel(position)
            distance = np.hypot(x - x_pixel, y - y_pixel)
            if distance < best_distance:
                best, best_distance = node, distance
        return best

    def nearest_probe(self, x_pixel, y_pixel, pixels=10):
        """Return the MZI whose GDS-aligned arm centre line is nearest a click."""
        if self.view.axis is None:
            return None
        point = np.array((x_pixel, y_pixel))
        best, best_distance = None, pixels
        for name, probe in self.arm_probes.items():
            for arm in (probe.hot_points, probe.cold_points):
                arm_pixels = self.view.axis.transData.transform(arm)
                distance = np.hypot(*(arm_pixels - point).T).min()
                if distance < best_distance:
                    best, best_distance = name, distance
        return best

    def _heater_mode(self):
        return self.pick_mode in ("heater", "heater_a", "heater_b")

    def on_hover(self, point, pixel):
        """Highlight what a click would act on; redraw only when that target changes."""
        key, draw = None, None
        if point is not None and self.layout is not None:
            if self._heater_mode():
                found = heater_polygon_at(self.layout, self.project.layers, point, 6 * self.view.pixel_size())
                if found is not None:
                    polygon = self.layout.layer(found[0]).polygons[found[1]]
                    key = ("polygon", found)

                    def draw_polygon(axis, polygon=polygon):
                        from matplotlib.patches import Polygon

                        axis.add_patch(Polygon(polygon, closed=True, facecolor=ACCENT, alpha=0.3,
                                               edgecolor=ACCENT, linewidth=2, zorder=4))
                    draw = draw_polygon
            elif self.pick_mode == "domain_b":
                corner = self.pick_memory["corner"]
                key = ("domain", point)

                def draw_box(axis, corner=corner, point=point):
                    from matplotlib.patches import Rectangle

                    axis.add_patch(Rectangle(corner, point[0] - corner[0], point[1] - corner[1], fill=False,
                                             edgecolor=ACCENT, linestyle=":", linewidth=1.2, zorder=5))
                draw = draw_box
            elif self.pick_mode in (None, "res_a", "res_b"):
                node = self.nearest_node(*pixel)
                if node is not None:
                    key = ("node", node)
                    position = self.project.node_position(node)

                    def draw_node(axis, position=position, node=node):
                        axis.plot(*position, marker="o", markersize=16, markerfacecolor="none",
                                  markeredgecolor=ACCENT, markeredgewidth=1.8, zorder=9)
                        axis.annotate(_plain(node), position, fontsize=8, color=ACCENT, xytext=(9, -12),
                                      textcoords="offset points", zorder=9)
                    draw = draw_node
                elif self.pick_mode is None:
                    probe_name = self.nearest_probe(*pixel)
                    if probe_name is not None:
                        probe = self.arm_probes[probe_name]
                        key = ("probe", probe_name)

                        def draw_probe(axis, probe=probe, probe_name=probe_name):
                            for arm in (probe.hot_points, probe.cold_points):
                                axis.plot(*arm.T, color=ACCENT, linewidth=2.2, zorder=9)
                            axis.annotate(_plain(probe_name), probe.hot_points[len(probe.hot_points) // 2],
                                          fontsize=8, color=ACCENT, xytext=(0, 8), textcoords="offset points",
                                          ha="center", zorder=9)
                        draw = draw_probe
        if key != self._hover_key:
            self._hover_key = key
            self.view.draw_hover(draw)
            if self.pick_mode is None:
                if key and key[0] == "probe":
                    self.pick_label.configure(text="Click an MZI arm to select its probe")
                else:
                    self.pick_label.configure(text="Drag to move, click to select" if key else "")

    def on_click(self, point, pixel):
        if self.pick_mode is not None:
            self.handle_pick(point, *pixel)
            return
        node = self.nearest_node(*pixel)
        if node is not None:
            tree, item = (self.heater_tree, node.split(":")[0]) if ":" in node else (self.pad_tree, node)
            if tree.exists(item):
                tree.selection_set(item)
                tree.see(item)
            return
        probe_name = self.nearest_probe(*pixel)
        if probe_name is not None:
            self.probe_tree.selection_set(probe_name)
            self.probe_tree.see(probe_name)
            self.draw_overlay()
            self._set_status(f"Selected MZI arm probe {probe_name}")

    def on_drag_start(self, point, pixel):
        if self.pick_mode is not None:
            return False
        node = self.nearest_node(*pixel)
        if node is None:
            return False
        self._drag = {"node": node, "heaters": list(self.project.heaters), "pads": list(self.project.pads)}
        return True

    def on_drag_move(self, point):
        self._move_node(self._drag["node"], point)
        self.view.draw_hover(None)
        self._hover_key = None
        self.draw_overlay()

    def on_drag_end(self, point, moved):
        drag, self._drag = self._drag, None
        node = drag["node"]
        if not moved:
            self.project.heaters, self.project.pads = drag["heaters"], drag["pads"]
            self.draw_overlay()
            self.on_click(point, self.view.pixel(self.project.node_position(node)))
            return
        self._move_node(node, point)
        self._clear_result()
        if ":" in node:
            name = node.split(":")[0]
            heater = next(h for h in self.project.heaters if h.name == name)
            self.solutions.pop(name, None)
            try:
                solution = self.solve_heater(heater)
            except Exception as exc:
                self.project.heaters, self.project.pads = drag["heaters"], drag["pads"]
                self.solutions.pop(name, None)
                self.solve_heaters(quiet=True)
                messagebox.showerror("Contact not moved", str(exc), parent=self)
            else:
                self._set_status(f"{name}: contact moved, R = {solution.resistance_ohm:.5g} Ω")
            self.refresh_heaters()
        else:
            self.refresh_pads()
            self._set_status(f"Moved pad {node}")
        self.draw_overlay()

    def _move_node(self, node, point):
        point = (float(point[0]), float(point[1]))
        if ":" in node:
            name, side = node.split(":")
            self.project.heaters = [
                dataclasses.replace(h, **{"point_a" if side == "A" else "point_b": point}) if h.name == name else h
                for h in self.project.heaters]
        else:
            self.project.pads = [dataclasses.replace(p, x=point[0], y=point[1]) if p.name == node else p
                                 for p in self.project.pads]

    def handle_pick(self, point, x_pixel=None, y_pixel=None):
        mode = self.pick_mode
        if mode == "heater":
            try:
                _, contact = self._heater_settings()
                point_a, point_b = suggest_contacts(self.layout, self.project.layers, point, contact)
            except Exception as exc:
                self._set_status(f"No heater there: {exc}")
                return
            self._confirm_heater(point_a, point_b)
            return
        if mode == "heater_a":
            self.pick_memory["a"] = point
            self._start_pick("heater_b", "Click heater contact B (Esc cancels)")
            self.draw_overlay()
            return
        if mode == "heater_b":
            point_a = self.pick_memory.pop("a")
            self._confirm_heater(point_a, point)
            if self.pick_mode == "heater_b":
                self._start_pick("heater_a", "Click contact A of the next heater (Esc to finish)")
            return
        if mode == "pad":
            self._edit_pad(None, point)
            self._start_pick("pad", "Click to place the next pad (Esc to finish)")
            return
        if mode == "domain_a":
            self.pick_memory["corner"] = point
            self._start_pick("domain_b", "Click the opposite corner of the thermal boundary (Esc cancels)")
            self.draw_overlay()
            return
        if mode == "domain_b":
            corner = self.pick_memory.pop("corner")
            self.cancel_pick()
            try:
                self.set_domain((*corner, *point))
            except ValueError as exc:
                messagebox.showerror("Thermal boundary", str(exc), parent=self)
            return
        if x_pixel is None:
            x_pixel, y_pixel = self.view.pixel(point)
        node = self.nearest_node(x_pixel, y_pixel)
        if node is None:
            self._set_status("No pad or heater contact there: click closer to one")
            return
        if mode == "res_a":
            self.pick_memory["node"] = node
            self._start_pick("res_b", f"From {node}: click the second node (Esc cancels)")
            self.draw_overlay()
            return
        first = self.pick_memory.pop("node")
        if node == first:
            self._set_status("A resistor needs two different nodes")
            return
        self._edit_resistor(None, first, node)
        self._start_pick("res_a", "Click the first node of the next resistor (Esc to finish)")
        self.draw_overlay()

    def _confirm_heater(self, point_a, point_b):
        self.pick_memory["proposal"] = (point_a, point_b)
        self.draw_overlay()
        dialog = HeaterDialog(self, self._next_name("H"), point_a, point_b)
        self.wait_window(dialog)
        self.pick_memory.pop("proposal", None)
        if dialog.heater is not None:
            self.add_heater(dialog.heater)
        self.draw_overlay()

    def add_heater(self, heater: Heater) -> bool:
        if ":" in heater.name or heater.name in self._used_names():
            messagebox.showerror("New heater", f"{heater.name!r} is already used or contains ':'.", parent=self)
            return False
        try:
            solution = self.solve_heater(heater)
        except Exception as exc:
            messagebox.showerror("Heater extraction failed", str(exc), parent=self)
            return False
        self.project.heaters.append(heater)
        self._clear_result()
        self.refresh_heaters()
        self.draw_overlay()
        self._set_status(f"{heater.name}: R = {solution.resistance_ohm:.5g} Ω between nodes "
                         f"{heater.node_a} and {heater.node_b}")
        return True

    # -------------------------------------------------------------- layout
    def _zoom_to(self, low, high, pad):
        if self.view.axis is None:
            return
        self.view.axis.set_xlim(low[0] - pad, high[0] + pad)
        self.view.axis.set_ylim(low[1] - pad, high[1] + pad)
        self.view.toolbar.push_current()
        self.canvases["Layout"].draw_idle()

    def _layout_box(self):
        x0, y0, x1, y1 = self.layout.bounds
        domain = self.project.settings.get("domain")
        if domain:  # the boundary may extend past the GDS; the background film fills it
            x0, y0 = min(x0, domain[0]), min(y0, domain[1])
            x1, y1 = max(x1, domain[2]), max(y1, domain[3])
        return x0, y0, x1, y1

    def fit_layout(self):
        if self.layout is None:
            return
        x0, y0, x1, y1 = self._layout_box()
        self.view.show((x0, y0, x1, y1), 0.02 * max(x1 - x0, y1 - y0))

    def fit_circuit(self):
        points = [self.project.node_position(n) for n in self.project.node_names()]
        points = [p for p in points if p is not None]
        domain = self.project.settings.get("domain")
        if domain:
            points += [tuple(domain[:2]), tuple(domain[2:])]
        if not points or self.layout is None:
            self.fit_layout()
            return
        self.draw_overlay()
        points = np.array(points)
        self.view.show((*points.min(axis=0), *points.max(axis=0)), self.layout.um(60))

    def _focus_box(self):
        points = [self.project.node_position(n) for n in self.project.node_names()]
        points = [p for p in points if p is not None]
        for probe in self.selected_probes():
            points.extend(map(tuple, probe.hot_points[[0, -1]]))
            points.extend(map(tuple, probe.cold_points[[0, -1]]))
        if not points:
            return None
        points = np.array(points)
        pad = self.layout.um(FOCUS_PAD_UM)
        return tuple(float(v) for v in (*(points.min(axis=0) - pad), *(points.max(axis=0) + pad)))

    def _large_role_layer(self):
        return any(len(layer.polygons) > LARGE_LAYER and
                   self.project.layers.get(layer.key, LayerSetting()).role != "Ignore"
                   for layer in self.layout.layers)

    def draw_layout(self, fit=False):
        """Redraw the GDS geometry (on load or role changes), then the circuit overlay."""
        if not hasattr(self, "view"):
            return
        if self.layout is None:
            self.view.clear()
            self._blank("Layout", "Load a GDS file")
            return
        from matplotlib.collections import PolyCollection

        focus = self._focus_box()
        self._base_focus = focus
        skipped = []

        def draw(axis):
            for layer in self.layout.layers:
                setting = self.project.layers.get(layer.key, LayerSetting())
                ignored = setting.role == "Ignore"
                if ignored and (not self.show_ignored.get() or len(layer.polygons) > SMALL_IGNORED_LAYER):
                    continue
                indices = range(len(layer.polygons))
                if len(layer.polygons) > LARGE_LAYER:
                    if focus is None:
                        skipped.append(key_text(layer.key))
                        continue
                    indices = layer.indices_in(focus)
                color = ROLE_COLORS[setting.role]
                axis.add_collection(PolyCollection(
                    [layer.polygons[i] for i in indices], closed=True, facecolor=color, edgecolor=color,
                    linewidths=0.4, alpha=0.12 if ignored else 0.45, zorder=1 if ignored else 2))
            title = _plain(self.layout.cell_name)
            if skipped:
                title += f"  (layers {', '.join(skipped)} are drawn once the circuit has nodes)"
            axis.set_title(title)
            axis.set_xlabel("GDS x")
            axis.set_ylabel("GDS y")

        kept = self.view.draw_base(draw, keep_view=not fit)
        self._hover_key = None
        if not kept:
            self.fit_layout()
        self.draw_overlay(check_focus=False)

    def draw_overlay(self, check_focus=True):
        """Redraw only the circuit, probes, boundary and pick markers."""
        if not hasattr(self, "view") or self.view.axis is None or self.layout is None:
            return
        self.refresh_domain()  # heaters, probes and the boundary all move the computational box
        if check_focus and self._large_role_layer() and self._focus_box() != self._base_focus:
            self.draw_layout()
            return

        def draw(axis):
            self._draw_circuit(axis)
            for probe in self.selected_probes():
                axis.plot(*probe.hot_points.T, color=HOT_COLOR, linewidth=1.1, alpha=0.8, zorder=3)
                axis.plot(*probe.cold_points.T, color=COLD_COLOR, linewidth=1.1, alpha=0.8, zorder=3)
            for key in ("a", "corner"):
                if key in self.pick_memory:
                    axis.plot(*self.pick_memory[key], marker="x", color=ACCENT, markersize=10, zorder=9)
            if "proposal" in self.pick_memory:
                for label, point in zip("AB", self.pick_memory["proposal"]):
                    axis.plot(*point, marker="o", markersize=12, markerfacecolor="none", markeredgecolor=ACCENT,
                              markeredgewidth=2, zorder=9)
                    axis.annotate(label, point, fontsize=9, color=ACCENT, xytext=(7, 7),
                                  textcoords="offset points", zorder=9)
            box = self.computational_box()
            if box is not None:
                from matplotlib.patches import Rectangle

                x0, y0, x1, y1, drawn, shape = box
                axis.add_patch(Rectangle((x0, y0), x1 - x0, y1 - y0, fill=False, edgecolor=ACCENT,
                                         linestyle="--" if drawn else ":", linewidth=1.4, zorder=5))
                label = "thermal boundary" if drawn else "computational box (auto)"
                if shape is not None:
                    label += f"  {shape[1]} × {shape[0]} cells"
                axis.annotate(label, (x0, y1), fontsize=7, color=ACCENT, xytext=(2, 3),
                              textcoords="offset points", zorder=8)
                handle = self.handle_box(box)
                if handle is not None:
                    hx0, hy0, hx1, hy1, (layers, rows, cols) = handle
                    axis.add_patch(Rectangle((hx0, hy0), hx1 - hx0, hy1 - hy0, fill=False, edgecolor="#4dabf7",
                                             linestyle="-.", linewidth=1.2, zorder=5))
                    axis.annotate(f"handle  {cols} × {rows} × {layers}", (hx0, hy1), fontsize=7, color="#4dabf7",
                                  xytext=(2, 3), textcoords="offset points", zorder=8)
            if "node" in self.pick_memory:
                position = self.project.node_position(self.pick_memory["node"])
                if position:
                    axis.plot(*position, marker="o", markersize=14, markerfacecolor="none",
                              markeredgecolor=ACCENT, markeredgewidth=2, zorder=9)

        self.view.draw_overlay(draw)

    def _draw_circuit(self, axis):
        symbol = self.layout.um(12)
        for resistor in self.project.resistors:
            a = self.project.node_position(resistor.node_a)
            b = self.project.node_position(resistor.node_b)
            if a is None or b is None:
                continue
            xs, ys = _resistor_path(np.array(a), np.array(b), symbol)
            axis.plot(xs, ys, color=TEXT, linewidth=0.8, alpha=0.75, zorder=6)
            if self.show_resistor_labels.get():
                middle = (np.array(a) + np.array(b)) / 2
                axis.annotate(f"{resistor.resistance_ohm:.4g} Ω", middle, fontsize=6, ha="center", va="bottom",
                              color=TEXT, zorder=8, xytext=(0, 5), textcoords="offset points")
        for heater in self.project.heaters:
            solution = self.solutions.get(heater.name)
            for label, point in (("A", heater.point_a), ("B", heater.point_b)):
                axis.plot(*point, marker="o", color=ROLE_COLORS["Heater"], markeredgecolor="black",
                          markersize=6, zorder=7)
                axis.annotate(label, point, fontsize=7, xytext=(3, 3), textcoords="offset points",
                              color=ROLE_COLORS["Heater"], zorder=8)
            middle = (np.array(heater.point_a) + np.array(heater.point_b)) / 2
            text = _plain(heater.name) if solution is None else f"{_plain(heater.name)}  {solution.resistance_ohm:.4g} Ω"
            axis.annotate(text, middle, fontsize=8, ha="center", va="top", color=ROLE_COLORS["Heater"],
                          xytext=(0, -5), textcoords="offset points", zorder=8)
        for pad in self.project.pads:
            color = PAD_COLORS.get(pad.kind, TEXT)
            axis.plot(pad.x, pad.y, marker="s" if pad.kind != "Node" else "D", color=color,
                      markeredgecolor="black", markersize=9 if pad.kind != "Node" else 6, zorder=7)
            axis.annotate(_plain(pad.name), (pad.x, pad.y), fontsize=8, color=color, xytext=(6, 4),
                          textcoords="offset points", zorder=8)

    # ---------------------------------------------------------------- run
    def _clear_result(self):
        self.stop_playback()
        self.result = None
        self.optical = None
        self._optical_text = None
        self.summary_var.set("")

    def run_simulation(self):
        if self._running or not self._require_layout():
            return
        if not self.project.heaters:
            messagebox.showinfo("No heaters", "Define at least one heater (section 3).", parent=self)
            return
        try:
            settings = self._settings_dict()
            prepared = self._prepare_model(settings, settings["optical_enabled"])
            if prepared is None:
                return
            solutions, circuit, probes, probe_heaters, bounds = prepared
            if all(pad.waveform.kind == "off" for pad in circuit.channels):
                raise ValueError("Every Drive pad is Off (0 V): no heater gets any power, so the whole map would "
                                 "stay at the ambient temperature.\n\nSelect the drive pads (V1 … V12) in the pad "
                                 "table and click 'Set waveform of selected...' to give them a voltage, step, "
                                 "square wave or temperature target.")
        except Exception as exc:
            messagebox.showerror("Invalid model", str(exc), parent=self)
            return
        self.project.settings = settings
        layers, background, layout = dict(self.project.layers), self.project.background, self.layout
        project = self.project
        heaters = list(self.project.heaters)
        live_optics = None
        if settings["optical_enabled"]:
            try:
                live_optics = self._live_optics_feed(probes, _parse_inputs(settings["optical_inputs_dbm"]),
                                                     self.optical_models(), _number(self.optical_loss, "Loss per MZI"))
            except Exception as exc:
                self._set_status(f"Live optics off: {exc}")
        self._running = True
        self._cancel.clear()
        self.run_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.progress.configure(value=0)
        note = f" ({len(circuit.floating)} unconnected element(s) ignored)" if circuit.floating else ""
        self._set_status("Rasterising the thermal stack..." + note)

        def progress(done, total):
            self.after(0, lambda: (self.progress.configure(value=100 * done / total),
                                   self._set_status(f"Integrating step {done:,} / {total:,}...")))

        def worker():
            try:
                grid = build_thermal_grid(layout, layers, background, bounds, settings["thermal_grid_um"])
                handle = None
                if settings["handle_enabled"]:
                    handle = project.handle_grid(layout, bounds, settings, max_cells=1_500_000)
                extra = "" if handle is None else (
                    f" + handle {handle.shape[1]} x {handle.shape[0]} x {handle.layers}")
                self.after(0, lambda: (self._set_status(
                    f"Thermal grid {grid.shape[1]} x {grid.shape[0]}{extra}: factorising..."),
                    self._start_live(grid, heaters, settings["ambient_c"])))
                last = [0.0]

                def live(t, rise):
                    # Throttled: at most ~4 redraws a second, and never queue one behind another.
                    now = time.monotonic()
                    if self._live_pending or now - last[0] < 0.25:
                        return
                    last[0] = now
                    self._live_pending = True
                    frame = rise.reshape(grid.shape) + settings["ambient_c"]   # a new array: safe to hand over
                    self.after(0, lambda: self._show_live(frame, t))

                result = simulate_network(
                    grid, solutions, circuit, settings["total_us"] * 1e-6, settings["step_us"] * 1e-6,
                    settings["ambient_c"], settings["substrate_h"], probes, settings["frames"],
                    settings["start_steady"], progress=progress, cancelled=self._cancel.is_set, live=live,
                    handle=handle, probe_heaters=probe_heaters or None, live_probes=live_optics)
            except SimulationCancelled:
                self.after(0, lambda: self._finish_run(None, None, None, heaters, "Simulation cancelled"))
                return
            except Exception as exc:
                self.after(0, lambda error=exc: self._finish_run(None, None, None, heaters, error))
                return
            self.after(0, lambda: self._finish_run(result, grid, circuit, heaters, None, handle))

        threading.Thread(target=worker, daemon=True).start()

    def _prepare_model(self, settings, optical):
        """Heater solutions, circuit, probes, probe → heater map and thermal box; None if heaters fail."""
        if not self.solve_heaters():
            return None
        solutions = [self.solutions[h.name] for h in self.project.heaters]
        circuit = CircuitNetwork([(s.heater, s.resistance_ohm) for s in solutions],
                                 self.project.pads, self.project.resistors)
        if not circuit.channels:
            raise ValueError("Add at least one Drive pad")
        probes = self.selected_probes()
        probe_heaters, added = {}, ()
        if optical:
            # Every MZI with a simulated heater gets a probe: its arm rise drives the optical phase.
            probe_heaters = {name: heater for name in self.arm_probes
                             if (heater := self.probe_heater(name)) is not None}
            chosen = {probe.name for probe in probes}
            added = tuple(self.arm_probes[name] for name in probe_heaters if name not in chosen)
        bounds = settings["domain"] or network_domain(solutions, probes + added, self.layout.um(settings["margin_um"]))
        _check_inside(bounds, solutions, probes)
        probes += tuple(probe for probe in added if _inside(bounds, probe))
        inside = {probe.name for probe in probes}
        probe_heaters = {name: heater for name, heater in probe_heaters.items() if name in inside}
        return solutions, circuit, probes, probe_heaters, bounds

    # ------------------------------------------------------- live switching
    LIVE_KEYS = ("thermal_grid_um", "margin_um", "electrical_grid_um", "contact_um", "substrate_h", "domain",
                 "handle_enabled", "handle_grid_um", "handle_margin_um", "mount_h", "trench_depth_um",
                 "mount_stack_enabled", "die_bounds", "handle_growth", "holder_margin_um")

    def start_live_switching(self):
        """Build (or reuse) the step responses of every heater, then open the live switching window."""
        if self._running or not self._require_layout():
            return
        if not self.project.heaters:
            messagebox.showinfo("No heaters", "Define at least one heater (section 3).", parent=self)
            return
        try:
            settings = self._settings_dict()
            inputs = _parse_inputs(self.optical_inputs.get())
            models = self.optical_models()
            loss = _number(self.optical_loss, "Loss per MZI")
            prepared = self._prepare_model(settings, True)
            if prepared is None:
                return
            solutions, circuit, probes, probe_heaters, bounds = prepared
            if not probe_heaters:
                raise ValueError("No MZI heater lies inside the thermal box: the live view needs at least one "
                                 "MZI whose heater (H1 … H12) is simulated.")
        except Exception as exc:
            messagebox.showerror("Invalid model", str(exc), parent=self)
            return
        self.project.settings = settings
        data = json.loads(self.project.to_json())
        data["settings"] = {key: settings.get(key) for key in self.LIVE_KEYS}
        data["probes"] = sorted(probe.name for probe in probes)
        key = json.dumps(data, sort_keys=True)
        cached = getattr(self, "_live_model", None)

        def open_window(response: StepResponse):
            from benes.thermal.live_gui import LiveWindow

            old = getattr(self, "live_window", None)
            if old is not None and old.winfo_exists():
                old.destroy()
            self.live_window = LiveWindow(self, response, circuit, probe_heaters, models, inputs, loss)

        if cached is not None and cached[0] == key:
            open_window(cached[1])
            return
        layers, background, layout = dict(self.project.layers), self.project.background, self.layout
        project = self.project
        self._running = True
        self._cancel.clear()
        self.run_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.progress.configure(value=0)
        self._set_status("Live model: rasterising the thermal stack...")

        def progress(time_s, residual):
            share = min(100.0, 100 * np.log10(1 / max(residual, 1e-9)) / np.log10(1 / 2e-3))
            self.after(0, lambda: (self.progress.configure(value=max(0.0, share)), self._set_status(
                f"Live model: step responses integrated to {time_s * 1e3:.4g} ms, "
                f"{100 * residual:.2g}% from steady...")))

        def worker():
            try:
                grid = build_thermal_grid(layout, layers, background, bounds, settings["thermal_grid_um"])
                handle = None
                if settings["handle_enabled"]:
                    handle = project.handle_grid(layout, bounds, settings, max_cells=1_500_000)
                # With the real mount, every crosstalk term settles on its own (seconds) time scale,
                # not at 0.2 % of the self-heating, which would cut the slow chip-scale tail.
                floor = 1e-3 if settings.get("mount_stack_enabled") else None
                response = compute_step_response(grid, solutions, settings["substrate_h"], probes, handle,
                                                 progress=progress, cancelled=self._cancel.is_set, floor=floor)
            except Exception as exc:
                self.after(0, lambda error=exc: finish(None, error))
                return
            self.after(0, lambda: finish(response, None))

        def finish(response, error):
            self._running = False
            self.run_button.configure(state="normal")
            self.cancel_button.configure(state="disabled")
            if error is not None:
                self.progress.configure(value=0)
                if isinstance(error, SimulationCancelled):
                    self._set_status("Live model cancelled")
                else:
                    self._set_status("Live model failed")
                    messagebox.showerror("Live model failed", str(error), parent=self)
                return
            self.progress.configure(value=100)
            self._live_model = (key, response)
            note = "" if response.settled else " (not fully settled: raise mount h or substrate h)"
            self._set_status(f"Live model ready: {len(response.probe_names)} MZIs, settles in "
                             f"{response.settle_s * 1e3:.3g} ms{note}")
            open_window(response)

        threading.Thread(target=worker, daemon=True).start()

    def _live_optics_feed(self, probes, inputs, models, loss):
        """A ``live_probes`` callback: phases and port powers at every step, drawn ~4 times a second.

        Runs in the solver thread; the GUI only gets copies, through ``after``.
        """
        names = list(BenesNetwork().switches)
        index = {probe.name: i for i, probe in enumerate(probes)}
        state = {"t": [], "phase": [], "out": [], "last": 0.0}
        self._live_optics_pending = False
        self._live_optics_axes = None

        def feed(time_s, arm, gains):
            phase = np.empty(len(names))
            for k, name in enumerate(names):
                model = models.get(name, MziPhase())
                i = index.get(name)
                drive = 0.0 if i is None or not gains.get(name) else equivalent_drive_mw(
                    arm[2 * i] - arm[2 * i + 1], gains[name])
                phase[k] = model.phase(drive)
            out = port_powers(names, phase[:, None], models, inputs, loss)[:, 0]
            state["t"].append(time_s)
            state["phase"].append(phase)
            state["out"].append(out)
            now = time.monotonic()
            if self._live_optics_pending or now - state["last"] < 0.25:
                return
            state["last"] = now
            self._live_optics_pending = True
            snapshot = (np.array(state["t"]), np.array(state["phase"]).T, np.array(state["out"]).T)
            self.after(0, lambda: self._show_live_optics(names, inputs, *snapshot))

        return feed

    def _show_live_optics(self, names, inputs, times, phase, out):
        self._live_optics_pending = False
        if not self._running:
            return
        figure = self.figures["Optical"]
        if self._live_optics_axes is None:
            figure.clear()
            port_ax, phase_ax = figure.subplots(2, 1, sharex=True)
            colors = __import__("matplotlib").colormaps["tab20"]
            ports = [port_ax.plot([], [], color=colors(2 * k % 20), label=f"Out{k + 1}")[0] for k in range(len(out))]
            phases = [phase_ax.plot([], [], color=colors(k % 20), label=_plain(n))[0] for k, n in enumerate(names)]
            lit = ", ".join(f"In{k + 1} {v:g} dBm" for k, v in sorted(inputs.items()))
            port_ax.set_title(_plain(f"Live output port power ({lit})"))
            port_ax.set_ylabel("Power (dBm)")
            port_ax.legend(fontsize=6, ncol=3, loc="lower left")
            phase_ax.set_title("Live MZI phase (0 = cross, 1 = bar)")
            phase_ax.set_ylabel("φ / π")
            phase_ax.set_xlabel("Time (µs)")
            phase_ax.legend(fontsize=6, ncol=4, loc="upper left")
            for axis in (port_ax, phase_ax):
                axis.grid(alpha=0.25)
            self._live_optics_axes = (port_ax, phase_ax, ports, phases)
        port_ax, phase_ax, ports, phases = self._live_optics_axes
        t_us = times * 1e6
        for line, row in zip(ports, out):
            line.set_data(t_us, row)
        for line, row in zip(phases, phase):
            line.set_data(t_us, row / np.pi)
        finite = out[np.isfinite(out)]
        if finite.size:
            top = float(finite.max())
            port_ax.set_ylim(top - 60, top + 3)
        port_ax.set_xlim(0, max(float(t_us[-1]), 1e-3))
        phase_ax.relim()
        phase_ax.autoscale_view(scalex=False)
        self.canvases["Optical"].draw_idle()

    def _start_live(self, grid, heaters, ambient_c):
        """Show the thermal box on the Temperature tab and refresh it while the run integrates."""
        self._clear_result()
        figure = self.figures["Temperature"]
        figure.clear()
        axis = figure.add_subplot(1, 1, 1)
        self._temperature_image = None   # playback must not touch the live map
        scale = self.map_scale.get()
        norm, label = _map_norm(scale, ambient_c, ambient_c + 1e-3)
        start = np.full(grid.shape, ambient_c, dtype=np.float32)
        self._live_image = axis.imshow(_map_data(scale, start, ambient_c), origin="lower", extent=grid.extent,
                                       cmap="inferno", interpolation="nearest", norm=norm)
        self._live_colorbar = figure.colorbar(self._live_image, ax=axis, label=label, shrink=0.7)
        for heater in heaters:
            axis.plot(*np.array((heater.point_a, heater.point_b)).T, color="#9be7ff", linewidth=0.6, alpha=0.6)
        axis.set_aspect("equal", adjustable="box")
        axis.set_xlabel("GDS x")
        axis.set_ylabel("GDS y")
        axis.set_title(f"Live, computational box {grid.shape[1]} × {grid.shape[0]} cells: factorising...")
        self._live_axis, self._live_ambient = axis, ambient_c
        self._live_pending = False
        self.canvases["Temperature"].draw_idle()
        self.views.select(self.plot_pages["Temperature"])

    def _show_live(self, frame, time_s):
        self._live_pending = False
        if not self._running or self._live_image is None:
            return
        peak = float(frame.max())
        scale = self.map_scale.get()
        norm, label = _map_norm(scale, self._live_ambient, peak)
        self._live_image.set_data(_map_data(scale, frame, self._live_ambient))
        self._live_image.set_norm(norm)
        self._live_colorbar.set_label(label)
        self._live_axis.set_title(f"Live: t = {time_s * 1e6:.6g} µs, peak {peak:.2f} °C "
                                  f"(ΔT {peak - self._live_ambient:.3g} K)")
        self.canvases["Temperature"].draw_idle()

    def _finish_run(self, result, grid, circuit, heaters, error, handle=None):
        self._running = False
        self._live_image = None
        self.run_button.configure(state="normal")
        self.cancel_button.configure(state="disabled")
        if error is not None:
            self.progress.configure(value=0)
            if isinstance(error, str):
                self._set_status(error)
            else:
                self._set_status("Simulation failed")
                messagebox.showerror("Simulation failed", str(error), parent=self)
            return
        self.result, self.result_grid, self.result_circuit = result, grid, circuit
        self.result_handle = handle
        self.map_combo.configure(values=(MAP_TOP, MAP_HANDLE) if handle is not None else (MAP_TOP,))
        if handle is None:
            self.map_choice.set(MAP_TOP)
        self.result_heaters = heaters
        self.progress.configure(value=100)
        hottest = int(np.argmax(result.heater_temperature_c.max(axis=1)))
        self.summary_var.set(
            f"Peak {result.peak_temperature_c:.2f} °C  |  hottest {result.heater_names[hottest]} "
            f"{result.heater_temperature_c[hottest].max():.2f} °C  |  grid {grid.shape[1]}x{grid.shape[0]}")
        notes = [f"{name} → {v:.4g} V" for name, v in result.temperature_voltages.items()]
        self._set_status("Simulation complete" + ("; temperature targets: " + ", ".join(notes) if notes else ""))
        self.optical = None
        self.draw_temperature()
        self.draw_electrical()
        self.views.select(self.plot_pages["Temperature"])
        if self.project.settings.get("optical_enabled"):
            self.compute_optics()
        else:
            self._blank("Optical", "Enable section 7 (or click Recompute there) for the port powers")

    # ------------------------------------------------------------ results
    def _step_index(self, frame_index):
        t = self.result.frame_times_s[frame_index]
        return int(np.argmin(np.abs(self.result.times_s - t)))

    def _map_source(self):
        """Frames, extent and title of the map chosen under the Temperature tab."""
        result = self.result
        handle = self.result_handle
        if result.handle_frames is not None and handle is not None and self.map_choice.get() == MAP_HANDLE:
            iy, ix, extent = handle.uniform_index()
            return result.handle_frames[:, iy, ix], extent, "Handle top"
        return result.frames, self.result_grid.extent, "Temperature"

    def draw_temperature(self):
        result, grid = self.result, self.result_grid
        if result is None:
            return
        self.stop_playback()
        figure = self.figures["Temperature"]
        figure.clear()
        layout = figure.add_gridspec(3, 2, width_ratios=(1.25, 1.0))
        map_ax = figure.add_subplot(layout[:, 0])
        heater_ax = figure.add_subplot(layout[0, 1])
        arm_ax = figure.add_subplot(layout[1, 1], sharex=heater_ax)
        drive_ax = figure.add_subplot(layout[2, 1], sharex=heater_ax)
        frames, extent, _ = self._map_source()
        scale = self.map_scale.get()
        norm, label = _map_norm(scale, result.ambient_c, float(frames.max()))
        self._temperature_image = map_ax.imshow(
            _map_data(scale, frames[0], result.ambient_c), origin="lower", extent=extent, cmap="inferno",
            interpolation="nearest", norm=norm)
        figure.colorbar(self._temperature_image, ax=map_ax, label=label, shrink=0.7)
        for heater in self.result_heaters:
            map_ax.plot(*np.array((heater.point_a, heater.point_b)).T, color="#9be7ff", linewidth=0.6, alpha=0.6)
        for probe_name in result.arm_traces:
            probe = self.arm_probes[probe_name]
            map_ax.plot(*probe.hot_points.T, color=HOT_COLOR, linewidth=0.8, alpha=0.7)
            map_ax.plot(*probe.cold_points.T, color=COLD_COLOR, linewidth=0.8, alpha=0.7)
        map_ax.set_aspect("equal", adjustable="box")
        map_ax.set_xlabel("GDS x")
        map_ax.set_ylabel("GDS y")
        self._temperature_axis = map_ax

        time_us = result.times_s * 1e6
        colors = __import__("matplotlib").colormaps["tab20"]
        for k, name in enumerate(result.heater_names):
            heater_ax.plot(time_us, result.heater_temperature_c[k], color=colors(k % 20), label=_plain(name), linewidth=1.2)
        heater_ax.set_ylabel("Heater T (°C)")
        heater_ax.set_title("Heater temperature (Joule-weighted mean)")
        heater_ax.legend(fontsize=6, ncol=3, loc="upper left")
        for number, (name, trace) in enumerate(result.arm_traces.items()):
            arm_ax.plot(time_us, trace.differential_temperature_c, color=colors(number % 20),
                        label=_plain(f"{name} ({self.probe_devices.get(name, '')})"))
        arm_ax.set_ylabel("Hot − cold arm (K)")
        arm_ax.set_title("MZI arm differential temperature")
        if result.arm_traces:
            arm_ax.legend(fontsize=6, ncol=3, loc="upper left")
        else:
            arm_ax.text(0.5, 0.5, "Select MZI probes (section 6) and run again", ha="center", va="center",
                        transform=arm_ax.transAxes, fontsize=8)
        for c, name in enumerate(result.channel_names):
            drive_ax.step(time_us, result.channel_voltage_v[c], where="mid", label=_plain(name), linewidth=1.0,
                          color=colors(c % 20))
        drive_ax.set_ylabel("Channel (V)")
        drive_ax.set_xlabel("Time (µs)")
        drive_ax.legend(fontsize=6, ncol=3, loc="upper left")
        for axis in (heater_ax, arm_ax, drive_ax):
            axis.grid(alpha=0.25)
        self._time_markers = tuple(axis.axvline(0, color=ACCENT, linewidth=0.9)
                                   for axis in (heater_ax, arm_ax, drive_ax))
        last = max(0, len(result.frame_times_s) - 1)
        for scale in self.scales:
            scale.configure(from_=0, to=last)
        self.time_var.set(last)
        self.show_frame(last)

    def draw_electrical(self):
        result = self.result
        if result is None:
            return
        figure = self.figures["Electrical"]
        figure.clear()
        layout = figure.add_gridspec(2, 2, width_ratios=(1.0, 1.1))
        text_ax = figure.add_subplot(layout[:, 0])
        text_ax.set_axis_off()
        power_ax = figure.add_subplot(layout[0, 1])
        current_ax = figure.add_subplot(layout[1, 1], sharex=power_ax)
        time_us = result.times_s * 1e6
        colors = __import__("matplotlib").colormaps["tab20"]
        for k, name in enumerate(result.heater_names):
            power_ax.plot(time_us, result.heater_power_w[k] * 1e3, color=colors(k % 20), label=_plain(name))
        power_ax.set_ylabel("Heater power (mW)")
        power_ax.legend(fontsize=6, ncol=3, loc="upper left")
        injected = self.result_circuit.laplacian @ (self.result_circuit.node_matrix @ result.channel_voltage_v)
        for c, name in enumerate(result.channel_names):
            current = injected[self.result_circuit.node_index[name]]
            current_ax.plot(time_us, current * 1e3, color=colors(c % 20), label=_plain(name))
        current_ax.set_ylabel("Channel current (mA)")
        current_ax.set_xlabel("Time (µs)")
        for axis in (power_ax, current_ax):
            axis.grid(alpha=0.25)
        self._electrical_text = text_ax.text(0.0, 1.0, "", va="top", ha="left", family="monospace", fontsize=7.5,
                                             transform=text_ax.transAxes)
        self._electrical_markers = tuple(axis.axvline(0, color=ACCENT, linewidth=0.9)
                                         for axis in (power_ax, current_ax))
        self.show_frame(self.time_var.get())

    def draw_optical(self):
        optical = self.optical
        if optical is None:
            return
        figure = self.figures["Optical"]
        figure.clear()
        layout = figure.add_gridspec(2, 2, width_ratios=(1.5, 1.0))
        port_ax = figure.add_subplot(layout[0, 0])
        phase_ax = figure.add_subplot(layout[1, 0], sharex=port_ax)
        text_ax = figure.add_subplot(layout[:, 1])
        text_ax.set_axis_off()
        time_us = optical.times_s * 1e6
        colors = __import__("matplotlib").colormaps["tab20"]
        heads = self.detected_output()
        styles = ("--", ":")                      # slowest head dashed, fastest dotted
        for port in range(optical.output_dbm.shape[0]):
            color = colors(2 * port % 20)
            port_ax.plot(time_us, optical.output_dbm[port], color=color, label=f"Out{port + 1}")
            for (_, detected), style in zip(heads, styles):
                port_ax.plot(time_us, detected[port], color=color, linestyle=style, linewidth=1.2)
            if len(heads) == 2:
                low, high = heads[0][1][port], heads[1][1][port]
                shown = np.isfinite(low) & np.isfinite(high)
                if shown.any():
                    port_ax.fill_between(time_us, np.where(shown, low, np.nan), np.where(shown, high, np.nan),
                                         color=color, alpha=0.15, linewidth=0)
        lit = ", ".join(f"In{k + 1} {v:g} dBm" for k, v in sorted(optical.input_dbm.items()))
        title = f"Output port power ({lit})"
        for (bandwidth, _), style in zip(heads, styles):
            port_ax.plot([], [], color=TEXT, linestyle=style, label=f"head {_hz(bandwidth)}")
        if heads:
            title += "; head, single pole: " + " to ".join(_hz(b) for b, _ in heads)
        port_ax.set_title(_plain(title))
        port_ax.set_ylabel("Power (dBm)")
        top = float(np.nanmax(np.where(np.isfinite(optical.output_dbm), optical.output_dbm, np.nan)))
        port_ax.set_ylim(top - 60, top + 3)    # 60 dB of range: the leak floors stay visible
        port_ax.legend(fontsize=6, ncol=3, loc="lower left")
        for number, name in enumerate(optical.switch_names):
            phase_ax.plot(time_us, optical.phase_rad[number] / np.pi, color=colors(number % 20), label=_plain(name))
        phase_ax.axhline(0, color=WIRE, linewidth=0.6)
        phase_ax.axhline(1, color=WIRE, linewidth=0.6, linestyle="--")
        phase_ax.set_title("MZI phase (0 = cross, 1 = bar)")
        phase_ax.set_ylabel("φ / π")
        phase_ax.set_xlabel("Time (µs)")
        phase_ax.legend(fontsize=6, ncol=4, loc="upper left")
        for axis in (port_ax, phase_ax):
            axis.grid(alpha=0.25)
        self._optical_text = text_ax.text(0.0, 1.0, "", va="top", ha="left", family="monospace", fontsize=7.5,
                                          transform=text_ax.transAxes)
        self._optical_markers = tuple(axis.axvline(0, color=ACCENT, linewidth=0.9) for axis in (port_ax, phase_ax))
        self.show_frame(self.time_var.get())

    def _schedule_detector(self):
        if self._detector_after is not None:
            self.after_cancel(self._detector_after)
        self._detector_after = self.after(500, self.redraw_detector)

    def redraw_detector(self):
        self._detector_after = None
        self._detected = None
        if self.optical is not None:
            self.draw_optical()

    def detected_output(self) -> list[tuple[float, np.ndarray]]:
        """[(bandwidth Hz, port dBm as that head reports them)], slowest first; empty when off or invalid."""
        if not self.detector_enabled.get() or self.optical is None:
            return []
        try:
            bandwidths = parse_bandwidths(self.detector_bandwidth.get())
            cached = getattr(self, "_detected", None)
            if cached is None or cached[0] is not self.optical or cached[1] != bandwidths:
                self._detected = (self.optical, bandwidths, [
                    (b, detected_dbm(self.optical.times_s, self.optical.output_dbm, b)) for b in bandwidths])
        except ValueError as exc:
            self._set_status(f"Head response not drawn: {exc}")
            return []
        return self._detected[2]

    def optical_text(self, step):
        optical = self.optical
        launched = float(mw_to_dbm(sum(10 ** (value / 10) for value in optical.input_dbm.values())))
        heads = self.detected_output()
        lines = [f"t = {optical.times_s[step] * 1e6:.6g} µs", "",
                 f"Port      P (dBm)   vs input (dB, {launched:.2f} dBm in)"
                 + "".join(f"  {_hz(b):>9}" for b, _ in heads)]
        for port, power in enumerate(optical.output_dbm[:, step]):
            lines.append(f"Out{port + 1:<4} {_dbm(power)}  {_dbm(power - launched)}"
                         + "".join(f"   {_dbm(d[port, step])}" for _, d in heads))
        if heads:
            lines[2] += "  (head dBm)"
        lines += ["", "MZI    heater x    φ/π", "       (mW, electrical: equiv. own-heater drive)"]
        for number, name in enumerate(optical.switch_names):
            phi = optical.phase_rad[number, step]
            lines.append(f"{name:<6} {optical.drive_mw[number, step]:9.3g} {phi / np.pi:7.3f}")
        if optical.notes:
            lines += [""] + optical.notes
        return "\n".join(lines)

    def circuit_text(self, step):
        result, circuit = self.result, self.result_circuit
        u = result.channel_voltage_v[:, step]
        lines = [f"t = {result.times_s[step] * 1e6:.6g} µs", "", "Channel        V       I (mA)"]
        for name, v, i in zip(result.channel_names, u, circuit.channel_currents(u)):
            lines.append(f"{name:<10} {v:8.4g}  {i * 1e3:9.4g}")
        lines += ["", "Heater      R (Ω)   P (mW)   T (°C)"]
        for k, name in enumerate(result.heater_names):
            lines.append(f"{name:<9} {circuit.heater_resistance[k]:8.4g} {result.heater_power_w[k, step] * 1e3:8.4g}"
                         f" {result.heater_temperature_c[k, step]:8.4g}")
        report = sorted((e for e in circuit.element_report(u) if not e["heater"]), key=lambda e: -e["power_w"])
        if report:
            lines += ["", "Resistors, top 15 by power", "(their heat is not in the thermal model)",
                      "Name           I (mA)   P (mW)"]
            for e in report[:15]:
                lines.append(f"{e['name']:<13} {e['current_a'] * 1e3:8.4g} {e['power_w'] * 1e3:8.4g}")
        if circuit.floating:
            lines += ["", "Unconnected, ignored: " + ", ".join(circuit.floating[:8])]
        return "\n".join(lines)

    def show_frame(self, value):
        result = self.result
        if result is None or self._temperature_image is None:
            return
        index = min(len(result.frame_times_s) - 1, max(0, int(round(float(value)))))
        time_us = result.frame_times_s[index] * 1e6
        frames, _, name = self._map_source()
        self._temperature_image.set_data(_map_data(self.map_scale.get(), frames[index], result.ambient_c))
        self._temperature_axis.set_title(f"{name} at {time_us:.6g} µs")
        self.frame_time_var.set(f"{time_us:.6g} µs  (frame {index + 1}/{len(result.frame_times_s)})")
        for marker in self._time_markers:
            marker.set_xdata([time_us, time_us])
        self.canvases["Temperature"].draw_idle()
        if self._electrical_text is not None and self.result_circuit is not None:
            self._electrical_text.set_text(_plain(self.circuit_text(self._step_index(index))))
            for marker in self._electrical_markers:
                marker.set_xdata([time_us, time_us])
            self.canvases["Electrical"].draw_idle()
        if self._optical_text is not None and self.optical is not None:
            self._optical_text.set_text(_plain(self.optical_text(self._step_index(index))))
            for marker in self._optical_markers:
                marker.set_xdata([time_us, time_us])
            self.canvases["Optical"].draw_idle()

    def toggle_playback(self):
        if self.result is None:
            return
        if self._animation_after is not None:
            self.stop_playback()
            return
        if int(round(self.time_var.get())) >= len(self.result.frame_times_s) - 1:
            self.time_var.set(0)
        self.play_button.configure(text="Pause")
        self._advance()

    def _advance(self):
        self._animation_after = None
        if self.result is None:
            self.stop_playback()
            return
        index = int(round(self.time_var.get())) + 1
        if index >= len(self.result.frame_times_s):
            self.stop_playback()
            return
        self.time_var.set(index)
        self.show_frame(index)
        self._animation_after = self.after(100, self._advance)

    def stop_playback(self):
        if self._animation_after is not None:
            self.after_cancel(self._animation_after)
            self._animation_after = None
        if hasattr(self, "play_button"):
            self.play_button.configure(text="Play")

    def export_results(self):
        if self.result is None:
            messagebox.showinfo("No results", "Run a transient before exporting.", parent=self)
            return
        path = filedialog.asksaveasfilename(parent=self, title="Export results", defaultextension=".npz",
                                            initialfile="electrothermal_transient.npz",
                                            filetypes=(("NumPy archive", "*.npz"), ("All files", "*.*")))
        if path:
            self.export_results_path(Path(path))

    def _optical_export(self) -> dict:
        optical = self.optical
        if optical is None:
            return {}
        inputs = np.full(optical.output_dbm.shape[0], -np.inf)
        for port, power in optical.input_dbm.items():
            inputs[port] = power
        models = {name: dataclasses.asdict(model) for name, model in self.optical_models().items()}
        heads = self.detected_output()
        head = {} if not heads else {"optical_output_detected_dbm": np.stack([d for _, d in heads]),
                                     "detector_bandwidth_hz": np.asarray([b for b, _ in heads])}
        return {**head, "optical_switch_names": np.asarray(optical.switch_names), "optical_phase_rad": optical.phase_rad,
                "optical_heater_drive_mw": optical.drive_mw, "optical_output_dbm": optical.output_dbm,
                "optical_input_dbm": inputs,
                "optical_notes": json.dumps({"models": models, "loss_db_per_mzi": self.optical_loss.get(),
                                             "notes": optical.notes,
                                             "phase": "phi = phase0 + pi x / x_pi; 0 = cross, pi = bar; x = "
                                                      "hot - cold arm rise / own steady arm gain (mW)"})}

    def export_results_path(self, path: Path):
        result, grid = self.result, self.result_grid
        handle = self.result_handle
        traces = list(result.arm_traces.values())
        empty = np.empty((0, len(result.times_s)))
        try:
            np.savez_compressed(
                path, x=grid.x, y=grid.y, times_s=result.times_s,
                heater_names=np.asarray(result.heater_names), heater_temperature_c=result.heater_temperature_c,
                heater_power_w=result.heater_power_w, heater_resistance_ohm=self.result_circuit.heater_resistance,
                channel_names=np.asarray(result.channel_names), channel_voltage_v=result.channel_voltage_v,
                frame_times_s=result.frame_times_s, temperature_c=result.frames,
                arm_probe_names=np.asarray([t.name for t in traces]),
                arm_hot_temperature_c=np.stack([t.hot_temperature_c for t in traces]) if traces else empty,
                arm_cold_temperature_c=np.stack([t.cold_temperature_c for t in traces]) if traces else empty,
                arm_differential_temperature_c=np.stack([t.differential_temperature_c for t in traces])
                if traces else empty,
                steady_matrix_k_per_w=result.steady_matrix if result.steady_matrix is not None else np.empty((0, 0)),
                handle_x=handle.x if handle is not None else np.empty(0),
                handle_y=handle.y if handle is not None else np.empty(0),
                handle_sublayer_thickness_m=handle.thickness_m if handle is not None else np.empty(0),
                handle_top_temperature_c=result.handle_frames if result.handle_frames is not None
                else np.empty((0, 0, 0)),
                arm_gain_k_per_w=json.dumps(result.arm_gain_k_per_w),
                **self._optical_export(),
                setup=self.project.to_json(),
                notes=json.dumps({
                    "heater_temperature": "Joule-power-weighted mean over each heater",
                    "arm_temperature": "mean along the full arm centre line; differential = hot - cold",
                    "temperature_targets_v": result.temperature_voltages,
                    "gds_coordinate_unit_m": grid.unit_m, "grid_step_m": grid.step_m,
                }),
            )
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc), parent=self)
            return
        self._set_status(f"Exported {path}")


def _inside(bounds, probe) -> bool:
    x0, y0, x1, y1 = bounds
    points = np.vstack((probe.hot_points, probe.cold_points))
    return bool(points[:, 0].min() >= x0 and points[:, 1].min() >= y0 and
                points[:, 0].max() <= x1 and points[:, 1].max() <= y1)


def _check_inside(bounds, solutions, probes):
    """Heaters and selected probes must lie inside the thermal boundary."""

    x0, y0, x1, y1 = bounds
    for solution in solutions:
        hx0, hy0, hx1, hy1 = solution.bounds
        if hx0 < x0 or hy0 < y0 or hx1 > x1 or hy1 > y1:
            raise ValueError(f"Heater {solution.heater.name} is not inside the thermal boundary")
    for probe in probes:
        if not _inside(bounds, probe):
            raise ValueError(f"MZI probe {probe.name} is not inside the thermal boundary; deselect it")


def _resistor_path(a: np.ndarray, b: np.ndarray, size: float):
    """A straight wire with a fixed-size zigzag resistor symbol at its middle."""

    vector = b - a
    length = float(np.hypot(*vector))
    if length == 0:
        return [a[0]], [a[1]]
    direction = vector / length
    normal = np.array((-direction[1], direction[0]))
    span = min(size, length / 2)
    t = (length - span) / 2 + np.linspace(0, span, 8)
    offsets = np.zeros_like(t)
    offsets[1:-1] = np.where(np.arange(1, len(t) - 1) % 2, 1, -1) * span * 0.2
    zig = a + np.outer(t, direction) + np.outer(offsets, normal)
    points = np.vstack((a, zig, b))
    return points[:, 0], points[:, 1]


def _ask_string(parent, title, label, initial=""):
    dialog = _FormDialog(parent, title, [(label, "value", initial)])
    parent.wait_window(dialog)
    return dialog.values["value"].strip() if dialog.values else None


class _FormDialog(tk.Toplevel):
    """Small modal form; subclasses add fields in ``build`` and validate in ``collect``."""

    def __init__(self, parent, title, fields=()):
        super().__init__(parent)
        self.title(title)
        self.configure(background=BG)
        self.resizable(False, False)
        self.transient(parent)
        self.values = None
        self.body = ttk.Frame(self, padding=12)
        self.body.pack(fill="both", expand=True)
        self.variables = {}
        self.row = 0
        for label, key, value in fields:
            self.add_entry(label, key, value)
        self.build()
        buttons = ttk.Frame(self.body)
        buttons.grid(row=99, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left")
        ttk.Button(buttons, text="Apply", style="Accent.TButton", command=self.accept).pack(side="left", padx=(6, 0))
        self.bind("<Return>", lambda _event: self.accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.update_idletasks()
        self.geometry(f"+{parent.winfo_rootx() + 120}+{parent.winfo_rooty() + 100}")
        self.grab_set()

    def add_entry(self, label, key, value, widget=None):
        label_widget = ttk.Label(self.body, text=label)
        label_widget.grid(row=self.row, column=0, sticky="w", padx=(0, 12), pady=2)
        variable = tk.StringVar(value=str(value))
        widget = widget(self.body, variable) if widget else ttk.Entry(self.body, textvariable=variable, width=26)
        widget.grid(row=self.row, column=1, sticky="ew", pady=2)
        self.variables[key] = variable
        self.row += 1
        return variable, label_widget, widget

    def add_combo(self, label, key, value, values):
        return self.add_entry(label, key, value, lambda parent, variable: ttk.Combobox(
            parent, textvariable=variable, values=list(values), state="readonly", width=24))

    def add_note(self, text):
        ttk.Label(self.body, text=text, wraplength=320).grid(row=self.row, column=0, columnspan=2,
                                                             sticky="w", pady=(0, 6))
        self.row += 1

    def build(self):
        pass

    def collect(self):
        return {key: variable.get() for key, variable in self.variables.items()}

    def accept(self):
        try:
            values = self.collect()
        except Exception as exc:
            messagebox.showerror(self.title(), str(exc), parent=self)
            return
        self.values = values
        self.destroy()


class WaveformFields:
    """Waveform controls shared by the pad and waveform dialogs."""

    def __init__(self, dialog: _FormDialog, waveform: Waveform):
        # Own key: the pad dialog's "kind" field is the pad kind (Drive / Ground / Node).
        self.kind, _, combo = dialog.add_combo("Waveform", "waveform", WAVEFORM_LABELS[waveform.kind],
                                               WAVEFORM_LABELS.values())
        self.value, self.value_label, self.value_entry = dialog.add_entry("Value", "value", f"{waveform.value:g}")
        self.high, self.high_label, self.high_entry = dialog.add_entry("High (V)", "high", f"{waveform.high:g}")
        self.period, self.period_label, self.period_entry = dialog.add_entry(
            "Period (µs)", "period", f"{waveform.period_s * 1e6:g}")
        self.duty, self.duty_label, self.duty_entry = dialog.add_entry("Duty (%)", "duty", f"{waveform.duty * 100:g}")
        self.delay, self.delay_label, self.delay_entry = dialog.add_entry(
            "Delay / step time (µs)", "delay", f"{waveform.delay_s * 1e6:g}")
        combo.bind("<<ComboboxSelected>>", lambda _event: self.update())
        self.update()

    def kind_key(self):
        return next(key for key, label in WAVEFORM_LABELS.items() if label == self.kind.get())

    def update(self):
        kind = self.kind_key()
        self.value_label.configure(text={"off": "Value (unused)", "constant": "Voltage (V)",
                                         "step": "Voltage before (V)", "square": "Low (V)",
                                         "temperature": "Target heater T (°C)"}[kind])
        self.high_label.configure(text="Voltage after (V)" if kind == "step" else "High (V)")
        for widgets, shown in (((self.value_label, self.value_entry), kind != "off"),
                               ((self.high_label, self.high_entry), kind in ("step", "square")),
                               ((self.period_label, self.period_entry), kind == "square"),
                               ((self.duty_label, self.duty_entry), kind == "square"),
                               ((self.delay_label, self.delay_entry), kind in ("step", "square"))):
            for widget in widgets:
                widget.grid() if shown else widget.grid_remove()

    def waveform(self) -> Waveform:
        values = {key: _number(variable, label) for key, variable, label in (
            ("value", self.value, "Value"), ("high", self.high, "High"), ("period", self.period, "Period"),
            ("duty", self.duty, "Duty"), ("delay", self.delay, "Delay"))}
        waveform = Waveform(self.kind_key(), values["value"], values["high"], values["period"] * 1e-6,
                            values["duty"] / 100, values["delay"] * 1e-6)
        waveform.validate("Waveform")
        return waveform


class WaveformDialog(_FormDialog):
    def __init__(self, parent, waveform: Waveform, title):
        self.initial = waveform
        self.waveform = None
        super().__init__(parent, title)

    def build(self):
        self.fields = WaveformFields(self, self.initial)

    def collect(self):
        self.waveform = self.fields.waveform()
        return {}


SWITCH_STATES = {"keep": "keep", "off": "0 V", "cross": "cross", "bar": "bar"}


class SwitchStateDialog(_FormDialog):
    """Pick cross / bar / 0 V per switch (or fill them from lightpaths) and an optional step on one switch.

    ``rows`` holds (switch, drive pad or None, calibration MziPhase or None). On Apply, ``result`` is
    (pad name -> Waveform, new optical inputs text or None, status summary).
    """

    def __init__(self, parent, rows, delay_us="100"):
        self.rows = rows
        self.delay_us = delay_us
        self.result = None
        self._filled = ""
        super().__init__(parent, "Switch states from calibration")

    def build(self):
        self.add_note("Each switch's pad is held at the voltage its calibration refined for cross or bar. "
                      "'keep' leaves the pad's waveform as it is. Lightpaths fill the switches they cross and "
                      "change as few as possible from the present choice.")
        self.routes, _, entry = self.add_entry("Lightpaths In>Out", "routes", "")
        entry.bind("<Return>", lambda _event: (self.fill_routes(), "break")[1])
        ttk.Button(self.body, text="Set the switches on these paths", command=self.fill_routes).grid(
            row=self.row, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        self.row += 1
        self.light_inputs = tk.BooleanVar(value=True)
        ttk.Checkbutton(self.body, text="Light only the path inputs (0 dBm) in section 7",
                        variable=self.light_inputs).grid(row=self.row, column=0, columnspan=2, sticky="w")
        self.row += 1
        self.route_note = ttk.Label(self.body, text="", foreground=ACCENT, wraplength=320)
        self.route_note.grid(row=self.row, column=0, columnspan=2, sticky="w")
        self.row += 1

        table = ttk.Frame(self.body)
        table.grid(row=self.row, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.row += 1
        for column, text in enumerate(("Switch", "Pad", "State", "Cross V", "Bar V")):
            ttk.Label(table, text=text, foreground=ACCENT).grid(row=0, column=column, sticky="w", padx=(0, 10))
        self.states = {}
        for index, (name, pad, model) in enumerate(self.rows, start=1):
            cross, bar = (model.cross_voltage_v, model.bar_voltage_v) if model else (None, None)
            choices = ["keep"] + (["off"] if pad else []) + [s for s, v in (("cross", cross), ("bar", bar))
                                                               if pad and v is not None]
            variable = tk.StringVar(value=SWITCH_STATES[self._initial(pad, cross, bar)])
            ttk.Label(table, text=name).grid(row=index, column=0, sticky="w", padx=(0, 10))
            ttk.Label(table, text=pad.name if pad else "no pad").grid(row=index, column=1, sticky="w", padx=(0, 10))
            ttk.Combobox(table, textvariable=variable, values=[SWITCH_STATES[c] for c in choices], width=7,
                         state="readonly" if pad else "disabled").grid(row=index, column=2, sticky="w", padx=(0, 10))
            for column, value in ((3, cross), (4, bar)):
                ttk.Label(table, text="—" if value is None else f"{value:.3g}").grid(row=index, column=column,
                                                                                     sticky="e", padx=(0, 10))
            self.states[name] = (variable, choices)
        quick = ttk.Frame(self.body)
        quick.grid(row=self.row, column=0, columnspan=2, sticky="ew", pady=(4, 6))
        self.row += 1
        for text, state in (("All cross", "cross"), ("All bar", "bar"), ("All 0 V", "off"), ("All keep", "keep")):
            ttk.Button(quick, text=text, command=lambda state=state: self.set_all(state)).pack(
                side="left", expand=True, fill="x", padx=(0, 3))

        names = [name for name, pad, _ in self.rows if pad]
        self.step_switch = self.add_combo("Step switch", "step", "none", ["none"] + names)[0]
        self.step_to = self.add_combo("Step to", "step_to", "toggle", ["toggle", "cross", "bar", "0 V"])[0]
        self.step_delay = self.add_entry("Step time (µs)", "delay", self.delay_us)[0]

    @staticmethod
    def _initial(pad, cross, bar) -> str:
        if pad is None:
            return "keep"
        waveform = pad.waveform
        if waveform.kind == "off":
            return "off"
        if waveform.kind not in ("constant", "step"):
            return "keep"
        for state, value in (("cross", cross), ("bar", bar)):
            if value is not None and abs(waveform.value - value) < 1e-9:
                return state
        return "keep"

    def state(self, name) -> str:
        label = self.states[name][0].get()
        return next(key for key, text in SWITCH_STATES.items() if text == label)

    def set_all(self, state):
        for variable, choices in self.states.values():
            if state in choices:
                variable.set(SWITCH_STATES[state])

    def fill_routes(self, raise_errors=False) -> bool:
        try:
            routes = parse_routes(self.routes.get())
            if not routes:
                raise ValueError("Write one or more lightpaths, e.g. 1>4, 3>2")
            prefer = {name: self.state(name) != "bar" for name in self.states}
            states = route_states(routes, prefer)
        except ValueError as exc:
            if raise_errors:
                raise
            messagebox.showerror("Lightpaths", str(exc), parent=self)
            return False
        missing = []
        for name, crossed in states.items():
            state = "cross" if crossed else "bar"
            variable, choices = self.states[name]
            if state in choices:
                variable.set(SWITCH_STATES[state])
            else:
                missing.append(f"{name} ({state})")
        text = "Paths use " + ", ".join(f"{n} {'cross' if c else 'bar'}" for n, c in states.items())
        if missing:
            text += ". No pad or calibrated voltage for " + ", ".join(missing) + ": set them by hand."
        self.route_note.configure(text=text)
        self._filled = self.routes.get().strip()
        return True

    def collect(self):
        routes = self.routes.get().strip()
        if routes and routes != self._filled:
            self.fill_routes(raise_errors=True)
        voltages = {}
        for name, pad, model in self.rows:
            state = self.state(name)
            if pad is not None and state != "keep":
                voltages[name] = (pad, state, model.state_voltage(state) if model else 0.0)
        waveforms = {pad.name: Waveform() if state == "off" else Waveform("constant", volts)
                     for pad, state, volts in voltages.values()}
        summary = []
        step = self.step_switch.get()
        if step and step != "none":
            if step not in voltages:
                raise ValueError(f"Choose cross, bar or 0 V for {step} before stepping it")
            pad, state, volts = voltages[step]
            target = self.step_to.get()
            target = {"0 V": "off"}.get(target, target)
            if target == "toggle":
                target = "cross" if state == "bar" else "bar"
            model = next(m for n, _, m in self.rows if n == step)
            high = model.state_voltage(target) if model else (0.0 if target == "off" else None)
            if high is None:
                raise ValueError(f"{step} has no calibrated {target} voltage")
            if target == state:
                raise ValueError(f"{step} is already {SWITCH_STATES[state]}: step it to another state")
            delay = _number(self.step_delay, "Step time") * 1e-6
            waveforms[pad.name] = Waveform("step", volts, high, delay_s=delay)
            waveforms[pad.name].validate(pad.name)
            summary.append(f"{step} steps {SWITCH_STATES[state]} → {SWITCH_STATES[target]} "
                           f"({volts:g} → {high:g} V) at {delay * 1e6:g} µs")
        inputs = None
        if routes and self.light_inputs.get():
            lit = {source for source, _ in parse_routes(routes)}
            inputs = ", ".join("0" if row in lit else "off" for row in range(6))
        held = [f"{name} {SWITCH_STATES[state]}" for name, (_, state, _) in voltages.items() if name != step]
        summary.insert(0, f"{len(held)} switches held" + (": " + ", ".join(held) if len(held) <= 6 else ""))
        self.result = (waveforms, inputs, "; ".join(summary))
        return {}


class PadDialog(_FormDialog):
    def __init__(self, parent, pad: Pad | None, position, heaters, taken):
        self.initial = pad or Pad(parent._next_name("P"), "Drive", *(position or (0.0, 0.0)))
        self.heaters, self.taken = heaters, taken
        self.pad = None
        super().__init__(parent, "Edit pad" if pad else "New pad")

    def build(self):
        pad = self.initial
        self.add_entry("Name", "name", pad.name)
        self.add_combo("Kind", "kind", pad.kind, PAD_KINDS)
        self.add_entry("x (GDS)", "x", f"{pad.x:.8g}")
        self.add_entry("y (GDS)", "y", f"{pad.y:.8g}")
        self.add_combo("Controlled heater", "heater", pad.heater, [""] + list(self.heaters))
        self.add_note("The controlled heater is only used by a temperature target. Waveforms apply to Drive pads.")
        self.fields = WaveformFields(self, pad.waveform)

    def collect(self):
        values = super().collect()
        name = values["name"].strip()
        if not name or ":" in name:
            raise ValueError("A pad needs a name without ':'")
        if name in self.taken:
            raise ValueError(f"{name!r} is already used")
        waveform = self.fields.waveform() if values["kind"] == "Drive" else Waveform()
        if waveform.kind == "temperature" and not values["heater"]:
            raise ValueError("A temperature target needs the heater it controls")
        self.pad = Pad(name, values["kind"], _number(self.variables["x"], "x"), _number(self.variables["y"], "y"),
                       waveform, values["heater"])
        return values


class HeaterDialog(_FormDialog):
    """Confirm a clicked heater: name and the two proposed contacts, all editable."""

    def __init__(self, parent, name, point_a, point_b):
        self.initial = Heater(name, tuple(point_a), tuple(point_b))
        self.heater = None
        super().__init__(parent, "New heater")

    def build(self):
        heater = self.initial
        self.add_note("Contacts A and B are marked on the layout. Edit them here, or drag them later.")
        self.add_entry("Name", "name", heater.name)
        self.add_entry("Contact A x", "ax", f"{heater.point_a[0]:.8g}")
        self.add_entry("Contact A y", "ay", f"{heater.point_a[1]:.8g}")
        self.add_entry("Contact B x", "bx", f"{heater.point_b[0]:.8g}")
        self.add_entry("Contact B y", "by", f"{heater.point_b[1]:.8g}")

    def collect(self):
        values = super().collect()
        name = values["name"].strip()
        if not name:
            raise ValueError("The heater needs a name")
        a = (_number(self.variables["ax"], "Contact A x"), _number(self.variables["ay"], "Contact A y"))
        b = (_number(self.variables["bx"], "Contact B x"), _number(self.variables["by"], "Contact B y"))
        self.heater = Heater(name, a, b)
        return values


class ResistorDialog(_FormDialog):
    def __init__(self, parent, resistor: Resistor, nodes, taken):
        self.initial, self.nodes, self.taken = resistor, nodes, taken
        self.resistor = None
        super().__init__(parent, "Resistor")

    def build(self):
        r = self.initial
        self.add_entry("Name", "name", r.name)
        self.add_combo("Node A", "a", r.node_a, self.nodes)
        self.add_combo("Node B", "b", r.node_b, self.nodes)
        self.add_entry("Resistance (Ω)", "ohm", f"{r.resistance_ohm:g}")

    def collect(self):
        values = super().collect()
        name = values["name"].strip()
        if not name or name in self.taken:
            raise ValueError("The resistor needs a unique name")
        if not values["a"] or not values["b"] or values["a"] == values["b"]:
            raise ValueError("Choose two different nodes")
        ohm = _number(self.variables["ohm"], "Resistance")
        if ohm <= 0:
            raise ValueError("Resistance must be positive")
        self.resistor = Resistor(name, values["a"], values["b"], ohm)
        return values


class LayerDialog(_FormDialog):
    def __init__(self, parent, key, setting: LayerSetting, background=False, title=None):
        self.key, self.initial, self.is_background = key, setting, background
        self.setting = None
        super().__init__(parent, title or ("Background film" if background else f"Layer {key[0]}/{key[1]}"))

    def build(self):
        setting = self.initial
        if not self.is_background:
            _, _, combo = self.add_combo("Role", "role", setting.role, ROLES)
            self.help = ttk.Label(self.body, text=ROLE_HELP[setting.role], wraplength=320)
            self.help.grid(row=self.row, column=0, columnspan=2, sticky="w", pady=(0, 6))
            self.row += 1
            combo.bind("<<ComboboxSelected>>", lambda _event: self._role_changed())
        material = setting.material or MATERIAL_PRESETS[DEFAULT_ROLE_MATERIAL["Heater"]]
        _, _, preset = self.add_combo("Preset", "preset", "", list(MATERIAL_PRESETS))
        preset.bind("<<ComboboxSelected>>",
                    lambda _event: self._apply(MATERIAL_PRESETS[self.variables["preset"].get()]))
        self.add_entry("Material name", "name", material.name)
        self.add_entry("Electrical conductivity (S/m)", "sigma", f"{material.electrical_conductivity:.6g}")
        self.add_entry("or sheet resistance (Ω/sq)", "rs", "")
        self.add_entry("Thermal conductivity (W/m K)", "k", f"{material.thermal_conductivity:g}")
        self.add_entry("Density (kg/m³)", "rho", f"{material.density:g}")
        self.add_entry("Heat capacity (J/kg K)", "cp", f"{material.heat_capacity:g}")
        self.add_entry("Thickness (µm)", "t", f"{material.thickness_um:g}")
        self.add_note("A sheet resistance, when given, sets the conductivity from the thickness. "
                      "Only Heater layers use the electrical conductivity.")

    def _role_changed(self):
        role = self.variables["role"].get()
        self.help.configure(text=ROLE_HELP[role])
        if role != "Ignore" and self.initial.role != role:
            self._apply(default_setting(role).material)

    def _apply(self, material: Material):
        for key, value in (("name", material.name), ("sigma", f"{material.electrical_conductivity:.6g}"),
                           ("k", f"{material.thermal_conductivity:g}"), ("rho", f"{material.density:g}"),
                           ("cp", f"{material.heat_capacity:g}"), ("t", f"{material.thickness_um:g}"), ("rs", "")):
            self.variables[key].set(value)

    def collect(self):
        values = super().collect()
        role = "Passive" if self.is_background else values["role"]
        if role == "Ignore":
            self.setting = LayerSetting("Ignore", None)
            return values
        material = Material(values["name"].strip() or "Custom", _number(self.variables["sigma"], "Conductivity"),
                            _number(self.variables["k"], "Thermal conductivity"),
                            _number(self.variables["rho"], "Density"), _number(self.variables["cp"], "Heat capacity"),
                            _number(self.variables["t"], "Thickness"))
        if values["rs"].strip():
            material = material.with_sheet_resistance(_number(self.variables["rs"], "Sheet resistance"))
        setting = LayerSetting(role, material)
        setting.validate(self.key or (0, 0))
        self.setting = setting
        return values


def main():
    ThermalSimulatorApp().mainloop()


if __name__ == "__main__":
    main()
