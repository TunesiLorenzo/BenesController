"""Thermal coupling κ from aggressor toggles with the victim MZI at quadrature.

For each victim a probe (``mzi_probing.plan_crosstalk``) lights one input,
reads one output through the JDSU and keeps every aggressor's own light away
from the detector (leak order). The victim is then biased at quadrature, where
the detected light is linear in its phase:

1. Bright and dark levels are read at the victim's calibrated voltages, and a
   bisection between them finds the voltage at the mid level.
2. The local slope is measured in detector-signal units per mW of *victim heater power*, by
   reading the level a little below and above the quadrature power (powers
   from the heater circuit). Any change of the light can then be expressed as
   the victim heater power that would cause it, with no phase sign to track.

Each aggressor is toggled between its two calibrated states while the DSO-X
records a waveform (``toggle_transient``). In victim-power units:

- the step just after the edge is electrical (shared stage ground); the circuit
  predicts it as the victim's own power change ΔP_victim;
- the settled step is electrical plus heat;
- κ = (settled − ΔP_victim) / ΔP_aggressor, the share of the aggressor's heater
  power that reaches the victim as heat. ΔP_aggressor also comes from the
  circuit, so the aggressor's own ground drop is accounted for.

The slow part is fitted with one exponential, c + a·(1 − exp(−t/τ)). Its
asymptote c + a replaces the measured settled step when the half-period is
too short for the heat to settle (τ > half-period / 5).
"""

from __future__ import annotations

import csv
import json
import math
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

from benes.hardware.hp8152a import HPRangeUnavailable, RANGES_DBM
from benes.measurements.arduino_hp_range import DEFAULT_HIGH_ADC, DEFAULT_RANGE_SETTLE_S
from benes.measurements.measurement_control import check_stop, wait
from benes.measurements.mzi_fit import MZIFit, fit_mzi_response
from benes.measurements.mzi_probing import stage_distance
from benes.measurements.toggle_transient import (decompose, export_figure, run_toggle_transient,
                                                 save_toggle_transient, summarize, switch_folder_name)

FOLDER = "thermal_coupling"
# Bisection steps between the bright and dark voltage: 0.1 V span / 2^8 ≈ 4 mV.
QUADRATURE_STEPS = 8
# Power step either side of quadrature for the slope: ≈ 0.2 rad for x_π ≈ 25 mW, still linear.
SLOPE_DELTA_MW = 1.5
# The victim must swing the reading by at least this much to be measured.
MIN_SWING_ADC = 5.0
DEFAULT_LEVEL_S = 0.25
DEFAULT_SETTLE_S = 0.3
DEFAULT_FAST_WINDOW_MS = (3.0, 15.0)
# When the electrical edge lands after the PC write (USB and board latency) [ms].
DEFAULT_EDGE_MS = 1.0
# Exponential time constants tried for the slow part [ms].
# A pair is optical crosstalk, not κ, when its probe carries light through the aggressor (leak order up
# to this) and at least INSTANT_FRACTION of its unexplained step is already there in the fast window.
OPTICAL_LEAK_MAX_ORDER = 2
INSTANT_FRACTION = 0.5
INSTANT_FLOOR_MW = 0.1
TAU_GRID_MS = tuple(10 ** (exponent / 20) for exponent in range(0, 81))  # 1 ms … 10 s


@dataclass(frozen=True)
class ColdScan:
    """A saved victim calibration sweep in its original heater-power coordinate."""

    victim: str
    input_port: int
    output_port: int
    power_mw: tuple[float, ...]
    response: tuple[float, ...]
    fit: MZIFit
    source: Path


def _saved_fit(record) -> MZIFit | None:
    fit = record.get("fit") or {}
    if fit.get("x_unit") != "mW":
        return None
    try:
        values = [float(fit[key]) for key in ("offset", "amplitude", "x_pi", "phase0_rad")]
        rms = float(fit.get("rms", 0.0))
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in (*values, rms)) or values[2] <= 0:
        return None
    return MZIFit(*values, rms, "mW")


def load_cold_scan(root, victim, input_port, output_port) -> ColdScan | None:
    """Load the newest cold calibration matching the victim's exact 1-based probe route.

    Calibration CSVs do not store their heater-power x values. Their saved fit does store Pπ,
    so a V² refit supplies the scale factor that recreates the original mW coordinate without
    depending on today's resistance settings.
    """
    if root is None:
        return None
    root = Path(root)
    files = [root] if root.is_file() else list(root.rglob("mzi_calibration.json"))
    files.sort(key=lambda path: (path.stat().st_mtime, str(path)), reverse=True)
    for path in files:
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
            record = (meta.get("mzi_calibrations") or {}).get(victim) or {}
            if int(record.get("input", 0)) != input_port or int(record.get("output", 0)) != output_port:
                continue
            saved_fit = _saved_fit(record)
            if saved_fit is None:
                continue
            lines = path.with_name("mzi_sweeps.csv").read_text(encoding="utf-8-sig").splitlines()
            rows = []
            for row in csv.DictReader(line for line in lines if line.strip() and not line.startswith("#")):
                if row.get("sweep", "calibration") != "calibration" or row.get("mzi") != victim:
                    continue
                if int(row.get("input", 0)) != input_port or int(row.get("output", 0)) != output_port:
                    continue
                voltage = float(row["voltage_v"])
                response = row.get("power_mW") or ""
                if response:
                    response = float(response)
                elif row.get("power_dbm"):
                    response = 10 ** (float(row["power_dbm"]) / 10)
                else:
                    continue
                if math.isfinite(voltage) and math.isfinite(response):
                    rows.append((voltage, response))
            if len(rows) < 4:
                continue
            rows.sort()
            voltage_squared = [voltage * voltage for voltage, _ in rows]
            voltage_fit = fit_mzi_response(voltage_squared, [response for _, response in rows], "V²")
            if voltage_fit is None or voltage_fit.x_pi <= 0:
                continue
            mw_per_v2 = saved_fit.x_pi / voltage_fit.x_pi
            return ColdScan(victim, input_port, output_port,
                            tuple(value * mw_per_v2 for value in voltage_squared),
                            tuple(response for _, response in rows), saved_fit, path)
        except (OSError, TypeError, ValueError, KeyError):
            continue
    return None


# --------------------------------------------------------------------------- bias


