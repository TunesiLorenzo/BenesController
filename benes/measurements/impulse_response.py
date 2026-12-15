"""Finite heater-pulse capture and averaging.

An electrical impulse is implemented as a short, rectangular heater-power
pulse.  Repeating the pulse with a long low-level recovery gives enough SNR to
see the delayed thermal response without turning the aggressor into a square
wave whose next edge truncates the tail.
"""

from __future__ import annotations

import csv
import json
import math
import random
from pathlib import Path

from benes.measurements.timed_capture import capture_schedule
from benes.measurements.toggle_transient import notch_filter


def _pulse_average(values, rise_indices, pre, post):
    """Baseline-subtracted mean/std around complete rising-edge windows."""
    windows = []
    for index in rise_indices:
        if index - pre < 0 or index + post > len(values):
            continue
        window = values[index - pre:index + post]
        baseline = sum(window[:pre]) / pre
        windows.append([value - baseline for value in window])
    if not windows:
        return [], [], 0
    count = len(windows)
    mean = [sum(column) / count for column in zip(*windows)]
    std = [math.sqrt(sum((value - average) ** 2 for value in column) / count)
           for column, average in zip(zip(*windows), mean)]
    return mean, std, count


def _reaverage(result, values):
    period = result["sample_period_s"]
    pre, post = result["pre"], result["post"]
    rises = [index for number, (index, _seconds) in enumerate(result["events"]) if number % 2 == 0]
    mean, std, count = _pulse_average(values, rises, pre, post)
    return {**result, "values": list(values), "mean": mean, "std": std, "count": count,
            "time_ms": [(offset - pre) * period * 1000 for offset in range(pre + post)]}


def run_impulse_response(meter, controller, lows, highs, pulse_s, recovery_s, repeats,
                         pre_s=0.005, stop=None, progress=None, jitter_s=0.0, seed=None):
    """Apply repeated low->high->low pulses while continuously capturing the detector waveform.

    ``recovery_s`` is the minimum low-level time between pulses.  Optional
    random delay is added between pulses to decorrelate mechanical vibration.
    Previous heater voltages are restored even if capture fails.
    """
    if not math.isfinite(pulse_s) or not 0.002 <= pulse_s <= 5:
        raise ValueError("Pulse width must be between 2 ms and 5 s")
    if not math.isfinite(recovery_s) or not 0.002 <= recovery_s <= 30:
        raise ValueError("Recovery must be between 2 ms and 30 s")
    repeats = int(repeats)
    if not 1 <= repeats <= 10000:
        raise ValueError("Repeats must be between 1 and 10000")
    if not math.isfinite(jitter_s) or not 0 <= jitter_s <= 5:
        raise ValueError("Random extra delay must be between 0 and 5 s")
    if not math.isfinite(pre_s) or pre_s <= 0:
        raise ValueError("Pre-pulse baseline must be positive")
    if seed is None:
        seed = random.SystemRandom().randrange(2 ** 31)
    generator = random.Random(seed)
    names = tuple(lows)
    if not names or set(names) != set(highs):
        raise ValueError("Low and high levels must name the same heater(s)")

    previous = {name: controller.applied_voltages.get(name, controller.settings["voltage"][name])
                for name in names}
    events = []
    cursor = recovery_s
    for number in range(repeats):
        events.append((cursor, lambda levels=highs: controller.drive_unpaced(levels)))
        cursor += pulse_s
        events.append((cursor, lambda levels=lows: controller.drive_unpaced(levels)))
        cursor += recovery_s
        if number + 1 < repeats and jitter_s:
            cursor += generator.uniform(0, jitter_s)
    total_s = cursor
    try:
        controller.drive_unpaced(lows)
        # Blocks of whole pulses, so a transfer pause never lengthens a pulse.
        capture = capture_schedule(meter, total_s, events, lead_s=max(2 * pre_s, 0.01),
                                   initial=lambda: controller.drive_unpaced(lows), group=2,
                                   stop=stop, progress=progress)
    finally:
        restore_error = None
        for name, voltage in previous.items():
            try:
                controller.drive_voltage(name, voltage)
            except Exception as error:
                restore_error = restore_error or error
        if restore_error is not None:
            raise RuntimeError(f"Could not restore the pulsed heaters: {restore_error}")

    period = capture["sample_period_s"]
    if not period:
        raise RuntimeError("The detector returned no timed samples")
    shortest_level = min(pulse_s, recovery_s)
    if period > shortest_level / 4:
        raise RuntimeError(
            f"The detector trace is too sparse ({period * 1000:.3g} ms/sample for a "
            f"{shortest_level * 1000:g} ms shortest level); reduce repeats or the timing")
    pre = max(1, round(min(pre_s, recovery_s / 2) / period))
    # End just before the following pulse; the final recovery has the same size.
    post = max(2, int((pulse_s + recovery_s) / period) - 1)
    result = {
        **capture,
        "lows": dict(lows), "highs": dict(highs),
        "pulse_s": pulse_s, "recovery_s": recovery_s, "repeats": repeats,
        "jitter_s": jitter_s, "seed": seed, "pre": pre, "post": post,
        "completed_pulses": len(capture["events"]) // 2,
    }
    return _reaverage(result, capture["values"])


