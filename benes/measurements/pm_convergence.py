"""Live convergence view of a Power Meter (New) joint table calibration.

``run_pm_calibration`` emits plain snapshots (see ``pm_calibration._snapshot``).
``ConvergenceHistory`` accumulates them and ``draw_convergence`` renders four
panels: the routing loss trend, the per-round voltage change against the
convergence tolerance, the latest measured scan, and the present leakage of
every table coordinate with the verification verdict.
"""

from __future__ import annotations

import math

BAR_COLOR = "tab:orange"
CROSS_COLOR = "tab:blue"
STATE_COLORS = (("bar", BAR_COLOR), ("cross", CROSS_COLOR))
FLOOR = 1e-5


class ConvergenceHistory:
    def __init__(self, names, tolerance_v):
        self.names = list(names)
        self.tolerance_v = tolerance_v
        self.updates = []
        self.round_ends = []
        self.restarts = []
        self.objectives = {}
        self.estimates = {}
        self.loss_history = []
        self.changes = []
        self.latest = None
        self.verification = None
        self.initialized = 0

    def record(self, snapshot):
        event = snapshot["event"]
        self.loss_history = list(snapshot.get("loss_history", self.loss_history))
        self.changes = list(snapshot.get("changes", self.changes))
        self.estimates = snapshot.get("estimates", self.estimates)
        if "objectives" in snapshot:
            self.objectives = snapshot["objectives"]
        if event == "init":
            self.initialized += 1
            self.latest = snapshot
        elif event == "switch":
            values = [value for pair in self.objectives.values() for value in pair.values()
                      if value is not None and math.isfinite(value)]
            mean = sum(values) / len(values) if values else None
            self.updates.append((snapshot["round"], snapshot["name"], mean))
            self.latest = snapshot
        elif event == "round":
            self.round_ends.append((len(self.updates), snapshot["round"]))
        elif event == "verification":
            self.verification = snapshot
        elif event == "restart":
            self.restarts.append(len(self.updates))


def _positive(value):
    return max(FLOOR, value) if value is not None and math.isfinite(value) else None


def _loss_panel(axis, history):
    if history.updates:
        xs = range(1, len(history.updates) + 1)
        ys = [_positive(mean) for _, _, mean in history.updates]
        axis.plot(xs, ys, ".-", color="tab:green", label="mean leakage of all 24 coordinates")
    for index, (end, number) in enumerate(history.round_ends):
        axis.axvline(end + 0.5, color="0.6", linestyle=":", linewidth=1)
        loss = history.loss_history[index] if index < len(history.loss_history) else None
        if _positive(loss) is not None:
            axis.plot(end, _positive(loss), "D", color="black", markersize=5,
                      label="end-of-round loss" if index == 0 else None)
        axis.annotate(f"R{number}", (end + 0.5, 1), xycoords=("data", "axes fraction"),
                      xytext=(2, -12), textcoords="offset points", fontsize=8, color="0.4")
    for start in history.restarts:
        axis.axvline(start + 0.5, color="tab:red", linestyle="--", linewidth=1)
    if history.updates:
        axis.set_yscale("log")
    axis.set(title="Routing leakage (wrong-output / total power)", xlabel="MZI updates", ylabel="Fraction")
    axis.grid(True, which="both", alpha=0.3)
    if history.updates:
        axis.legend(fontsize=7, loc="upper right")
    else:
        axis.text(0.5, 0.5, f"Initializing: {history.initialized}/{len(history.names)} coarse scans",
                  transform=axis.transAxes, ha="center", va="center", color="0.4")


def _change_panel(axis, history):
    changes = [(index + 1, value) for index, value in enumerate(history.changes)
               if value is not None and math.isfinite(value)]
    if changes:
        colors = ["tab:green" if index > 1 and value <= history.tolerance_v else "tab:gray"
                  for index, value in changes]
        axis.bar([index for index, _ in changes], [max(value, 0.005) for _, value in changes], color=colors)
        axis.set_xticks([index for index, _ in changes])
    axis.axhline(history.tolerance_v, color="tab:red", linestyle="--", linewidth=1,
                 label=f"tolerance {history.tolerance_v:g} V")
    if changes:
        axis.set_yscale("log")
    axis.set(title="Largest table change per round (green: stable)", xlabel="Round", ylabel="|ΔV| [V]")
    axis.grid(True, which="both", axis="y", alpha=0.3)
    axis.legend(fontsize=7, loc="upper right")