@dataclass(frozen=True)
class QuadratureBias:
    victim: str
    voltage: float
    level_adc: float
    bright_adc: float
    dark_adc: float
    # Victim heater power at the bias, from the circuit [mW].
    power_mw: float
    # d(reading)/d(victim heater power) at the bias [ADC/mW].
    slope_adc_per_mw: float
    # "measured", or "fringe model" when the measured slope had the wrong sign or barely moved.
    slope_source: str = "measured"
    # The measured slope, kept also when the fringe model replaced it [ADC/mW].
    measured_slope_adc_per_mw: float | None = None


def probe_voltages(probe, calibration) -> dict[str, float]:
    """Calibrated voltages of every background MZI of ``probe`` (cross → its cross voltage, else 0 V)."""
    voltages = {}
    for name, crossed in probe.background:
        if crossed:
            value = calibration[name]["cross"]
            voltages[name] = 0.0 if value is None else float(value)
        else:
            value = calibration[name]["straight"]
            if value is None:
                raise ValueError(f"{name} must be at bar for the {probe.name} probe but has no bar voltage")
            voltages[name] = float(value)
    return voltages


def state_voltages(name, crossed, calibration) -> float:
    value = calibration[name]["cross" if crossed else "straight"]
    if value is None:
        if crossed:
            return 0.0
        raise ValueError(f"{name} has no calibrated bar voltage")
    return float(value)


def voltage_for_power(circuit, voltages, name, target_mw, high_v=10.0, steps=40) -> float:
    """The voltage of ``name`` that gives it ``target_mw`` with the other heaters at ``voltages``."""
    def power(voltage):
        return circuit.heater_powers_mw({**voltages, name: voltage})[name]

    low, high = 0.0, high_v
    if target_mw <= power(low):
        return low
    if target_mw >= power(high):
        return high
    for _ in range(steps):
        middle = (low + high) / 2
        if power(middle) < target_mw:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def opposite_quadrature_endpoints(circuit, voltages, victim, bright_v, dark_v, high_v=10.0):
    """Bright/dark voltages for the adjacent half-fringe, whose quadrature has the opposite slope.

    The calibrated bright and dark states are treated as neighbouring extrema in heater power.  Either
    extremum can be mirrored to predict the next extremum.  Prefer the attainable candidate that needs
    the lower voltage; ``find_quadrature`` subsequently measures the endpoints and rejects a bad fringe.
    """
    def power(voltage):
        return circuit.heater_powers_mw({**voltages, victim: voltage})[victim]

    bright_power, dark_power = power(bright_v), power(dark_v)
    if abs(bright_power - dark_power) < 1e-9:
        raise RuntimeError(f"{victim}: calibrated bright and dark states have the same heater power")
    candidates = []
    # Continue through dark to the next bright extremum.
    next_bright_power = 2 * dark_power - bright_power
    if next_bright_power >= 0:
        next_bright_v = voltage_for_power(circuit, voltages, victim, next_bright_power, high_v)
        if abs(power(next_bright_v) - next_bright_power) <= max(0.05, 0.01 * next_bright_power):
            candidates.append((max(next_bright_v, dark_v), next_bright_v, dark_v))
    # Continue through bright to the previous dark extremum.
    previous_dark_power = 2 * bright_power - dark_power
    if previous_dark_power >= 0:
        previous_dark_v = voltage_for_power(circuit, voltages, victim, previous_dark_power, high_v)
        if abs(power(previous_dark_v) - previous_dark_power) <= max(0.05, 0.01 * previous_dark_power):
            candidates.append((max(bright_v, previous_dark_v), bright_v, previous_dark_v))
    if not candidates:
        raise RuntimeError(f"{victim}: the opposite quadrature is outside the 0-{high_v:g} V search range")
    _, alternate_bright_v, alternate_dark_v = min(candidates)
    return alternate_bright_v, alternate_dark_v


def find_quadrature(drive, read_level, circuit, voltages, victim, bright_v, dark_v,
                    steps=QUADRATURE_STEPS, delta_mw=SLOPE_DELTA_MW, min_swing=MIN_SWING_ADC,
                    clip_adc=None) -> QuadratureBias:
    """Bias ``victim`` at its mid level between ``bright_v`` and ``dark_v``.

    ``drive(voltage)`` sets the victim and waits; ``read_level()`` returns the
    mean reading. The others stay at ``voltages``. With ``clip_adc``, a bright
    reading at or above it is clipped by the detector and rejected.
    """
    drive(bright_v)
    bright = read_level()
    drive(dark_v)
    dark = read_level()
    if clip_adc is not None and bright >= clip_adc:
        raise RuntimeError(f"{victim}: bright reading {bright:.1f} ADC is clipped (≥ {clip_adc:g}); "
                           "use a higher fixed HP range")
    if bright - dark < min_swing:
        raise RuntimeError(f"{victim} swings the reading by only {bright - dark:.1f} ADC "
                           f"({bright:.1f} bright, {dark:.1f} dark); is the probe lit?")
    target = (bright + dark) / 2
    # The level falls monotonically from the bright voltage to the dark one.
    near, far = bright_v, dark_v
    for _ in range(steps):
        middle = (near + far) / 2
        drive(middle)
        if read_level() > target:
            near = middle
        else:
            far = middle
    voltage = (near + far) / 2

    def power(value):
        return circuit.heater_powers_mw({**voltages, victim: value})[victim]

    # The level falls from bright to dark, so the slope sign is known before it is measured. On a cos²
    # half-fringe the steepest slope is π/2 times the secant between its extremes.
    endpoint_span = power(dark_v) - power(bright_v)
    if abs(endpoint_span) < 1e-9:
        raise RuntimeError(f"{victim}: calibrated bright and dark states have the same heater power")
    model_slope = math.pi / 2 * (dark - bright) / endpoint_span

    centre = power(voltage)
    below = voltage_for_power(circuit, voltages, victim, max(0.0, centre - delta_mw))
    above = voltage_for_power(circuit, voltages, victim, centre + delta_mw)
    span = power(above) - power(below)
    if span <= 0:
        raise RuntimeError(f"{victim}: no heater power range around the quadrature voltage {voltage:.3f} V")
    # below → above → below: a reading still settling from the previous step biases the two
    # below readings in opposite directions, so their mean cancels it to first order.
    drive(below)
    first_below = read_level()
    drive(above)
    level_above = read_level()
    drive(below)
    second_below = read_level()
    measured = (level_above - (first_below + second_below) / 2) / span
    drive(voltage)
    level = read_level()
    if abs(measured) * delta_mw < 0.05 * (bright - dark):
        # A reading that does not follow the victim cannot be rescued by a model slope.
        raise RuntimeError(f"{victim}: the reading barely moves around quadrature ({measured:+.3f} ADC/mW)")
    if measured * model_slope > 0:
        slope, source = measured, "measured"
    else:
        slope, source = model_slope, "fringe model"
    return QuadratureBias(victim, voltage, level, bright, dark, centre, slope, source, measured)