def notched_impulse_result(result, freqs, width_hz=1.0):
    """Return a display copy whose raw trace is notched and re-averaged."""
    values = notch_filter(result["values"], result["sample_period_s"], freqs, width_hz)
    return {**_reaverage(result, values),
            "notch": {"freqs_hz": list(freqs), "width_hz": width_hz}}


def summarize_impulse(result):
    """Peak, pulse-end value, recovery tail and signed response area."""
    mean, times = result["mean"], result["time_ms"]
    after = [index for index, value in enumerate(times) if value >= 0 and index < len(mean)]
    if not after:
        return {"peak_delta_adc": None, "peak_time_ms": None, "pulse_end_delta_adc": None,
                "tail_delta_adc": None, "area_adc_ms": None}
    peak = max(after, key=lambda index: abs(mean[index]))
    pulse_ms = result["pulse_s"] * 1000
    pulse_end = min(after, key=lambda index: abs(times[index] - pulse_ms))
    tail_start = pulse_ms + result["recovery_s"] * 1000 * 0.75
    tail = [mean[index] for index in after if times[index] >= tail_start]
    area = sum((mean[left] + mean[right]) * (times[right] - times[left]) / 2
               for left, right in zip(after, after[1:]))
    return {"peak_delta_adc": mean[peak], "peak_time_ms": times[peak],
            "pulse_end_delta_adc": mean[pulse_end],
            "tail_delta_adc": sum(tail) / len(tail) if tail else mean[after[-1]],
            "area_adc_ms": area}


