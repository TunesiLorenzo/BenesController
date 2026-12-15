"""Tkinter front end for the standalone 2D electro-thermal simulator."""

from __future__ import annotations

import json
import threading
import tkinter as tk
import warnings
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import numpy as np

from benes.gui.theme import ACCENT, BG, PANEL, TEXT, apply_theme
from benes.gui.widgets import VerticalScrolledFrame
from benes.thermal.model import (
    MATERIAL_PRESETS,
    ArmProbe,
    CircuitResistor,
    GridModel,
    LayoutGeometry,
    Material,
    SimulationResult,
    build_grid,
    build_heater_grid,
    calculate_arm_traces,
    electrical_from_lumped,
    load_gds,
    simulate_pulse,
    solve_lumped_circuit,
    solve_electrical,
)


# Notebook tabs that are not yet mapped have a 1x1 px canvas; constrained layout
# then warns harmlessly until the tab is shown at its real size.
warnings.filterwarnings("ignore", message="constrained_layout not applied because axes sizes collapsed")

class ThermalSimulatorApp(tk.Tk):
    """Independent desktop application; it does not initialise controller hardware."""

    def __init__(self):
        super().__init__()
        self.title("GDS 2D electro-thermal simulator")
        self.geometry("1280x800")
        self.minsize(940, 620)
        self.configure(background=BG)
        apply_theme(self)
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        self.layout: LayoutGeometry | None = None
        self.gds_path: Path | None = None
        self.cell_names: tuple[str, ...] = ()
        self.assignments: dict[tuple[int, int], Material | None] = {}
        self.background = MATERIAL_PRESETS["Silicon dioxide"]
        self.heater_material = MATERIAL_PRESETS["Titanium nitride"]
        self.external_resistors = [
            CircuitResistor("input lead", "VIN", "H+", 1.0),
            CircuitResistor("return lead", "H-", "GND", 1.0),
        ]
        self.heater_polygon = None
        self.arm_probes: dict[str, ArmProbe] = {}
        self.grid: GridModel | None = None
        self.source_polygon = None
        self.ground_polygon = None
        self.source_point = None
        self.ground_point = None
        self.result: SimulationResult | None = None
        self.last_settings = {}
        self.pick_mode: str | None = None
        self._running = False
        self._temperature_image = None
        self._animation_after = None

        self._build_menu()
        self._build_ui()
        self._build_plots()
        self._set_status("Load a GDS file to begin")

    def _build_menu(self):
        menu = tk.Menu(self)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Load GDS...", command=self.load_dialog)
        file_menu.add_command(label="Export results...", command=self.export_results)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.destroy)
        menu.add_cascade(label="File", menu=file_menu)
        self.configure(menu=menu)

    def _build_ui(self):
        body = ttk.Panedwindow(self, orient="horizontal")
        body.pack(fill="both", expand=True)
        scroller = VerticalScrolledFrame(body)
        scroller.configure(width=355)
        body.add(scroller, weight=0)
        controls = scroller.content
        controls.configure(padding=10)
        self.views = ttk.Notebook(body)
        body.add(self.views, weight=1)

        layout_box = ttk.LabelFrame(controls, text="1. GDS layout", padding=8)
        layout_box.pack(fill="x", pady=(0, 8))
        ttk.Button(layout_box, text="Load GDS...", command=self.load_dialog).pack(fill="x")
        ttk.Label(layout_box, text="Top cell").pack(anchor="w", pady=(8, 2))
        self.cell_var = tk.StringVar()
        self.cell_combo = ttk.Combobox(layout_box, textvariable=self.cell_var, state="readonly")
        self.cell_combo.pack(fill="x")
        self.cell_combo.bind("<<ComboboxSelected>>", lambda _event: self.change_cell())
        self.file_label = ttk.Label(layout_box, text="No file", wraplength=310)
        self.file_label.pack(anchor="w", pady=(7, 0))

        model_box = ttk.LabelFrame(controls, text="2. Electrical model", padding=8)
        model_box.pack(fill="x", pady=(0, 8))
        self.electrical_mode = tk.StringVar(value="Lumped resistor network")
        self.electrical_mode_combo = ttk.Combobox(
            model_box, textvariable=self.electrical_mode, state="readonly",
            values=("Lumped resistor network", "Distributed GDS sheet"),
        )
        self.electrical_mode_combo.pack(fill="x")
        self.electrical_mode_combo.bind("<<ComboboxSelected>>", lambda _event: self.draw_layout())
        ttk.Label(
            model_box,
            text="Lumped mode solves named terminal resistors and meshes only the heater rectangle.",
            wraplength=310,
        ).pack(anchor="w", pady=(5, 0))

        lumped_box = ttk.LabelFrame(controls, text="3a. Lumped network and heater", padding=8)
        lumped_box.pack(fill="x", pady=(0, 8))
        ttk.Button(lumped_box, text="Pick heater polygon from GDS", command=self.start_heater_pick).pack(fill="x")
        self.heater_x = self._entry_row(lumped_box, "Heater centre x (GDS)", "")
        self.heater_y = self._entry_row(lumped_box, "Heater centre y (GDS)", "")
        self.heater_length = self._entry_row(lumped_box, "Heater length x (GDS)", "")
        self.heater_width = self._entry_row(lumped_box, "Heater width y (GDS)", "")
        heater_buttons = ttk.Frame(lumped_box)
        heater_buttons.pack(fill="x", pady=(5, 5))
        self.heater_material_button = ttk.Button(
            heater_buttons, text="Heater material: Titanium nitride", command=self.edit_heater_material)
        self.heater_material_button.pack(side="left", expand=True, fill="x")
        ttk.Button(heater_buttons, text="Estimate R", command=self.estimate_heater_resistance).pack(
            side="left", padx=(6, 0))

        self.source_node = self._entry_row(lumped_box, "Voltage terminal", "VIN")
        self.ground_node = self._entry_row(lumped_box, "Ground terminal", "GND")
        self.heater_name = self._entry_row(lumped_box, "Heater element name", "heater")
        self.heater_node_a = self._entry_row(lumped_box, "Heater terminal A", "H+")
        self.heater_node_b = self._entry_row(lumped_box, "Heater terminal B", "H-")
        self.heater_resistance = self._entry_row(lumped_box, "Heater resistance (ohm)", "100")
        ttk.Label(lumped_box, text="External lumped resistors").pack(anchor="w", pady=(6, 2))
        self.resistor_tree = ttk.Treeview(
            lumped_box, columns=("a", "b", "ohm"), show="tree headings", height=4, selectmode="browse")
        self.resistor_tree.heading("#0", text="Name")
        self.resistor_tree.heading("a", text="Terminal A")
        self.resistor_tree.heading("b", text="Terminal B")
        self.resistor_tree.heading("ohm", text="Ohm")
        self.resistor_tree.column("#0", width=90)
        self.resistor_tree.column("a", width=65)
        self.resistor_tree.column("b", width=65)
        self.resistor_tree.column("ohm", width=55)
        self.resistor_tree.pack(fill="x")
        self.resistor_tree.bind("<Double-1>", lambda _event: self.edit_resistor())
        resistor_buttons = ttk.Frame(lumped_box)
        resistor_buttons.pack(fill="x", pady=(5, 0))
        ttk.Button(resistor_buttons, text="Add", command=self.add_resistor).pack(side="left", expand=True, fill="x")
        ttk.Button(resistor_buttons, text="Edit", command=self.edit_resistor).pack(
            side="left", expand=True, fill="x", padx=4)
        ttk.Button(resistor_buttons, text="Remove", command=self.remove_resistor).pack(
            side="left", expand=True, fill="x")
        self.refresh_resistors()

        material_box = ttk.LabelFrame(controls, text="3b. Distributed-sheet layer materials", padding=8)
        material_box.pack(fill="x", pady=(0, 8))
        self.layer_tree = ttk.Treeview(material_box, columns=("material", "sigma", "thickness"),
                                       show="tree headings", height=7, selectmode="browse")
        self.layer_tree.heading("#0", text="Layer/datatype")
        self.layer_tree.heading("material", text="Material")
        self.layer_tree.heading("sigma", text="sigma (S/m)")
        self.layer_tree.heading("thickness", text="t (um)")
        self.layer_tree.column("#0", width=95, stretch=False)
        self.layer_tree.column("material", width=100)
        self.layer_tree.column("sigma", width=78, stretch=False)
        self.layer_tree.column("thickness", width=55, stretch=False)
        self.layer_tree.pack(fill="x")
        self.layer_tree.bind("<Double-1>", lambda _event: self.edit_material())
        buttons = ttk.Frame(material_box)
        buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(buttons, text="Edit selected...", command=self.edit_material).pack(
            side="left", expand=True, fill="x")
        ttk.Button(buttons, text="Disable", command=self.disable_material).pack(side="left", padx=(6, 0))
        self.background_button = ttk.Button(material_box, text="Background: Silicon dioxide",
                                            command=self.edit_background)
        self.background_button.pack(fill="x", pady=(6, 0))

        grid_box = ttk.LabelFrame(controls, text="4. Mesh and distributed-sheet contacts", padding=8)
        grid_box.pack(fill="x", pady=(0, 8))
        self.grid_um = self._entry_row(grid_box, "Grid size (um)", "2.0")
        self.margin_um = self._entry_row(grid_box, "Margin (um)", "10.0")
        self.contact_um = self._entry_row(grid_box, "Contact diameter (um)", "20.0")
        ttk.Label(grid_box, text="Select a button, then click the contact position in Layout.", wraplength=305).pack(
            anchor="w", pady=(5, 5))
        pad_buttons = ttk.Frame(grid_box)
        pad_buttons.pack(fill="x")
        ttk.Button(pad_buttons, text="Pick driven pad", command=lambda: self.start_pick("source")).pack(
            side="left", expand=True, fill="x")
        ttk.Button(pad_buttons, text="Pick ground pad", command=lambda: self.start_pick("ground")).pack(
            side="left", expand=True, fill="x", padx=(6, 0))
        self.source_label = ttk.Label(grid_box, text="Driven: not selected")
        self.source_label.pack(anchor="w", pady=(6, 0))
        self.ground_label = ttk.Label(grid_box, text="Ground: not selected")
        self.ground_label.pack(anchor="w")

        pulse_box = ttk.LabelFrame(controls, text="5. Voltage pulse and thermal boundary", padding=8)
        pulse_box.pack(fill="x", pady=(0, 8))
        self.voltage = self._entry_row(pulse_box, "Pulse voltage (V)", "1.0")
        self.pulse_us = self._entry_row(pulse_box, "Pulse duration (us)", "100")
        self.total_us = self._entry_row(pulse_box, "Total time (us)", "500")
        self.step_us = self._entry_row(pulse_box, "Time step (us)", "2")
        self.ambient_c = self._entry_row(pulse_box, "Ambient (C)", "20")
        self.substrate_h = self._entry_row(pulse_box, "Substrate h (W/m2 K)", "100000")

        probe_box = ttk.LabelFrame(controls, text="6. MZI arm temperature probes", padding=8)
        probe_box.pack(fill="x", pady=(0, 8))
        ttk.Label(
            probe_box,
            text="Select one or more MZIs. Traces are full-arm spatial means; ΔT = hot - cold.",
            wraplength=310,
        ).pack(anchor="w", pady=(0, 5))
        self.probe_tree = ttk.Treeview(
            probe_box, columns=("hot", "cold"), show="tree headings", height=6, selectmode="extended")
        self.probe_tree.heading("#0", text="MZI")
        self.probe_tree.heading("hot", text="Hot samples")
        self.probe_tree.heading("cold", text="Cold samples")
        self.probe_tree.column("#0", width=90)
        self.probe_tree.column("hot", width=85)
        self.probe_tree.column("cold", width=85)
        self.probe_tree.pack(fill="x")
        self.probe_tree.bind("<<TreeviewSelect>>", lambda _event: self.draw_layout())
        probe_buttons = ttk.Frame(probe_box)
        probe_buttons.pack(fill="x", pady=(5, 0))
        ttk.Button(probe_buttons, text="Select all", command=self.select_all_probes).pack(
            side="left", expand=True, fill="x")
        ttk.Button(probe_buttons, text="Clear", command=self.clear_probes).pack(
            side="left", expand=True, fill="x", padx=(5, 0))
        self.load_benes_arm_probes()

        self.run_button = ttk.Button(controls, text="Run electro-thermal simulation", style="Accent.TButton",
                                     command=self.run_simulation)
        self.run_button.pack(fill="x", pady=(0, 8))
        self.progress = ttk.Progressbar(controls, style="Activity.Horizontal.TProgressbar", maximum=100)
        self.progress.pack(fill="x")

        status = ttk.Frame(self, padding=(10, 5))
        status.pack(fill="x", side="bottom")
        self.status_var = tk.StringVar()
        ttk.Label(status, textvariable=self.status_var).pack(side="left", fill="x", expand=True)
        self.summary_var = tk.StringVar()
        ttk.Label(status, textvariable=self.summary_var, foreground=ACCENT).pack(side="right")

    @staticmethod
    def _entry_row(parent, label: str, initial: str) -> tk.StringVar:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=label).pack(side="left")
        variable = tk.StringVar(value=initial)
        ttk.Entry(row, textvariable=variable, width=13).pack(side="right")
        return variable

    def _build_plots(self):
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
            from matplotlib.figure import Figure
        except ImportError as exc:
            messagebox.showerror("Missing dependency", "The simulator needs matplotlib.\n\n"
                                 "python -m pip install matplotlib", parent=self)
            raise RuntimeError("matplotlib is required") from exc

        self.plot_pages = {}
        self.figures = {}
        self.canvases = {}
        for name in ("Layout", "Electrical", "Temperature"):
            page = ttk.Frame(self.views)
            self.views.add(page, text=name)
            figure = Figure(figsize=(7, 5), dpi=100, facecolor=BG, layout="constrained")
            canvas = FigureCanvasTkAgg(figure, master=page)
            toolbar = NavigationToolbar2Tk(canvas, page, pack_toolbar=False)
            toolbar.pack(fill="x", side="bottom")
            canvas.get_tk_widget().pack(fill="both", expand=True)
            self.plot_pages[name] = page
            self.figures[name] = figure
            self.canvases[name] = canvas
        self.canvases["Layout"].mpl_connect("button_press_event", self.on_layout_click)
        self.time_var = tk.DoubleVar(value=0)
        timeline = ttk.Frame(self.plot_pages["Temperature"], padding=(8, 4))
        timeline.pack(fill="x", side="bottom")
        self.play_button = ttk.Button(timeline, text="Play", command=self.toggle_temperature_playback)
        self.play_button.pack(side="left")
        self.time_scale = ttk.Scale(
            timeline, variable=self.time_var, from_=0, to=0, command=self.show_temperature_frame)
        self.time_scale.pack(fill="x", side="left", expand=True, padx=8)
        self.frame_time_var = tk.StringVar(value="0 us")
        ttk.Label(timeline, textvariable=self.frame_time_var, width=13, anchor="e").pack(side="right")
        self._blank_plot("Layout", "Load a GDS file")
        self._blank_plot("Electrical", "Run a simulation")
        self._blank_plot("Temperature", "Run a simulation")

    def _blank_plot(self, name: str, text: str):
        figure = self.figures[name]
        figure.clear()
        axis = figure.add_subplot(111)
        axis.set_facecolor(PANEL)
        axis.text(0.5, 0.5, text, color=TEXT, ha="center", va="center", transform=axis.transAxes)
        axis.set_axis_off()
        self.canvases[name].draw_idle()

    def _set_status(self, text: str):
        self.status_var.set(text)
        self.update_idletasks()

    def load_dialog(self):
        path = filedialog.askopenfilename(parent=self, title="Load GDS layout",
                                          filetypes=(("GDSII layout", "*.gds *.gdsii"), ("All files", "*.*")))
        if path:
            self.load_path(Path(path))

    def load_path(self, path: Path, cell_name: str | None = None):
        try:
            layout, names = load_gds(path, cell_name)
        except Exception as exc:
            messagebox.showerror("Cannot load GDS", str(exc), parent=self)
            return
        self.layout, self.gds_path, self.cell_names = layout, path, names
        self.cell_combo.configure(values=names)
        self.cell_var.set(layout.cell_name)
        self.file_label.configure(text=str(path))
        old = self.assignments
        self.assignments = {layer.key: old.get(layer.key) for layer in layout.layers}
        self.grid = None
        self.source_polygon = self.ground_polygon = None
        self.source_point = self.ground_point = None
        self.heater_polygon = None
        for variable in (self.heater_x, self.heater_y, self.heater_length, self.heater_width):
            variable.set("")
        self.source_label.configure(text="Driven: not selected")
        self.ground_label.configure(text="Ground: not selected")
        self.result = None
        self.refresh_layers()
        self.draw_layout()
        self._set_status(f"Loaded {path.name}: {layout.cell_name}, {len(layout.layers)} layers")

    def change_cell(self):
        if self.gds_path is not None and self.cell_var.get():
            self.load_path(self.gds_path, self.cell_var.get())

    def refresh_layers(self):
        self.layer_tree.delete(*self.layer_tree.get_children())
        if self.layout is None:
            return
        for layer in self.layout.layers:
            material = self.assignments.get(layer.key)
            values = ("disabled", "-", "-") if material is None else (
                material.name, f"{material.electrical_conductivity:.3g}", f"{material.thickness_um:g}")
            self.layer_tree.insert("", "end", iid=f"{layer.key[0]}/{layer.key[1]}",
                                   text=f"{layer.key[0]}/{layer.key[1]}", values=values)

    def load_benes_arm_probes(self):
        """Load the twelve arm centre lines mapped from the project's Beneš GDS."""

        from benes.core.chip_geometry import MZIS

        self.arm_probes = {
            mzi.name: ArmProbe(mzi.name, mzi.arm_path("hot"), mzi.arm_path("cold")) for mzi in MZIS
        }
        self.probe_tree.delete(*self.probe_tree.get_children())
        for name, probe in self.arm_probes.items():
            self.probe_tree.insert(
                "", "end", iid=name, text=name,
                values=(len(probe.hot_points), len(probe.cold_points)),
            )

    def selected_arm_probes(self) -> tuple[ArmProbe, ...]:
        return tuple(self.arm_probes[name] for name in self.probe_tree.selection())

    def select_all_probes(self):
        self.probe_tree.selection_set(self.probe_tree.get_children())
        self.draw_layout()

    def clear_probes(self):
        self.probe_tree.selection_remove(self.probe_tree.selection())
        self.draw_layout()

    def _selected_layer(self):
        selection = self.layer_tree.selection()
        if not selection:
            messagebox.showinfo("Select a layer", "Select a layer in the table first.", parent=self)
            return None
        layer, datatype = selection[0].split("/")
        return int(layer), int(datatype)

    def edit_material(self):
        key = self._selected_layer()
        if key is None:
            return
        initial = self.assignments.get(key) or MATERIAL_PRESETS["Titanium nitride"]
        dialog = MaterialDialog(self, initial, allow_disable=True, title=f"Material for layer {key[0]}/{key[1]}")
        self.wait_window(dialog)
        if dialog.accepted:
            self.assignments[key] = dialog.material
            self._invalidate_grid()
            self.refresh_layers()
            self.draw_layout()

    def disable_material(self):
        key = self._selected_layer()
        if key is not None:
            self.assignments[key] = None
            self._invalidate_grid()
            self.refresh_layers()
            self.draw_layout()

    def edit_background(self):
        dialog = MaterialDialog(self, self.background, allow_disable=False, title="Background material")
        self.wait_window(dialog)
        if dialog.accepted and dialog.material is not None:
            self.background = dialog.material
            self.background_button.configure(text=f"Background: {self.background.name}")
            self._invalidate_grid()

    def edit_heater_material(self):
        dialog = MaterialDialog(self, self.heater_material, allow_disable=False, title="Heater material")
        self.wait_window(dialog)
        if dialog.accepted and dialog.material is not None:
            self.heater_material = dialog.material
            self.heater_material_button.configure(text=f"Heater material: {self.heater_material.name}")
            self._invalidate_grid()

    def refresh_resistors(self):
        self.resistor_tree.delete(*self.resistor_tree.get_children())
        for index, resistor in enumerate(self.external_resistors):
            self.resistor_tree.insert(
                "", "end", iid=str(index), text=resistor.name,
                values=(resistor.node_a, resistor.node_b, f"{resistor.resistance_ohm:g}"),
            )

    def add_resistor(self):
        dialog = ResistorDialog(self, title="Add resistor")
        self.wait_window(dialog)
        if dialog.accepted:
            self.external_resistors.append(dialog.resistor)
            self.refresh_resistors()

    def edit_resistor(self):
        selection = self.resistor_tree.selection()
        if not selection:
            messagebox.showinfo("Select a resistor", "Select an external resistor first.", parent=self)
            return
        index = int(selection[0])
        dialog = ResistorDialog(self, self.external_resistors[index], title="Edit resistor")
        self.wait_window(dialog)
        if dialog.accepted:
            self.external_resistors[index] = dialog.resistor
            self.refresh_resistors()

    def remove_resistor(self):
        selection = self.resistor_tree.selection()
        if selection:
            del self.external_resistors[int(selection[0])]
            self.refresh_resistors()

    def estimate_heater_resistance(self):
        try:
            x0, _y0, x1, _y1 = self._heater_rectangle()
            width = float(self.heater_width.get()) * self.layout.unit_m
            length = (x1 - x0) * self.layout.unit_m
            material = self.heater_material
            if material.electrical_conductivity <= 0:
                raise ValueError("The heater material has zero electrical conductivity")
            resistance = length / (
                material.electrical_conductivity * material.thickness_um * 1e-6 * width)
        except Exception as exc:
            messagebox.showerror("Cannot estimate resistance", str(exc), parent=self)
            return
        self.heater_resistance.set(f"{resistance:.8g}")
        self._set_status(f"Estimated rectangular heater resistance: {resistance:.6g} ohm")

    def _invalidate_grid(self):
        self.grid = None
        self.result = None

    def draw_layout(self):
        if self.layout is None:
            return
        from matplotlib.patches import Polygon

        figure = self.figures["Layout"]
        figure.clear()
        axis = figure.add_subplot(111)
        axis.set_facecolor(PANEL)
        cmap = __import__("matplotlib").colormaps["tab20"]
        keys = [layer.key for layer in self.layout.layers]
        for number, layer in enumerate(self.layout.layers):
            enabled = (self.electrical_mode.get() == "Lumped resistor network" or
                       self.assignments.get(layer.key) is not None)
            color = cmap(number % 20)
            for index, points in enumerate(layer.polygons):
                selected = (layer.key, index) in (
                    self.source_polygon, self.ground_polygon, self.heater_polygon)
                if (layer.key, index) == self.heater_polygon:
                    edge, width = ACCENT, 2.8
                elif (layer.key, index) == self.source_polygon:
                    edge, width = "#ff5b5b", 2.5
                elif (layer.key, index) == self.ground_polygon:
                    edge, width = "#55aaff", 2.5
                else:
                    edge, width = color, 0.7
                axis.add_patch(Polygon(points, closed=True, facecolor=color,
                                       alpha=0.55 if enabled else 0.08, edgecolor=edge, linewidth=width,
                                       zorder=3 if selected else 1))
        x0, y0, x1, y1 = self.layout.bounds
        padx, pady = max((x1 - x0) * 0.03, 1e-9), max((y1 - y0) * 0.03, 1e-9)
        axis.set_xlim(x0 - padx, x1 + padx)
        axis.set_ylim(y0 - pady, y1 + pady)
        axis.set_aspect("equal", adjustable="box")
        axis.set_title(f"{self.layout.cell_name} — pick a heater or distributed contact", color=TEXT)
        axis.set_xlabel("GDS x coordinate", color=TEXT)
        axis.set_ylabel("GDS y coordinate", color=TEXT)
        axis.tick_params(colors=TEXT)
        for spine in axis.spines.values():
            spine.set_color(TEXT)
        if keys:
            labels = [f"{key[0]}/{key[1]}" for key in keys]
            axis.text(0.01, 0.01, "Layers: " + ", ".join(labels), transform=axis.transAxes,
                      color=TEXT, fontsize=8, va="bottom")
        if self.source_point is not None:
            axis.scatter(*self.source_point, s=90, facecolors="none", edgecolors="#ff5b5b",
                         linewidths=2.2, label="driven contact", zorder=5)
        if self.ground_point is not None:
            axis.scatter(*self.ground_point, s=90, facecolors="none", edgecolors="#55aaff",
                         linewidths=2.2, label="ground contact", zorder=5)
        for probe in self.selected_arm_probes():
            axis.plot(probe.hot_points[:, 0], probe.hot_points[:, 1], color="#ff6b6b",
                      linewidth=1.5, alpha=0.9, zorder=4)
            axis.plot(probe.cold_points[:, 0], probe.cold_points[:, 1], color="#4dabf7",
                      linewidth=1.5, alpha=0.9, zorder=4)
            middle = probe.hot_points[len(probe.hot_points) // 2]
            axis.text(middle[0], middle[1], probe.name, color=TEXT, fontsize=8, zorder=7)
        if self.source_point is not None or self.ground_point is not None:
            axis.legend(loc="upper right")
        try:
            hx0, hy0, hx1, hy1 = self._heater_rectangle()
        except (ValueError, AttributeError):
            pass
        else:
            from matplotlib.patches import Rectangle
            axis.add_patch(Rectangle(
                (hx0, hy0), hx1 - hx0, hy1 - hy0, fill=False,
                edgecolor=ACCENT, linewidth=2.2, linestyle="--", zorder=6,
            ))
        self.canvases["Layout"].draw_idle()

    def start_pick(self, mode: str):
        if self.layout is None:
            messagebox.showinfo("Load a layout", "Load a GDS file first.", parent=self)
            return
        conductive = [key for key, material in self.assignments.items()
                      if material is not None and material.electrical_conductivity > 1e-12]
        if not conductive:
            messagebox.showinfo(
                "Define a conductor", "Assign an electrically conductive material to at least one layer.", parent=self)
            return
        self.pick_mode = mode
        self.views.select(self.plot_pages["Layout"])
        self._set_status(f"Click the {'driven' if mode == 'source' else 'ground'} pad polygon")

    def start_heater_pick(self):
        if self.layout is None:
            messagebox.showinfo("Load a layout", "Load a GDS file first.", parent=self)
            return
        self.pick_mode = "heater"
        self.views.select(self.plot_pages["Layout"])
        self._set_status("Click the GDS polygon to approximate as a rectangular heater")

    def on_layout_click(self, event):
        if self.pick_mode is None or event.xdata is None or event.ydata is None or self.layout is None:
            return
        candidates = []
        for layer in self.layout.layers:
            material = self.assignments.get(layer.key)
            if self.pick_mode != "heater" and (
                    material is None or material.electrical_conductivity <= 1e-12):
                continue
            for index, points in enumerate(layer.polygons):
                if _point_in_polygon(event.xdata, event.ydata, points):
                    area = abs(np.dot(points[:, 0], np.roll(points[:, 1], 1)) -
                               np.dot(points[:, 1], np.roll(points[:, 0], 1))) / 2
                    candidates.append((area, (layer.key, index)))
        if not candidates:
            message = "No GDS polygon at that point" if self.pick_mode == "heater" else (
                "No enabled conductive polygon at that point")
            self._set_status(message)
            return
        key = min(candidates)[1]
        selected_mode = self.pick_mode
        if self.pick_mode == "heater":
            self.heater_polygon = key
            points = self.layout.layer(key[0]).polygons[key[1]]
            x0, y0 = points.min(axis=0)
            x1, y1 = points.max(axis=0)
            self.heater_x.set(f"{(x0 + x1) / 2:.9g}")
            self.heater_y.set(f"{(y0 + y1) / 2:.9g}")
            self.heater_length.set(f"{x1 - x0:.9g}")
            self.heater_width.set(f"{y1 - y0:.9g}")
        elif self.pick_mode == "source":
            self.source_polygon = key
            self.source_point = (event.xdata, event.ydata)
            self.source_label.configure(
                text=f"Driven: {event.xdata:.4g}, {event.ydata:.4g} on layer {key[0][0]}/{key[0][1]}")
        else:
            self.ground_polygon = key
            self.ground_point = (event.xdata, event.ydata)
            self.ground_label.configure(
                text=f"Ground: {event.xdata:.4g}, {event.ydata:.4g} on layer {key[0][0]}/{key[0][1]}")
        self.pick_mode = None
        self.draw_layout()
        self._set_status("Heater rectangle selected" if selected_mode == "heater" else "Contact selected")

    def _heater_rectangle(self):
        if self.layout is None:
            raise ValueError("Load a GDS layout first")
        try:
            x = float(self.heater_x.get())
            y = float(self.heater_y.get())
            length = float(self.heater_length.get())
            width = float(self.heater_width.get())
        except ValueError as exc:
            raise ValueError("Enter the heater centre, length and width or pick a GDS polygon") from exc
        if not all(np.isfinite((x, y, length, width))) or length <= 0 or width <= 0:
            raise ValueError("Heater length and width must be positive")
        return x - length / 2, y - width / 2, x + length / 2, y + width / 2

    def _settings(self):
        def number(variable, label):
            try:
                return float(variable.get())
            except ValueError as exc:
                raise ValueError(f"{label} must be a number") from exc

        return {
            "electrical_mode": self.electrical_mode.get(),
            "grid_um": number(self.grid_um, "Grid size"),
            "margin_um": number(self.margin_um, "Margin"),
            "contact_um": number(self.contact_um, "Contact diameter"),
            "voltage_v": number(self.voltage, "Pulse voltage"),
            "pulse_s": number(self.pulse_us, "Pulse duration") * 1e-6,
            "total_s": number(self.total_us, "Total time") * 1e-6,
            "step_s": number(self.step_us, "Time step") * 1e-6,
            "ambient_c": number(self.ambient_c, "Ambient"),
            "substrate_h": number(self.substrate_h, "Substrate h"),
        }

    def run_simulation(self):
        if self._running:
            return
        if self.layout is None:
            messagebox.showinfo("Load a layout", "Load a GDS file first.", parent=self)
            return
        lumped = self.electrical_mode.get() == "Lumped resistor network"
        if not lumped and (self.source_point is None or self.ground_point is None):
            messagebox.showinfo(
                "Select pads", "Select both a driven pad and a ground pad in the Layout view.", parent=self)
            return
        try:
            settings = self._settings()
            probes = self.selected_arm_probes()
            if lumped:
                heater = CircuitResistor(
                    self.heater_name.get().strip(), self.heater_node_a.get().strip(),
                    self.heater_node_b.get().strip(), float(self.heater_resistance.get()),
                )
                circuit = solve_lumped_circuit(
                    (*self.external_resistors, heater), self.source_node.get(), self.ground_node.get(),
                    settings["voltage_v"],
                )
                grid, heater_mask = build_heater_grid(
                    self._heater_rectangle(), self.layout.unit_m, self.heater_material, self.background,
                    settings["grid_um"], settings["margin_um"],
                    include_points=tuple(
                        points for probe in probes for points in (probe.hot_points, probe.cold_points)),
                )
                electrical = electrical_from_lumped(grid, heater_mask, circuit, heater.name)
                source = ground = None
                settings["heater_rectangle"] = list(self._heater_rectangle())
                settings["lumped_resistors"] = [vars(resistor) for resistor in (*self.external_resistors, heater)]
            else:
                grid = build_grid(self.layout, self.assignments, settings["grid_um"], self.background,
                                  settings["margin_um"])
                source = grid.contact_mask(*self.source_point, settings["contact_um"])
                ground = grid.contact_mask(*self.ground_point, settings["contact_um"])
                electrical = None
                xmin, xmax, ymin, ymax = grid.extent
                for probe in probes:
                    points = np.vstack((probe.hot_points, probe.cold_points))
                    if (points[:, 0].min() < xmin or points[:, 0].max() > xmax or
                            points[:, 1].min() < ymin or points[:, 1].max() > ymax):
                        raise ValueError(
                            f"MZI probe {probe.name} lies outside the GDS thermal domain; "
                            "deselect it or increase the margin")
        except Exception as exc:
            messagebox.showerror("Invalid model", str(exc), parent=self)
            return
        self.grid = grid
        self.last_settings = dict(settings)
        self._running = True
        self.run_button.configure(state="disabled")
        self.progress.configure(value=0)
        if lumped:
            self._set_status(
                f"Circuit solved instantly; integrating {grid.shape[1]} x {grid.shape[0]} heater mesh...")
        else:
            self._set_status(f"Solving {grid.shape[1]} x {grid.shape[0]} electrical mesh...")

        def progress(done, total):
            self.after(0, lambda: self.progress.configure(value=100 * done / total))

        def worker():
            try:
                solved_electrical = electrical or solve_electrical(
                    grid, source, ground, settings["voltage_v"])
                self.after(0, lambda: self._set_status(
                    f"Electrical solution: {solved_electrical.resistance_ohm:.4g} ohm; "
                    "integrating temperature..."))
                result = simulate_pulse(
                    grid, solved_electrical, settings["pulse_s"], settings["total_s"], settings["step_s"],
                    settings["ambient_c"], settings["substrate_h"], progress=progress,
                )
                result.arm_traces = calculate_arm_traces(grid, result, probes)
            except Exception as exc:
                self.after(0, lambda error=exc: self._simulation_failed(error))
                return
            self.after(0, lambda: self._simulation_done(result))

        threading.Thread(target=worker, daemon=True).start()

    def _simulation_failed(self, exc: Exception):
        self._running = False
        self.run_button.configure(state="normal")
        self.progress.configure(value=0)
        self._set_status("Simulation failed")
        messagebox.showerror("Simulation failed", str(exc), parent=self)

    def _simulation_done(self, result: SimulationResult):
        self._running = False
        self.result = result
        self.run_button.configure(state="normal")
        self.progress.configure(value=100)
        e = result.electrical
        power_label = "Pheater" if e.circuit is not None else "P"
        self.summary_var.set(
            f"R {e.resistance_ohm:.4g} ohm  |  I {e.current_a * 1e3:.4g} mA  |  "
            f"{power_label} {e.total_power_w * 1e3:.4g} mW  |  Tmax {result.peak_temperature_c:.3f} C")
        self._set_status("Simulation complete")
        self.draw_electrical()
        self.draw_temperature()
        self.views.select(self.plot_pages["Temperature"])

    def draw_electrical(self):
        if self.result is None or self.grid is None:
            return
        figure = self.figures["Electrical"]
        figure.clear()
        voltage_ax, power_ax = figure.subplots(1, 2)
        extent = self.grid.extent
        power_density = self.result.electrical.power_w / (self.grid.dx_m * self.grid.dy_m) / 1e6
        power = power_ax.imshow(power_density, origin="lower", extent=extent, cmap="inferno", interpolation="nearest")
        circuit = self.result.electrical.circuit
        if circuit is None:
            voltage = voltage_ax.imshow(
                self.result.electrical.potential_v, origin="lower", extent=extent,
                cmap="viridis", interpolation="nearest")
            voltage_ax.set_title("Electrical potential (V)")
            voltage_ax.set_aspect("equal", adjustable="box")
            voltage_ax.set_xlabel("GDS x")
            voltage_ax.set_ylabel("GDS y")
            figure.colorbar(voltage, ax=voltage_ax, shrink=0.8)
        else:
            voltage_ax.set_axis_off()
            voltage_ax.set_title("Lumped circuit solution")
            lines = [
                f"Supply: {circuit.source_node} = {circuit.voltage_v:.6g} V",
                f"Return: {circuit.ground_node} = 0 V",
                f"Equivalent R: {circuit.equivalent_resistance_ohm:.6g} ohm",
                f"Supply current: {circuit.source_current_a * 1e3:.6g} mA",
                "", "Node voltages:",
            ]
            lines.extend(f"  {node}: {value:.6g} V" for node, value in sorted(circuit.node_voltages_v.items()))
            lines.extend(("", "Element current / power:"))
            lines.extend(
                f"  {name}: {circuit.currents_a[name] * 1e3:.6g} mA / {power_w * 1e3:.6g} mW"
                for name, power_w in circuit.powers_w.items()
            )
            voltage_ax.text(0.02, 0.98, "\n".join(lines), va="top", ha="left", family="monospace",
                            transform=voltage_ax.transAxes)
        power_ax.set_title("Heater areal Joule power (W/mm2)")
        figure.colorbar(power, ax=power_ax, shrink=0.8)
        power_ax.set_aspect("equal", adjustable="box")
        power_ax.set_xlabel("GDS x")
        power_ax.set_ylabel("GDS y")
        self.canvases["Electrical"].draw_idle()

    def draw_temperature(self):
        if self.result is None or self.grid is None:
            return
        self.stop_temperature_playback()
        figure = self.figures["Temperature"]
        figure.clear()
        layout = figure.add_gridspec(2, 2, width_ratios=(1.15, 1.0))
        map_ax = figure.add_subplot(layout[:, 0])
        arm_ax = figure.add_subplot(layout[0, 1])
        differential_ax = figure.add_subplot(layout[1, 1], sharex=arm_ax)
        self._temperature_image = map_ax.imshow(
            self.result.temperature_c[0], origin="lower", extent=self.grid.extent, cmap="inferno",
            interpolation="nearest", vmin=self.result.ambient_c, vmax=max(self.result.peak_temperature_c,
                                                                          self.result.ambient_c + 1e-9))
        self._temperature_axis = map_ax
        figure.colorbar(self._temperature_image, ax=map_ax, label="Temperature (C)", shrink=0.8)
        for probe in self.selected_arm_probes():
            map_ax.plot(probe.hot_points[:, 0], probe.hot_points[:, 1], color="#ff6b6b", linewidth=1.2)
            map_ax.plot(probe.cold_points[:, 0], probe.cold_points[:, 1], color="#4dabf7", linewidth=1.2)
        time_us = self.result.times_s * 1e6
        arm_ax.plot(time_us, self.result.max_temperature_c, color="#777777", linestyle="--", label="domain max")
        colors = __import__("matplotlib").colormaps["tab10"]
        for number, (name, trace) in enumerate(self.result.arm_traces.items()):
            color = colors(number % 10)
            arm_ax.plot(time_us, trace.hot_temperature_c, color=color, label=f"{name} hot")
            arm_ax.plot(time_us, trace.cold_temperature_c, color=color, linestyle=":", label=f"{name} cold")
            differential_ax.plot(time_us, trace.differential_temperature_c, color=color, label=name)
        for axis in (arm_ax, differential_ax):
            axis.axvspan(0, self.result.pulse_duration_s * 1e6, color="#ffbe69", alpha=0.15)
            axis.grid(alpha=0.25)
        self._time_markers = (
            arm_ax.axvline(0, color="#78b9ff", linewidth=1),
            differential_ax.axvline(0, color="#78b9ff", linewidth=1),
        )
        arm_ax.set_ylabel("Full-arm mean T (C)")
        arm_ax.set_title("Absolute arm temperatures")
        differential_ax.set_xlabel("Time (us)")
        differential_ax.set_ylabel("Hot - cold (C)")
        differential_ax.set_title("Differential arm temperature")
        arm_ax.legend(fontsize=7, ncol=2, loc="best")
        if self.result.arm_traces:
            differential_ax.legend(fontsize=7, ncol=2, loc="best")
        else:
            differential_ax.text(
                0.5, 0.5, "Select one or more MZI probes and run again",
                ha="center", va="center", transform=differential_ax.transAxes)
        map_ax.set_aspect("equal", adjustable="box")
        map_ax.set_xlabel("GDS x")
        map_ax.set_ylabel("GDS y")
        self.time_scale.configure(from_=0, to=max(0, len(self.result.times_s) - 1))
        self.time_var.set(0)
        self.show_temperature_frame(0)
        self.canvases["Temperature"].draw_idle()

    def show_temperature_frame(self, value):
        if self.result is None or self._temperature_image is None:
            return
        index = min(len(self.result.times_s) - 1, max(0, int(round(float(value)))))
        time_us = self.result.times_s[index] * 1e6
        self._temperature_image.set_data(self.result.temperature_c[index])
        self._temperature_axis.set_title(f"Temperature at {time_us:.4g} us")
        self.frame_time_var.set(f"{time_us:.5g} us")
        for marker in self._time_markers:
            marker.set_xdata([time_us, time_us])
        self.canvases["Temperature"].draw_idle()

    def toggle_temperature_playback(self):
        if self.result is None:
            return
        if self._animation_after is not None:
            self.stop_temperature_playback()
            return
        if int(round(self.time_var.get())) >= len(self.result.times_s) - 1:
            self.time_var.set(0)
            self.show_temperature_frame(0)
        self.play_button.configure(text="Pause")
        self._advance_temperature_playback()

    def _advance_temperature_playback(self):
        self._animation_after = None
        if self.result is None:
            self.stop_temperature_playback()
            return
        index = int(round(self.time_var.get())) + 1
        if index >= len(self.result.times_s):
            self.stop_temperature_playback()
            return
        self.time_var.set(index)
        self.show_temperature_frame(index)
        self._animation_after = self.after(120, self._advance_temperature_playback)

    def stop_temperature_playback(self):
        if self._animation_after is not None:
            self.after_cancel(self._animation_after)
            self._animation_after = None
        if hasattr(self, "play_button"):
            self.play_button.configure(text="Play")

    def export_results(self):
        if self.result is None or self.grid is None or self.layout is None:
            messagebox.showinfo("No results", "Run a simulation before exporting.", parent=self)
            return
        initial = f"{self.layout.path.stem}_{self.layout.cell_name}_electrothermal.npz"
        path = filedialog.asksaveasfilename(parent=self, title="Export simulation results", initialfile=initial,
                                            defaultextension=".npz",
                                            filetypes=(("NumPy archive", "*.npz"), ("All files", "*.*")))
        if not path:
            return
        metadata = {
            "gds": str(self.layout.path), "cell": self.layout.cell_name,
            "pulse_duration_s": self.result.pulse_duration_s, "ambient_c": self.result.ambient_c,
            "voltage_v": self.result.electrical.voltage_v,
            "resistance_ohm": self.result.electrical.resistance_ohm,
            "current_a": self.result.electrical.current_a,
            "gds_coordinate_unit_m": self.layout.unit_m,
            "grid_dx_m": self.grid.dx_m, "grid_dy_m": self.grid.dy_m,
            "settings": self.last_settings,
            "source_contact": self.source_point, "ground_contact": self.ground_point,
            "heater_rectangle": self.last_settings.get("heater_rectangle"),
            "heater_material": vars(self.heater_material),
            "lumped_resistors": self.last_settings.get("lumped_resistors", []),
            "background": vars(self.background),
            "layer_materials": {
                f"{key[0]}/{key[1]}": None if material is None else vars(material)
                for key, material in self.assignments.items()
            },
            "arm_temperature_definition": "spatial mean along full arm centreline; differential = hot - cold",
            "arm_probe_names": list(self.result.arm_traces),
        }
        try:
            traces = tuple(self.result.arm_traces.values())
            trace_shape = (0, len(self.result.times_s))
            np.savez_compressed(
                path, x=self.grid.x, y=self.grid.y, times_s=self.result.times_s,
                temperature_c=self.result.temperature_c, max_temperature_c=self.result.max_temperature_c,
                potential_v=self.result.electrical.potential_v, power_w=self.result.electrical.power_w,
                arm_probe_names=np.asarray([trace.name for trace in traces]),
                arm_hot_temperature_c=np.stack([trace.hot_temperature_c for trace in traces])
                if traces else np.empty(trace_shape),
                arm_cold_temperature_c=np.stack([trace.cold_temperature_c for trace in traces])
                if traces else np.empty(trace_shape),
                arm_differential_temperature_c=np.stack(
                    [trace.differential_temperature_c for trace in traces])
                if traces else np.empty(trace_shape),
                metadata=json.dumps(metadata),
            )
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc), parent=self)
            return
        self._set_status(f"Exported {path}")