class HPRangeChanged(RuntimeError):
    """The HP 8152A left the fixed range (or turned autorange back on) during a measurement."""


def choose_fixed_range(hp, channel, read_level, high_adc=DEFAULT_HIGH_ADC,
                       settle_s=DEFAULT_RANGE_SETTLE_S, pause=time.sleep) -> int:
    """Turn HP autorange off and pick the most sensitive range on which ``read_level()`` stays below ``high_adc``.

    Call it with the victim at its bright voltage, so every level of the probe fits. One range lower
    reads 10× higher, so it is tried only while the reading is under a tenth of ``high_adc``.
    """
    range_dbm = hp.read_range_dbm(channel)
    hp.set_fixed_analog_range(channel, range_dbm)
    pause(settle_s)
    tried = {range_dbm}
    for _ in range(len(RANGES_DBM)):
        level = read_level()
        if level >= high_adc:
            target = range_dbm + 10
            if target not in RANGES_DBM:
                raise RuntimeError(
                    f"bright detector reading {level:.4g} is too high even on the {range_dbm} dBm range")
        elif 10 * level < high_adc and range_dbm - 10 in RANGES_DBM and range_dbm - 10 not in tried:
            target = range_dbm - 10
        else:
            return range_dbm
        try:
            hp.set_fixed_analog_range(channel, target)
        except HPRangeUnavailable:
            if target > range_dbm:
                raise
            # The head refused a more sensitive range: stay on the one that fits.
            hp.set_fixed_analog_range(channel, range_dbm)
            pause(settle_s)
            return range_dbm
        tried.add(target)
        range_dbm = target
        pause(settle_s)
    raise RuntimeError("could not settle on a fixed HP range")


def confirm_fixed_range(hp, channel, range_dbm) -> None:
    """Raise HPRangeChanged unless the HP still holds ``range_dbm`` with autorange off."""
    if hp.autorange_enabled(channel):
        raise HPRangeChanged(f"HP autorange turned back on (expected fixed {range_dbm} dBm)")
    actual = hp.read_range_dbm(channel)
    if actual != range_dbm:
        raise HPRangeChanged(f"HP range moved from {range_dbm} to {actual} dBm")


# --------------------------------------------------------------------------- analysis


def fit_slow(times_ms, values, start_ms):
    """Best c + a·(1 − exp(−(t − start)/τ)) over ``TAU_GRID_MS``: (τ, c, a, rms) or None."""
    data = [(time_ms - start_ms, value) for time_ms, value in zip(times_ms, values) if time_ms >= start_ms]
    if len(data) < 10:
        return None
    best = None
    for tau in TAU_GRID_MS:
        basis = [1 - math.exp(-elapsed / tau) for elapsed, _ in data]
        n = len(data)
        mean_b = sum(basis) / n
        mean_y = sum(value for _, value in data) / n
        sbb = sum((b - mean_b) ** 2 for b in basis)
        if sbb <= 1e-12:
            continue
        a = sum((b - mean_b) * (value - mean_y) for b, (_, value) in zip(basis, data)) / sbb
        c = mean_y - a * mean_b
        sse = sum((value - c - a * b) ** 2 for b, (_, value) in zip(basis, data))
        if best is None or sse < best[3]:
            best = (tau, c, a, sse)
    if best is None:
        return None
    tau, c, a, sse = best
    return tau, c, a, math.sqrt(sse / len(data))


@dataclass(frozen=True)
class CouplingPair:
    victim: str
    aggressor: str
    stage_distance: int
    leak_order: int | None
    probe: str
    bias: QuadratureBias
    aggressor_low_v: float
    aggressor_high_v: float
    # Circuit heater-power changes as the aggressor goes low → high [mW].
    aggressor_delta_mw: float
    victim_delta_mw: float
    # Measured steps in victim heater power [mW]. ``fast_mw`` is the step at the edge, with the heat
    # that already arrived taken out by extrapolating the slow fit back; ``window_mw`` is the plain mean
    # over the fast window, which still holds some heat.
    fast_mw: float | None
    window_mw: float | None
    settled_mw: float | None
    settled_se_mw: float | None
    # Slow exponential: time constant [ms] and its asymptote [mW]; None without a fit.
    tau_ms: float | None
    asymptote_mw: float | None
    # True when the half-period is long enough (≥ 5τ) for the measured settled step to stand.
    settled: bool
    kappa: float | None
    kappa_se: float | None
    folder: str
    fit_limited: bool = False
    # Optional repeat at the adjacent quadrature, whose optical slope must have the opposite sign.
    check_bias: QuadratureBias | None = None
    check_fast_mw: float | None = None
    check_settled_mw: float | None = None
    check_tau_ms: float | None = None
    check_kappa: float | None = None
    # Fixed HP 8152A range held for this pair (autorange off); None without the HP.
    hp_range_dbm: int | None = None
    check_kappa_se: float | None = None
    quadrature_check: str = "not_run"
    check_folder: str = ""

    @property
    def electrical_ratio(self) -> float | None:
        """Measured fast step over the circuit's ground prediction (1 = the circuit is right)."""
        if self.fast_mw is None or abs(self.victim_delta_mw) < 0.05:
            return None
        return self.fast_mw / self.victim_delta_mw

    @property
    def total_mw(self) -> float | None:
        """The step κ is taken from: settled, or the fitted asymptote when the window was too short."""
        return self.settled_mw if self.settled or self.asymptote_mw is None else self.asymptote_mw

    @property
    def combined(self) -> dict | None:
        """Both quadratures solved together; see ``combine_quadratures``."""
        return combine_quadratures(self)

    @property
    def optical_leak(self) -> bool:
        """See ``is_optical_leak``."""
        return is_optical_leak(self)

    @property
    def best_kappa(self) -> tuple[float | None, float | None, str]:
        """(κ, its error, source): both quadratures combined when possible, else the main quadrature."""
        combined = self.combined
        if combined is not None:
            return combined["kappa"], combined["kappa_se"], "combined"
        return self.kappa, self.kappa_se, "main"


