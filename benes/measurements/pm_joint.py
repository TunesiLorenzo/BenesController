"""Measured, multi-context coordinate descent for a shared MZI voltage table.

An external intensity dip is not assigned to an individual MZI state.  Each
coordinate is instead the voltage of one *logical* state in the complete
table.  Its loss is wrong-output power over all received power, measured for
both local input arms in several complete network configurations.  Harmonic
and quadratic fits propose measurements; only freshly measured voltages are
returned.  The caller performs independent routing validation before saving.
"""

from __future__ import annotations

import math
import random
import time
from collections import Counter
from dataclasses import asdict, dataclass
from statistics import median

from benes.measurements.measurement_control import check_stop
from benes.measurements.mzi_fit import MZISweep, SweepPoint
from benes.measurements.mzi_probing import Probe
from benes.measurements.pm_joint_acquisition import JointAcquisition


RESOLUTION_V = 0.01
COARSE_POINTS = 13
MIN_MEASURABLE_SWING = 0.002


def _linear_solve(matrix, values):
    """Small pivoted linear solve; no optional numeric dependency is needed."""
    rows = [list(map(float, row)) + [float(value)] for row, value in zip(matrix, values)]
    count = len(rows)
    for column in range(count):
        pivot = max(range(column, count), key=lambda row: abs(rows[row][column]))
        if abs(rows[pivot][column]) < 1e-12:
            return None
        rows[column], rows[pivot] = rows[pivot], rows[column]
        scale = rows[column][column]
        rows[column] = [value / scale for value in rows[column]]
        for row in range(count):
            if row != column:
                scale = rows[row][column]
                rows[row] = [a - scale * b for a, b in zip(rows[row], rows[column])]
    return tuple(row[-1] for row in rows)


def _regression(xs, ys, frequency):
    columns = [(1.0, math.cos(frequency * x), math.sin(frequency * x)) for x in xs]
    coefficients = _linear_solve(
        [[sum(row[i] * row[j] for row in columns) for j in range(3)] for i in range(3)],
        [sum(row[i] * y for row, y in zip(columns, ys)) for i in range(3)],
    )
    if coefficients is None:
        return None
    residual = sum((sum(a * b for a, b in zip(row, coefficients)) - y) ** 2
                   for row, y in zip(columns, ys))
    return coefficients, residual


@dataclass(frozen=True)
class Fringe:
    """A proposal model, never evidence that an external null is a local state."""

    frequency_v2: float
    offset: float
    cosine: float
    sine: float
    rms: float
    swing: float
    cycles: float

    @property
    def half_period_v2(self):
        return math.pi / self.frequency_v2

    def value(self, x):
        return self.offset + self.cosine * math.cos(self.frequency_v2 * x) + self.sine * math.sin(self.frequency_v2 * x)

    def minima(self, low_x, high_x):
        phase = math.atan2(self.sine, self.cosine) + math.pi
        start = math.ceil((self.frequency_v2 * low_x - phase) / (2 * math.pi))
        finish = math.floor((self.frequency_v2 * high_x - phase) / (2 * math.pi))
        return tuple((phase + 2 * math.pi * turn) / self.frequency_v2 for turn in range(start, finish + 1))


