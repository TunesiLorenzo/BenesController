"""Predicted electrical jump at the detector when one heater toggles.

Heaters of one stage return through a shared on-chip ground (``benes.core.heater_circuit``).
When an aggressor heater switches on, the ground it shares rises at once and every
other heater of that stage receives less power. If such a heater sits on the lit
path, the detected light changes within the edge latency, long before any heat
arrives. That immediate change is predicted here from the circuit and each path
MZI's calibration fit:

    φ = π·P/x_π + φ₀,   ΔP from the circuit,   T ∝ (1 + s·cos φ)/2

with s chosen so the path port is the bright one at the commanded voltage. The
prediction is the ratio of the path transmission with the aggressor high to that
with it low. A loaded aggressor scan adds the measured step just after the edge
(electrical, plus anything faster than the window) and the settled step at the
end of each half-period (electrical plus heat).
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path

from benes.measurements.mzi_fit import FIT_TRUST_FRACTION

CALIBRATION_FILE = "mzi_calibration.json"
# Just after the write: past the ~1-2 ms edge latency, and one period of the ~84 Hz line long.
DEFAULT_FAST_WINDOW_MS = (3.0, 15.0)


@dataclass(frozen=True)
class CalibrationFit:
    """The cos² fit of one MZI against heater power [mW] and the run it came from."""

    x_pi: float
    phase0: float
    source: str

    def phase(self, power_mw: float) -> float:
        return math.pi * power_mw / self.x_pi + self.phase0


def usable_fit(record) -> bool:
    if not isinstance(record, dict) or record.get("x_unit") != "mW":
        return False
    values = [record.get(key) for key in ("x_pi", "phase0_rad", "amplitude", "rms")]
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values):
        return False
    x_pi, _, amplitude, rms = values
    return x_pi > 0 and amplitude > 0 and rms < FIT_TRUST_FRACTION * amplitude


def latest_fits(root: Path) -> dict[str, CalibrationFit]:
    """The newest usable fit per MZI among every ``mzi_calibration.json`` under ``root``.

    Folder names start with their timestamp, so sorting them orders the runs.
    """
    fits = {}
    for path in sorted(Path(root).rglob(CALIBRATION_FILE), key=lambda item: item.parent.name):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for name, item in (record.get("mzi_calibrations") or {}).items():
            fit = item.get("fit") if isinstance(item, dict) else None
            if usable_fit(fit):
                fits[name] = CalibrationFit(float(fit["x_pi"]), float(fit["phase0_rad"]), path.parent.name)
    return fits


def lit_input(network, states: dict[str, bool], output: int) -> int:
    """The input (0-based) that ``states`` route to ``output`` (0-based)."""
    for source in range(network.size):
        if network.trace(source, states).rows[-1] == output:
            return source
    raise ValueError(f"No input reaches output {output + 1}")


@dataclass(frozen=True)
class PathShift:
    """One heater on the lit path, as the aggressor's edge changes it."""

    name: str
    crossed: bool
    delta_mw: float
    delta_rad: float | None
    # Share of the light this MZI sends on along the path before the edge (None without a fit).
    bright_fraction: float | None


@dataclass(frozen=True)
class JumpPrediction:
    aggressor: str
    low_v: float
    high_v: float
    source: int
    output: int
    shifts: tuple[PathShift, ...]
    # Path transmission with the aggressor high over that with it low; None if a moved heater has no fit.
    ratio: float | None
    # Path MZIs whose power moves but have no calibration fit.
    unfitted: tuple[str, ...]
    # The aggressor routes the detected light itself: its edge is switching, not a ground jump.
    on_path: bool = False

    @property
    def relative_change(self) -> float | None:
        return None if self.ratio is None or self.on_path else self.ratio - 1

    @property
    def moved(self) -> tuple[PathShift, ...]:
        """Path heaters whose power the aggressor changes by more than 1 µW."""
        return tuple(shift for shift in self.shifts if abs(shift.delta_mw) > 1e-3)


