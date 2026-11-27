"""MZI data, fitting, calibration extraction, and detector adapters."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from benes.measurements.measurement_control import check_stop, select_output, wait
from benes.measurements.osa_reading import read_output_spectrum
from benes.measurements.wdm_comb import line_powers

# A probed MZI must change the reading by at least this much to be trusted.
DEFAULT_MIN_EXTINCTION_DB = 3.0
# Points within this share of the swing of the brightest count as bright.
EXTREME_TIE_FRACTION = 0.02
# Points within this many dB of the darkest count as dark.
DARK_TIE_DB = 1.0
# The fit only has to find the right fringe, so it is used while its rms stays
# below this share of the amplitude.
FIT_TRUST_FRACTION = 0.15
# The measured extreme is selected within this phase of a fitted null.
EXTREME_WINDOW_RAD = math.pi / 4
# A fringe turn is confirmed when the reading moves back by this share of the swing.
TURN_FRACTION = 0.5
# A lobe cut by the sweep's end counts when it reaches this outer share of the swing.
EDGE_FRACTION = 1 / 3
# A state must be the real optical extremum, never the flat start of a fringe: heater power goes as
# V², so readings are flat near 0 V and look like a turn even when the true extremum would need
# negative power. With a trusted fit, a state's lobe must have its extremum inside the sweep, or the
# point must be within this phase of the bright (0) or dark (π) condition. ~0.1 rad is a -26 dB
# residual leak (in the dark state, and in the other output of the bright one), about what a 0.1 V
# grid step costs elsewhere.
EDGE_STATE_TOLERANCE_RAD = 0.1
# Fine re-scan around each coarse state: ± this phase, in this many steps evenly spaced in heater
# power, rounded to the board's 0.01 V. ±0.35 rad covers a coarse pick up to ~0.25 rad off.
REFINE_HALF_WIDTH_RAD = 0.35
REFINE_POINTS = 15
REFINE_FALLBACK_HALF_V = 0.15
VOLTAGE_RESOLUTION_V = 0.01
LIGHT_TOLERANCE, LIGHT_POLL_S, LIGHT_MAX_READS = 0.1, 0.2, 25


@dataclass(frozen=True)
class SweepPoint:
    voltage: float
    power: float | None
    reference: float | None = None

    @property
    def contrast_db(self) -> float | None:
        """Probed line over the other-state line, when both were measured."""
        if not self.power or not self.reference or self.power <= 0 or self.reference <= 0:
            return None
        return 10 * math.log10(self.power / self.reference)


@dataclass(frozen=True)
class MZIFit:
    """T(x) = offset + amplitude*(1 + cos(pi*x/x_pi + phase0))/2."""

    offset: float
    amplitude: float
    x_pi: float
    phase0: float
    rms: float
    # "mW" of heater power, or "V²" when the heater resistance is unknown.
    x_unit: str

    def phase(self, x):
        return math.pi * x / self.x_pi + self.phase0

    def model(self, x):
        return self.offset + self.amplitude * (1 + math.cos(self.phase(x))) / 2

    @property
    def phase_per_x(self):
        """Victim phase per unit of its own heater drive [rad/x_unit]."""
        return math.pi / self.x_pi


@dataclass(frozen=True)
class MZISweep:
    probe: object
    points: tuple[SweepPoint, ...]
    cross: SweepPoint
    bar: SweepPoint
    extinction_db: float
    fit: MZIFit | None
    unit: str
    # "cross"/"bar" -> the fine re-scan around that state (``refine_window`` / ``pick_refined``).
    refine: dict | None = None

    @property
    def name(self):
        return self.probe.name


@dataclass(frozen=True)
class Reading:
    power: float | None
    reference: float | None = None


def dbm_to_mw(dbm):
    return None if dbm is None else 10 ** (dbm / 10)


def mw_to_dbm(mw):
    return None if mw is None or mw <= 0 else 10 * math.log10(mw)


class OSALineDetector:
    label, unit = "OSA · all lasers on", "mW"

    def __init__(self, switch, read_spectrum, wavelengths, half_window_nm):
        self.switch, self.read_spectrum = switch, read_spectrum
        self.wavelengths, self.half_window_nm = dict(wavelengths), half_window_nm

    @property
    def inputs(self):
        return tuple(sorted(self.wavelengths))

    @property
    def outputs(self):
        return tuple(range(6))

    @property
    def background_settle_s(self):
        return getattr(self.switch, "settings", {}).get("settle_s", 0.0)

    def begin(self):
        pass

    def prepare(self, probe):
        if probe.input not in self.wavelengths:
            raise ValueError(f"Input {probe.input + 1} has no WDM line for {probe.name}")
        select_output(self.switch, probe.output)

    def read(self, probe):
        lines = line_powers(*read_output_spectrum(self.read_spectrum, probe.output), self.wavelengths,
                            self.half_window_nm)
        return Reading(dbm_to_mw(lines.get(probe.input)), dbm_to_mw(lines.get(probe.other_input)))

    def finish(self):
        pass


class PowerMeterDetector:
    def __init__(self, read_power, lasers, unit="mW", switch=None, fixed_output=None, label="Power meter",
                 begin_curve=None, end_curve=None, rescan_points=None, finish_curve_points=None):
        if (switch is None) == (fixed_output is None):
            raise ValueError("Read the power meter through the JDSU or on one fixed output")
        self.read_power, self.lasers, self.unit = read_power, lasers, unit
        self.switch, self.fixed_output, self.label = switch, fixed_output, label
        self.begin_curve, self.end_curve = begin_curve, end_curve
        self.rescan_points, self.finish_curve_points = rescan_points, finish_curve_points

    @property
    def inputs(self):
        return tuple(range(6))

    @property
    def outputs(self):
        return tuple(range(6)) if self.switch else (self.fixed_output,)

    @property
    def background_settle_s(self):
        return max(getattr(self.lasers, "settings", {}).get("settle_s", 0.0),
                   getattr(self.switch, "settings", {}).get("settle_s", 0.0) if self.switch else 0.0)

    def begin(self):
        self.lasers.begin()

    def prepare(self, probe):
        if probe.output not in self.outputs:
            raise ValueError(f"{probe.name} needs the power meter on output {probe.output + 1}")
        if self.switch:
            select_output(self.switch, probe.output)
        self.lasers.light_only(probe.input)
        if self.begin_curve:
            self.begin_curve()

    def read(self, probe):
        return Reading(self.read_power())

    def wait_for_light(self, probe, stop_event=None, sleep=time.sleep):
        previous = None
        for _ in range(LIGHT_MAX_READS):
            check_stop(stop_event)
            power = self.read_power()
            settled = (previous is not None and power is not None and min(previous, power) > 0
                       and abs(power - previous) <= LIGHT_TOLERANCE * max(previous, power))
            if settled:
                if self.begin_curve:
                    self.begin_curve()
                return True
            previous = power
            wait(LIGHT_POLL_S, stop_event, sleep)
        if self.begin_curve:
            self.begin_curve()
        return False

    def finish(self):
        try:
            if self.end_curve:
                self.end_curve()
        finally:
            self.lasers.finish()


def linear_fit(basis, values):
    """Least-squares a, b in values ~= a + b*basis; returns (a, b, SSE)."""
    n = len(values)
    mean_x, mean_y = sum(basis) / n, sum(values) / n
    sxx = sum((x - mean_x) ** 2 for x in basis)
    if sxx <= 0:
        return mean_y, 0.0, sum((y - mean_y) ** 2 for y in values)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(basis, values)) / sxx
    intercept = mean_y - slope * mean_x
    return intercept, slope, sum((intercept + slope * x - y) ** 2 for x, y in zip(basis, values))


def fit_mzi_response(xs, powers, x_unit) -> MZIFit | None:
    """Fit a cos² response by grid search over x_pi and phase."""
    data = [(x, power) for x, power in zip(xs, powers) if power is not None and math.isfinite(power)]
    if len(data) < 4:
        return None
    xs, powers = [x for x, _ in data], [power for _, power in data]
    span = max(xs) - min(xs)
    if span <= 0 or max(powers) <= min(powers):
        return None

    def evaluate(x_pi, phase0):
        basis = [(1 + math.cos(math.pi * x / x_pi + phase0)) / 2 for x in xs]
        offset, amplitude, error = linear_fit(basis, powers)
        if amplitude < 0:
            return error, x_pi, (phase0 + math.pi) % (2 * math.pi), offset + amplitude, -amplitude
        return error, x_pi, phase0, offset, amplitude

    best = None
    for step in range(120):
        x_pi = span / 12 * (60 ** (step / 119))
        for phase_step in range(36):
            candidate = evaluate(x_pi, phase_step * math.pi / 36)
            if best is None or candidate[0] < best[0]:
                best = candidate
    for _ in range(3):
        _, x_pi, phase0 = best[:3]
        for scale in [1 + step / 200 for step in range(-12, 13)]:
            for shift in [step * math.pi / 360 for step in range(-6, 7)]:
                candidate = evaluate(x_pi * scale, phase0 + shift)
                if candidate[0] < best[0]:
                    best = candidate
    error, x_pi, phase0, offset, amplitude = best
    return MZIFit(offset, amplitude, x_pi, phase0 % (2 * math.pi), math.sqrt(error / len(powers)), x_unit)


def _extreme(points, value, highest):
    return min(points, key=lambda point: ((-1 if highest else 1) * value(point), abs(point.voltage)))


def fit_trusted(fit) -> bool:
    return fit is not None and fit.amplitude > 0 and fit.rms < FIT_TRUST_FRACTION * fit.amplitude


def fitted_extremes(fit, xs, points):
    """Return the measured points nearest the fit's first maximum and null."""
    measured = [(x, point) for x, point in zip(xs, points) if point.power is not None]
    start, stop = min(x for x, _ in measured), max(x for x, _ in measured)
    start_phase = fit.phase(start)
    targets = []
    for offset in (0.0, math.pi):
        turns = math.ceil((start_phase - math.pi / 2 - offset) / (2 * math.pi))
        target = (offset + 2 * math.pi * turns - fit.phase0) / fit.phase_per_x
        targets.append(min(max(target, start), stop))
    bright, null = (min(measured, key=lambda item: (abs(item[0] - target), item[0])) for target in targets)
    window = EXTREME_WINDOW_RAD / fit.phase_per_x
    near = [item for item in measured if abs(item[0] - targets[1]) <= window] or [null]
    return bright[1], min(near, key=lambda item: (item[1].power, item[0]))[1]