def combine_quadratures(pair) -> dict | None:
    """Separate the victim's phase from a change of transmitted light, using both quadratures.

    A toggle step at a quadrature is, in ADC, ``slope · X + ε · level``: ``X`` is the victim-equivalent
    heater power (a phase, which reverses with the slope) and ``ε`` is a fractional change of the light
    reaching the detector (coupling, loss), which does not. Two quadratures with opposite slopes give
    both. Returns ``{"kappa", "kappa_se", "phase_mw", "light_change"}`` (light_change as a fraction), or
    None without a usable opposite-quadrature measurement.
    """
    main, check = pair.bias, pair.check_bias
    if (check is None or pair.kappa is None or pair.check_kappa is None
            or main.slope_adc_per_mw * check.slope_adc_per_mw >= 0 or abs(pair.aggressor_delta_mw) < 1e-6):
        return None
    s_m, s_c = main.slope_adc_per_mw, check.slope_adc_per_mw
    l_m, l_c = main.level_adc, check.level_adc
    determinant = s_m * l_c - s_c * l_m
    if l_m <= 0 or l_c <= 0 or abs(determinant) < 1e-9:
        return None
    delta = pair.aggressor_delta_mw
    a_m = (pair.kappa * delta + pair.victim_delta_mw) * s_m
    a_c = (pair.check_kappa * delta + pair.victim_delta_mw) * s_c
    phase_mw = (a_m * l_c - a_c * l_m) / determinant
    light_change = (s_m * a_c - s_c * a_m) / determinant
    kappa_se = None
    if pair.kappa_se is not None and pair.check_kappa_se is not None:
        kappa_se = math.hypot(l_c * s_m * pair.kappa_se, l_m * s_c * pair.check_kappa_se) / abs(determinant)
    return {"kappa": (phase_mw - pair.victim_delta_mw) / delta, "kappa_se": kappa_se,
            "phase_mw": phase_mw, "light_change": light_change}


def is_optical_leak(pair) -> bool:
    """True when the unexplained step arrives at the edge on a probe that carries the aggressor's light.

    With ``leak_order`` ≤ ``OPTICAL_LEAK_MAX_ORDER`` light leaking through the aggressor reaches the
    detector, and toggling the aggressor changes it at once. Heat needs time to arrive, so when at least
    ``INSTANT_FRACTION`` of the step beyond the circuit's ground prediction is already in the fast
    window, the pair measures optical crosstalk, not κ.
    """
    if pair.leak_order is None or pair.leak_order > OPTICAL_LEAK_MAX_ORDER:
        return False
    total = pair.total_mw
    if pair.fast_mw is None or total is None:
        return False
    fast_excess = pair.fast_mw - pair.victim_delta_mw
    total_excess = total - pair.victim_delta_mw
    floor = max(INSTANT_FLOOR_MW, 3 * (pair.settled_se_mw or 0.0))
    return abs(fast_excess) > floor and abs(fast_excess) >= INSTANT_FRACTION * abs(total_excess)


def analyze_toggle(result, bias: QuadratureBias, aggressor_delta_mw, victim_delta_mw,
                   fast_window_ms=DEFAULT_FAST_WINDOW_MS, edge_ms=DEFAULT_EDGE_MS):
    """Steps in victim-power units, the slow fit and κ for one toggle run."""
    parts = decompose(result)
    anti = parts["anti"]
    times = result["time_ms"][:len(anti)]
    to_mw = 1 / bias.slope_adc_per_mw
    fast = [value for time_ms, value in zip(times, anti) if fast_window_ms[0] <= time_ms < fast_window_ms[1]]
    window_mw = sum(fast) / len(fast) * to_mw if fast else None
    fast_mw = window_mw
    summary = summarize(result)
    settled_mw = None if summary["anti_step_adc"] is None else summary["anti_step_adc"] * to_mw
    se_mw = None if summary["anti_step_se_adc"] is None else abs(summary["anti_step_se_adc"] * to_mw)
    fit = fit_slow(times, anti, fast_window_ms[0])
    tau_ms = asymptote_mw = None
    half_ms = result["half_period_s"] * 1000
    settled = True
    fit_limited = False
    if fit is not None:
        tau_ms, c, a, _ = fit
        if tau_ms < TAU_GRID_MS[-1]:
            asymptote_mw = (c + a) * to_mw
            settled = 5 * tau_ms <= half_ms
        else:
            # A fit pinned to the largest tried tau has no identifiable asymptote in this window.
            settled = False
            fit_limited = True
        lead = fast_window_ms[0] - edge_ms
        # Extrapolate the heat back to the edge only over less than half a time constant.
        if lead >= 0 and tau_ms >= 2 * lead:
            fast_mw = (c + a * (1 - math.exp(lead / tau_ms))) * to_mw
    total = settled_mw if settled or asymptote_mw is None else asymptote_mw
    kappa = kappa_se = None
    if total is not None and abs(aggressor_delta_mw) > 1e-6:
        kappa = (total - victim_delta_mw) / aggressor_delta_mw
        kappa_se = None if se_mw is None else se_mw / abs(aggressor_delta_mw)
    return {"fast_mw": fast_mw, "window_mw": window_mw, "settled_mw": settled_mw, "settled_se_mw": se_mw, "tau_ms": tau_ms,
            "asymptote_mw": asymptote_mw, "settled": settled, "fit_limited": fit_limited,
            "kappa": kappa, "kappa_se": kappa_se}