def predict_jump(circuit, network, fits: dict[str, CalibrationFit], states: dict[str, bool],
                 voltages: dict[str, float], output: int, aggressor: str, low_v: float,
                 high_v: float) -> JumpPrediction:
    """Electrical change of the light at ``output`` (0-based) as ``aggressor`` goes low → high."""
    source = lit_input(network, states, output)
    path = network.trace(source, states).states
    low = {**voltages, aggressor: low_v}
    high = {**voltages, aggressor: high_v}
    before, after = circuit.heater_powers_mw(low), circuit.heater_powers_mw(high)
    shifts, unfitted, ratio = [], [], 1.0
    for name, crossed in path:
        if name == aggressor:
            # The aggressor itself steers the light; that is switching, not a ground jump.
            continue
        delta = after[name] - before[name]
        fit = fits.get(name)
        if fit is None:
            shifts.append(PathShift(name, crossed, delta, None, None))
            if abs(delta) > 1e-3:
                unfitted.append(name)
            continue
        phase = fit.phase(before[name])
        sign = 1.0 if math.cos(phase) >= 0 else -1.0
        bright = (1 + sign * math.cos(phase)) / 2
        delta_rad = math.pi * delta / fit.x_pi
        ratio *= (1 + sign * math.cos(phase + delta_rad)) / 2 / bright
        shifts.append(PathShift(name, crossed, delta, delta_rad, bright))
    return JumpPrediction(aggressor, low_v, high_v, source, output, tuple(shifts),
                          None if unfitted else ratio, tuple(unfitted),
                          on_path=any(name == aggressor for name, _ in path))


# --------------------------------------------------------------------------- measured scans


@dataclass(frozen=True)
class MeasuredToggle:
    """One aggressor of a saved scan: its setup and the measured steps [ADC]."""

    aggressor: str
    folder: Path
    settings: dict
    # Mean detector level just before the low → high edges [ADC].
    level_adc: float
    fast_adc: float | None
    settled_adc: float | None

    @property
    def states(self) -> dict[str, bool]:
        return {name: state == "cross" for name, state in self.settings["switch_states"].items()}

    @property
    def low_v(self) -> float:
        return float(self.settings["lows"][self.aggressor])

    @property
    def high_v(self) -> float:
        return float(self.settings["highs"][self.aggressor])


def _window_mean(times, values, start, stop):
    chosen = [value for time, value in zip(times, values) if start <= time < stop]
    return sum(chosen) / len(chosen) if chosen else None


