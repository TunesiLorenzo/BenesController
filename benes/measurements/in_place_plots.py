"""Figures for one in-place calibration run folder (see ``in_place_model``).

* ``in_place_validation.png``: leak of the held-out configurations with the cold
  calibration table, with the model, and after re-tuning.
* ``in_place_ground.png``: per MZI and state, the voltage shift from the cold
  table to the in-place optimum, measured and predicted by the shared-ground
  circuit alone.
* ``in_place_fit.png``: spread of the in-place heater power per MZI, and the
  model's voltage error on the held-out configurations.
* ``in_place_powers.png``: heater power per state, in place and from the cold
  table; what differs is not explained by the shared grounds.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from benes.measurements.in_place_model import (COLD_TABLE_FILE, MODEL_FILE, STATES, load_configurations,
                                              load_model, table_prior)

# Reference categorical slots in fixed order, the diverging pair and the text inks.
SERIES = ("#2a78d6", "#eb6834", "#1baf7a")
SURFACE, TEXT, MUTED, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"
METHODS = (("table", "Cold table"), ("model", "In-place model"), ("tuned", "Re-tuned"))


def _style(axes):
    axes.set_facecolor(SURFACE)
    for side in ("top", "right"):
        axes.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        axes.spines[side].set_color(GRID)
    axes.tick_params(colors=MUTED, labelsize=9)
    axes.grid(color=GRID, linewidth=0.6)
    axes.set_axisbelow(True)


def _figure(width, height, columns=1):
    from matplotlib.figure import Figure

    figure = Figure(figsize=(width, height), facecolor=SURFACE, layout="constrained")
    return figure, figure.subplots(1, columns)


def load_validation(folder: Path) -> list[dict]:
    """Rows of ``validation.csv``; leaks in dBm, None where the meter read nothing."""
    path = Path(folder) / "validation.csv"
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            rows.append({"configuration": int(row["configuration"]), "mzi": row["mzi"], "state": row["state"],
                         **{key: float(row[f"leak_{key}_dbm"]) if row[f"leak_{key}_dbm"] else None
                            for key, _ in METHODS},
                         "error_v": float(row["model_minus_tuned_v"]) if row["model_minus_tuned_v"] else None})
    return rows


def _median(values):
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def plot_validation(rows, names, path: Path):
    figure, (spread, per_mzi) = _figure(12, 5, 2)
    for color, (key, label) in zip(SERIES, METHODS):
        values = sorted(row[key] for row in rows if row[key] is not None)
        fractions = [(index + 1) / len(values) for index in range(len(values))]
        spread.step(values, fractions, where="post", color=color, linewidth=2,
                    label=f"{label} (median {_median(values):.1f} dBm)")
    spread.set_xlabel("Leak at the MZI's unused output [dBm]", color=TEXT)
    spread.set_ylabel("Share of MZI readings at or below", color=TEXT)
    spread.set_title("All held-out MZI readings", color=TEXT, loc="left", fontsize=11)
    spread.legend(frameon=False, fontsize=9, loc="upper left")
    _style(spread)

    for row_index, name in enumerate(names):
        medians = [_median(row[key] for row in rows if row["mzi"] == name) for key, _ in METHODS]
        known = [value for value in medians if value is not None]
        if len(known) > 1:
            per_mzi.plot([min(known), max(known)], [row_index, row_index], color=GRID, linewidth=2, zorder=1)
        # A small vertical offset per method keeps coinciding medians visible.
        for offset, color, value in zip((-0.18, 0.0, 0.18), SERIES, medians):
            if value is not None:
                per_mzi.scatter([value], [row_index + offset], s=64, color=color, edgecolor=SURFACE, linewidth=2,
                                zorder=2)
    per_mzi.set_yticks(range(len(names)), names)
    per_mzi.invert_yaxis()
    per_mzi.set_xlabel("Median leak over the held-out configurations [dBm]", color=TEXT)
    per_mzi.set_title("Per MZI, same colours: lower is better", color=TEXT, loc="left", fontsize=11)
    _style(per_mzi)
    count = len({row["configuration"] for row in rows})
    figure.suptitle(f"Validation on {count} configurations the fit never saw", color=TEXT, x=0.01,
                    ha="left", fontsize=13)
    figure.savefig(path, dpi=150)


def _state_rows(names):
    return [(name, crossed, key) for name in names for crossed, key in STATES]


def plot_ground(configurations, table, circuit, path: Path):
    """Measured cold-table-to-in-place shift against the circuit's prediction from the cold table."""
    prior = table_prior(circuit, table)
    measured, predicted = {}, {}
    for configuration in configurations:
        from_table = circuit.voltages_for_powers({name: prior[name][configuration.states[name]]
                                                  for name in circuit.names})
        for name in configuration.tuned:
            key = (name, configuration.states[name])
            measured.setdefault(key, []).append(configuration.voltages[name])
            predicted.setdefault(key, []).append(from_table[name])
    rows = [row for row in _state_rows(circuit.names) if (row[0], row[1]) in measured]
    figure, axes = _figure(8, 0.32 * len(rows) + 1.6)
    for offset, color, values, label in ((-0.15, SERIES[0], measured, "Measured in place"),
                                         (0.15, SERIES[1], predicted, "Shared-ground circuit")):
        shifts = [sum(values[name, crossed]) / len(values[name, crossed]) - table[name][key]
                  for name, crossed, key in rows]
        axes.scatter(shifts, [index + offset for index in range(len(rows))], s=48, color=color,
                     edgecolor=SURFACE, linewidth=1.5, label=label, zorder=2)
    for index in range(1, len(rows)):
        if rows[index][0][:2] != rows[index - 1][0][:2]:
            axes.axhline(index - 0.5, color=MUTED, linewidth=0.6)
    axes.axvline(0, color=MUTED, linewidth=1)
    axes.set_yticks(range(len(rows)), [f"{name} {key}" for name, _, key in rows])
    axes.invert_yaxis()
    axes.set_xlabel("In-place voltage minus cold-table voltage [V]", color=TEXT)
    axes.set_title("Does the shared ground explain the shift? Dots side by side: yes", color=TEXT,
                   loc="left", fontsize=11)
    axes.legend(frameon=False, fontsize=9, loc="lower right")
    _style(axes)
    figure.savefig(path, dpi=150)