def fit_fringe(points, minimum_cycles=0.4, maximum_cycles=4.0):
    """Fit an unknown-frequency sinusoid to measured (V, fractional loss) data.

    A bounded frequency search avoids assigning a period to a flat trace.  A
    clipped fringe can still provide a starting proposal; neither the fitted
    phase nor frequency certifies a cross/bar voltage.
    """
    usable = [(float(v) ** 2, float(y)) for v, y in points if y is not None and math.isfinite(y)]
    if len(usable) < 5:
        return None
    xs, ys = zip(*usable)
    span = max(xs) - min(xs)
    swing = max(ys) - min(ys)
    if span <= 0 or swing < MIN_MEASURABLE_SWING:
        return None
    # Centering keeps the small least-squares system well conditioned.
    origin = min(xs)
    centered = [x - origin for x in xs]
    maximum_cycles = min(maximum_cycles, (len(set(xs)) - 1) / 2 - 0.1)
    if maximum_cycles <= minimum_cycles:
        return None
    best = None
    count = 160
    step = (maximum_cycles - minimum_cycles) / count
    for index in range(count + 1):
        cycles = minimum_cycles + index * step
        frequency = cycles * 2 * math.pi / span
        fit = _regression(centered, ys, frequency)
        if fit is not None and (best is None or fit[1] < best[0]):
            best = (fit[1], cycles, fit[0])
    if best is None:
        return None
    for _ in range(3):
        center = best[1]
        step /= 8
        for index in range(-8, 9):
            cycles = center + index * step
            if not minimum_cycles <= cycles <= maximum_cycles:
                continue
            fit = _regression(centered, ys, cycles * 2 * math.pi / span)
            if fit is not None and fit[1] < best[0]:
                best = (fit[1], cycles, fit[0])
    residual, cycles, (offset, a, b) = best
    frequency = cycles * 2 * math.pi / span
    cosine = a * math.cos(frequency * origin) - b * math.sin(frequency * origin)
    sine = a * math.sin(frequency * origin) + b * math.cos(frequency * origin)
    rms = math.sqrt(residual / len(usable))
    if math.hypot(a, b) < MIN_MEASURABLE_SWING / 2 or rms > 0.3 * swing:
        return None
    return Fringe(frequency, offset, cosine, sine, rms, swing, cycles)


def routing_contexts(network, name, crossed, *, backgrounds=2, seed=197):
    """Complete ideal configurations covering both input arms of ``name``.

    These describe desired routing, not assumptions about the present heater
    states.  They remain fixed between optimization passes.  A second,
    independent seed can be used by callers for withheld validation contexts.
    """
    if name not in network.switches:
        raise ValueError(f"Unknown MZI: {name}")
    if isinstance(backgrounds, bool) or not isinstance(backgrounds, int) or backgrounds < 2:
        raise ValueError("Use at least two complete backgrounds")
    names = tuple(network.switches)
    stage, pair = network.switches[name]
    rng = random.Random(seed)
    reference = dict.fromkeys(names, False)
    reference[name] = bool(crossed)
    reference_traces = [network.trace(source, reference) for source in range(network.size)]
    sources = [next(source for source, trace in enumerate(reference_traces) if trace.rows[stage] == row)
               for row in pair]
    # Keep the two ideal illuminated prefixes fixed.  Both backgrounds can
    # then use the same lasers, and acquisition groups the contexts by input
    # while holding one selector output.  Downstream and unused branches
    # still change, exposing configuration-dependent cancellations.
    protected = {other for source in sources for other, _ in reference_traces[source].states
                 if network.switches[other][0] < stage}
    configurations = []
    for index in range(backgrounds):
        if index == 0:
            states = dict.fromkeys(names, False)
        elif index == 1:
            states = dict.fromkeys(names, True)
        else:
            states = {other: bool(rng.getrandbits(1)) for other in names}
        for other in protected:
            states[other] = reference[other]
        states[name] = bool(crossed)
        configurations.append(states)
    contexts = []
    for background, states in enumerate(configurations):
        traces = [network.trace(source, states) for source in range(network.size)]
        for arm, row in enumerate(pair):
            source = next(source for source, trace in enumerate(traces) if trace.rows[stage] == row)
            contexts.append({"states": dict(states), "input": source,
                             "expected_output": traces[source].rows[-1],
                             "arm": arm, "background": background})
    return contexts