def export_calibration_movement(result, pair: CouplingPair, cold: ColdScan, path,
                                fast_window_ms=DEFAULT_FAST_WINDOW_MS) -> Path:
    """Plot the cold MZI curve beside the toggle in equivalent victim-heater power."""
    from matplotlib.figure import Figure

    figure = Figure(figsize=(11, 4.4))
    scan_axis, transient_axis = figure.subplots(1, 2, gridspec_kw={"width_ratios": (1.05, 1.4)})

    low, high = min(cold.response), max(cold.response)
    span = high - low
    normalize = (lambda value: (value - low) / span) if span > 0 else (lambda _value: 0.5)
    scan_axis.plot(cold.power_mw, [normalize(value) for value in cold.response], ".", color="black",
                   markersize=4, label="cold scan")
    dense = [min(cold.power_mw) + index * (max(cold.power_mw) - min(cold.power_mw)) / 400
             for index in range(401)]
    scan_axis.plot(dense, [normalize(cold.fit.model(value)) for value in dense], color="#707070",
                   linewidth=1, alpha=0.8, label="cold cos² fit")

    total = pair.settled_mw if pair.settled or pair.asymptote_mw is None else pair.asymptote_mw
    markers = [
        (pair.bias.power_mw, "quadrature bias", "black", "-"),
        (pair.bias.power_mw + pair.victim_delta_mw, "circuit-only", "#2979c9", "--"),
    ]
    if pair.fast_mw is not None:
        markers.append((pair.bias.power_mw + pair.fast_mw, "measured fast", "#e49322", ":"))
    if total is not None:
        label = "measured asymptote" if not pair.settled and pair.asymptote_mw is not None else "measured settled"
        markers.append((pair.bias.power_mw + total, label, "#c43c39", "-."))
    for value, label, color, style in markers:
        scan_axis.axvline(value, color=color, linestyle=style, linewidth=1.4,
                          label=f"{label}: {value:.2f} mW")
    scan_axis.set(xlabel=f"{pair.victim} calibration heater power [mW]",
                  ylabel="normalized cold optical response",
                  title=f"Cold MZI scan · In {cold.input_port} → Out {cold.output_port}")
    scan_axis.grid(True, alpha=0.3)
    scan_axis.legend(fontsize=7, loc="best")

    parts = decompose(result)
    anti = parts["anti"]
    times = result["time_ms"][:len(anti)]
    movement = [value / pair.bias.slope_adc_per_mw for value in anti]
    transient_axis.plot(times, movement, color="#542788", linewidth=1.4, label="measured equivalent movement")
    transient_axis.axvline(0, color="black", linewidth=0.8, alpha=0.55)
    transient_axis.axvspan(fast_window_ms[0], fast_window_ms[1], color="#e49322", alpha=0.12,
                           label="fast window")
    transient_axis.axhline(pair.victim_delta_mw, color="#2979c9", linestyle="--", linewidth=1.2,
                           label=f"circuit ΔP: {pair.victim_delta_mw:+.2f} mW")
    if total is not None:
        transient_axis.axhline(total, color="#c43c39", linestyle="-.", linewidth=1.2,
                               label=f"total ΔP: {total:+.2f} mW")
    transient_axis.set(xlabel="time from aggressor command [ms]", ylabel="victim-equivalent ΔP [mW]",
                       title=f"{pair.aggressor} → {pair.victim}")
    transient_axis.grid(True, alpha=0.3)
    transient_axis.legend(fontsize=7, loc="best")
    figure.suptitle(f"Thermal-coupling movement on the cold calibration · {cold.source.parent.name}", fontsize=10)
    figure.tight_layout()
    path = Path(path)
    figure.savefig(path, dpi=160, bbox_inches="tight")
    return path


def quadrature_consistency(primary, alternate, primary_bias, alternate_bias) -> str:
    """Whether the same physical step reverses raw ADC sign on opposite optical slopes."""
    if primary_bias.slope_adc_per_mw * alternate_bias.slope_adc_per_mw >= 0:
        return "fail_same_slope"

    def total(analysis):
        if analysis["settled"] or analysis["asymptote_mw"] is None:
            return analysis["settled_mw"]
        return analysis["asymptote_mw"]

    first, second = total(primary), total(alternate)
    if first is None or second is None:
        return "inconclusive"
    first_noise = primary["settled_se_mw"] or 0.0
    second_noise = alternate["settled_se_mw"] or 0.0
    if abs(first) <= 3 * first_noise or abs(second) <= 3 * second_noise:
        return "inconclusive"
    # With opposite slopes, equal equivalent-power signs necessarily give opposite raw ADC signs.
    return "pass" if first * second > 0 else "fail_sign"


def kappa_by_distance(pairs) -> dict[int, tuple[float, float | None, int]]:
    """Weighted mean κ per stage distance: {distance: (κ, standard error or None, pairs)}.

    Each pair contributes its ``best_kappa`` (both quadratures combined when measured). Optical-leak
    pairs are left out, and so are single-quadrature values whose sign check failed.
    """
    groups = {}
    for pair in pairs:
        kappa, se, source = pair.best_kappa
        if kappa is None or pair.optical_leak:
            continue
        if source == "main" and pair.quadrature_check.startswith("fail"):
            continue
        groups.setdefault(min(pair.stage_distance, 2), []).append((kappa, se))
    summary = {}
    for distance, members in sorted(groups.items()):
        weights = [1 / se ** 2 if se else None for _, se in members]
        if all(weights):
            total = sum(weights)
            mean = sum(w * kappa for w, (kappa, _) in zip(weights, members)) / total
            se = math.sqrt(1 / total)
        else:
            mean = sum(kappa for kappa, _ in members) / len(members)
            se = None
        if len(members) > 1:
            spread = math.sqrt(sum((kappa - mean) ** 2 for kappa, _ in members) / (len(members) - 1))
            # Pairs differ more than their own noise: quote the scatter of the mean instead.
            se = max(se or 0.0, spread / math.sqrt(len(members)))
        summary[distance] = (mean, se, len(members))
    return summary


# --------------------------------------------------------------------------- run


def create_folder(dataset_root, fallback_root) -> Path:
    parent = (Path(dataset_root) / "aggressor_toggle" if dataset_root is not None
              else Path(fallback_root) / "Toggle_transient")
    folder = parent / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{FOLDER}"
    folder.mkdir(parents=True, exist_ok=False)
    return folder