class ResistorDialog(tk.Toplevel):
    def __init__(self, parent, resistor: CircuitResistor | None = None, title: str = "Resistor"):
        super().__init__(parent)
        self.title(title)
        self.configure(background=BG)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.accepted = False
        self.resistor = None
        resistor = resistor or CircuitResistor("resistor", "A", "B", 1.0)
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        self.variables = {}
        fields = (
            ("Name", "name", resistor.name),
            ("Terminal A", "node_a", resistor.node_a),
            ("Terminal B", "node_b", resistor.node_b),
            ("Resistance (ohm)", "resistance", f"{resistor.resistance_ohm:g}"),
        )
        for row, (label, key, value) in enumerate(fields):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=2)
            variable = tk.StringVar(value=value)
            ttk.Entry(body, textvariable=variable, width=24).grid(row=row, column=1, sticky="ew", pady=2)
            self.variables[key] = variable
        buttons = ttk.Frame(body)
        buttons.grid(row=len(fields), column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left")
        ttk.Button(buttons, text="Apply", style="Accent.TButton", command=self.accept).pack(
            side="left", padx=(6, 0))
        self.bind("<Return>", lambda _event: self.accept())
        self.bind("<Escape>", lambda _event: self.destroy())

    def accept(self):
        try:
            resistor = CircuitResistor(
                self.variables["name"].get().strip(), self.variables["node_a"].get().strip(),
                self.variables["node_b"].get().strip(), float(self.variables["resistance"].get()),
            )
            if not resistor.name or not resistor.node_a or not resistor.node_b:
                raise ValueError("Name and both terminals are required")
            if resistor.node_a == resistor.node_b:
                raise ValueError("The two terminals must be different")
            if not np.isfinite(resistor.resistance_ohm) or resistor.resistance_ohm <= 0:
                raise ValueError("Resistance must be positive")
        except Exception as exc:
            messagebox.showerror("Invalid resistor", str(exc), parent=self)
            return
        self.resistor = resistor
        self.accepted = True
        self.destroy()


class MaterialDialog(tk.Toplevel):
    def __init__(self, parent, material: Material, allow_disable: bool, title: str):
        super().__init__(parent)
        self.title(title)
        self.configure(background=BG)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.accepted = False
        self.material: Material | None = None
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        self.enabled = tk.BooleanVar(value=True)
        if allow_disable:
            ttk.Checkbutton(body, text="Enable this layer", variable=self.enabled).grid(
                row=0, column=0, columnspan=2, sticky="w", pady=(0, 7))
        ttk.Label(body, text="Preset").grid(row=1, column=0, sticky="w", padx=(0, 12), pady=2)
        self.preset = ttk.Combobox(body, values=tuple(MATERIAL_PRESETS), state="readonly")
        self.preset.grid(row=1, column=1, sticky="ew", pady=2)
        self.preset.bind("<<ComboboxSelected>>", self._apply_preset)
        fields = (
            ("Name", "name", material.name),
            ("Electrical conductivity (S/m)", "sigma", f"{material.electrical_conductivity:g}"),
            ("Thermal conductivity (W/m K)", "k", f"{material.thermal_conductivity:g}"),
            ("Density (kg/m3)", "rho", f"{material.density:g}"),
            ("Heat capacity (J/kg K)", "cp", f"{material.heat_capacity:g}"),
            ("Thickness (um)", "thickness", f"{material.thickness_um:g}"),
        )
        self.variables = {}
        for row, (label, key, value) in enumerate(fields, 2):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=2)
            variable = tk.StringVar(value=value)
            ttk.Entry(body, textvariable=variable, width=22).grid(row=row, column=1, sticky="ew", pady=2)
            self.variables[key] = variable
        buttons = ttk.Frame(body)
        buttons.grid(row=8, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left")
        ttk.Button(buttons, text="Apply", style="Accent.TButton", command=self.accept).pack(side="left", padx=(6, 0))
        self.bind("<Return>", lambda _event: self.accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.update_idletasks()
        self.geometry(f"+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 80}")

    def _apply_preset(self, _event=None):
        material = MATERIAL_PRESETS[self.preset.get()]
        values = {
            "name": material.name, "sigma": material.electrical_conductivity,
            "k": material.thermal_conductivity, "rho": material.density,
            "cp": material.heat_capacity, "thickness": material.thickness_um,
        }
        for key, value in values.items():
            self.variables[key].set(f"{value:g}" if isinstance(value, float) else value)

    def accept(self):
        if not self.enabled.get():
            self.material = None
            self.accepted = True
            self.destroy()
            return
        try:
            self.material = Material(
                self.variables["name"].get().strip() or "Custom",
                float(self.variables["sigma"].get()), float(self.variables["k"].get()),
                float(self.variables["rho"].get()), float(self.variables["cp"].get()),
                float(self.variables["thickness"].get()),
            )
            self.material.validate()
        except Exception as exc:
            messagebox.showerror("Invalid material", str(exc), parent=self)
            return
        self.accepted = True
        self.destroy()


def _point_in_polygon(x: float, y: float, polygon: np.ndarray) -> bool:
    inside = False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        yi, yj = polygon[i, 1], polygon[j, 1]
        if (yi > y) != (yj > y):
            crossing = (polygon[j, 0] - polygon[i, 0]) * (y - yi) / (yj - yi) + polygon[i, 0]
            if x < crossing:
                inside = not inside
        j = i
    return inside


def main():
    ThermalSimulatorApp().mainloop()


if __name__ == "__main__":
    main()