def read_toggle(folder: Path, fast_window_ms=DEFAULT_FAST_WINDOW_MS) -> MeasuredToggle | None:
    """A saved single-aggressor toggle (``settings.json`` + ``averaged.csv``), or None."""
    folder = Path(folder)
    try:
        settings = json.loads((folder / "settings.json").read_text(encoding="utf-8"))
        with (folder / "averaged.csv").open(encoding="utf-8", newline="") as file:
            rows = list(csv.DictReader(file))
    except (OSError, ValueError):
        return None
    aggressors = settings.get("aggressors") or []
    if len(aggressors) != 1 or not rows or "switch_states" not in settings or "applied_voltages" not in settings:
        return None
    times = [float(row["time_ms"]) for row in rows]
    response = [float(row["toggle_response"]) for row in rows]
    before = [float(row["rising_mean"]) for row, time in zip(rows, times) if time < 0]
    if not before:
        return None
    tail = len(times) - max(1, len(times) // 4)
    settled = response[tail:]
    return MeasuredToggle(aggressors[0], folder, settings, sum(before) / len(before),
                          _window_mean(times, response, *fast_window_ms),
                          sum(settled) / len(settled) if settled else None)


def read_scan(folder: Path, fast_window_ms=DEFAULT_FAST_WINDOW_MS) -> list[MeasuredToggle]:
    """Every aggressor of an aggressor scan folder (or the one toggle saved in ``folder``)."""
    folder = Path(folder)
    single = read_toggle(folder, fast_window_ms)
    if single is not None:
        return [single]
    found = (read_toggle(child, fast_window_ms) for child in sorted(folder.iterdir()) if child.is_dir())
    return [item for item in found if item is not None]


def predict_scan(circuit, network, fits, measured: list[MeasuredToggle], dark_adc: float = 0.0):
    """(measurement, prediction, predicted step [ADC] or None) for each aggressor of a scan."""
    rows = []
    for item in measured:
        output = item.settings.get("output")
        if output is None:
            raise ValueError(f"{item.folder.name}: the scan did not record its output")
        prediction = predict_jump(circuit, network, fits, item.states, item.settings["applied_voltages"],
                                  int(output) - 1, item.aggressor, item.low_v, item.high_v)
        change = prediction.relative_change
        rows.append((item, prediction, None if change is None else (item.level_adc - dark_adc) * change))
    return rows


def write_prediction(folder: Path, rows, fits) -> Path:
    """``electrical_jump.csv`` next to the scan: prediction against the measured steps."""
    path = Path(folder) / "electrical_jump.csv"
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["aggressor", "low_v", "high_v", "input", "output", "path_mzi", "delta_mw", "delta_rad",
                         "bright_fraction", "fit_source", "level_adc", "predicted_adc", "predicted_relative",
                         "measured_fast_adc", "measured_settled_adc"])
        for item, prediction, predicted in rows:
            moved = prediction.moved or (None,)
            for shift in moved:
                fit = fits.get(shift.name) if shift is not None else None
                writer.writerow([
                    prediction.aggressor, prediction.low_v, prediction.high_v, prediction.source + 1,
                    prediction.output + 1, "" if shift is None else shift.name,
                    "" if shift is None else f"{shift.delta_mw:.4f}",
                    "" if shift is None or shift.delta_rad is None else f"{shift.delta_rad:.4f}",
                    "" if shift is None or shift.bright_fraction is None else f"{shift.bright_fraction:.4f}",
                    "" if fit is None else fit.source, f"{item.level_adc:.3f}",
                    "" if predicted is None else f"{predicted:.3f}",
                    "" if prediction.relative_change is None else f"{prediction.relative_change:.5f}",
                    "" if item.fast_adc is None else f"{item.fast_adc:.3f}",
                    "" if item.settled_adc is None else f"{item.settled_adc:.3f}"])
    return path


def draw_prediction(axis, labels, predicted, fast=None, settled=None, unit="ADC", title=None, colors=None):
    """Grouped bars per aggressor: predicted electrical jump, and the measured fast and settled steps."""
    colors = {"predicted": "#7aa2f7", "fast": "#2bb39a", "settled": "#ff9f6b", **(colors or {})}
    axis.clear()
    series = [("predicted electrical jump", predicted, colors["predicted"])]
    if fast is not None:
        series.append(("measured just after the edge", fast, colors["fast"]))
    if settled is not None:
        series.append(("measured settled (end of half-period)", settled, colors["settled"]))
    width = 0.8 / len(series)
    for index, (label, values, color) in enumerate(series):
        offset = (index - (len(series) - 1) / 2) * width
        positions = [position + offset for position, value in enumerate(values) if value is not None]
        axis.bar(positions, [value for value in values if value is not None], width=width, color=color,
                 label=label)
    axis.set_xticks(range(len(labels)), labels)
    axis.axhline(0, color="#888", linewidth=0.6)
    axis.set(xlabel="Aggressor", ylabel=f"Δ {unit}", title=title or "Electrical ground jump")
    axis.grid(axis="y", alpha=0.3)
    axis.legend(fontsize=8)


def export_prediction(path: Path, labels, predicted, fast=None, settled=None, unit="ADC", title=None) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(max(6, 0.9 * len(labels) + 3), 4), dpi=120)
    FigureCanvasAgg(figure)
    draw_prediction(figure.subplots(), labels, predicted, fast, settled, unit, title)
    figure.tight_layout()
    figure.savefig(path)