def _scan_panel(axis, history):
    snapshot = history.latest
    if snapshot is None:
        axis.text(0.5, 0.5, "No scan yet", transform=axis.transAxes, ha="center", va="center", color="0.4")
        axis.set(title="Latest measurement")
        return
    name = snapshot["name"]
    if snapshot["event"] == "init":
        points = snapshot.get("scan", [])
        if points:
            axis.plot([v for v, _ in points], [o for _, o in points], "o", color="tab:green",
                      label="measured (both input arms)")
        fringe = snapshot.get("fringe")
        if fringe and points:
            low, high = min(v for v, _ in points), max(v for v, _ in points)
            grid = [low + (high - low) * index / 200 for index in range(201)]
            axis.plot(grid, [fringe["offset"] + fringe["cosine"] * math.cos(fringe["frequency_v2"] * v * v)
                             + fringe["sine"] * math.sin(fringe["frequency_v2"] * v * v) for v in grid],
                      "-", color="0.5", linewidth=1, label="fitted fringe (in V²)")
        for state, color in STATE_COLORS:
            voltage = snapshot.get("proposal", {}).get(state)
            if voltage is not None:
                axis.axvline(voltage, color=color, linestyle="--", label=f"{state} proposal {voltage:.2f} V")
        title = f"{name}: coarse identification scan"
    else:
        for state, color in STATE_COLORS:
            points = sorted(snapshot.get("scan", {}).get(state, []))
            if points:
                axis.plot([v for v, _ in points], [_positive(o) for _, o in points], ".-", color=color,
                          alpha=0.8, label=f"{state} contexts")
            voltage = snapshot.get("estimates", {}).get(name, {}).get(state)
            if voltage is not None:
                axis.axvline(voltage, color=color, linestyle="--", label=f"{state} → {voltage:.2f} V")
        axis.set_yscale("log")
        title = f"{name}: round {snapshot['round']} refinement scan"
    axis.set(title=title, xlabel="Voltage [V]", ylabel="Wrong-output / total power")
    axis.grid(True, which="both", alpha=0.3)
    axis.legend(fontsize=7, loc="best")


def _leakage_panel(axis, history):
    names = history.names
    width = 0.38
    for offset, (state, color) in zip((-width / 2, width / 2), STATE_COLORS):
        values = [_positive(history.objectives.get(name, {}).get(state)) for name in names]
        indices = [index for index, value in enumerate(values) if value is not None]
        axis.bar([index + offset for index in indices], [values[index] for index in indices],
                 width=width, color=color, label=state)
    axis.set_xticks(range(len(names)))
    axis.set_xticklabels(names, rotation=60, fontsize=7)
    axis.set_yscale("log")
    axis.set_ylim(FLOOR, 1)
    title = "Current leakage per coordinate"
    verification = history.verification
    if verification is not None:
        failing = set()
        parts = []
        for kind, label in (("adjacent", "switch"), ("routes", "36 routes"), ("held_out", "held-out")):
            groups = [group for group in verification["checks"] if group["kind"] == kind]
            if not groups:
                continue
            passed = sum(group["passed"] for group in groups)
            readings = sum(group["readings_passed"] for group in groups)
            total = sum(group["readings"] for group in groups)
            parts.append(f"{label} {readings}/{total}")
            failing.update(group["name"] for group in groups if not group["passed"] and group["name"])
        verdict = "PASS" if verification["passed"] else "FAIL"
        if not verification["labels_resolved"]:
            parts.insert(0, "labels unresolved")
        title = f"R{verification['round']} verification {verdict}\n" + ", ".join(parts)
        for label in axis.get_xticklabels():
            if label.get_text() in failing:
                label.set_color("tab:red")
    axis.set(title=title, ylabel="Wrong-output / total power")
    axis.grid(True, which="both", axis="y", alpha=0.3)
    axis.legend(fontsize=7, loc="upper right")


def draw_convergence(figure, history):
    figure.clear()
    axes = figure.subplots(2, 2)
    _loss_panel(axes[0][0], history)
    _change_panel(axes[0][1], history)
    _scan_panel(axes[1][0], history)
    _leakage_panel(axes[1][1], history)
    figure.tight_layout()