def run_thermal_coupling(controller, network, circuit, plan, meter, lasers, select_output, folder: Path, *,
                         half_period_s=1.0, cycles=40, jitter_s=0.024, settle_s=DEFAULT_SETTLE_S,
                         level_s=DEFAULT_LEVEL_S, fast_window_ms=DEFAULT_FAST_WINDOW_MS, edge_ms=DEFAULT_EDGE_MS,
                         verify_opposite_quadrature=False, calibration_root=None,
                         hp=None, hp_channel=1, detector_high=DEFAULT_HIGH_ADC, stop=None,
                         on_status=None, on_pair=None, on_progress=None, sleep=time.sleep):
    """Measure every (victim, aggressor) pair of ``plan`` (a ``CrosstalkPlan``); returns the pairs.

    ``meter`` supplies the time-resolved detector waveform, ``lasers`` a ``LaserBank`` and
    ``select_output(output)`` routes a 0-based output to it. Every heater is
    returned to its previous voltage at the end, also on error.

    ``hp`` is the HP 8152A feeding the waveform detector through its BNC. When given, its
    autorange is turned off and each victim probe gets one fixed range, checked
    before every toggle and after; a pair during which it changed is rejected.
    The caller restores the HP settings afterwards.
    """
    calibration = controller.settings["calibration"]
    previous = {name: controller.applied_voltages.get(name, controller.settings["voltage"][name])
                for name in network.switches}
    pairs, failures = [], {}
    total = sum(len(group.aggressors) for group in plan.groups)
    run_settings = {"settle_s": settle_s, "level_s": level_s, "half_period_s": half_period_s, "cycles": cycles,
                    "jitter_s": jitter_s, "fast_window_ms": list(fast_window_ms), "edge_ms": edge_ms,
                    "slope_delta_mw": SLOPE_DELTA_MW, "verify_opposite_quadrature": verify_opposite_quadrature,
                    "hp_fixed_range": hp is not None, "hp_channel": hp_channel if hp is not None else None,
                    "detector_high": detector_high if hp is not None else None,
                    "hp_ranges_dbm": {}}
    clip_adc = detector_high if hp is not None else None

    def status(text):
        if on_status is not None:
            on_status(text)

    def read_level():
        check_stop(stop)
        values = meter.capture_with_events(level_s, [], stop=stop)["values"]
        if not values:
            raise RuntimeError("The waveform detector returned no samples")
        return sum(values) / len(values)

    lasers.begin()
    try:
        for group in plan.groups:
            check_stop(stop)
            probe = group.probe
            victim = probe.name
            cold_scan = load_cold_scan(calibration_root, victim, probe.input + 1, probe.output + 1)
            try:
                background = probe_voltages(probe, calibration)
                bright_v = state_voltages(victim, probe.bright_crossed, calibration)
                dark_v = state_voltages(victim, not probe.bright_crossed, calibration)
            except ValueError as error:
                for aggressor in group.aggressors:
                    failures[aggressor, victim] = str(error)
                continue
            status(f"{victim}: {probe.describe()}; lighting input {probe.input + 1}, output {probe.output + 1}")
            select_output(probe.output)
            lasers.light_only(probe.input)
            for name, voltage in background.items():
                controller.drive_voltage(name, voltage)

            def drive(voltage, victim=victim):
                controller.drive_voltage(victim, round(voltage, 3))
                wait(settle_s, stop, sleep)

            fixed_range = None
            try:
                if hp is not None:
                    drive(bright_v)
                    fixed_range = choose_fixed_range(hp, hp_channel, read_level, high_adc=detector_high,
                                                     pause=lambda s: wait(s, stop, sleep))
                    run_settings["hp_ranges_dbm"][f"{victim} · {probe.describe()}"] = fixed_range
                    status(f"{victim}: HP fixed at {fixed_range} dBm, autorange off")
                bias = find_quadrature(drive, read_level, circuit, background, victim, bright_v, dark_v,
                                       clip_adc=clip_adc)
                if hp is not None:
                    confirm_fixed_range(hp, hp_channel, fixed_range)
            except RuntimeError as error:
                for aggressor in group.aggressors:
                    failures[aggressor, victim] = str(error)
                status(f"{victim}: skipped, {error}")
                continue
            check_bias, check_error = None, ""
            if verify_opposite_quadrature:
                try:
                    check_bright_v, check_dark_v = opposite_quadrature_endpoints(
                        circuit, background, victim, bright_v, dark_v)
                    check_bias = find_quadrature(
                        drive, read_level, circuit, background, victim, check_bright_v, check_dark_v,
                        clip_adc=clip_adc)
                    if hp is not None:
                        confirm_fixed_range(hp, hp_channel, fixed_range)
                    if bias.slope_adc_per_mw * check_bias.slope_adc_per_mw >= 0:
                        check_error = "opposite fringe has the same measured slope sign"
                    drive(bias.voltage)
                except HPRangeChanged as error:
                    check_bias, check_error = None, str(error)
                    hp.set_fixed_analog_range(hp_channel, fixed_range)
                    drive(bias.voltage)
                except RuntimeError as error:
                    check_error = str(error)
                    drive(bias.voltage)
            status(f"{victim}: quadrature at {bias.voltage:.3f} V ({bias.level_adc:.1f} ADC between "
                   f"{bias.dark_adc:.1f} and {bias.bright_adc:.1f}); slope {bias.slope_adc_per_mw:+.2f} ADC/mW")
            configuration = {**background, victim: bias.voltage}
            for aggressor in group.aggressors:
                check_stop(stop)
                crossed = dict(probe.background)[aggressor]
                try:
                    low = state_voltages(aggressor, crossed, calibration)
                    high = state_voltages(aggressor, not crossed, calibration)
                except ValueError as error:
                    failures[aggressor, victim] = str(error)
                    continue
                before = circuit.heater_powers_mw({**configuration, aggressor: low})
                after = circuit.heater_powers_mw({**configuration, aggressor: high})
                aggressor_delta = after[aggressor] - before[aggressor]
                victim_delta = after[victim] - before[victim]
                status(f"{aggressor} → {victim}: toggling {low:g} ↔ {high:g} V "
                       f"({aggressor_delta:+.1f} mW), {cycles} cycles of {half_period_s * 1000:g} ms")
                done = len(pairs) + len(failures)

                def progress(elapsed, samples, done=done):
                    if on_progress is not None:
                        on_progress(done, total, elapsed)

                try:
                    if hp is not None:
                        confirm_fixed_range(hp, hp_channel, fixed_range)
                    result = run_toggle_transient(meter, controller, {aggressor: low}, {aggressor: high},
                                                  half_period_s, cycles, stop=stop, progress=progress,
                                                  jitter_s=jitter_s)
                    if stop is not None and stop.is_set():
                        break
                    if hp is not None:
                        confirm_fixed_range(hp, hp_channel, fixed_range)
                except HPRangeChanged as error:
                    failures[aggressor, victim] = f"{error} during the toggle; pair rejected"
                    status(f"{aggressor} → {victim}: rejected, {error}")
                    hp.set_fixed_analog_range(hp_channel, fixed_range)
                    controller.drive_voltage(victim, round(bias.voltage, 3))
                    continue
                target = folder / f"{switch_folder_name(victim)}_from_{switch_folder_name(aggressor)}"
                save_toggle_transient(result, target, {
                    "mode": "thermal_coupling", "victim": victim, "aggressors": [aggressor],
                    "output": probe.output + 1, "input": probe.input + 1,
                    "switch_states": {name: "cross" if crossed else "bar"
                                      for name, crossed in probe.states(probe.bright_crossed).items()},
                    "applied_voltages": configuration, "quadrature": asdict(bias),
                    "cold_calibration": None if cold_scan is None else str(cold_scan.source)})
                try:
                    export_figure(result, target / "toggle_edges.png", None,
                                  f"{aggressor} → victim {victim} at quadrature · {low:g}↔{high:g} V")
                except ImportError:
                    pass
                analysis = analyze_toggle(result, bias, aggressor_delta, victim_delta, fast_window_ms, edge_ms)
                check_analysis, check_folder, check_status = None, "", "not_run"
                if verify_opposite_quadrature:
                    if check_bias is None:
                        check_status = "unavailable" + (f": {check_error}" if check_error else "")
                    elif check_error:
                        check_status = "fail_same_slope"
                    else:
                        drive(check_bias.voltage)
                        status(f"{aggressor} → {victim}: validating at opposite quadrature "
                               f"{check_bias.voltage:.3f} V ({check_bias.slope_adc_per_mw:+.2f} ADC/mW)")
                        check_result = run_toggle_transient(
                            meter, controller, {aggressor: low}, {aggressor: high},
                            half_period_s, cycles, stop=stop, progress=progress, jitter_s=jitter_s)
                        if stop is not None and stop.is_set():
                            break
                        range_error = ""
                        if hp is not None:
                            try:
                                confirm_fixed_range(hp, hp_channel, fixed_range)
                            except HPRangeChanged as error:
                                range_error = str(error)
                                hp.set_fixed_analog_range(hp_channel, fixed_range)
                        if range_error:
                            check_status = f"unavailable: {range_error} during the check toggle"
                        else:
                            check_target = target / "opposite_quadrature"
                            save_toggle_transient(check_result, check_target, {
                                "mode": "thermal_coupling_opposite_quadrature", "victim": victim,
                                "aggressors": [aggressor], "output": probe.output + 1, "input": probe.input + 1,
                                "switch_states": {name: "cross" if crossed else "bar"
                                                  for name, crossed in probe.states(probe.bright_crossed).items()},
                                "applied_voltages": {**configuration, victim: check_bias.voltage},
                                "quadrature": asdict(check_bias)})
                            try:
                                export_figure(check_result, check_target / "toggle_edges.png", None,
                                              f"{aggressor} → victim {victim} · opposite quadrature")
                            except ImportError:
                                pass
                            check_analysis = analyze_toggle(
                                check_result, check_bias, aggressor_delta, victim_delta, fast_window_ms, edge_ms)
                            check_status = quadrature_consistency(analysis, check_analysis, bias, check_bias)
                            check_folder = str(Path(target.name) / "opposite_quadrature")
                pair = CouplingPair(victim, aggressor, stage_distance(network, aggressor, victim),
                                    group.leak_order(aggressor), probe.describe(), bias, low, high,
                                    aggressor_delta, victim_delta, folder=target.name,
                                    check_bias=check_bias,
                                    check_fast_mw=None if check_analysis is None else check_analysis["fast_mw"],
                                    check_settled_mw=None if check_analysis is None else check_analysis["settled_mw"],
                                    check_tau_ms=None if check_analysis is None else check_analysis["tau_ms"],
                                    check_kappa=None if check_analysis is None else check_analysis["kappa"],
                                    check_kappa_se=None if check_analysis is None else check_analysis["kappa_se"],
                                    quadrature_check=check_status, check_folder=check_folder,
                                    hp_range_dbm=fixed_range,
                                    **analysis)
                if cold_scan is not None:
                    try:
                        export_calibration_movement(result, pair, cold_scan, target / "calibration_movement.png",
                                                    fast_window_ms)
                    except ImportError:
                        pass
                pairs.append(pair)
                if on_pair is not None:
                    on_pair(pair)
                # The aggressor toggle restores its own voltage; re-assert the victim's bias.
                controller.drive_voltage(victim, round(bias.voltage, 3))
            write_results(folder, pairs, failures, run_settings)
    finally:
        errors = []
        for name, voltage in previous.items():
            try:
                controller.drive_voltage(name, voltage)
            except Exception as error:
                errors.append(f"{name}: {error}")
        try:
            lasers.finish()
        except Exception as error:
            errors.append(f"lasers: {error}")
        if pairs or failures:
            write_results(folder, pairs, failures, run_settings)
        if errors:
            raise RuntimeError("Could not restore the bench: " + "; ".join(errors))
    return pairs, failures