def training_contexts(network, seed=197, compact=True):
    """One balanced objective shared by every table-coordinate update."""
    names = tuple(network.switches)
    rng = random.Random(seed)

    def coverage_of(states, source):
        trace = network.trace(source, states)
        local = [(name, state, network.switches[name][1].index(trace.rows[network.switches[name][0]]))
                 for name, state in trace.states]
        # Pairs of switches lit in sequence. Without every bar/cross
        # combination of such a pair, flipping both can cancel on every
        # training path and a wrong table still reaches zero loss.
        pairs = [(first[:2], second[:2]) for index, first in enumerate(local) for second in local[index + 1:]]
        return set(local), set(pairs)

    configurations = [dict.fromkeys(names, False), dict.fromkeys(names, True)]
    possible = set()
    for _ in range(64):
        states = {name: bool(rng.getrandbits(1)) for name in names}
        for variant in (states, {name: not value for name, value in states.items()}):
            for source in range(network.size):
                possible |= coverage_of(variant, source)[1]
    covered = set()
    for states in configurations:
        for source in range(network.size):
            covered |= coverage_of(states, source)[1]
    for _ in range(256):
        if covered >= possible:
            break
        candidates = []
        for _ in range(16):
            states = {name: bool(rng.getrandbits(1)) for name in names}
            gain = set()
            for source in range(network.size):
                gain |= coverage_of(states, source)[1]
            candidates.append((len(gain - covered), states, gain))
        best, states, gain = max(candidates, key=lambda item: item[0])
        if best:
            configurations.append(states)
            covered |= gain
    contexts = [{"states": dict(states), "input": source, "expected_output": network.mapping(states)[source],
                 "background": index}
                for index, states in enumerate(configurations) for source in range(network.size)]
    if not compact:
        return contexts
    coverage = [coverage_of(context["states"], context["input"]) for context in contexts]
    counts = Counter(item for local, _ in coverage for item in local)
    pair_counts = Counter(item for _, pairs in coverage for item in pairs)
    selected = set(range(len(contexts)))
    for index in reversed(range(len(contexts))):
        local, pairs = coverage[index]
        if all(counts[item] > 2 for item in local) and all(pair_counts[item] > 1 for item in pairs):
            selected.remove(index)
            for item in local:
                counts[item] -= 1
            for item in pairs:
                pair_counts[item] -= 1
    # This fixed pool is used for every coordinate and every round.  Dropping
    # different contexts per switch would no longer descend one global loss.
    return [context for index, context in enumerate(contexts) if index in selected]


