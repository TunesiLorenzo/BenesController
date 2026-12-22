"""Heater waveforms with a timed detector capture.

Toggles aggressor switches between two voltages while the detector (Arduino
A0 stream, or DSO-X captures in short blocks; see ``timed_capture``)
records, then averages the optical response around every edge. A response
with the victim heater's own time constant points to the shared stage
ground; a delayed, slower one points to thermal crosstalk.

t = 0 in the averages is the PC's serial write. USB buffering and the
voltage board add roughly a millisecond, with jitter, before the real edge.

Vibration that is phase-locked to the toggle survives averaging. A random
extra delay on every level (``jitter_s``) puts each edge at a random
vibration phase so it averages out. ``notch_filter`` removes narrow
vibration lines from a trace for display; it also takes a little out of
the real step where a toggle harmonic falls inside a notch.
"""

from __future__ import annotations

import csv
from datetime import datetime
import json
import math
from pathlib import Path
import random

from benes.measurements.timed_capture import capture_schedule

DEFAULT_NOTCH_HZ = (41.75, 83.5, 167.0)
DEFAULT_NOTCH_WIDTH_HZ = 1.0
RAMP_MIN_STEP_S = 0.002
RAMP_TARGET_STEP_V = 0.05
MAX_RAMP_COMMANDS = 100000


def plan_levels(names, low, high, calibration):
    """Return the low and high voltage of each switch.

    A blank ``high`` uses each switch's calibrated bar ("straight") voltage.
    """
    names = tuple(names)
    if not names:
        raise ValueError("Select at least one switch to toggle")
    low = float(low)
    if not math.isfinite(low):
        raise ValueError("Low voltage must be a number")
    lows, highs = {}, {}
    for name in names:
        if high is None or str(high).strip() == "":
            value = calibration[name]["straight"]
            if value is None:
                raise ValueError(f"{name} has no calibrated bar voltage; enter High [V]")
        else:
            value = float(high)
        if not math.isfinite(value):
            raise ValueError("High voltage must be a number")
        lows[name], highs[name] = low, float(value)
    return lows, highs


def validate_detector_baseline(reading, maximum_v):
    """Return the raw DSO-X mean, rejecting an unusable optical baseline."""
    mean_v = float(reading.raw_mean)
    maximum_v = float(maximum_v)
    if not math.isfinite(mean_v):
        raise RuntimeError("The DSO-X baseline is not finite")
    if abs(mean_v) > maximum_v:
        raise RuntimeError(
            f"DSO-X baseline {mean_v:.3g} V exceeds the configured {maximum_v:g} V maximum. "
            "The detector/photoreceiver may be saturated; reduce the Newport laser current or "
            "optical power, then restart the scan")
    return mean_v


def plan_random_light_paths(network, random_source=None):
    """Plan three random paths per input, one to each output-switch pair.

    The last Beneš stage contains the three switches serving outputs 1/2,
    3/4 and 5/6.  Choosing one output from every pair gives each input three
    distinct output switches, while choosing one of ``network.routes`` keeps
    the physical route random as well.
    """
    generator = random_source or random.SystemRandom()
    plans = []
    for source in range(network.size):
        destinations = [generator.choice(pair) for pair in ((0, 1), (2, 3), (4, 5))]
        generator.shuffle(destinations)
        for destination in destinations:
            routes = network.routes(source, destination)
            if not routes:
                raise RuntimeError(f"No physical path from input {source + 1} to output {destination + 1}")
            route = generator.choice(routes)
            plans.append({
                "input": source + 1,
                "output": destination + 1,
                "states": dict(route.states),
                "switches": tuple(name for name, _crossed in route.states),
            })
    return plans


def light_path_folder(parent, input_port, output_port, now=None) -> Path:
    """Create ``date-time-inputX-outputY`` below the user-selected parent."""
    moment = datetime.now() if now is None else now
    folder = Path(parent) / f"{moment:%Y%m%d-%H%M%S}-input{int(input_port)}-output{int(output_port)}"
    folder.mkdir(parents=True, exist_ok=False)
    return folder