# --------------------------------------------------------------------------- results

CSV_FIELDS = ("victim", "aggressor", "stage_distance", "leak_order", "probe", "quadrature_v", "bright_adc",
              "dark_adc", "slope_adc_per_mw", "slope_source", "measured_slope_adc_per_mw", "aggressor_low_v", "aggressor_high_v", "aggressor_delta_mw",
              "victim_delta_mw", "fast_mw", "window_mw", "electrical_ratio", "settled_mw", "settled_se_mw", "tau_ms",
              "asymptote_mw", "settled", "fit_limited", "kappa", "kappa_se",
              "check_quadrature_v", "check_slope_adc_per_mw", "check_slope_source", "check_fast_mw", "check_settled_mw",
              "check_tau_ms", "check_kappa", "check_kappa_se", "quadrature_check", "check_folder", "hp_range_dbm",
              "quadrature_level_adc", "check_level_adc", "combined_kappa", "combined_kappa_se", "combined_phase_mw",
              "light_change_pct", "optical_leak", "best_kappa", "best_kappa_se", "kappa_source", "folder")


def pair_row(pair: CouplingPair) -> dict:
    combined = pair.combined
    best, best_se, source = pair.best_kappa
    return {"victim": pair.victim, "aggressor": pair.aggressor, "stage_distance": pair.stage_distance,
            "leak_order": "" if pair.leak_order is None else pair.leak_order, "probe": pair.probe,
            "quadrature_v": pair.bias.voltage, "bright_adc": pair.bias.bright_adc, "dark_adc": pair.bias.dark_adc,
            "slope_adc_per_mw": pair.bias.slope_adc_per_mw, "slope_source": pair.bias.slope_source,
            "measured_slope_adc_per_mw": pair.bias.measured_slope_adc_per_mw,
            "aggressor_low_v": pair.aggressor_low_v,
            "aggressor_high_v": pair.aggressor_high_v, "aggressor_delta_mw": pair.aggressor_delta_mw,
            "victim_delta_mw": pair.victim_delta_mw, "fast_mw": pair.fast_mw, "window_mw": pair.window_mw,
            "electrical_ratio": pair.electrical_ratio, "settled_mw": pair.settled_mw,
            "settled_se_mw": pair.settled_se_mw, "tau_ms": pair.tau_ms, "asymptote_mw": pair.asymptote_mw,
            "settled": pair.settled, "fit_limited": pair.fit_limited, "kappa": pair.kappa,
            "kappa_se": pair.kappa_se,
            "check_quadrature_v": None if pair.check_bias is None else pair.check_bias.voltage,
            "check_slope_adc_per_mw": None if pair.check_bias is None else pair.check_bias.slope_adc_per_mw,
            "check_slope_source": None if pair.check_bias is None else pair.check_bias.slope_source,
            "check_fast_mw": pair.check_fast_mw, "check_settled_mw": pair.check_settled_mw,
            "check_tau_ms": pair.check_tau_ms, "check_kappa": pair.check_kappa,
            "check_kappa_se": pair.check_kappa_se, "quadrature_check": pair.quadrature_check,
            "check_folder": pair.check_folder, "hp_range_dbm": pair.hp_range_dbm,
            "quadrature_level_adc": pair.bias.level_adc,
            "check_level_adc": None if pair.check_bias is None else pair.check_bias.level_adc,
            "combined_kappa": None if combined is None else combined["kappa"],
            "combined_kappa_se": None if combined is None else combined["kappa_se"],
            "combined_phase_mw": None if combined is None else combined["phase_mw"],
            "light_change_pct": None if combined is None else 100 * combined["light_change"],
            "optical_leak": pair.optical_leak, "best_kappa": best, "best_kappa_se": best_se,
            "kappa_source": source if best is not None else "",
            "folder": pair.folder}