class JointTableCalibrator:
    """Optimize all table coordinates without trusting initial switch labels.

    ``initialize`` performs low-resolution identification scans and supplies
    two separated voltage candidates per switch.  ``refine`` updates all 24
    logical-state coordinates against measured multi-context leakage.  Saved
    tables are optional starting hints and are never verification evidence.
    """

    def __init__(self, controller, detector, network, voltages, settle_s,
                 tolerance_v=0.05, on_progress=None, on_point=None,
                 stop_event=None, sleep=time.sleep):
        supplied = tuple(sorted(set(float(value) for value in voltages)))
        if len(supplied) < 3 or any(not math.isfinite(value) or value < 0 for value in supplied):
            raise ValueError("Joint calibration needs at least three finite nonnegative voltages")
        first = math.ceil(supplied[0] / RESOLUTION_V - 1e-10)
        last = math.floor(supplied[-1] / RESOLUTION_V + 1e-10)
        if last - first < 4:
            raise ValueError("The approved range needs at least five reachable 0.01 V positions")
        if not math.isfinite(settle_s) or settle_s < 0:
            raise ValueError("Settling time must be finite and nonnegative")
        if not math.isfinite(tolerance_v) or tolerance_v < RESOLUTION_V:
            raise ValueError("Voltage tolerance must be at least the 0.01 V board resolution")
        self.low, self.high = round(first * RESOLUTION_V, 6), round(last * RESOLUTION_V, 6)
        self.voltages, self.tolerance_v = supplied, tolerance_v
        self.controller, self.detector, self.network = controller, detector, network
        self.on_progress, self.on_point, self.stop_event = on_progress, on_point, stop_event
        self.acq = JointAcquisition(controller, detector, network, voltages, settle_s,
                                    tolerance_v=tolerance_v, on_progress=on_progress,
                                    stop_event=stop_event, sleep=sleep)
        self.latest_name = None
        self.latest_diagnostics = None
        self.initialization = {}
        self.fringes = {}
        self.current_estimates = {}
        self._contexts = {}
        self._through_cache = {}
        self.training = training_contexts(network)
        self._coarse = self._grid(self.low ** 2, self.high ** 2, COARSE_POINTS)

    def _command(self, value):
        return round(max(self.low, min(self.high, round(float(value) / RESOLUTION_V) * RESOLUTION_V)), 6)

    def _grid(self, low_x, high_x, count):
        return tuple(sorted({self._command(math.sqrt(max(0, low_x + (high_x - low_x) * i / (count - 1))))
                             for i in range(count)}))

    def _progress(self, phase, **values):
        if self.on_progress is not None:
            self.on_progress({"phase": phase, "name": self.latest_name, **values})

    def through(self, name):
        """Training configurations whose ideal light path crosses ``name``.

        Only these depend on its voltage once the rest of the table is right,
        so scanning the others would only cost bench time.
        """
        if name not in self._through_cache:
            self._through_cache[name] = [
                context for context in self.training
                if any(other == name for other, _ in self.network.trace(context["input"], context["states"]).states)]
        return self._through_cache[name]

    def contexts(self, name, state, backgrounds=2):
        key = (name, state, backgrounds)
        if key not in self._contexts:
            self._contexts[key] = [context for context in self.through(name)
                                   if context["states"][name] == (state == "cross")]
        return self._contexts[key]

    def state_dict(self):
        return {"initialization": self.initialization,
                "fringes": {name: asdict(fit) for name, fit in self.fringes.items()}}

    def load_state_dict(self, state):
        self.initialization = dict(state.get("initialization", {}))
        self.fringes = {name: Fringe(**value) for name, value in state.get("fringes", {}).items()
                        if name in self.network.switches}

    def restore_initialization(self, initialization):
        self.initialization = dict(initialization)
        self.fringes = {name: Fringe(**value["fringe"]) for name, value in initialization.items()
                        if name in self.network.switches and value.get("fringe")}

    def _line(self, name, voltages, contexts, estimates, phase, repeats=1):
        check_stop(self.stop_event)
        values = tuple(dict.fromkeys(self._command(voltage) for voltage in voltages))
        results = self.acq.line(name, values, contexts, estimates, phase=phase, repeats=repeats)
        if len(results) != len(values):
            raise ValueError("Acquisition returned an incomplete voltage scan")
        for value, result in zip(values, results):
            if abs(result["voltage_v"] - value) > 1e-8:
                raise ValueError("Acquisition changed the requested voltage order")
            objective = result.get("objective")
            if not result.get("valid") or objective is None or not math.isfinite(objective) or not 0 <= objective <= 1:
                raise ValueError(f"{name}: incomplete or unsupported routing measurement at {value:.2f} V")
        return results

    @staticmethod
    def _fit(results):
        return fit_fringe([(result["voltage_v"], result["objective"]) for result in results])

    def _initial_pair(self, fit, results):
        """Choose a useful proposal pair, without calling an external dip bar."""
        span = self.high ** 2 - self.low ** 2
        half = fit.half_period_v2 if fit is not None else span / 3
        # A range that does not contain opposite endpoints cannot be repaired
        # by extrapolating a voltage outside the operator's approved range.
        if half > span:
            half = span / 2
        minima = fit.minima(self.low ** 2, self.high ** 2) if fit is not None else ()
        candidates = []
        for x in minima:
            for other in (x - half, x + half):
                if self.low ** 2 <= other <= self.high ** 2:
                    a, b = self._command(math.sqrt(x)), self._command(math.sqrt(other))
                    if a != b:
                        candidates.append((max(a, b), a, b))
        if candidates:
            _, a, b = min(candidates)
            return {"bar": a, "cross": b}
        best = min(results, key=lambda result: (result["objective"], result["voltage_v"]))["voltage_v"]
        x = min(max(best ** 2, self.low ** 2), self.high ** 2 - half)
        return {"bar": self._command(math.sqrt(x)), "cross": self._command(math.sqrt(x + half))}

    def initialize(self, start=None, on_update=None):
        """Acquire period proposals and return a complete, unverified table."""
        start = start or {}
        estimates = {}
        span = self.high ** 2 - self.low ** 2
        for name in self.network.switches:
            values = start.get(name, {})
            try:
                bar, cross = float(values["bar"]), float(values["cross"])
                usable = (math.isfinite(bar) and math.isfinite(cross) and self.low <= bar <= self.high
                          and self.low <= cross <= self.high and abs(bar - cross) >= 2 * RESOLUTION_V)
            except (KeyError, TypeError, ValueError, OverflowError):
                usable = False
            estimates[name] = ({"bar": self._command(bar), "cross": self._command(cross)} if usable else
                               {"bar": self.low, "cross": self._command(math.sqrt(self.low ** 2 + span / 2))})
        self.current_estimates = estimates
        for index, name in enumerate(self.network.switches):
            check_stop(self.stop_event)
            self.latest_name = name
            self._progress("initialization", index=index + 1, total=len(estimates), status="coarse identification")
            # Use both arms.  This scan only supplies a period and a starting
            # phase, so it is not repeated under four expensive contexts.
            contexts = routing_contexts(self.network, name, False)[:2]
            results = self._line(name, self._coarse, contexts, estimates, "initialization")
            fit = self._fit(results)
            if fit is not None:
                self.fringes[name] = fit
            proposal = self._initial_pair(fit, results)
            used_hint = bool(start.get(name)) and all(
                isinstance(start[name].get(state), (int, float))
                and math.isfinite(start[name][state]) and self.low <= start[name][state] <= self.high
                for state in ("bar", "cross")) and abs(estimates[name]["bar"] - estimates[name]["cross"]) >= 2 * RESOLUTION_V
            if not used_hint:
                estimates[name] = proposal
            diagnostics = {"phase": "initialization", "name": name, "scan": results,
                           "period_resolved": fit is not None, "proposal": proposal,
                           "used_saved_hint": used_hint, "verified": False}
            if fit is not None:
                diagnostics["half_period_v2"] = fit.half_period_v2
                diagnostics["fit_rms"] = fit.rms
                diagnostics["fringe"] = asdict(fit)
            self.initialization[name] = diagnostics
            self.latest_diagnostics = diagnostics
            if on_update is not None:
                on_update(name, {other: dict(values) for other, values in estimates.items()}, diagnostics)
        # Relabeling here is a measured starting proposal, not a verified
        # assignment.  Arbitrary end-to-end fringe phases otherwise commonly
        # initialize most binary states backwards and trap local descent.
        self._orient_start(estimates)
        if on_update is not None:
            name = next(reversed(estimates))
            on_update(name, {other: dict(values) for other, values in estimates.items()}, self.initialization[name])
        return estimates

    def _orient_start(self, estimates):
        contexts = [context for context in training_contexts(self.network, compact=False) if context["background"] < 4]
        profiles = self.acq.batch(contexts, estimates, phase="initial_label_proposal", repeats=1)
        names = tuple(self.network.switches)
        best = None
        runner_up = -math.inf
        configurations = [context["states"] for context in contexts[::self.network.size]]
        coupling = self.acq.output_coupling()
        normalized = []
        for profile in profiles:
            corrected = [max(0.0, profile["powers_mw"][output]) / coupling[output]
                         for output in range(self.network.size)]
            total = sum(corrected)
            normalized.append([value / total if total > 0 else 0.0 for value in corrected])
        for mask in range(1 << len(names)):
            score = 0.0
            for background, states in enumerate(configurations):
                flipped = {name: states[name] ^ bool(mask >> index & 1) for index, name in enumerate(names)}
                mapping = self.network.mapping(flipped)
                score += sum(normalized[background * self.network.size + source][output]
                             for source, output in enumerate(mapping))
            if best is None or score > best[0]:
                if best is not None:
                    runner_up = max(runner_up, best[0])
                best = (score, mask)
            else:
                runner_up = max(runner_up, score)
        score, mask = best
        swapped = [name for index, name in enumerate(names) if mask >> index & 1]
        for name in swapped:
            estimates[name] = {"bar": estimates[name]["cross"], "cross": estimates[name]["bar"]}
        proposal = {"swapped": swapped, "mean_routing_share": score / len(profiles),
                    "score_gap": (score - runner_up) / len(profiles), "verified": False,
                    "profiles": profiles}
        for diagnostic in self.initialization.values():
            diagnostic["label_proposal"] = proposal

    def restart(self, estimates, attempt=1):
        """Deterministic bounded phase perturbation for a stalled joint run.

        Both logical voltages receive the same V-squared shift when possible,
        retaining their measured approximate half-period separation.  This is
        only a new starting table; all coordinates must be measured again.
        """
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise ValueError("Restart attempt must be a positive integer")
        rng = random.Random(7919 + attempt)
        span = self.high ** 2 - self.low ** 2
        result = {}
        for name in self.network.switches:
            pair = estimates[name]
            half = self.fringes[name].half_period_v2 if name in self.fringes else span / 3
            shift = rng.choice((-1, 1)) * rng.uniform(0.2, 0.55) * half
            xs = {state: float(pair[state]) ** 2 for state in ("bar", "cross")}
            shift = max(self.low ** 2 - min(xs.values()), min(self.high ** 2 - max(xs.values()), shift))
            result[name] = {state: self._command(math.sqrt(x + shift)) for state, x in xs.items()}
        return result

    @staticmethod
    def _quadratic_candidate(results):
        ordered = sorted(results, key=lambda result: result["voltage_v"])
        best = min(range(len(ordered)), key=lambda index: ordered[index]["objective"])
        if best == 0 or best == len(ordered) - 1:
            return None
        chosen = ordered[best - 1:best + 2]
        origin = chosen[1]["voltage_v"] ** 2
        xs = [result["voltage_v"] ** 2 - origin for result in chosen]
        coefficients = _linear_solve([[x * x, x, 1] for x in xs],
                                     [result["objective"] for result in chosen])
        if coefficients is None or coefficients[0] <= 0:
            return None
        vertex = -coefficients[1] / (2 * coefficients[0])
        if xs[0] < vertex < xs[-1] and vertex + origin >= 0:
            return math.sqrt(vertex + origin)
        return None

    @staticmethod
    def _partition(name, state, results):
        partition = []
        for result in results:
            profiles = [profile for profile in result["profiles"] if profile["states"][name] == (state == "cross")]
            values = [profile["objective"] for profile in profiles if profile.get("objective") is not None]
            # No informative configuration for this state: nothing to descend.
            partition.append({**result, "profiles": profiles,
                              "objective": sum(values) / len(values) if values else 1.0})
        return partition

    def _switch(self, name, estimates, round_number):
        current = dict(estimates[name])
        fit = self.fringes.get(name)
        grids = {}
        mode = "global" if round_number <= 1 or fit is None else "local"
        for state, voltage in current.items():
            if mode == "global":
                grid = self._coarse
            else:
                radius = max(0.16 * fit.half_period_v2, 2 * max(voltage, 0.25) * self.tolerance_v * 3)
                grid = self._grid(max(self.low ** 2, voltage ** 2 - radius),
                                  min(self.high ** 2, voltage ** 2 + radius), 5)
            grids[state] = tuple(sorted(set(grid + (voltage,))))
        grid = tuple(sorted(set(grids["bar"] + grids["cross"])))
        diagnostic = {state: {"name": name, "state": state, "before_v": current[state],
                              "attempts": [], "verified": False} for state in ("bar", "cross")}
        self.latest_diagnostics = {"states": diagnostic}
        self.acq.reset_references()
        scanned = self._line(name, grid, self.through(name), estimates, "joint_scan")
        partitioned = {state: self._partition(name, state, scanned) for state in ("bar", "cross")}
        if mode == "local" and any(
                min(points, key=lambda point: point["objective"])["voltage_v"] in (grid[0], grid[-1])
                and min(point["objective"] for point in points) > 0.03 for points in partitioned.values()):
            for state, points in partitioned.items():
                diagnostic[state]["attempts"].append({"mode": mode, "points": points})
            grid = tuple(sorted(set(self._coarse + tuple(current.values()))))
            scanned = self._line(name, grid, self.through(name), estimates, "joint_global_retry")
            partitioned = {state: self._partition(name, state, scanned) for state in ("bar", "cross")}
            mode = "global"
        proposals, confirmation_values = {}, set(current.values())
        flank = max(self.tolerance_v, 2 * RESOLUTION_V)
        for state, points in partitioned.items():
            diagnostic[state]["attempts"].append({"mode": mode, "points": points})
            best = min(points, key=lambda point: (point["objective"], abs(point["voltage_v"] - current[state])))
            candidates = [best["voltage_v"]]
            fitted = self._fit(points) if mode == "global" else None
            if fitted is not None:
                self.fringes[name] = fitted
                candidates.extend(math.sqrt(x) for x in fitted.minima(self.low ** 2, self.high ** 2))
            quadratic = self._quadratic_candidate(points)
            if quadratic is not None:
                candidates.append(quadratic)
            proposals[state] = sorted({self._command(value) for value in candidates})
            for proposal in proposals[state]:
                confirmation_values.update((self._command(proposal - flank), proposal,
                                            self._command(proposal + flank)))
        # Bar and cross are independent coordinates in disjoint configurations
        # of the same global loss.  Measuring them together halves selector
        # moves without coupling their optimization objectives.
        confirmation = self._line(name, sorted(confirmation_values), self.through(name),
                                  estimates, "joint_confirmation")
        confirmation = self._edge_retry(name, estimates, confirmation, current)
        edges = (self.low, self.high)
        endpoints, traces = {}, {}
        for state in ("bar", "cross"):
            confirmed = self._partition(name, state, confirmation)
            points = partitioned[state]
            old = next(point for point in confirmed if point["voltage_v"] == current[state])
            # A small penalty prefers an interior minimum, which can be
            # bracketed, over an equally good one on the range limit.
            chosen = min(confirmed, key=lambda point: (point["objective"] + (0.01 if point["voltage_v"] in edges else 0),
                                                       abs(point["voltage_v"] - current[state])))
            selected = chosen["voltage_v"]
            left = [point for point in confirmed if point["voltage_v"] < selected]
            right = [point for point in confirmed if point["voltage_v"] > selected]
            swing = max(point["objective"] for point in points) - min(point["objective"] for point in points)
            bracketed = selected not in (self.low, self.high)
            supported = (bracketed and bool(left and right) and swing >= MIN_MEASURABLE_SWING
                         and chosen["objective"] <= min(point["objective"] for point in left + right))
            diagnostic[state]["attempts"].append({"mode": "confirmation", "points": confirmed})
            diagnostic[state].update({"after_v": selected, "before_objective": old["objective"],
                                      "objective": chosen["objective"], "swing": swing,
                                      "bracketed": bracketed, "supported": supported,
                                      "verified": supported, "confirmation": confirmed,
                                      "contexts": self.contexts(name, state)})
            endpoints[state] = SweepPoint(selected, chosen["objective"])
            traces[state] = points + confirmed
        self._separate(name, estimates, endpoints, traces, diagnostic)
        return endpoints, traces, diagnostic

    def _edge_retry(self, name, estimates, confirmation, current):
        """Measure the same fringe phase one period inside the range.

        A minimum on the approved voltage limit cannot be bracketed, so it is
        never accepted. The fringe repeats every period in V², so the same
        state usually also exists one period away, inside the range.
        """
        fit = self.fringes.get(name)
        if fit is None:
            return confirmation
        flank = max(self.tolerance_v, 2 * RESOLUTION_V)
        extra = set()
        for state in ("bar", "cross"):
            confirmed = self._partition(name, state, confirmation)
            best = min(confirmed, key=lambda point: (point["objective"], abs(point["voltage_v"] - current[state])))
            if best["voltage_v"] not in (self.low, self.high):
                continue
            x = best["voltage_v"] ** 2
            for other in (x - 2 * fit.half_period_v2, x + 2 * fit.half_period_v2):
                if self.low ** 2 < other < self.high ** 2:
                    voltage = self._command(math.sqrt(other))
                    extra.update((self._command(voltage - flank), voltage, self._command(voltage + flank)))
        extra -= {result["voltage_v"] for result in confirmation}
        if not extra:
            return confirmation
        merged = {result["voltage_v"]: result for result in confirmation}
        merged.update((result["voltage_v"], result) for result in
                      self._line(name, sorted(extra), self.through(name), estimates, "joint_edge_retry"))
        return [merged[voltage] for voltage in sorted(merged)]

    def _separate(self, name, estimates, endpoints, traces, diagnostic):
        """Keep bar and cross on opposite fringe phases.

        Each coordinate descends its own partition of the loss, so both can
        settle on one physical state when other switches are still wrong.
        The fitted period then places the worse state half a period from the
        better one, and that antipode is measured before it is accepted.
        """
        fit = self.fringes.get(name)
        if fit is None:
            return
        separation = fit.frequency_v2 * (endpoints["cross"].voltage ** 2 - endpoints["bar"].voltage ** 2)
        separation = (separation + math.pi) % (2 * math.pi) - math.pi
        if abs(separation) >= math.pi / 2:
            return
        keep = min(("bar", "cross"), key=lambda state: endpoints[state].power)
        move = "cross" if keep == "bar" else "bar"
        x = endpoints[keep].voltage ** 2
        antipodes = [math.sqrt(other) for other in (x - fit.half_period_v2, x + fit.half_period_v2)
                     if self.low ** 2 <= other <= self.high ** 2]
        if not antipodes:
            return
        flank = max(self.tolerance_v, 2 * RESOLUTION_V)
        values = sorted({self._command(value + offset) for value in antipodes for offset in (-flank, 0, flank)})
        table = {other: dict(pair) for other, pair in estimates.items()}
        table[name][keep] = endpoints[keep].voltage
        measured = self._partition(name, move, self._line(name, values, self.through(name), table,
                                                          "joint_separation"))
        chosen = min(measured, key=lambda point: point["objective"])
        diagnostic[move]["attempts"].append({"mode": "separation", "points": measured})
        diagnostic[move].update({"after_v": chosen["voltage_v"], "objective": chosen["objective"],
                                 "separated_from": keep})
        endpoints[move] = SweepPoint(chosen["voltage_v"], chosen["objective"])
        traces[move] = traces[move] + measured

    def refine(self, estimates, round_number, on_update=None, skip_names=()):
        """Return a complete updated table, GUI traces, and measured evidence.

        The method intentionally never marks a table verified.  Independent
        full-output routing checks, voltage stability, and ambiguity checks
        belong to the caller and are required before persistence.
        """
        if isinstance(round_number, bool) or not isinstance(round_number, int) or round_number < 1:
            raise ValueError("Round number must be a positive integer")
        table = {}
        for name in self.network.switches:
            if name not in estimates or not {"bar", "cross"} <= set(estimates[name]):
                raise ValueError(f"{name}: a complete starting table is required")
            table[name] = {}
            for state in ("bar", "cross"):
                value = float(estimates[name][state])
                if not math.isfinite(value) or not self.low <= value <= self.high:
                    raise ValueError(f"{name}: starting voltage outside approved range")
                table[name][state] = self._command(value)
        self.current_estimates = table
        names = list(self.network.switches)
        if round_number % 2 == 0:
            names.reverse()
        sweeps, diagnostics = {}, {}
        for index, name in enumerate(names):
            if name in skip_names:
                continue
            check_stop(self.stop_event)
            self.latest_name = name
            self._progress("joint_refinement", index=index + 1, total=len(names), round=round_number,
                           status="optimizing shared cross/bar coordinates")
            endpoints, traces, per_state = self._switch(name, table, round_number)
            all_points = []
            losses = {state: point.power for state, point in endpoints.items()}
            for state, points in traces.items():
                table[name][state] = endpoints[state].voltage
                for result in points:
                    point = SweepPoint(result["voltage_v"], result["objective"])
                    all_points.append(point)
                    if self.on_point is not None:
                        self.on_point(name, len(all_points), len(points) * 2, point)
            probe_contexts = routing_contexts(self.network, name, True)
            context = probe_contexts[0]
            probe = Probe(name, context["input"], context["expected_output"], True,
                          tuple((other, crossed) for other, crossed in context["states"].items() if other != name),
                          probe_contexts[1]["input"])
            leakage = max(losses.values())
            isolation = 10 * math.log10(max(1e-15, 1 - leakage) / max(1e-15, leakage))
            sweeps[name] = MZISweep(probe, tuple(all_points), endpoints["cross"], endpoints["bar"],
                                    isolation, None, "fraction")
            diagnostics[name] = {"method": "joint_routing_loss", "round": round_number,
                                 "states": per_state,
                                 "verified": all(item["supported"] for item in per_state.values()),
                                 "table_verified": False,
                                 "training_context_count": len(self.training),
                                 "supported": all(item["supported"] for item in per_state.values()),
                                 "objective": sum(losses.values()) / 2}
            self.latest_diagnostics = diagnostics[name]
            if on_update is not None:
                on_update(name, {other: dict(values) for other, values in table.items()},
                          sweeps[name], diagnostics[name])
        # Coordinate descent cannot exchange a pair whose labels are reversed;
        # the measured global relabelling can. A swap counts as a voltage
        # change, so a relabelled round is never taken as converged.
        self._orient_start(table)
        self.current_estimates = table
        return table, sweeps, diagnostics