def draw_impulse(axes, result, latency_ms=None, title=None, color="#2bb39a", baseline=None):
    """Draw the averaged response, early-time detail and the raw pulse train."""
    average, early, trace = axes
    for axis in axes:
        axis.clear()
    times, mean, count = result["time_ms"], result["mean"], result["count"]
    unit = result.get("signal_unit", "ADC")
    if mean:
        se = [value / math.sqrt(count) for value in result["std"]]
        for axis in (average, early):
            axis.plot(times, mean, color=color, linewidth=1.2, label=f"mean pulse response (n={count})")
            axis.fill_between(times, [value - error for value, error in zip(mean, se)],
                              [value + error for value, error in zip(mean, se)],
                              color=color, alpha=0.2, linewidth=0)
    if baseline is not None and baseline.get("mean"):
        baseline_count = baseline["count"]
        baseline_times = baseline["time_ms"]
        baseline_mean = baseline["mean"]
        baseline_se = [value / math.sqrt(baseline_count) for value in baseline["std"]]
        for axis in (average, early):
            axis.plot(baseline_times, baseline_mean, color="#ff9f6b", linewidth=1.0,
                      label=f"low-level noise baseline (n={baseline_count})")
            axis.fill_between(
                baseline_times,
                [value - error for value, error in zip(baseline_mean, baseline_se)],
                [value + error for value, error in zip(baseline_mean, baseline_se)],
                color="#ff9f6b", alpha=0.12, linewidth=0)
    pulse_ms = result["pulse_s"] * 1000
    for axis in (average, early):
        axis.axvspan(0, pulse_ms, color="#c792ea", alpha=0.12, label="aggressor high")
        axis.axvline(0, color="#9baec6", linewidth=0.8, linestyle="--")
        axis.axvline(pulse_ms, color="#c792ea", linewidth=0.8, linestyle="--")
        axis.axhline(0, color="#9baec6", linewidth=0.5)
        if latency_ms is not None:
            axis.axvline(latency_ms, color="#ff9f6b", linewidth=0.9, linestyle=":", label="edge latency (est.)")
        axis.set(xlabel="Time from pulse-on PC write [ms]", ylabel=f"Detector change [{unit}]")
        axis.grid(True, alpha=0.4)
        axis.legend(fontsize=7)
    average.set_title("Averaged impulse response (+/-1 s.e.)")
    early_limit = min(times[-1] if times else pulse_ms, max(20.0, pulse_ms + 5.0))
    early.set_xlim(left=times[0] if times else -1, right=early_limit)
    early.set_title(f"Early response (first {early_limit:g} ms)")

    period_ms = result["sample_period_s"] * 1000
    shown_s = min(result.get("elapsed_s", 0), 3 * (result["pulse_s"] + result["recovery_s"] + result.get("jitter_s", 0)))
    shown = min(len(result["values"]), max(1, round(shown_s / result["sample_period_s"])))
    trace.plot([index * period_ms for index in range(shown)], result["values"][:shown],
               color=color, linewidth=0.6)
    for number, (index, _seconds) in enumerate(result["events"]):
        if index >= shown:
            break
        trace.axvline(index * period_ms, color="#c792ea" if number % 2 else "#53dfbb",
                      linewidth=0.8, linestyle="--")
    trace.set(xlabel="Capture time [ms]", ylabel=f"Detector signal [{unit}]", title="Raw trace, first pulses")
    trace.grid(True, alpha=0.4)
    if title:
        average.figure.suptitle(title, fontsize=10)


def export_impulse_figure(result, path, latency_ms=None, title=None, baseline=None):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(15, 4.5), dpi=120)
    FigureCanvasAgg(figure)
    draw_impulse(figure.subplots(1, 3), result, latency_ms, title, baseline=baseline)
    figure.tight_layout()
    figure.savefig(path)
    return Path(path)


def save_impulse_response(result, folder, context=None):
    """Save the raw detector trace, write markers, averaged pulse and metadata."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    period = result["sample_period_s"]
    jumps = set(result["jump_indices"])
    with open(folder / "trace.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("index", "time_ms", "signal_value", "jump"))
        for index, value in enumerate(result["values"]):
            writer.writerow((index, f"{index * period * 1000:.4f}", value, int(index in jumps)))
    with open(folder / "events.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("event", "direction", "sample_index", "pc_time_s"))
        for number, (index, seconds) in enumerate(result["events"]):
            writer.writerow((number, "off" if number % 2 else "on", index, f"{seconds:.6f}"))
    with open(folder / "averaged.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("time_ms", "mean_delta_adc", "std_delta_adc", "se_delta_adc", "pulse_count"))
        for time_ms, mean, std in zip(result["time_ms"], result["mean"], result["std"]):
            writer.writerow((f"{time_ms:.4f}", f"{mean:.6f}", f"{std:.6f}",
                             f"{std / math.sqrt(result['count']):.6f}", result["count"]))
    settings = {key: result[key] for key in ("lows", "highs", "pulse_s", "recovery_s", "repeats",
                                             "completed_pulses", "sample_period_s", "elapsed_s",
                                             "skipped_bytes", "jitter_s", "seed")}
    settings.update(samples=len(result["values"]), averaged_pulses=result["count"],
                    signal_unit=result.get("signal_unit", "ADC"), detector=result.get("detector"),
                    jump_flags=len(result["jump_indices"]), summary=summarize_impulse(result),
                    note="t = 0 is the pulse-on PC write; USB and board latency delay the physical edge.",
                    **(context or {}))
    (folder / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return folder