def write_results(folder: Path, pairs, failures, settings=None) -> None:
    """``thermal_coupling.csv`` (one row per pair), ``thermal_coupling.json`` with κ by distance, and a plot."""
    folder = Path(folder)
    with (folder / "thermal_coupling.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for pair in pairs:
            writer.writerow({key: "" if value is None else value for key, value in pair_row(pair).items()})
    by_distance = kappa_by_distance(pairs)
    record = {"settings": dict(settings or {}), "pairs": [pair_row(pair) for pair in pairs],
              "kappa_by_stage_distance": {str(distance): {"kappa": kappa, "se": se, "pairs": count}
                                          for distance, (kappa, se, count) in by_distance.items()},
              "kappa_method": "both quadratures combined (phase separated from light change) where the opposite "
                              "quadrature was measured, else the main quadrature; optical-leak pairs excluded",
              "optical_leak_pairs": [f"{pair.aggressor}->{pair.victim}" for pair in pairs if pair.optical_leak],
              "not_measured": {f"{aggressor}->{victim}": reason for (aggressor, victim), reason in failures.items()}}
    (folder / "thermal_coupling.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if pairs:
        try:
            export_coupling_figure(folder / "thermal_coupling.png", pairs)
        except ImportError:
            pass


def _bias_from_settings(path: Path) -> QuadratureBias | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))["quadrature"]
    except (OSError, KeyError, ValueError):
        return None
    return QuadratureBias(**record)


def reanalyze_results(folder) -> list[CouplingPair]:
    """Rebuild a finished run's pairs from its files and rewrite its CSV, JSON and plot with this analysis."""
    folder = Path(folder)
    record = json.loads((folder / "thermal_coupling.json").read_text(encoding="utf-8"))
    names = {field.name for field in fields(CouplingPair)}
    pairs = []
    for row in record["pairs"]:
        bias = _bias_from_settings(folder / row["folder"] / "settings.json")
        if bias is None:
            raise ValueError(f"{row['folder']}: no quadrature saved in settings.json")
        check_bias = None
        if row.get("check_folder"):
            check_bias = _bias_from_settings(folder / row["check_folder"] / "settings.json")
        values = {key: value for key, value in row.items() if key in names}
        values.update(bias=bias, check_bias=check_bias)
        values.setdefault("hp_range_dbm", None)
        if values.get("leak_order") == "":
            values["leak_order"] = None
        pairs.append(CouplingPair(**values))
    failures = {tuple(key.split("->", 1)): reason for key, reason in record.get("not_measured", {}).items()}
    write_results(folder, pairs, failures, record.get("settings"))
    return pairs


DISTANCE_COLORS = {0: "#ff9f6b", 1: "#7aa2f7", 2: "#9baec6"}
DISTANCE_LABELS = {0: "same stage", 1: "adjacent stage", 2: "2+ stages"}


def draw_coupling(axes, pairs, colors=None):
    """Left: κ per pair, coloured by stage distance. Right: measured fast step against the circuit."""
    colors = {**DISTANCE_COLORS, **(colors or {})}
    left, right = axes
    left.clear()
    right.clear()
    shown = [pair for pair in pairs if pair.best_kappa[0] is not None]
    labels = [f"{pair.aggressor}→{pair.victim}" + (" (optical)" if pair.optical_leak else "") for pair in shown]
    for index, pair in enumerate(shown):
        distance = min(pair.stage_distance, 2)
        kappa, se, _ = pair.best_kappa
        left.bar(index, 100 * kappa, color="#bbbbbb" if pair.optical_leak else colors[distance],
                 yerr=None if se is None else 100 * se,
                 hatch=None if pair.settled else "//", edgecolor="#333" if not pair.settled else None)
    for distance, (kappa, se, count) in kappa_by_distance(shown).items():
        left.axhline(100 * kappa, color=colors[distance], linestyle="--", linewidth=1,
                     label=f"{DISTANCE_LABELS[distance]}: {100 * kappa:.2f}"
                           + (f" ± {100 * se:.2f}" if se else "") + f" % ({count})")
    left.set_xticks(range(len(shown)), labels, rotation=60, ha="right", fontsize=7)
    left.axhline(0, color="#888", linewidth=0.6)
    left.set(ylabel="κ [% of aggressor heater power]", title="κ per pair (hatched: extrapolated · grey: optical leak, excluded)")
    if shown:
        left.legend(fontsize=7)
    measured = [pair for pair in pairs if pair.fast_mw is not None]
    for pair in measured:
        right.scatter(pair.victim_delta_mw, pair.fast_mw, color=colors[min(pair.stage_distance, 2)], s=18)
    if measured:
        span = [min(min(p.victim_delta_mw, p.fast_mw) for p in measured),
                max(max(p.victim_delta_mw, p.fast_mw) for p in measured)]
        right.plot(span, span, color="#888", linewidth=0.8, linestyle=":")
    right.set(xlabel="circuit ground ΔP victim [mW]", ylabel="measured fast step [mW victim]",
              title="Electrical jump: measured vs circuit")


def export_coupling_figure(path: Path, pairs) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(max(8, 0.35 * len(pairs) + 6), 4.5), dpi=120)
    FigureCanvasAgg(figure)
    draw_coupling(figure.subplots(1, 2, gridspec_kw={"width_ratios": (2, 1)}), pairs)
    figure.tight_layout()
    figure.savefig(path)