def first_adjacent_extremes(points, value, linear, resolve=None):
    """The first bright and dark turning points that are adjacent in the sweep, or None.

    A turn is confirmed once the reading moves back by TURN_FRACTION of the full
    swing, so noise inside a lobe cannot split it. A lobe touching either end of
    the sweep may be cut off mid-slope; it counts only if it reaches the outer
    EDGE_FRACTION of the swing (in dB for a dark lobe of linear power). With
    ``resolve(kind, point)``, every turn is passed through it: it returns the
    point to use for that state, or None when the lobe is not a real state.
    """
    points = sorted(points, key=lambda point: point.voltage)
    values = [value(point) for point in points]
    high, low = max(values), min(values)
    swing = high - low
    if len(points) < 2 or swing <= 0:
        return None
    rise = TURN_FRACTION * swing

    def outer(kind, index):
        level = values[index]
        if kind == "bright":
            return level >= high - EDGE_FRACTION * swing
        if linear and low > 0:
            depth, extinction = 10 * math.log10(high / level), 10 * math.log10(high / low)
            return depth >= (1 - EDGE_FRACTION) * extinction
        return level <= low + EDGE_FRACTION * swing

    turns = []
    hi = lo = 0
    trend = None
    for index, level in enumerate(values):
        if level > values[hi]:
            hi = index
        if level < values[lo]:
            lo = index
        if trend != "down" and values[hi] - level >= rise:
            turns.append(("bright", hi))
            trend, lo = "down", index
        elif trend != "up" and level - values[lo] >= rise:
            turns.append(("dark", lo))
            trend, hi = "up", index
    # The last lobe has no confirming retreat, so it is an edge lobe.
    if trend == "down" and lo > turns[-1][1] and outer("dark", lo):
        turns.append(("dark", lo))
    elif trend == "up" and hi > turns[-1][1] and outer("bright", hi):
        turns.append(("bright", hi))
    if turns and turns[0][1] == 0 and not outer(*turns[0]):
        turns.pop(0)
    states = [(kind, points[index]) for kind, index in turns]
    if resolve is not None:
        states = [(kind, resolve(kind, point)) for kind, point in states]
        states = [(kind, point) for kind, point in states if point is not None]
    for first, second in zip(states, states[1:]):
        if first[0] != second[0]:
            found = dict((first, second))
            return found["bright"], found["dark"]
    return None