def plot_fit(model, rows, names, path: Path):
    """Power spread per MZI, and next to it the held-out voltage errors when the run measured them."""
    if rows:
        figure, (spread, errors) = _figure(12, 5, 2)
    else:
        figure, spread = _figure(6.5, 5)
    rms = [model.rms.get(name) or 0.0 for name in names]
    spread.barh(range(len(names)), rms, color=SERIES[0], height=0.6)
    for index, (name, value) in enumerate(zip(names, rms)):
        spread.text(value, index, f" {value:.2f} ({model.rows.get(name, 0)} rows)", va="center",
                    fontsize=8, color=MUTED)
    spread.set_yticks(range(len(names)), names)
    spread.invert_yaxis()
    spread.set_xlabel("Spread of the in-place heater power, rms [mW]", color=TEXT)
    spread.set_title("How constant each state's power is across configurations", color=TEXT, loc="left",
                     fontsize=11)
    _style(spread)
    if not rows:
        figure.savefig(path, dpi=150)
        return

    for index, name in enumerate(names):
        values = [row["error_v"] for row in rows if row["mzi"] == name and row["error_v"] is not None]
        errors.scatter(values, [index] * len(values), s=36, color=SERIES[1], edgecolor=SURFACE, linewidth=1.5,
                       zorder=2)
    errors.axvline(0, color=MUTED, linewidth=1)
    errors.set_yticks(range(len(names)), names)
    errors.invert_yaxis()
    errors.set_xlabel("Model minus re-tuned voltage [V]", color=TEXT)
    errors.set_title("Held-out configurations: one dot each", color=TEXT, loc="left", fontsize=11)
    _style(errors)
    figure.savefig(path, dpi=150)


def plot_powers(model, table, circuit, path: Path):
    prior = table_prior(circuit, table)
    names = list(circuit.names)
    figure, panels = _figure(12, 5, 2)
    for axes, (crossed, key) in zip(panels, STATES):
        for offset, color, values, label in ((-0.15, SERIES[0], prior, "Cold table, heater alone"),
                                             (0.15, SERIES[1], model.power_mw, "In place (fitted)")):
            axes.scatter([values[name][crossed] for name in names], [i + offset for i in range(len(names))], s=56,
                         color=color, edgecolor=SURFACE, linewidth=1.5, label=label, zorder=2)
        axes.set_yticks(range(len(names)), names)
        axes.invert_yaxis()
        axes.set_xlabel("Heater power [mW]", color=TEXT)
        axes.set_title(f"{key.capitalize()} state", color=TEXT, loc="left", fontsize=11)
        _style(axes)
    panels[0].legend(frameon=False, fontsize=9, loc="lower right")
    figure.suptitle("Heater power per state, ground drop already removed: a gap is not the ground", color=TEXT,
                    x=0.01, ha="left", fontsize=13)
    figure.savefig(path, dpi=150)


def plot_run(folder: Path, circuit) -> list[str]:
    """Write every figure for the run in ``folder``; returns the file names written."""
    folder = Path(folder)
    names = list(circuit.names)
    model = load_model(folder / MODEL_FILE)
    rows = load_validation(folder)
    files = []
    if rows:
        plot_validation(rows, names, folder / "in_place_validation.png")
        files.append("in_place_validation.png")
    table_path = folder / COLD_TABLE_FILE
    if table_path.exists():
        table = json.loads(table_path.read_text(encoding="utf-8"))
        plot_ground(load_configurations(folder / "configurations.jsonl"), table, circuit,
                    folder / "in_place_ground.png")
        plot_powers(model, table, circuit, folder / "in_place_powers.png")
        files += ["in_place_ground.png", "in_place_powers.png"]
    plot_fit(model, rows, names, folder / "in_place_fit.png")
    files.append("in_place_fit.png")
    return files


if __name__ == "__main__":
    import sys

    from benes.core.heater_circuit import circuit_for
    from benes.core.network import BenesNetwork
    from benes.hardware.voltage_controller import BenesVoltageController
    from benes.measurements.in_place_model import MODEL_FOLDER
    from benes.paths import app_dir

    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
    else:
        runs = sorted(path for path in (app_dir() / "Results" / MODEL_FOLDER).iterdir() if path.is_dir())
        target = runs[-1]
    network = BenesNetwork()
    circuit = circuit_for(BenesVoltageController(tuple(network.switches)), network.switches)
    print("\n".join(str(target / name) for name in plot_run(target, circuit)))