def write_light_path_plan(parent, plans, now=None) -> Path:
    """Write one human-readable CSV containing every path planned for a run."""
    moment = datetime.now() if now is None else now
    parent = Path(parent)
    base = parent / f"{moment:%Y%m%d-%H%M%S}-light-paths"
    path = base.with_suffix(".csv")
    suffix = 2
    while path.exists():
        path = parent / f"{base.name}-{suffix}.csv"
        suffix += 1
    fields = ("order", "input", "output", "path_switches", "path_states", "path_voltages",
              "off_path_switches")
    with open(path, "x", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for order, plan in enumerate(plans, start=1):
            states = plan["states"]
            voltages = plan.get("voltages", {})
            writer.writerow({
                "order": order,
                "input": plan["input"],
                "output": plan["output"],
                "path_switches": " -> ".join(plan["switches"]),
                "path_states": "; ".join(
                    f"{name}={'cross' if crossed else 'bar'}" for name, crossed in states.items()),
                "path_voltages": "; ".join(
                    f"{name}={float(voltages[name]):g} V" for name in plan["switches"] if name in voltages),
                "off_path_switches": "; ".join(plan.get("aggressors", ())),
            })
    return path


def write_light_path_scan_settings(plan_file, settings) -> Path:
    """Write the settings shared by every path and aggressor in one random scan."""
    plan_file = Path(plan_file)
    path = plan_file.with_name(f"{plan_file.stem}-settings.json")
    payload = {"light_path_plan": plan_file.name, **dict(settings)}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def edge_average(values, edges, pre, post):
    """Mean and standard deviation of ``values`` around each edge index.

    Edges whose window would run off either end are skipped.
    """
    windows = [values[index - pre:index + post] for index in edges
               if index - pre >= 0 and index + post <= len(values)]
    if not windows:
        return [], [], 0
    count = len(windows)
    mean = [sum(column) / count for column in zip(*windows)]
    std = [math.sqrt(sum((value - average) ** 2 for value in column) / count)
           for column, average in zip(zip(*windows), mean)]
    return mean, std, count


def plan_level_durations(half_period_s, cycles, jitter_s=0.0, seed=None):
    """Length of each of the ``2 * cycles`` levels: the half-period plus a uniform 0…jitter delay.

    Returns (durations, seed); the seed is drawn when not given so the run can be reproduced.
    """
    if not math.isfinite(jitter_s) or not 0 <= jitter_s <= 5:
        raise ValueError("Jitter must be between 0 and 5 s")
    if seed is None:
        seed = random.SystemRandom().randrange(2 ** 31)
    generator = random.Random(seed)
    return [half_period_s + (generator.uniform(0, jitter_s) if jitter_s else 0.0)
            for _ in range(2 * int(cycles))], seed


def run_toggle_transient(meter, controller, lows, highs, half_period_s, cycles,
                         pre_s=0.005, stop=None, progress=None, jitter_s=0.0, seed=None):
    """Toggle ``lows`` → ``highs`` for ``cycles`` periods and average the edges.

    The switches start at low for one half-period of baseline. Each level
    then lasts the half-period plus a random 0…``jitter_s`` delay, so the
    averaging window (one half-period) never reaches the next edge. Their
    previous voltages are restored afterwards, also on error.
    """
    if not math.isfinite(half_period_s) or not 0.002 <= half_period_s <= 10:
        raise ValueError("Half-period must be between 2 ms and 10 s")
    cycles = int(cycles)
    if not 1 <= cycles <= 10000:
        raise ValueError("Cycles must be between 1 and 10000")
    durations, seed = plan_level_durations(half_period_s, cycles, jitter_s, seed)
    names = tuple(lows)
    previous = {name: controller.applied_voltages.get(name, controller.settings["voltage"][name])
                for name in names}
    starts, elapsed = [], half_period_s
    for duration in durations:
        starts.append(elapsed)
        elapsed += duration
    events = [(start, (lambda levels=(highs if step % 2 == 0 else lows): controller.drive_unpaced(levels)))
              for step, start in enumerate(starts)]
    try:
        controller.drive_unpaced(lows)
        # Blocks of whole low->high->low cycles; each later block starts
        # 2*pre before its first edge so no edge window spans two captures.
        capture = capture_schedule(meter, elapsed, events, lead_s=max(2 * pre_s, 0.01),
                                   initial=lambda: controller.drive_unpaced(lows), group=2,
                                   stop=stop, progress=progress)
    finally:
        restore_error = None
        for name, voltage in previous.items():
            try:
                controller.drive_voltage(name, voltage)
            except Exception as error:  # keep restoring the others
                restore_error = restore_error or error
        if restore_error is not None:
            raise RuntimeError(f"Could not restore the toggled switches: {restore_error}")
    period = capture["sample_period_s"]
    if not period:
        raise RuntimeError("The detector returned no timed samples")
    if period > half_period_s / 10:
        raise RuntimeError(
            f"The detector trace is too sparse ({period * 1000:.3g} ms/sample for a "
            f"{half_period_s * 1000:g} ms half-period); reduce cycles or the half-period")
    pre = max(1, round(min(pre_s, half_period_s / 2) / period))
    post = max(2, int(half_period_s / period) - 1)
    edges = [index for index, _ in capture["events"]]
    rising_mean, rising_std, rising_count = edge_average(capture["values"], edges[0::2], pre, post)
    falling_mean, falling_std, falling_count = edge_average(capture["values"], edges[1::2], pre, post)
    return {
        **capture,
        "lows": dict(lows), "highs": dict(highs),
        "half_period_s": half_period_s, "cycles": cycles,
        "jitter_s": jitter_s, "seed": seed,
        "completed_edges": len(edges),
        "pre": pre,
        "time_ms": [(offset - pre) * period * 1000 for offset in range(pre + post)],
        "rising": {"mean": rising_mean, "std": rising_std, "count": rising_count},
        "falling": {"mean": falling_mean, "std": falling_std, "count": falling_count},
    }


def triangle_ramp_parameters(low, high, ms_per_v, half_period_s=None):
    """Return ramp duration and steps; the rest of each half-period holds its endpoint."""
    low, high, ms_per_v = float(low), float(high), float(ms_per_v)
    if not all(map(math.isfinite, (low, high, ms_per_v))) or ms_per_v <= 0:
        raise ValueError("Ramp time per 1 V must be a positive, finite number of ms")
    if high - low < 0.02:
        raise ValueError("Triangle High must exceed Low by at least 0.02 V")
    ramp_s = (high - low) * ms_per_v / 1000
    if not 0.01 <= ramp_s <= 10:
        raise ValueError("Triangle rise/fall time must be between 10 ms and 10 s")
    if half_period_s is not None:
        half_period_s = float(half_period_s)
        if not math.isfinite(half_period_s) or not 0.002 <= half_period_s <= 10:
            raise ValueError("Half-period must be between 2 ms and 10 s")
        if ramp_s > half_period_s + 1e-12:
            raise ValueError(f"Ramp needs {ramp_s * 1000:g} ms, but half-period is "
                             f"{half_period_s * 1000:g} ms; increase Half-period or speed up Ramp")
    voltage_steps = math.ceil((high - low) / RAMP_TARGET_STEP_V)
    timed_steps = max(2, math.floor(ramp_s / RAMP_MIN_STEP_S))
    return ramp_s, max(2, min(voltage_steps, timed_steps))


def run_triangle_transient(meter, controller, low, high, ms_per_v, half_period_s, cycles,
                           name, pre_s=0.005, stop=None, progress=None):
    """Ramp one aggressor, then sample each endpoint through its full half-period."""
    ramp_s, steps = triangle_ramp_parameters(low, high, ms_per_v, half_period_s)
    cycles = int(cycles)
    if not 1 <= cycles <= 10000:
        raise ValueError("Cycles must be between 1 and 10000")
    if 2 * cycles * steps > MAX_RAMP_COMMANDS:
        raise ValueError("Too many ramp commands; reduce Cycles or increase ramp speed")
    previous = controller.applied_voltages.get(name, controller.settings["voltage"][name])
    drive = lambda voltage: controller.drive_unpaced({name: voltage})
    events, planned = [], []
    for cycle in range(cycles):
        rise_start = (2 * cycle + 1) * half_period_s
        for direction, start in ((1, rise_start), (-1, rise_start + half_period_s)):
            initial = low if direction == 1 else high
            events.append((start, lambda: None))  # mark the ramp start without an extra serial write
            planned.append((start, initial, False))
            for step in range(1, steps + 1):
                voltage = round(initial + direction * (high - low) * step / steps, 2)
                when = start + ramp_s * step / steps
                events.append((when, lambda value=voltage: drive(value)))
                planned.append((when, voltage, True))
    elapsed = (2 * cycles + 1) * half_period_s
    try:
        drive(low)
        capture = capture_schedule(meter, elapsed, events, lead_s=max(2 * pre_s, 0.01),
                                   initial=lambda: drive(low), group=2 * (steps + 1),
                                   stop=stop, progress=progress)
    finally:
        controller.drive_voltage(name, previous)
    period = capture["sample_period_s"]
    if not period:
        raise RuntimeError("The detector returned no timed samples")
    if period > ramp_s / 10:
        raise RuntimeError(
            f"The detector trace is too sparse ({period * 1000:.3g} ms/sample for a "
            f"{ramp_s * 1000:g} ms ramp); slow the ramp or reduce cycles")
    pre = max(1, round(min(pre_s, half_period_s / 2) / period))
    post = max(2, int(half_period_s / period) - 1)
    marks = capture["events"]
    starts = [mark for index, mark in enumerate(marks) if index % (steps + 1) == 0]
    rise_mean, rise_std, rise_count = edge_average(capture["values"],
                                                   [index for index, _ in starts[0::2]], pre, post)
    fall_mean, fall_std, fall_count = edge_average(capture["values"],
                                                   [index for index, _ in starts[1::2]], pre, post)
    return {
        **capture,
        "events": starts,
        "ramp_commands": [(when, fired, voltage) for (when, voltage, command), (_, fired)
                          in zip(planned, marks) if command],
        "lows": {name: low}, "highs": {name: high},
        "half_period_s": half_period_s, "cycles": cycles,
        "waveform": "triangle", "ramp_ms_per_v": ms_per_v,
        "ramp_duration_s": ramp_s, "ramp_steps": steps,
        "jitter_s": 0.0, "seed": None, "completed_edges": len(starts),
        "pre": pre,
        "time_ms": [(offset - pre) * period * 1000 for offset in range(pre + post)],
        "rising": {"mean": rise_mean, "std": rise_std, "count": rise_count},
        "falling": {"mean": fall_mean, "std": fall_std, "count": fall_count},
    }


def notch_filter(values, sample_period_s, freqs=DEFAULT_NOTCH_HZ, width_hz=DEFAULT_NOTCH_WIDTH_HZ):
    """Zero-phase FFT notch: remove ``width_hz`` around each frequency, with raised-cosine shoulders.

    Each end is extended by 1 s of point-reflected trace (continuous in
    value and slope) so the FFT wrap-around does not ring; the first and
    last ~0.5 s are still less clean. The mean (0 Hz) is kept. A 1 Hz notch
    removes >99 % of a stable line and costs a step ~0.6 % of its height as
    a slow ripple at the notch frequency.
    """
    import numpy as np

    data = np.asarray(values, dtype=float)
    if len(data) < 4 or not freqs:
        return data.tolist()
    pad = min(len(data) - 2, max(1, round(1.0 / sample_period_s)))
    padded = np.concatenate((2 * data[0] - data[pad:0:-1], data, 2 * data[-1] - data[-2:-pad - 2:-1]))
    spectrum = np.fft.rfft(padded)
    frequency = np.fft.rfftfreq(len(padded), sample_period_s)
    gain = np.ones_like(frequency)
    half = width_hz / 2
    for centre in freqs:
        distance = np.abs(frequency - centre)
        shoulder = (distance >= half) & (distance < width_hz)
        gain[distance < half] = 0.0
        gain[shoulder] *= 0.5 - 0.5 * np.cos(np.pi * (distance[shoulder] - half) / half)
    filtered = np.fft.irfft(spectrum * gain, n=len(padded))
    return filtered[pad:pad + len(data)].tolist()


def locked_notch_lines(result, freqs, width_hz=DEFAULT_NOTCH_WIDTH_HZ):
    """Split ``freqs`` into (safe, skipped) for this run.

    Without jitter the toggle is a strict square wave whose odd harmonics
    of 1/(2·half-period) carry the real step. A notch within ``width_hz`` of
    one of them cuts the step itself and leaves a ripple at that frequency
    (e.g. 41.67 Hz is the 25th harmonic of a 300 ms half-period), so those
    lines are skipped. With jitter the harmonics are smeared and every
    line is kept.
    """
    if result.get("jitter_s") or not result.get("half_period_s"):
        return tuple(freqs), ()
    toggle_hz = 1 / (2 * result["half_period_s"])
    safe, skipped = [], []
    for frequency in freqs:
        order = round((frequency / toggle_hz - 1) / 2) * 2 + 1  # nearest odd harmonic
        (skipped if abs(frequency - order * toggle_hz) < width_hz else safe).append(frequency)
    return tuple(safe), tuple(skipped)


def notched_result(result, freqs=DEFAULT_NOTCH_HZ, width_hz=DEFAULT_NOTCH_WIDTH_HZ):
    """Copy of ``result`` with the trace notch-filtered and the edges re-averaged.

    Lines that coincide with the toggle's own harmonics are skipped (see
    ``locked_notch_lines``) and listed in ``result["notch"]["skipped_hz"]``.
    """
    freqs, skipped = locked_notch_lines(result, freqs, width_hz)
    values = notch_filter(result["values"], result["sample_period_s"], freqs, width_hz)
    pre = result["pre"]
    post = len(result["time_ms"]) - pre
    edges = [index for index, _ in result["events"]]
    averaged = {}
    for key, chosen in (("rising", edges[0::2]), ("falling", edges[1::2])):
        mean, std, count = edge_average(values, chosen, pre, post)
        averaged[key] = {"mean": mean, "std": std, "count": count}
    return {**result, **averaged, "values": values,
            "notch": {"freqs_hz": list(freqs), "skipped_hz": list(skipped), "width_hz": width_hz}}


def load_saved_result(folder):
    """Rebuild a run's result dict from trace.csv, edges.csv, averaged.csv and settings.json."""
    folder = Path(folder)
    settings = json.loads((folder / "settings.json").read_text(encoding="utf-8"))
    values, jumps = [], []
    with open(folder / "trace.csv", encoding="utf-8") as handle:
        next(handle)
        for index, line in enumerate(handle):
            cells = line.split(",")
            if len(cells) < 4:
                continue
            values.append(float(cells[2]))
            if cells[3].strip() not in ("0", ""):
                jumps.append(index)
    with open(folder / "edges.csv", newline="", encoding="utf-8") as handle:
        events = [(int(row["sample_index"]), float(row["pc_time_s"])) for row in csv.DictReader(handle)]
    with open(folder / "averaged.csv", newline="", encoding="utf-8") as handle:
        averaged = list(csv.DictReader(handle))
    time_ms = [float(row["time_ms"]) for row in averaged]

    def edge(key):
        return {"mean": [float(row[f"{key}_mean"]) for row in averaged if row[f"{key}_mean"] != ""],
                "std": [float(row[f"{key}_std"]) for row in averaged if row[f"{key}_std"] != ""],
                "count": settings.get(f"{key}_edges", 0)}

    return {**settings, "values": values, "jump_indices": jumps, "events": events, "time_ms": time_ms,
            "pre": sum(1 for value in time_ms if value < -1e-9), "rising": edge("rising"),
            "falling": edge("falling")}


SCAN_SUBFOLDER = "aggressor_toggle"


def scan_folder(dataset_root, fallback_root, kind, output) -> Path:
    """New timestamped folder in the dataset's ``aggressor_toggle`` (or the fallback)."""
    parent = (Path(dataset_root) / SCAN_SUBFOLDER if dataset_root is not None
              else Path(fallback_root) / "Toggle_transient")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = parent / f"{stamp}_{kind}_out{output if output is not None else 'current'}"
    folder.mkdir(parents=True, exist_ok=False)
    return folder


def switch_folder_name(name) -> str:
    return str(name).replace(".", "_")


def decompose(result):
    """Baseline-subtracted edges and their antisymmetric/symmetric parts.

    A steady two-level toggle mirrors exactly, so (rise − fall)/2 is the
    toggle response and (rise + fall)/2 is everything that does not flip
    with it: fringe curvature, switching disturbances or locked vibration.
    """
    pre = result["pre"]
    parts = {}
    for key in ("rising", "falling"):
        mean = result[key]["mean"]
        baseline = sum(mean[:pre]) / pre if mean else 0.0
        parts[key] = [value - baseline for value in mean]
    rise, fall = parts["rising"], parts["falling"]
    length = min(len(rise), len(fall))
    parts["anti"] = [(rise[i] - fall[i]) / 2 for i in range(length)]
    parts["sym"] = [(rise[i] + fall[i]) / 2 for i in range(length)]
    return parts


def summarize(result) -> dict:
    """Optical change near the end of each half-period and the largest symmetric excursion."""
    parts = decompose(result)
    anti, sym = parts["anti"], parts["sym"]
    if not anti:
        return {"anti_step_adc": None, "anti_step_se_adc": None, "sym_peak_adc": None, "sym_peak_ms": None}
    tail = slice(result["pre"] + 3 * (len(anti) - result["pre"]) // 4, len(anti))
    tail_values = anti[tail] or anti[result["pre"]:] or anti
    if tail.start >= tail.stop:
        tail = slice(max(0, len(anti) - len(tail_values)), len(anti))
    rising, falling = result["rising"], result["falling"]
    se = [math.hypot(rising["std"][i] / math.sqrt(rising["count"]),
                     falling["std"][i] / math.sqrt(falling["count"])) / 2
          for i in range(tail.start, tail.stop)]
    # Neighbouring samples are correlated, so report the typical per-sample error, not its mean's.
    peak = max(range(result["pre"], len(sym)), key=lambda i: abs(sym[i]), default=None)
    return {
        "anti_step_adc": sum(tail_values) / len(tail_values),
        "anti_step_se_adc": sum(se) / len(se) if se else None,
        "sym_peak_adc": None if peak is None else sym[peak],
        "sym_peak_ms": None if peak is None else result["time_ms"][peak],
    }


def draw_toggle(axes, result, markers=None, title=None, colors=None):
    """Draw averaged edges, their decomposition and the raw trace on three axes."""
    colors = {"rise": "#2bb39a", "fall": "#ff9f6b", "edge": "#9baec6", "self": "#53dfbb", "xt": "#c792ea",
              **(colors or {})}
    edges, split, trace = axes
    for axis in axes:
        axis.clear()
    parts = decompose(result)
    unit = result.get("signal_unit", "ADC")
    for key, color, label in (("rising", colors["rise"], "low→high"), ("falling", colors["fall"], "high→low")):
        count = result[key]["count"]
        if not parts[key]:
            continue
        sigma = [deviation / math.sqrt(count) for deviation in result[key]["std"]]
        edges.plot(result["time_ms"], parts[key], color=color, linewidth=1.2, label=f"{label} (n={count})")
        edges.fill_between(result["time_ms"], [d - s for d, s in zip(parts[key], sigma)],
                           [d + s for d, s in zip(parts[key], sigma)], color=color, alpha=0.2, linewidth=0)
    times = result["time_ms"][:len(parts["anti"])]
    split.plot(times, parts["anti"], color=colors["rise"], linewidth=1.2, label="(rise − fall)/2: toggle response")
    split.plot(times, parts["sym"], color=colors["fall"], linewidth=1.0, label="(rise + fall)/2: non-flipping")
    for axis in (edges, split):
        axis.axvline(0, color=colors["edge"], linewidth=0.8, linestyle="--")
        axis.axhline(0, color=colors["edge"], linewidth=0.5)
        if markers is not None:
            latency, self_tau, crosstalk_tau = markers
            for position, color, text in ((latency, colors["edge"], "edge (est.)"),
                                          (latency + self_tau, colors["self"], "ground shift τ"),
                                          (latency + crosstalk_tau, colors["xt"], "crosstalk τ")):
                axis.axvline(position, color=color, linewidth=1.0, linestyle=":")
                axis.text(position, 1.0, f" {text}", transform=axis.get_xaxis_transform(),
                          rotation=90, va="top", ha="right", fontsize=7, color=color)
        axis.set_xlabel("Time from ramp start [ms]" if result.get("waveform") == "triangle"
                        else "Time from PC write [ms]")
        axis.grid(True, alpha=0.4)
        axis.legend(fontsize=7)
    triangle = result.get("waveform") == "triangle"
    edges.set(ylabel=f"Δ {unit} from pre-{'ramp' if triangle else 'edge'} level",
              title=f"Averaged {'ramps' if triangle else 'edges'} (±1 s.e.)")
    split.set(ylabel=f"Δ {unit}", title="Toggle response vs non-flipping part")
    period_ms = result["sample_period_s"] * 1000
    shown = min(len(result["values"]), max(1, int(result["half_period_s"] * 9 / result["sample_period_s"])))
    trace.plot([index * period_ms for index in range(shown)], result["values"][:shown],
               color=colors["rise"], linewidth=0.6)
    for number, (index, _) in enumerate(result["events"]):
        if index >= shown:
            break
        trace.axvline(index * period_ms, color=colors["fall"] if number % 2 else colors["self"],
                      linewidth=0.8, linestyle="--")
    trace.set(xlabel="Time [ms]", ylabel=f"Detector signal [{unit}]", title="Raw trace, first periods")
    trace.grid(True, alpha=0.4)
    if title:
        edges.figure.suptitle(title, fontsize=10)


def export_figure(result, path, markers=None, title=None) -> Path:
    """Save the three-panel toggle figure as a PNG without a GUI backend."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(15, 4.5), dpi=120)
    FigureCanvasAgg(figure)
    draw_toggle(figure.subplots(1, 3), result, markers, title)
    figure.tight_layout()
    figure.savefig(path)
    return Path(path)


def write_scan_summary(folder, rows, markers=None, notch=None, signal_unit="ADC", waveform="square") -> None:
    """Summary CSV plus a bar chart of each aggressor's optical change and non-flipping peak."""
    folder = Path(folder)
    fields = ("aggressor", "low_v", "high_v", "anti_step_adc", "anti_step_se_adc", "sym_peak_adc", "sym_peak_ms",
              "rising_edges", "falling_edges", "jump_flags", "folder", "error")
    with open(folder / "summary.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: ("" if row.get(key) is None else row.get(key)) for key in fields})
    measured = [row for row in rows if row.get("anti_step_adc") is not None]
    if not measured:
        return
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(max(6, 0.8 * len(measured) + 3), 4), dpi=120)
    FigureCanvasAgg(figure)
    axis = figure.subplots()
    positions = range(len(measured))
    axis.bar([p - 0.2 for p in positions], [row["anti_step_adc"] for row in measured], width=0.4,
             yerr=[row["anti_step_se_adc"] or 0 for row in measured], color="#2bb39a",
             label=("end-of-ramp optical change (rise − fall)/2" if waveform == "triangle"
                    else "settled toggle step (rise − fall)/2"))
    axis.bar([p + 0.2 for p in positions], [row["sym_peak_adc"] for row in measured], width=0.4,
             color="#ff9f6b", label="largest non-flipping excursion")
    axis.set_xticks(list(positions), [row["aggressor"] for row in measured])
    axis.axhline(0, color="#888", linewidth=0.6)
    axis.set(xlabel="Aggressor switch", ylabel=f"Δ {signal_unit}",
             title="Aggressor triangular scan" if waveform == "triangle" else "Aggressor toggle scan")
    axis.grid(True, axis="y", alpha=0.4)
    axis.legend(fontsize=8)
    figure.tight_layout()
    figure.savefig(folder / "summary.png")
    write_scan_overlay(folder, markers)
    if notch is not None:
        write_scan_overlay(folder, markers, notch=notch)


def _read_averaged(path):
    """(time_ms, toggle_response, non_flipping) columns of a saved averaged.csv."""
    times, anti, sym = [], [], []
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row.get("toggle_response") in (None, "") or row.get("non_flipping") in (None, ""):
                continue
            times.append(float(row["time_ms"]))
            anti.append(float(row["toggle_response"]))
            sym.append(float(row["non_flipping"]))
    return times, anti, sym


def _smooth(values, width):
    """Centered moving average; keeps the length, shrinks the window at the ends."""
    if width <= 1:
        return list(values)
    half = width // 2
    sums = [0.0]
    for value in values:
        sums.append(sums[-1] + value)
    return [(sums[min(len(values), i + half + 1)] - sums[max(0, i - half)])
            / (min(len(values), i + half + 1) - max(0, i - half)) for i in range(len(values))]


def scan_runs(folder):
    """[(aggressor label, averaged.csv path)] of a scan folder, in summary.csv order when present."""
    folder = Path(folder)
    runs = []
    summary = folder / "summary.csv"
    if summary.is_file():
        with open(summary, newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                path = folder / (row.get("folder") or "") / "averaged.csv"
                if row.get("folder") and path.is_file():
                    runs.append((row["aggressor"], path))
    if not runs:
        runs = [(child.name.replace("_", "."), child / "averaged.csv")
                for child in sorted(folder.iterdir()) if (child / "averaged.csv").is_file()]
    return runs


def write_scan_overlay(folder, markers=None, smooth_ms=0.2, zoom_ms=20.0, notch=None):
    """Overlay every aggressor of a scan on shared axes with a legend outside the plot.

    Reads the saved ``averaged.csv`` files, so it also works on old scans.
    Panels: toggle response over the whole half-period, the same zoomed on
    the first ``zoom_ms`` (ground shift), and the non-flipping part.
    With ``notch`` = (freqs, width_hz) each trace is notch-filtered and
    re-averaged first, and the figure is saved as ``overlay_notch.png``.
    Returns the PNG path, or None when the folder holds no runs.
    """
    folder = Path(folder)
    runs = scan_runs(folder)
    if not runs:
        return None
    try:
        run_settings = json.loads((runs[0][1].parent / "settings.json").read_text(encoding="utf-8"))
        signal_unit = run_settings.get("signal_unit", "ADC")
        triangle = run_settings.get("waveform") == "triangle"
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        signal_unit = "ADC"
        triangle = False
    from matplotlib import colormaps
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    palette = colormaps["tab10" if len(runs) <= 10 else "tab20"]
    figure = Figure(figsize=(17, 5), dpi=120)
    FigureCanvasAgg(figure)
    full, zoom, sym_axis = figure.subplots(1, 3)
    lines, applied, skipped = [], set(), set()
    for number, (label, path) in enumerate(runs):
        if notch is None:
            times, anti, sym = _read_averaged(path)
        else:
            filtered = notched_result(load_saved_result(path.parent), *notch)
            applied.update(filtered["notch"]["freqs_hz"])
            skipped.update(filtered["notch"]["skipped_hz"])
            parts = decompose(filtered)
            anti, sym = parts["anti"], parts["sym"]
            times = filtered["time_ms"][:len(anti)]
        if len(times) < 2:
            continue
        width = max(1, round(smooth_ms / (times[1] - times[0])))
        color = palette(number % palette.N)
        line, = full.plot(times, _smooth(anti, width), color=color, linewidth=1.1, label=label)
        cut = [i for i, t in enumerate(times) if t <= zoom_ms]
        zoom.plot([times[i] for i in cut], _smooth([anti[i] for i in cut], width), color=color, linewidth=1.1)
        sym_axis.plot(times, _smooth(sym, width), color=color, linewidth=1.1)
        lines.append(line)
    response = "Ramp response" if triangle else "Toggle response"
    for axis, title in ((full, f"{response} (rise − fall)/2"),
                        (zoom, f"{response}, first {zoom_ms:g} ms"),
                        (sym_axis, "Non-flipping part (rise + fall)/2")):
        axis.axvline(0, color="#888", linewidth=0.8, linestyle="--")
        axis.axhline(0, color="#888", linewidth=0.5)
        if markers is not None:
            latency, self_tau, crosstalk_tau = markers
            for position, color, text in ((latency, "#888", "edge (est.)"),
                                          (latency + self_tau, "#2bb39a", "ground shift τ"),
                                          (latency + crosstalk_tau, "#9b59b6", "crosstalk τ")):
                if axis is zoom and position > zoom_ms:
                    continue
                axis.axvline(position, color=color, linewidth=1.0, linestyle=":")
                axis.text(position, 1.0, f" {text}", transform=axis.get_xaxis_transform(),
                          rotation=90, va="top", ha="right", fontsize=7, color=color)
        axis.set(xlabel="Time from ramp start [ms]" if triangle else "Time from PC write [ms]",
                 ylabel=f"Δ {signal_unit}", title=title)
        axis.grid(True, alpha=0.4)
    zoom.set_xlim(right=zoom_ms)
    figure.legend(handles=lines, title="Aggressor", loc="center left", bbox_to_anchor=(0.87, 0.5),
                  fontsize=9, title_fontsize=9, frameon=False)
    filtering = f"{smooth_ms:g} ms moving average"
    if notch is not None:
        filtering += (f" · notch {', '.join(f'{value:g}' for value in sorted(applied)) or 'none'} Hz"
                      f" (width {notch[1]:g} Hz)")
        if skipped:
            filtering += (f" · skipped {', '.join(f'{value:g}' for value in sorted(skipped))} Hz"
                          " (on a toggle harmonic, no jitter)")
    figure.suptitle(f"{folder.name} · all aggressors · {filtering}", fontsize=10)
    figure.tight_layout(rect=(0, 0, 0.86, 0.96))
    path = folder / ("overlay.png" if notch is None else "overlay_notch.png")
    figure.savefig(path)
    return path


def _markers_from_settings(folder):
    for _label, path in scan_runs(folder):
        try:
            values = json.loads((path.parent / "settings.json").read_text(encoding="utf-8")).get("markers_ms")
        except (OSError, ValueError):
            continue
        if values:
            return values.get("latency", 0.0), values.get("self_tau", 0.0), values.get("crosstalk_tau", 0.0)
    return None


def save_toggle_transient(result, folder: Path, context=None) -> Path:
    """Write the full trace, edge marks and averages into ``folder``."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    period = result["sample_period_s"]
    jumps = set(result["jump_indices"])
    with open(folder / "trace.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("index", "time_ms", "signal_value", "jump"))
        for index, value in enumerate(result["values"]):
            writer.writerow((index, f"{index * period * 1000:.4f}", value, int(index in jumps)))
    with open(folder / "edges.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("edge", "direction", "sample_index", "pc_time_s"))
        for number, (index, seconds) in enumerate(result["events"]):
            writer.writerow((number, "rising" if number % 2 == 0 else "falling", index, f"{seconds:.6f}"))
    with open(folder / "averaged.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("time_ms", "rising_mean", "rising_std", "falling_mean", "falling_std",
                         "toggle_response", "non_flipping"))
        rising, falling = result["rising"], result["falling"]
        parts = decompose(result)
        for row, time_ms in enumerate(result["time_ms"]):
            cells = [f"{time_ms:.4f}"]
            for edge in (rising, falling):
                cells += ([f"{edge['mean'][row]:.4f}", f"{edge['std'][row]:.4f}"]
                          if row < len(edge["mean"]) else ["", ""])
            cells += [f"{parts[key][row]:.4f}" if row < len(parts[key]) else "" for key in ("anti", "sym")]
            writer.writerow(cells)
    if "ramp_commands" in result:
        with open(folder / "voltage_ramp.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(("planned_time_s", "actual_pc_time_s", "voltage_v"))
            writer.writerows(result["ramp_commands"])
    settings = {key: result[key] for key in ("lows", "highs", "half_period_s", "cycles", "completed_edges",
                                             "sample_period_s", "elapsed_s", "skipped_bytes")}
    settings.update(jitter_s=result.get("jitter_s", 0.0), seed=result.get("seed"),
                    captures=result.get("captures", 1), block_starts=result.get("block_starts", [0]),
                    signal_unit=result.get("signal_unit", "ADC"), detector=result.get("detector"),
                    waveform=result.get("waveform", "square"), ramp_ms_per_v=result.get("ramp_ms_per_v"),
                    ramp_duration_s=result.get("ramp_duration_s"), ramp_steps=result.get("ramp_steps"))
    settings.update(samples=len(result["values"]), jump_flags=len(result["jump_indices"]),
                    rising_edges=result["rising"]["count"], falling_edges=result["falling"]["count"],
                    summary=summarize(result),
                    note=("t = 0 marks the planned start of each ramp; voltage commands follow at "
                          "timed intervals. Their actual PC write times are in voltage_ramp.csv."
                          if result.get("waveform") == "triangle" else
                          "t = 0 is the PC serial write; USB and board latency delay the real edge."),
                    **(context or {}))
    (folder / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return folder


def main(argv=None):
    """Regenerate overlay.png (and with --notch, overlay_notch.png) for saved scans."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m benes.measurements.toggle_transient", description=main.__doc__)
    parser.add_argument("folders", nargs="+", help="a scan folder, or a folder of scans (e.g. aggressor_toggle)")
    parser.add_argument("--notch", nargs="*", type=float, metavar="HZ",
                        help="also write overlay_notch.png; without values uses "
                             + " ".join(f"{value:g}" for value in DEFAULT_NOTCH_HZ) + " Hz")
    parser.add_argument("--width", type=float, default=DEFAULT_NOTCH_WIDTH_HZ, help="notch width in Hz")
    arguments = parser.parse_args(argv)
    notch = None
    if arguments.notch is not None:
        notch = (tuple(arguments.notch) or DEFAULT_NOTCH_HZ, arguments.width)
    for argument in arguments.folders:
        root = Path(argument)
        targets = [root] if (root / "summary.csv").is_file() else [
            child for child in sorted(root.iterdir()) if child.is_dir() and (child / "summary.csv").is_file()]
        for target in targets:
            markers = _markers_from_settings(target)
            print(write_scan_overlay(target, markers) or f"{target}: no runs")
            if notch is not None:
                print(write_scan_overlay(target, markers, notch=notch))


if __name__ == "__main__":
    main()