def extract_calibration(probe, points, xs, unit="mW", x_unit="mW",
                        min_extinction_db=DEFAULT_MIN_EXTINCTION_DB) -> MZISweep:
    """Extract cross/bar voltages from measured sweep extremes and an optional fit."""
    points = tuple(points)
    fit = fit_mzi_response(xs, [point.power for point in points], x_unit)
    with_contrast = [point for point in points if point.contrast_db is not None]
    contrast = len(with_contrast) >= 2 and len(with_contrast) == len([point for point in points if point.power is not None])
    if contrast:
        measured, value = with_contrast, lambda point: point.contrast_db
        extinction = max(map(value, measured)) - min(map(value, measured))
    else:
        measured = [point for point in points if point.power is not None and math.isfinite(point.power)]
        if len(measured) < 2:
            raise ValueError(f"{probe.name}: the detector returned fewer than two readings")
        value = lambda point: point.power
        high, low = max(map(value, measured)), min(map(value, measured))
        extinction = math.inf if low <= 0 < high else 10 * math.log10(high / low) if low > 0 else 0.0
    if extinction < min_extinction_db:
        raise ValueError(f"{probe.name}: only {extinction:.1f} dB change at output {probe.output + 1}; "
                         f"check that input {probe.input + 1} is lit and the detector is on that output")
    # Save actual optical extrema from the sweep. A cosine fit can describe the
    # fringe for analysis, but must not move a commanded state away from a
    # measured reading. The states are the first adjacent bright/dark pair, so
    # both sit on the lowest-power half-fringe; the global extremes are used only
    # when the sweep shows no such pair.
    resolve = _edge_check(fit, xs, points, measured)
    pair = first_adjacent_extremes(measured, value, not contrast, resolve)
    if pair:
        bright, dark = pair
    else:
        # Without an adjacent pair, take the global extremes; an unconfirmed sweep edge is only the slope
        # running out, and the next point inward would be no better, so refuse instead of guessing.
        found = {}
        for kind in ("bright", "dark"):
            point = _extreme(measured, value, kind == "bright")
            found[kind] = resolve(kind, point)
            if found[kind] is None:
                raise ValueError(f"{probe.name}: the {kind} state is not inside the sweep "
                                 f"({point.voltage:g} V is where the fringe is cut); extend the voltage range")
        bright, dark = found["bright"], found["dark"]
    cross, bar = (bright, dark) if probe.bright_crossed else (dark, bright)
    return MZISweep(probe, points, cross, bar, extinction, fit, unit)


