"""Live switching window: toggle MZIs while the output ports are plotted continuously."""

from __future__ import annotations

import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Mapping

import numpy as np

from benes.gui.theme import ACCENT, BG, PANEL, WIRE
from benes.thermal.live import LiveSession, StepResponse
from benes.thermal.model import CircuitNetwork
from benes.thermal.optics import MziPhase, parse_input_dbm

# Simulated time per second of wall-clock time.
SPEEDS = {"10 µs / s": 1e-5, "100 µs / s": 1e-4, "1 ms / s": 1e-3, "10 ms / s": 1e-2, "100 ms / s": 0.1,
          "1 s / s (real time)": 1.0}
WINDOWS = {"1 ms": 1e-3, "5 ms": 5e-3, "20 ms": 2e-2, "100 ms": 0.1, "500 ms": 0.5, "2 s": 2.0, "10 s": 10.0}
TICK_MS = 80
SAMPLES_PER_TICK = 24
MAX_WALL_STEP_S = 0.25          # a stalled UI does not make the simulation jump ahead
DBM_RANGE = 60.0
CROSS_COLOR, BAR_COLOR, CUSTOM_COLOR = "#4dabf7", "#ff9f43", "#b197fc"


class LiveWindow(tk.Toplevel):
    def __init__(self, parent, response: StepResponse, circuit: CircuitNetwork, switch_heaters: Mapping[str, str],
                 models: Mapping[str, MziPhase], input_dbm: Mapping[int, float], loss_db_per_mzi: float = 0.0):
        super().__init__(parent)
        self.title("Live switching: electro-thermal → optical")
        self.geometry("1400x860")
        self.configure(background=BG)
        self.session = LiveSession(response, circuit, switch_heaters, models, input_dbm, loss_db_per_mzi)
        self.names = self.session.switch_names
        self.bar_state = dict.fromkeys(self.names, False)
        self.custom = dict.fromkeys(self.names, False)
        self.chunks: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        self.markers: list[tuple[float, str, list]] = []
        self.running = True
        self._after = None
        self._last_wall = time.monotonic()

        self._build_controls()
        self._build_plot()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._apply_states(None)
        self.session.reset(steady=True)
        self._push(self.session.advance(0.0))
        self._refresh_rows()
        self._tick()

    # ------------------------------------------------------------------ UI
    def _build_controls(self):
        panel = ttk.Frame(self, padding=10)
        panel.pack(side="left", fill="y")

        row = ttk.Frame(panel)
        row.pack(fill="x")
        self.play_button = ttk.Button(row, text="Pause", command=self.toggle_running, width=8)
        self.play_button.pack(side="left")
        ttk.Button(row, text="Reset: settled", command=lambda: self.reset(True)).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Reset: cold", command=lambda: self.reset(False)).pack(side="left", padx=(6, 0))

        grid = ttk.Frame(panel)
        grid.pack(fill="x", pady=(8, 0))
        ttk.Label(grid, text="Speed (simulated time per second)").grid(row=0, column=0, sticky="w")
        self.speed = tk.StringVar(value="1 ms / s")
        ttk.Combobox(grid, textvariable=self.speed, values=tuple(SPEEDS), state="readonly", width=18
                     ).grid(row=0, column=1, sticky="e", padx=(6, 0))
        ttk.Label(grid, text="Window shown").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.window = tk.StringVar(value="5 ms")
        ttk.Combobox(grid, textvariable=self.window, values=tuple(WINDOWS), state="readonly", width=18
                     ).grid(row=1, column=1, sticky="e", padx=(6, 0), pady=(4, 0))
        ttk.Label(grid, text="Inputs In1 … In6 (dBm, off)").grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.inputs = tk.StringVar(value=", ".join(self._input_text(i) for i in range(6)))
        entry = ttk.Entry(grid, textvariable=self.inputs, width=20)
        entry.grid(row=2, column=1, sticky="e", padx=(6, 0), pady=(4, 0))
        entry.bind("<Return>", lambda _event: self.apply_inputs())
        entry.bind("<FocusOut>", lambda _event: self.apply_inputs())
        self.trim_cross = tk.BooleanVar(value=True)
        ttk.Checkbutton(panel, text="Cross at the trimmed voltage (φ = 0), as the controller; else 0 V",
                        variable=self.trim_cross, command=lambda: self._apply_states(
                            "trimmed cross" if self.trim_cross.get() else "cross at 0 V")).pack(anchor="w", pady=(6, 0))
        self.compensate = tk.BooleanVar(value=False)
        ttk.Checkbutton(panel, text="Compensate the shared grounds (solve all pad voltages together); "
                        "else solo voltages, calibrated one MZI at a time", variable=self.compensate,
                        command=lambda: self._apply_states("compensated" if self.compensate.get() else "solo V")
                        ).pack(anchor="w")

        self.clock = ttk.Label(panel, text="", foreground=ACCENT)
        self.clock.pack(anchor="w", pady=(6, 0))

        box = ttk.LabelFrame(panel, text="Switches (click to toggle; type a voltage and press Enter)", padding=6)
        box.pack(fill="x", pady=(8, 0))
        for column, title in enumerate(("MZI", "State", "Pad V", "Heater mW", "φ / π")):
            ttk.Label(box, text=title).grid(row=0, column=column, sticky="w", padx=3)
        self.rows = {}
        for number, name in enumerate(self.names, start=1):
            available = self.session.channel_of(name) is not None
            ttk.Label(box, text=name).grid(row=number, column=0, sticky="w", padx=3)
            button = tk.Button(box, width=7, relief="flat", foreground="#101418",
                               command=lambda name=name: self.toggle(name),
                               state="normal" if available else "disabled")
            button.grid(row=number, column=1, padx=3, pady=1)
            volts = tk.StringVar()
            entry = ttk.Entry(box, textvariable=volts, width=7, state="normal" if available else "disabled")
            entry.grid(row=number, column=2, padx=3)
            entry.bind("<Return>", lambda _event, name=name: self.set_custom(name))
            power = ttk.Label(box, text="", width=8, anchor="e")
            power.grid(row=number, column=3, padx=3)
            phase = ttk.Label(box, text="", width=7, anchor="e")
            phase.grid(row=number, column=4, padx=3)
            self.rows[name] = (button, volts, power, phase)
        self.missing = [name for name in self.names if self.session.channel_of(name) is None]
        buttons = ttk.Frame(panel)
        buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(buttons, text="All cross", command=lambda: self.set_all(False)).pack(side="left", expand=True,
                                                                                     fill="x")
        ttk.Button(buttons, text="All bar", command=lambda: self.set_all(True)).pack(side="left", expand=True,
                                                                                   fill="x", padx=(6, 0))
        if self.missing:
            ttk.Label(panel, wraplength=380, text="Not simulated (held at their 0 V phase): "
                      + ", ".join(self.missing)).pack(anchor="w", pady=(6, 0))

        ports = ttk.LabelFrame(panel, text="Output ports now", padding=6)
        ports.pack(fill="x", pady=(8, 0))
        self.port_labels = []
        for port in range(6):
            label = ttk.Label(ports, text="", font=("Consolas", 12))
            label.grid(row=port // 2, column=port % 2, sticky="w", padx=6)
            self.port_labels.append(label)
        ttk.Label(panel, wraplength=380, text=(
            "Each toggle re-solves the drive circuit (shared grounds included) and starts a step of the "
            "heater powers; the arm temperatures are the full-grid step responses superposed, so a "
            f"change takes {self.session.response.settle_s * 1e3:.3g} ms to settle completely. Bar and "
            "trimmed cross are the pad voltages that alone put the fitted phase on π and 0.")
                  ).pack(anchor="w", pady=(8, 0))

    def _build_plot(self):
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure

        page = ttk.Frame(self)
        page.pack(side="left", fill="both", expand=True)
        self.figure = Figure(figsize=(8, 6), dpi=100, layout="constrained")
        self.canvas = FigureCanvasTkAgg(self.figure, master=page)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.port_ax = self.figure.add_subplot(2, 1, 1)
        self.phase_ax = self.figure.add_subplot(2, 1, 2, sharex=self.port_ax)
        colors = __import__("matplotlib").colormaps["tab20"]
        self.port_lines = [self.port_ax.plot([], [], color=colors(2 * p % 20), label=f"Out{p + 1}", linewidth=1.4)[0]
                           for p in range(6)]
        self.phase_lines = [self.phase_ax.plot([], [], color=colors(i % 20), label=name, linewidth=1.1)[0]
                            for i, name in enumerate(self.names)]
        self.port_ax.set_ylabel("Output power (dBm)")
        self.port_ax.legend(fontsize=7, ncol=6, loc="lower left")
        self.phase_ax.axhline(0, color=WIRE, linewidth=0.6)
        self.phase_ax.axhline(1, color=WIRE, linewidth=0.6, linestyle="--")
        self.phase_ax.set_ylabel("MZI phase φ / π (0 cross, 1 bar)")
        self.phase_ax.set_xlabel("Simulated time (ms)")
        self.phase_ax.legend(fontsize=7, ncol=6, loc="lower left")
        for axis in (self.port_ax, self.phase_ax):
            axis.grid(alpha=0.25)
        self._set_port_limits()

    def _input_text(self, port):
        value = self.session.input_dbm.get(port)
        return "off" if value is None else f"{value:g}"

    def _set_port_limits(self):
        top = max(self.session.input_dbm.values())
        self.port_ax.set_ylim(top - DBM_RANGE, top + 3)

    # ------------------------------------------------------------- actions
    def toggle_running(self):
        self.running = not self.running
        self.play_button.configure(text="Pause" if self.running else "Run")
        self._last_wall = time.monotonic()

    def reset(self, steady):
        self.session.reset(steady=steady)
        self.chunks.clear()
        self._clear_markers()
        self._mark("reset, settled" if steady else "reset, cold")
        self._push(self.session.advance(0.0))

    def apply_inputs(self):
        try:
            inputs = parse_input_dbm(self.inputs.get())
        except ValueError as exc:
            messagebox.showerror("Inputs", str(exc), parent=self)
            return
        if inputs != self.session.input_dbm:
            self.session.input_dbm = inputs
            self._set_port_limits()
            self._mark("inputs")

    def toggle(self, name):
        self.bar_state[name] = not self.bar_state[name]
        self.custom[name] = False
        self._apply_states(f"{name} → {'bar' if self.bar_state[name] else 'cross'}")

    def set_all(self, bar):
        for name in self.names:
            self.bar_state[name], self.custom[name] = bar, False
        self._apply_states("all bar" if bar else "all cross")

    def _apply_states(self, mark):
        """Set every switch not under a typed voltage to its cross or bar voltage, as one change."""
        session = self.session
        drives = {name: session.state_drive_mw(name, self.bar_state[name], self.trim_cross.get())
                  for name in self.names if session.channel_of(name) is not None and not self.custom[name]}
        try:
            volts = session.state_voltages(drives, self.compensate.get())
        except ValueError as exc:
            messagebox.showerror("Drive", str(exc), parent=self)
            return
        session.set_voltages(volts)
        for name in drives:
            self.rows[name][1].set(f"{session.voltages[session.channel_of(name)]:.3f}")
        if mark:
            self._mark(mark)
        self._refresh_rows()

    def set_custom(self, name):
        channel = self.session.channel_of(name)
        try:
            volts = float(self.rows[name][1].get())
            if not np.isfinite(volts):
                raise ValueError
        except ValueError:
            messagebox.showerror("Voltage", f"{name}: the pad voltage must be a number", parent=self)
            return
        self.custom[name] = True
        self.session.set_voltage(channel, volts)
        if self.compensate.get():
            self._apply_states(f"{name} {volts:g} V")      # the others re-solve around the new voltage
        else:
            self._mark(f"{name} {volts:g} V")
            self._refresh_rows()

    # ------------------------------------------------------------ plotting
    def _mark(self, text):
        t_ms = self.session.time_s * 1e3
        line = self.port_ax.axvline(t_ms, color=ACCENT, linewidth=0.8, linestyle=":")
        line2 = self.phase_ax.axvline(t_ms, color=ACCENT, linewidth=0.8, linestyle=":")
        label = self.port_ax.text(t_ms, 1.0, " " + text, transform=self.port_ax.get_xaxis_transform(),
                                  rotation=90, va="top", ha="left", fontsize=7, color=ACCENT, clip_on=True)
        self.markers.append((t_ms, text, [line, line2, label]))

    def _clear_markers(self):
        for _, _, artists in self.markers:
            for artist in artists:
                artist.remove()
        self.markers.clear()

    def _push(self, frame):
        self.chunks.append((frame.times_s, frame.output_dbm, frame.phase_rad))
        self.last = frame

    def _tick(self):
        self._after = None
        if not self.winfo_exists():
            return
        now = time.monotonic()
        wall, self._last_wall = min(now - self._last_wall, MAX_WALL_STEP_S), now
        if self.running and wall > 0:
            self._push(self.session.advance(SPEEDS[self.speed.get()] * wall, SAMPLES_PER_TICK))
        self._draw()
        self._after = self.after(TICK_MS, self._tick)

    def _draw(self):
        window = WINDOWS[self.window.get()]
        now = self.session.time_s
        start = now - window
        while len(self.chunks) > 1 and self.chunks[1][0][0] < start:
            self.chunks.pop(0)
        times = np.concatenate([c[0] for c in self.chunks]) * 1e3
        ports = np.concatenate([c[1] for c in self.chunks], axis=1)
        phases = np.concatenate([c[2] for c in self.chunks], axis=1) / np.pi
        floor = self.port_ax.get_ylim()[0] - 10
        for p, line in enumerate(self.port_lines):
            line.set_data(times, np.maximum(ports[p], floor))     # -inf (dark) drawn below the axis
        for i, line in enumerate(self.phase_lines):
            line.set_data(times, phases[i])
        self.port_ax.set_xlim(max(start, 0.0) * 1e3, max(now, window) * 1e3)
        low, high = float(np.nanmin(phases)), float(np.nanmax(phases))
        self.phase_ax.set_ylim(min(-0.25, low - 0.05), max(1.25, high + 0.05))
        while self.markers and self.markers[0][0] < start * 1e3:
            for artist in self.markers.pop(0)[2]:
                artist.remove()
        self._refresh_rows()
        self.canvas.draw_idle()

    def _refresh_rows(self):
        frame = getattr(self, "last", None)
        session = self.session
        self.clock.configure(text=f"t = {session.time_s * 1e3:.4f} ms simulated  ({self.speed.get()}"
                                  f"{'' if self.running else ', paused'})")
        for i, name in enumerate(self.names):
            button, _, power, phase = self.rows[name]
            link = session.links[name]
            if link is not None:
                if self.custom[name]:
                    button.configure(text="custom", background=CUSTOM_COLOR, activebackground=CUSTOM_COLOR)
                else:
                    state, color = ("BAR", BAR_COLOR) if self.bar_state[name] else ("CROSS", CROSS_COLOR)
                    button.configure(text=state, background=color, activebackground=color)
                power.configure(text=f"{session.power[link[1]] * 1e3:.2f}")
            else:
                button.configure(text="—", background=PANEL)
            if frame is not None:
                phase.configure(text=f"{frame.phase_rad[i, -1] / np.pi:+.3f}")
        if frame is not None:
            for port, label in enumerate(self.port_labels):
                value = frame.output_dbm[port, -1]
                text = f"{value:7.2f} dBm" if np.isfinite(value) else "   dark"
                label.configure(text=f"Out{port + 1} {text}")

    def close(self):
        if self._after is not None:
            self.after_cancel(self._after)
            self._after = None
        self.destroy()