def refine_window(fit, x_per_v2, voltage, v_max, half_width_rad=REFINE_HALF_WIDTH_RAD,
                  count=REFINE_POINTS) -> list[float]:
    """Voltages for a fine re-scan around a coarse state, evenly spaced in heater power.

    ``x_per_v2`` converts V² to the fit's x (heater mW per V², or 1 for V²). Near 0 V the phase moves
    slowly with voltage, so the window is set in phase, not volts. Without a trusted fit it falls back
    to ±REFINE_FALLBACK_HALF_V.
    """
    if fit_trusted(fit) and x_per_v2 > 0:
        x0, dx = x_per_v2 * voltage * voltage, half_width_rad / fit.phase_per_x
        low, high = max(0.0, x0 - dx), min(x_per_v2 * v_max * v_max, x0 + dx)
        xs = [low + (high - low) * index / (count - 1) for index in range(count)]
        volts = [math.sqrt(x / x_per_v2) for x in xs]
    else:
        low, high = max(0.0, voltage - REFINE_FALLBACK_HALF_V), min(v_max, voltage + REFINE_FALLBACK_HALF_V)
        volts = [low + (high - low) * index / (count - 1) for index in range(count)]
    steps = sorted({round(round(v / VOLTAGE_RESOLUTION_V) * VOLTAGE_RESOLUTION_V, 2) for v in volts})
    return [v for v in steps if 0.0 <= v <= v_max]


def pick_refined(kind, points, fit, x_per_v2, near_voltage):
    """The measured fine-scan point nearest the real ``kind`` ("bright"/"dark") extremum, and that extremum's voltage.

    The fine readings are fitted locally with the coarse fit's period held fixed,
    P = a + C·cos(θ) + S·sin(θ) with θ = π·x/x_π (linear least squares), so only the
    fringe's position and depth come from the fine data. The state stays a measured
    point: the one nearest the fitted extremum of the lobe at ``near_voltage``. Without
    a trusted coarse fit, or too few readings, it is the measured extreme.

    For a dark state, a point with no reading (the meter's below-range answer) is a
    candidate too: at a deep null the light is darker than the meter can read, so that
    point is not missing data but the best one. It is never used for the local fit.
    """
    measured = [point for point in points if point.power is not None and math.isfinite(point.power)]
    if not measured:
        raise ValueError("the fine re-scan returned no readings")
    bright = kind == "bright"
    below_range = [] if bright else [point for point in points if point.power is None]
    extreme = max if bright else min
    fallback = extreme(measured, key=lambda point: point.power), None
    if not fit_trusted(fit) or len(measured) < 4 or x_per_v2 <= 0:
        return fallback
    import numpy as np

    xs = np.array([x_per_v2 * point.voltage ** 2 for point in measured])
    theta = math.pi * xs / fit.x_pi
    design = np.column_stack([np.ones_like(theta), np.cos(theta), np.sin(theta)])
    (_, c, s), *_ = np.linalg.lstsq(design, np.array([point.power for point in measured]), rcond=None)
    if math.hypot(c, s) <= 0:
        return fallback
    # P = a + b·cos(θ − ψ): bright where θ = ψ (mod 2π), dark where θ = ψ + π.
    psi = math.atan2(s, c) + (0.0 if bright else math.pi)
    theta0 = math.pi * x_per_v2 * near_voltage ** 2 / fit.x_pi
    target_theta = psi + 2 * math.pi * round((theta0 - psi) / (2 * math.pi))
    target_x = target_theta * fit.x_pi / math.pi
    target_v = math.sqrt(max(target_x, 0.0) / x_per_v2)
    chosen = min(measured + below_range,
                 key=lambda point: (abs(x_per_v2 * point.voltage ** 2 - max(target_x, 0.0)), point.voltage))
    return chosen, target_v


def _edge_check(fit, xs, points, measured):
    """``state_ok(kind, point)``: is this measured point a real bright/dark state, not a fringe cut short?

    With a trusted fit, the point's own lobe must have its true extremum inside the swept range (then
    only the voltage grid limits how close the point is), or the point must already be within
    EDGE_STATE_TOLERANCE_RAD of it. A lobe whose extremum would need less power than the sweep's start
    (negative heater power) or more than its end is never a state, however flat it reads near 0 V.
    Without a trusted fit the first point is never a state and the rest keep the reading-based rules.
    """
    x_of = {id(point): x for point, x in zip(points, xs)}
    first = min(measured, key=lambda point: point.voltage)
    last = max(measured, key=lambda point: point.voltage)
    x_low, x_high = x_of[id(first)], x_of[id(last)]
    trusted = fit_trusted(fit)

    def residual(kind, point):
        target = 0.0 if kind == "bright" else math.pi
        return (fit.phase(x_of[id(point)]) - target + math.pi) % (2 * math.pi) - math.pi

    def resolve(kind, point):
        """The state to use for this turn: the point itself, the sweep end its lobe peaks past, or None."""
        if not trusted:
            return None if point is first else point
        offset = residual(kind, point)
        if abs(offset) <= EDGE_STATE_TOLERANCE_RAD:
            return point
        extremum_x = x_of[id(point)] - offset / fit.phase_per_x
        if x_low <= extremum_x <= x_high:
            return point
        # The lobe peaks past the sweep: its end is the state only if it is already there.
        end = first if extremum_x < x_low else last
        return end if abs(residual(kind, end)) <= EDGE_STATE_TOLERANCE_RAD else None

    return resolve
