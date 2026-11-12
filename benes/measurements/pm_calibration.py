"""Joint power-only calibration of the complete cross/bar voltage table.

One fixed input laser is enabled at a time. Both voltages of every MZI are
optimized against complete routing requirements under multiple backgrounds.
An individual end-to-end null never establishes a local switch state.
Only a stable table with unique labels, both-arm differential checks, 36-route
coverage and independent complete configurations is persisted. Port indices
are zero-based. Earlier local-null checkpoints cannot resume this method.
"""

from __future__ import annotations

import csv
import json
import math
import random
import time
from dataclasses import asdict, dataclass, field, replace
from itertools import product
from pathlib import Path

from benes.measurements.measurement_control import CalibrationStopped, check_stop, select_output, wait
from benes.measurements.mzi_characterization import _session, heater_drive, require_ready, save_calibration
from benes.measurements.mzi_fit import MZIFit, MZISweep, SweepPoint, extract_calibration, mw_to_dbm
from benes.measurements.mzi_probing import Probe
from benes.measurements.pm_joint import JointTableCalibrator
from benes.measurements.power_route_check import plan_route_checks

# Rounds of sweeps; the run stops as soon as a round changes nothing.
DEFAULT_MAX_ROUNDS = 6
# A round is converged when no voltage moved by more than this [V].
DEFAULT_TOLERANCE_V = 0.05
# Mean routing leakage below which a round's table is verified even if not yet stable.
VERIFY_LOSS = 0.01
# A permutation test trusts an input whose brightest output beats the next by this much [dB].
DEFAULT_LABEL_MARGIN_DB = 10.0
# At most this many permutation tests after each round.
DEFAULT_MAX_LABEL_TESTS = 6
# The route check found the Newport lasers need this long after switching [s].
LASER_CHANGE_SETTLE_S = 5.0
# Candidate tests scored per label-test choice, at most.
_TEST_SCORE_BUDGET = 2_000_000


# --------------------------------------------------------------------------- topology


def leak_paths(network, states, name, source, max_leaks=2):
    """Every path from ``source`` with at most ``max_leaks`` held MZIs leaking.

    ``name`` is free (both states, no leak cost); every other MZI follows
    ``states`` or, at the cost of one leak, the other state. Returns
    (output, leaks, state of ``name`` or None if not passed).
    """
    found = []
    stages = len(network.pairs)

    def visit(stage, row, leaks, swept):
        if stage == stages:
            found.append((row, leaks, swept))
            return
        switch = network.at.get((stage, row))
        if switch is None:
            visit(stage + 1, network.step(stage, row, False), leaks, swept)
        elif switch == name:
            for crossed in (True, False):
                visit(stage + 1, network.step(stage, row, crossed), leaks, crossed)
        else:
            visit(stage + 1, network.step(stage, row, states[switch]), leaks, swept)
            if leaks < max_leaks:
                visit(stage + 1, network.step(stage, row, not states[switch]), leaks + 1, swept)

    visit(0, source, 0, None)
    return found


@dataclass(frozen=True)
class IsolatedProbe:
    probe: Probe
    # Paths reaching the read output after exactly one and exactly two leaks.
    first_order: int
    second_order: int


# Topology searches depend only on the wiring, so they are kept between runs.
_PROBE_CACHE: dict = {}
_TABLE_CACHE: dict = {}


def _isolated(network, name, fixed, inputs, outputs):
    fixed = dict(fixed)
    others = [other for other in network.switches if other != name]
    free = [other for other in others if other not in fixed]
    best = None
    for bits in product((True, False), repeat=len(free)):
        states = {**fixed, **dict(zip(free, bits))}
        bars = sum(not crossed for crossed in states.values())
        for source in inputs:
            paths = leak_paths(network, states, name, source)
            ends = {crossed: row for row, leaks, crossed in paths if leaks == 0 and crossed is not None}
            if len(ends) != 2 or ends[True] == ends[False]:
                continue
            for bright_crossed in (True, False):
                output = ends[bright_crossed]
                if output not in outputs:
                    continue
                first = sum(1 for row, leaks, _ in paths if row == output and leaks == 1)
                second = sum(1 for row, leaks, _ in paths if row == output and leaks == 2)
                key = (first, second, bars, source, output, not bright_crossed)
                if best is None or key < best[0]:
                    best = (key, states, source, output, bright_crossed)
    if best is None:
        return None
    key, states, source, output, bright_crossed = best
    background = tuple((other, states[other]) for other in others)
    dark = network.mapping({**states, name: not bright_crossed})
    probe = Probe(name, source, output, bright_crossed, background, dark.index(output))
    return IsolatedProbe(probe, key[0], key[1])


def isolated_probe(network, name, fixed=None, inputs=None, outputs=None) -> IsolatedProbe | None:
    """The probe of ``name`` whose read output is hardest for leaked light to reach.

    Every other MZI not in ``fixed`` may take either state. Probes are ranked
    by the number of paths that reach the read output after one leak, then
    after two, then by fewest MZIs held at bar.
    """
    if name not in network.switches:
        raise ValueError(f"Unknown MZI: {name}")
    fixed = tuple(sorted((other, bool(crossed)) for other, crossed in (fixed or {}).items() if other != name))
    inputs = tuple(range(network.size) if inputs is None else inputs)
    outputs = frozenset(range(network.size) if outputs is None else outputs)
    key = (network.pairs, network.links, name, fixed, inputs, outputs)
    if key not in _PROBE_CACHE:
        _PROBE_CACHE[key] = _isolated(network, name, fixed, inputs, outputs)
    return _PROBE_CACHE[key]


# --------------------------------------------------------------------------- sweep extraction


def extract_extremes(controller, probe, points, voltages, unit="mW") -> MZISweep:
    """Cross and bar from the measured optical extrema of the sweep."""
    points = tuple(points)
    drives = [heater_drive(controller, probe.name, voltage) for voltage in voltages]
    xs, x_unit = [x for x, _ in drives], drives[0][1]
    if sum(point.power is not None and math.isfinite(point.power) for point in points) < 4:
        raise ValueError(f"{probe.name}: fewer than four readings")
    return extract_calibration(probe, points, xs, unit, x_unit)


# --------------------------------------------------------------------------- label tests


@dataclass(frozen=True)
class LabelTest:
    """One commanded configuration, every input lit in turn, every output read."""

    states: dict
    # powers[input][output] in mW, None when unreadable.
    powers: tuple
    # Output each input reaches when the labels are right.
    expected: tuple
    # Brightest output per input, None when no output reads.
    brightest: tuple
    # Brightest over the next output, per input [dB]; None without a second reading.
    margins_db: tuple
    margin_db: float
    power_uncertainty: tuple[float, float] | None = None

    def clean(self, source) -> bool:
        margin = self.margins_db[source]
        return self.brightest[source] is not None and margin is not None and margin >= self.margin_db

    @property
    def observed(self) -> tuple:
        """Output per input, None where the input is not clearly routed."""
        return tuple(self.brightest[source] if self.clean(source) else None for source in range(len(self.powers)))


@dataclass(frozen=True)
class LabelResult:
    tests: tuple[LabelTest, ...]
    # MZIs whose cross and bar voltages were the wrong way round.
    swapped: tuple[str, ...]
    # Label assignments still consistent with the tests (1 when fully settled).
    remaining: int
    # Mismatched input readings of the best assignment; 0 when consistent.
    mismatches: int
    # (test index, input) whose light was not clearly at one output.
    ambiguous: tuple[tuple[int, int], ...]
    # MZIs on the routes of the ambiguous inputs: likely left part-way.
    suspects: tuple[str, ...]

    @property
    def consistent(self) -> bool:
        return self.mismatches == 0

    @property
    def resolved(self) -> bool:
        """A unique assignment supported by complete, unambiguous measurements."""
        return self.consistent and self.remaining == 1 and not self.ambiguous


def route_table(network):
    """(names, mapping of every configuration); bit k of a configuration set means names[k] is cross."""
    key = (network.pairs, network.links)
    if key not in _TABLE_CACHE:
        names = tuple(network.switches)
        table = [network.mapping({name: bool(bits >> index & 1) for index, name in enumerate(names)})
                 for bits in range(1 << len(names))]
        _TABLE_CACHE[key] = names, table
    return _TABLE_CACHE[key]


def _power_evidence(powers, target=None, power_uncertainty=None):
    """Conservative isolation from measured values and an explicit head specification.

    A finite signed linear measurement is distinct from an absent reading.
    Zero can establish isolation only with a nonzero specified uncertainty;
    an unavailable sentinel never establishes a power bound.
    """
    absolute, relative = 0.0, 0.0
    if power_uncertainty is not None:
        absolute, relative = power_uncertainty
        if (not math.isfinite(absolute) or absolute < 0 or not math.isfinite(relative)
                or not 0 <= relative < 1):
            raise ValueError("Optical power uncertainty must have finite nonnegative bounds")
    complete = all(value is not None and math.isfinite(value)
                   and (value >= 0 if absolute > 0 else value > 0) for value in powers)
    positive = [(value, output) for output, value in enumerate(powers)
                if value is not None and math.isfinite(value) and value > 0]
    brightest = max(positive)[1] if positive else None
    if target is None:
        target = brightest
    margin = None
    if complete and target is not None:
        lower = max(0.0, powers[target] * (1 - relative) - absolute)
        competitors = [value * (1 + relative) + absolute for output, value in enumerate(powers)
                       if output != target]
        upper = max(competitors) if competitors else None
        if lower > 0 and upper is not None and upper > 0:
            margin = 10 * (math.log10(lower) - math.log10(upper))
    return brightest, margin, complete


def evaluate_label_test(states, powers, expected, margin_db, power_uncertainty=None) -> LabelTest:
    if not math.isfinite(margin_db) or margin_db <= 0:
        raise ValueError("Pass margin must be positive")
    size = len(expected)
    if len(powers) != size or any(len(row) != size for row in powers):
        raise ValueError("Read every input at every output for a label test")
    brightest, margins = [], []
    for row in powers:
        output, margin, _ = _power_evidence(row, power_uncertainty=power_uncertainty)
        brightest.append(output)
        margins.append(margin)
    return LabelTest(dict(states), tuple(tuple(row) for row in powers), tuple(expected), tuple(brightest),
                     tuple(margins), margin_db, power_uncertainty)


def choose_label_test(table, hypotheses, rng=None):
    """Configuration bits that best split ``hypotheses``, or None when none splits them.

    Scored by the largest group of hypotheses predicting the same
    permutation, then by the number of groups.
    """
    rng = rng or random.Random(0)
    candidates = range(len(table))
    budget = max(1, _TEST_SCORE_BUDGET // max(1, len(hypotheses)))
    if len(table) > budget:
        candidates = sorted(rng.sample(range(len(table)), budget))
    best = None
    for config in candidates:
        groups = {}
        for hypothesis in hypotheses:
            key = table[config ^ hypothesis]
            groups[key] = groups.get(key, 0) + 1
        score = (max(groups.values()), -len(groups), config)
        if best is None or score < best[0]:
            best = (score, config)
    if best is None or best[0][0] == len(hypotheses):
        return None
    return best[1]


def resolve_labels(network, measure, margin_db=DEFAULT_LABEL_MARGIN_DB, max_tests=DEFAULT_MAX_LABEL_TESTS,
                   on_test=None, stop_event=None, power_uncertainty=None) -> LabelResult:
    """Find which MZIs have cross and bar swapped.

    ``measure(states)`` applies the commanded ``states`` with the current
    labels and returns powers[input][output] in mW. The first test is
    all-cross; each further test is the configuration that best splits the
    assignments still consistent with every clean reading.
    """
    if not isinstance(max_tests, int) or isinstance(max_tests, bool) or max_tests < 1:
        raise ValueError("Use at least one label test")
    names, table = route_table(network)
    count = len(table)
    mismatches = [0] * count
    tests, ambiguous = [], []
    config = count - 1  # every MZI cross
    rng = random.Random(0)
    while True:
        check_stop(stop_event)
        states = {name: bool(config >> index & 1) for index, name in enumerate(names)}
        powers = measure(states)
        test = evaluate_label_test(states, powers, table[config], margin_db, power_uncertainty)
        tests.append(test)
        for source, output in enumerate(test.observed):
            if output is None:
                ambiguous.append((len(tests) - 1, source))
                continue
            for hypothesis in range(count):
                if table[config ^ hypothesis][source] != output:
                    mismatches[hypothesis] += 1
        if on_test is not None:
            on_test(test, len(tests))
        fewest = min(mismatches)
        hypotheses = [hypothesis for hypothesis in range(count) if mismatches[hypothesis] == fewest]
        if len(hypotheses) == 1 or len(tests) >= max_tests:
            break
        following = choose_label_test(table, hypotheses, rng)
        if following is None:
            break
        config = following
    # Indistinguishable assignments route every configuration alike; keep the fewest swaps.
    best = min(hypotheses, key=lambda hypothesis: (bin(hypothesis).count("1"), hypothesis))
    swapped = tuple(name for index, name in enumerate(names) if best >> index & 1)
    suspects = _suspects(network, names, tests, ambiguous, best)
    return LabelResult(tuple(tests), swapped, len(hypotheses), fewest, tuple(ambiguous), suspects)


def _suspects(network, names, tests, ambiguous, hypothesis):
    """MZIs on every ambiguous input's physical route, or on any of them when they share none."""
    routes = []
    for index, source in ambiguous:
        # The physical state is the commanded one, flipped where the label is swapped.
        states = {name: tests[index].states[name] != bool(hypothesis >> position & 1)
                  for position, name in enumerate(names)}
        routes.append({name for name, _ in network.trace(source, states).states})
    if not routes:
        return ()
    shared = set.intersection(*routes) or set.union(*routes)
    return tuple(name for name in names if name in shared)


def measure_configuration(controller, detector, network, estimates, states, settle_s, stop_event=None,
                          sleep=time.sleep, reverse=False, on_output=None, sources=None):
    """Apply ``states`` with the estimated voltages; light each input and read all six outputs."""
    for name in network.switches:
        check_stop(stop_event)
        estimate = estimates.get(name)
        if estimate is None:
            raise ValueError(f"{name}: no measured endpoints for routing verification")
        voltage = estimate["cross" if states[name] else "bar"]
        if controller.applied_voltages.get(name) != voltage:
            controller.drive_voltage(name, voltage)
    wait(settle_s, stop_event, sleep)
    powers = [None] * network.size
    if sources is None:
        sources = range(network.size - 1, -1, -1) if reverse else range(network.size)
    for source in sources:
        check_stop(stop_event)
        if getattr(detector.lasers, "lit", None) != source:
            detector.lasers.light_only(source, minimum_settle_s=LASER_CHANGE_SETTLE_S)
        row, raw_row = [], []
        for output in range(network.size):
            check_stop(stop_event)
            select_output(detector.switch, output)
            for attempt in range(3):
                check_stop(stop_event)
                try:
                    power = detector.read_power()
                except ValueError as error:
                    if not getattr(error, "measurement_retryable", False):
                        raise
                    power = None
                if power is not None or attempt == 2:
                    break
                wait(0.3, stop_event, sleep)
            signed = getattr(detector, "allow_negative_readings", False)
            if power is not None and (not math.isfinite(power) or (power < 0 and not signed)):
                raise ValueError(f"Invalid optical power at output {output + 1}")
            raw_row.append(power)
            if power is not None:
                power = max(0.0, power)
            row.append(power)
            if on_output is not None:
                on_output(source, output, power)
        powers[source] = row
        positive_total = sum(value for value in row if value is not None)
        negative_total = sum(-value for value in raw_row if value is not None and value < 0)
        if negative_total > 0.1 * positive_total:
            raise ValueError("Negative meter offset exceeds 10% of positive routing power")
        uncertainty = getattr(detector, "power_uncertainty", None)
        if uncertainty is not None and any(value is not None and value < -uncertainty[0] for value in raw_row):
            raise ValueError("Negative meter offset exceeds the head uncertainty; check the meter zero")
        if not hasattr(detector, "raw_configuration_powers"):
            detector.raw_configuration_powers = {}
        detector.raw_configuration_powers[source] = raw_row
    return powers


# --------------------------------------------------------------------------- the run


@dataclass
class PMCalibrationRun:
    """Filled as the run goes, so a stopped run keeps what was measured."""

    # One {name: MZISweep} per round, as measured.
    rounds: list = field(default_factory=list)
    # One LabelResult per round that ran label tests, and that round's number.
    labels: list = field(default_factory=list)
    label_rounds: list = field(default_factory=list)
    # name -> latest MZISweep, with cross and bar swapped where the labels said so.
    results: dict = field(default_factory=dict)
    # name -> {"cross": V, "bar": V}, the current best voltages.
    estimates: dict = field(default_factory=dict)
    # Largest voltage change of each completed round [V]; inf when an MZI had no earlier value.
    changes: list = field(default_factory=list)
    # (round, name, why) for sweeps that failed or need attention.
    warnings: list = field(default_factory=list)
    converged: bool = False
    # The unfinished round keeps its original sweep order and starting estimates.
    active_order: list = field(default_factory=list)
    active_previous: dict = field(default_factory=dict)
    # Adaptive searches and raw profiles; endpoints remain provisional until verified.
    minima: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    verified: bool = False
    saved: bool = False
    input_wavelengths_nm: dict = field(default_factory=dict)
    power_uncertainty: tuple[float, float] | None = None
    meter_head_id: str = ""
    method: str = "joint_table_v3"
    initialized: bool = False
    initialization: dict = field(default_factory=dict)
    acquisition: dict = field(default_factory=dict)
    loss_history: list = field(default_factory=list)
    restart_count: int = 0
    last_progress: dict = field(default_factory=dict)
    initial_hints: dict = field(default_factory=dict)
    pending_commit: bool = False

    def swap(self, name) -> None:
        """Exchange ``name``'s cross and bar: its bright extreme was the other state."""
        estimate = self.estimates[name]
        estimate["cross"], estimate["bar"] = estimate["bar"], estimate["cross"]
        item = self.results.get(name)
        if item is not None:
            probe = replace(item.probe, bright_crossed=not item.probe.bright_crossed)
            self.results[name] = MZISweep(probe, item.points, item.bar, item.cross, item.extinction_db,
                                          item.fit, item.unit)
        detail = self.minima.get(name)
        if detail is not None:
            if "states" in detail:
                detail["states"]["cross"], detail["states"]["bar"] = (
                    detail["states"]["bar"], detail["states"]["cross"])
                detail["verified"] = False
                detail["label_corrected"] = True
            for entry in detail.get("nulls", []) + detail.get("wavelength_checks", []):
                if entry.get("state") in ("cross", "bar"):
                    entry["state"] = "bar" if entry["state"] == "cross" else "cross"


def _change(previous, current, names):
    largest = 0.0
    for name in names:
        before, after = previous.get(name), current.get(name)
        if after is None:
            continue
        if before is None:
            return math.inf
        largest = max(largest, abs(before["cross"] - after["cross"]), abs(before["bar"] - after["bar"]))
    return largest


def _sweep_from_record(record):
    probe = record["probe"]
    probe["background"] = tuple(tuple(item) for item in probe["background"])
    fit = record["fit"]
    return MZISweep(
        Probe(**probe), tuple(SweepPoint(**point) for point in record["points"]),
        SweepPoint(**record["cross"]), SweepPoint(**record["bar"]),
        math.inf if record["extinction_db"] is None else record["extinction_db"],
        None if fit is None else MZIFit(**fit), record["unit"])


def _label_from_record(record):
    tests = tuple(LabelTest(test["states"], tuple(tuple(row) for row in test["powers"]),
                            tuple(test["expected"]), tuple(test["brightest"]),
                            tuple(test["margins_db"]), test["margin_db"], test.get("power_uncertainty"))
                  for test in record["tests"])
    return LabelResult(tests, tuple(record["swapped"]), record["remaining"], record["mismatches"],
                       tuple(tuple(item) for item in record["ambiguous"]), tuple(record["suspects"]))


def _finite_record(value):
    """Represent unresolved/infinite quantities as JSON null, never invented data."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite_record(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_record(item) for item in value]
    return value


def save_pm_checkpoint(path, context, run):
    """Atomically save a restartable run at a completed measurement boundary."""
    path = Path(path)
    record = {"version": 3, "method": "joint_table_v3", "context": context, "run": {
        "rounds": [{name: asdict(item) for name, item in sweeps.items()} for sweeps in run.rounds],
        "labels": [asdict(item) for item in run.labels], "label_rounds": run.label_rounds,
        "results": {name: asdict(item) for name, item in run.results.items()},
        "estimates": run.estimates, "changes": run.changes, "warnings": run.warnings,
        "converged": run.converged, "active_order": run.active_order,
        "active_previous": run.active_previous, "minima": run.minima, "checks": run.checks,
        "verified": run.verified, "saved": run.saved, "input_wavelengths_nm": run.input_wavelengths_nm,
        "power_uncertainty": run.power_uncertainty, "meter_head_id": run.meter_head_id,
        "initialized": run.initialized, "initialization": run.initialization, "acquisition": run.acquisition,
        "loss_history": run.loss_history, "restart_count": run.restart_count, "last_progress": run.last_progress,
        "initial_hints": run.initial_hints, "pending_commit": run.pending_commit}}
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(_finite_record(record), indent=2, allow_nan=False) + "\n", encoding="utf-8")
    pending.replace(path)


def load_pm_checkpoint(path):
    """Return the saved context and run, rejecting incomplete or unsupported files."""
    record = json.loads(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("version") != 3
            or record.get("method") != "joint_table_v3" or not isinstance(record.get("context"), dict)):
        raise ValueError("This checkpoint uses the removed calibration method; start a new joint table calibration")
    data = record["run"]
    run = PMCalibrationRun()
    run.rounds = [{name: _sweep_from_record(item) for name, item in sweeps.items()}
                  for sweeps in data["rounds"]]
    run.labels = [_label_from_record(item) for item in data["labels"]]
    run.label_rounds = list(data["label_rounds"])
    run.estimates = dict(data["estimates"])
    run.results = {name: _sweep_from_record(item) for name, item in data["results"].items()}
    run.changes = [math.inf if value is None else value for value in data["changes"]]
    run.warnings = [tuple(item) for item in data["warnings"]]
    run.converged = bool(data["converged"])
    run.active_order = list(data["active_order"])
    run.active_previous = dict(data["active_previous"])
    run.minima = dict(data["minima"])
    run.checks = list(data["checks"])
    run.verified = bool(data["verified"])
    run.saved = bool(data["saved"])
    run.input_wavelengths_nm = dict(data.get("input_wavelengths_nm", {}))
    run.power_uncertainty = data.get("power_uncertainty")
    run.meter_head_id = data.get("meter_head_id", "")
    run.initialized = bool(data.get("initialized", False))
    run.initialization = dict(data.get("initialization", {}))
    run.acquisition = dict(data.get("acquisition", {}))
    run.loss_history = list(data.get("loss_history", []))
    run.restart_count = int(data.get("restart_count", 0))
    run.last_progress = dict(data.get("last_progress", {}))
    run.initial_hints = dict(data.get("initial_hints", {}))
    run.pending_commit = bool(data.get("pending_commit", False))
    if len(run.rounds) < len(run.changes) or len(run.rounds) > len(run.changes) + 1:
        raise ValueError("Invalid Power Meter (New) checkpoint round state")
    if len(run.rounds) > len(run.changes) and (not run.active_order or
                                                any(name not in run.active_order for name in run.rounds[-1])):
        raise ValueError("Invalid Power Meter (New) checkpoint sweep order")
    return record["context"], run


def _profile_record(powers, source, expected, states, margin_db, alternative=None, power_uncertainty=None):
    """A full-port routing check; absent or clipped readings cannot certify isolation."""
    brightest, margin, complete = _power_evidence(powers, expected, power_uncertainty)
    wanted = powers[expected]
    differential = None
    if complete and alternative is not None and wanted + powers[alternative] > 0:
        differential = (wanted - powers[alternative]) / (wanted + powers[alternative])
    return {"input": source, "expected_output": expected, "alternative_output": alternative,
            "brightest_output": brightest, "powers_mw": list(powers), "margin_db": margin,
            "differential": differential, "states": dict(states), "power_uncertainty": power_uncertainty,
            "passed": complete and brightest == expected and margin is not None and margin >= margin_db}


def verify_adjacent(controller, detector, network, estimates, probe, settle_s,
                    margin_db=DEFAULT_LABEL_MARGIN_DB, stop_event=None, sleep=time.sleep):
    """Test both states and both input arms at the same shared endpoint voltages.

    The second input uses its own fixed laser wavelength. Opposing output powers
    must exchange dominance when the MZI switches, so a reversed label cannot
    pass merely because the right output happened to receive some light.
    """
    background = dict.fromkeys(network.switches, True)
    background.update(probe.background)
    mappings = {state: network.mapping({**background, probe.name: state}) for state in (True, False)}
    sources = [source for source in range(network.size) if mappings[True][source] != mappings[False][source]]
    readings = []
    for source in sources:
        for state in (True, False):
            check_stop(stop_event)
            states = {**background, probe.name: state}
            powers = measure_configuration(controller, detector, network, estimates, states, settle_s,
                                           stop_event, sleep, sources=(source,))[source]
            readings.append(_profile_record(powers, source, mappings[state][source], states,
                                            margin_db, mappings[not state][source],
                                            getattr(detector, "power_uncertainty", None)))
            readings[-1]["raw_signed_powers_mw"] = detector.raw_configuration_powers[source]
    return {"kind": "adjacent", "name": probe.name, "passed": len(readings) == 4
            and all(row["passed"] and row["differential"] is not None and row["differential"] > 0
                    for row in readings), "readings": readings}


def verify_all_routes(controller, detector, network, estimates, settle_s,
                      margin_db=DEFAULT_LABEL_MARGIN_DB, stop_event=None, sleep=time.sleep,
                      on_output=None):
    """Reuse the 36-route coverage plan under alternating idle-heater backgrounds."""
    readings = []
    for source, target, route in plan_route_checks(network):
        check_stop(stop_event)
        # All switches, including those off the lit path, use measured endpoints.
        # Alternating backgrounds exercises different total heating conditions.
        states = dict.fromkeys(network.switches, (source + target) % 2 == 0)
        states.update(route.states)
        powers = measure_configuration(controller, detector, network, estimates, states, settle_s,
                                       stop_event, sleep, on_output=on_output, sources=(source,))[source]
        readings.append(_profile_record(powers, source, target, states, margin_db,
                                        power_uncertainty=getattr(detector, "power_uncertainty", None)))
        readings[-1]["raw_signed_powers_mw"] = detector.raw_configuration_powers[source]
    return {"kind": "routes", "name": None, "passed": len(readings) == network.size ** 2
            and all(row["passed"] for row in readings), "readings": readings}


def _verification_powers(profile, coupling=None):
    # Routing evidence uses the measured raw powers. Dark subtraction is useful
    # for optimization but must not create apparently perfect extinction.
    # Dividing by each output's relative coupling compares routed light, not
    # fiber and facet losses, so a dim correct port is not beaten by leakage
    # into a bright one.
    coupling = coupling or [1.0] * len(profile["raw_signed_powers_mw"])
    return [None if value is None else max(0.0, value) / coupling[output]
            for output, value in enumerate(profile["raw_signed_powers_mw"])]


def _coupled_uncertainty(uncertainty, coupling):
    """Scale the absolute meter bound to the weakest corrected output."""
    if uncertainty is None:
        return None
    return (uncertainty[0] / min(coupling), uncertainty[1])


def joint_verification_contexts(network, excluded=()):
    """Both arms/states, all 36 routes, and held-out complete configurations."""
    contexts = []
    for name in network.switches:
        probe = isolated_probe(network, name).probe
        background = dict.fromkeys(network.switches, True)
        background.update(probe.background)
        mappings = {state: network.mapping({**background, name: state}) for state in (True, False)}
        affected = [source for source in range(network.size) if mappings[True][source] != mappings[False][source]]
        for source in affected:
            for state in (True, False):
                contexts.append({"kind": "adjacent", "name": name, "input": source,
                                 "expected_output": mappings[state][source],
                                 "alternative_output": mappings[not state][source],
                                 "states": {**background, name: state}})
    for source, target, route in plan_route_checks(network):
        states = dict.fromkeys(network.switches, (source + target) % 2 == 0)
        states.update(route.states)
        contexts.append({"kind": "routes", "name": None, "input": source,
                         "expected_output": target, "states": states})
    used = {tuple(bool(states[name]) for name in network.switches) for states in excluded}
    used_mappings = {network.mapping(states) for states in excluded}
    rng = random.Random(7301)
    configs = []
    while len(configs) < 4:
        states = {name: bool(rng.getrandbits(1)) for name in network.switches}
        key, mapping = tuple(states.values()), network.mapping(states)
        if key in used or mapping in used_mappings:
            continue
        used.add(key)
        used_mappings.add(mapping)
        configs.append(states)
        for source, target in enumerate(mapping):
            contexts.append({"kind": "held_out", "name": None, "configuration": len(configs),
                             "input": source, "expected_output": target, "states": dict(states)})
    return contexts


def _scan_points(detail, state):
    """Every measured (voltage, objective) of one coordinate, across search modes."""
    attempts = detail.get("states", {}).get(state, {}).get("attempts", [])
    return [(point["voltage_v"], point["objective"]) for attempt in attempts for point in attempt.get("points", [])
            if point.get("objective") is not None and math.isfinite(point["objective"])]


def _snapshot(run, event, round_number, **extra):
    """Plain-data progress for the live convergence view; never fed back into the search."""
    return {"event": event, "round": round_number,
            "estimates": {name: dict(pair) for name, pair in run.estimates.items()},
            "objectives": {name: {state: value.get("objective") for state, value in detail.get("states", {}).items()}
                           for name, detail in run.minima.items()},
            "loss_history": list(run.loss_history),
            "changes": [None if not math.isfinite(change) else change for change in run.changes], **extra}


def _verification_snapshot(run, round_number):
    labels = run.labels[-1] if run.labels else None
    checks = []
    for group in run.checks:
        if group.get("round") != round_number:
            continue
        passed = [row["passed"] and (group["kind"] != "adjacent" or (row["differential"] or 0) > 0)
                  for row in group["readings"]]
        checks.append({"kind": group["kind"], "name": group["name"], "passed": group["passed"],
                       "readings": len(passed), "readings_passed": sum(passed)})
    return _snapshot(run, "verification", round_number, checks=checks, passed=run.verified,
                     labels_resolved=bool(labels and labels.resolved and not labels.swapped))


def _joint_verify(core, run, network, margin_db, max_label_tests, round_number,
                  on_label_test, on_labels, on_label_output, stop_event, checkpoint):
    core.acq.latest_name = None
    coupling = core.acq.output_coupling()
    uncertainty = _coupled_uncertainty(run.power_uncertainty, coupling)
    def measure(states):
        contexts = [{"states": states, "input": source,
                     "expected_output": network.mapping(states)[source]} for source in range(network.size)]
        profiles = core.acq.batch(contexts, run.estimates, phase="label_verification", repeats=3)
        powers = [_verification_powers(profile, coupling) for profile in profiles]
        if on_label_output is not None:
            for source, row in enumerate(powers):
                for output, power in enumerate(row):
                    on_label_output(source, output, power)
        return powers

    labels = resolve_labels(network, measure, margin_db=margin_db, max_tests=max_label_tests,
                            on_test=on_label_test, stop_event=stop_event,
                            power_uncertainty=uncertainty)
    run.labels.append(labels)
    run.label_rounds.append(round_number)
    if labels.resolved:
        for name in labels.swapped:
            run.swap(name)
        core.current_estimates = {name: dict(pair) for name, pair in run.estimates.items()}
        if on_labels is not None:
            on_labels(labels, round_number)
    checkpoint()
    if not labels.resolved or labels.swapped:
        run.warnings.append((round_number, "labels", "Unique routing labels require another refinement pass"
                             if labels.resolved else "Routing labels remain ambiguous or inconsistent"))
        return False
    excluded = []
    for detail in run.minima.values():
        for state in detail.get("states", {}).values():
            excluded.extend(context["states"] for context in state.get("contexts", [])
                            if isinstance(context, dict) and "states" in context)
    contexts = joint_verification_contexts(network, excluded)
    profiles = core.acq.batch(contexts, run.estimates, phase="routing_verification", repeats=3)
    groups = {}
    for context, profile in zip(contexts, profiles):
        key = context["kind"], context["name"]
        group = groups.setdefault(key, {"kind": context["kind"], "name": context["name"],
                                        "round": round_number, "readings": [], "passed": True,
                                        "output_coupling": list(coupling)})
        evidence = _profile_record(_verification_powers(profile, coupling), context["input"],
                                   context["expected_output"], context["states"], margin_db,
                                   context.get("alternative_output"), uncertainty)
        evidence.update(raw_signed_powers_mw=list(profile["raw_signed_powers_mw"]),
                        dark_corrected_powers_mw=list(profile["powers_mw"]),
                        voltages_v=dict(profile["voltages_v"]), configuration=context.get("configuration"))
        group["readings"].append(evidence)
        passed = evidence["passed"]
        if context["kind"] == "adjacent":
            passed = passed and evidence["differential"] is not None and evidence["differential"] > 0
        group["passed"] = group["passed"] and passed
    complete = (len(contexts) == 12 * 4 + 36 + 4 * network.size
                and len(profiles) == len(contexts) and len(groups) == len(network.switches) + 2)
    run.checks.extend(groups.values())
    checkpoint()
    return complete and all(group["passed"] for group in groups.values())


def run_pm_calibration(controller, detector, network, voltages, settle_s, start=None, names=None,
                       max_rounds=DEFAULT_MAX_ROUNDS, tolerance_v=DEFAULT_TOLERANCE_V,
                       label_margin_db=DEFAULT_LABEL_MARGIN_DB, max_label_tests=DEFAULT_MAX_LABEL_TESTS,
                       label_tests=True, save=True, run=None, on_round=None, on_step=None, on_point=None,
                       on_result=None, on_label_test=None, on_labels=None, on_label_output=None,
                       stop_event=None, sleep=time.sleep, on_checkpoint=None,
                       input_wavelengths_nm=None, on_progress=None, on_failure=None,
                       on_snapshot=None) -> PMCalibrationRun:
    """Find one shared complete table; a failed or stopped run never persists it."""
    voltages = tuple(sorted(set(float(value) for value in voltages)))
    if (len(voltages) < 3 or any(not math.isfinite(v) or not 0 <= v <= 10 for v in voltages)
            or math.floor(voltages[-1] * 100) - math.ceil(voltages[0] * 100) < 4):
        raise ValueError("Choose at least five reachable voltages in an approved interval within 0 to 10 V")
    require_ready(controller, network, voltages, settle_s)
    names = list(network.switches if names is None else names)
    if len(names) != len(network.switches) or set(names) != set(network.switches):
        raise ValueError("Joint table calibration requires all 12 MZIs in one run")
    if (not isinstance(max_rounds, int) or isinstance(max_rounds, bool) or not 2 <= max_rounds <= 10):
        raise ValueError("Use 2 to 10 complete refinement rounds")
    if not label_tests:
        raise ValueError("Joint table calibration requires routing label verification")
    if not math.isfinite(tolerance_v) or tolerance_v < 0.01:
        raise ValueError("The convergence tolerance must be at least 0.01 V")
    if not math.isfinite(label_margin_db) or label_margin_db <= 0:
        raise ValueError("Pass margin must be finite and positive")
    if set(detector.inputs) != set(range(network.size)) or set(detector.outputs) != set(range(network.size)):
        raise ValueError("Joint table calibration requires all six switchable inputs and readable outputs")
    if not all(callable(getattr(detector.lasers, method, None)) for method in ("dark", "light_only")):
        raise ValueError("Joint calibration needs a laser bank that can turn all inputs off and select one input")
    if save and not callable(getattr(controller, "set_calibrations", None)):
        raise ValueError("The voltage controller must support atomic table persistence")
    run = PMCalibrationRun() if run is None else run
    if run.method != "joint_table_v3":
        raise ValueError("The previous calibration method has been removed; start a new run")
    if not run.initial_hints and not run.initialized and start:
        run.initial_hints = {name: dict(pair) for name, pair in start.items()}
    head_id = getattr(detector, "head_id", "")
    uncertainty = getattr(detector, "power_uncertainty", None)
    if run.meter_head_id and run.meter_head_id != head_id:
        raise ValueError("The meter head changed since this checkpoint; start a new calibration")
    if run.power_uncertainty is not None and tuple(run.power_uncertainty) != tuple(uncertainty or ()):
        raise ValueError("The meter uncertainty changed since this checkpoint; start a new calibration")
    run.power_uncertainty, run.meter_head_id = uncertainty, head_id
    if input_wavelengths_nm is not None:
        wavelengths = {str(source): float(value) for source, value in input_wavelengths_nm.items()}
        if any(int(source) not in range(network.size) or not math.isfinite(value) or value <= 0
               for source, value in wavelengths.items()):
            raise ValueError("Input wavelengths must be finite positive metadata for existing inputs")
        if run.input_wavelengths_nm and run.input_wavelengths_nm != wavelengths:
            raise ValueError("Input wavelengths changed since this checkpoint")
        run.input_wavelengths_nm = wavelengths
    for name, pair in run.estimates.items():
        if name not in network.switches or any(state not in pair or not math.isfinite(pair[state])
                                               or not voltages[0] <= pair[state] <= voltages[-1]
                                               for state in ("bar", "cross")):
            raise ValueError("Checkpoint table voltages are outside the approved interval")
    run.verified = run.saved = run.converged = False
    last_checkpoint = [time.monotonic()]
    active_name = [None]
    core = None

    def checkpoint():
        if core is not None:
            run.acquisition = core.acq.latest_diagnostics
            if callable(getattr(core, "state_dict", None)):
                run.initialization = core.state_dict()
        if on_checkpoint is not None:
            on_checkpoint(run)
        last_checkpoint[0] = time.monotonic()

    def progress(event):
        run.last_progress = dict(event)
        name = event.get("name")
        if name in names and name != active_name[0]:
            active_name[0] = name
            if on_step is not None:
                on_step(isolated_probe(network, name).probe, names.index(name) + 1, len(names))
        if on_progress is not None:
            on_progress(event)
        if core is not None and time.monotonic() - last_checkpoint[0] >= 30:
            checkpoint()

    def emit(snapshot):
        if on_snapshot is not None:
            on_snapshot(snapshot)

    core = JointTableCalibrator(controller, detector, network, voltages, settle_s, tolerance_v=tolerance_v,
                                on_progress=progress, on_point=on_point, stop_event=stop_event, sleep=sleep)
    if run.initialization and callable(getattr(core, "load_state_dict", None)):
        core.load_state_dict(run.initialization)

    def body():
        try:
            core.acq.initialise()
            checkpoint()
            if not run.initialized:
                # Provisional defaults in a partial initialization are not
                # saved hints. Reusing them as hints would suppress discovery.
                hints = run.initial_hints
                def initialized(name, estimates, detail):
                    run.estimates = {key: dict(pair) for key, pair in estimates.items()}
                    run.initialization[name] = detail
                    checkpoint()
                    emit(_snapshot(run, "init", 0, name=name,
                                   scan=[(point["voltage_v"], point["objective"]) for point in detail.get("scan", [])],
                                   fringe=detail.get("fringe"), proposal=dict(detail.get("proposal", {}))))
                run.estimates = core.initialize(start=hints, on_update=initialized)
                run.initialized = True
                checkpoint()
            if run.pending_commit:
                run.verified = _joint_verify(core, run, network, label_margin_db, max_label_tests, len(run.changes),
                                             on_label_test, on_labels, on_label_output, stop_event, checkpoint)
                emit(_verification_snapshot(run, len(run.changes)))
                if run.verified:
                    check_stop(stop_event)
                    if save:
                        controller.set_calibrations({name: dict(run.estimates[name]) for name in names})
                        run.saved = True
                    run.converged, run.pending_commit = True, False
                    checkpoint()
                    return run
                run.pending_commit = False
                run.warnings.append((len(run.changes), "verification", "Pending table failed fresh verification; it was not saved"))
                checkpoint()
            for round_number in range(len(run.changes) + 1, max_rounds + 1):
                check_stop(stop_event)
                if on_round is not None:
                    on_round(round_number, max_rounds)
                if len(run.rounds) == round_number:
                    sweeps, previous = run.rounds[-1], run.active_previous
                else:
                    previous = {name: dict(pair) for name, pair in run.estimates.items()}
                    sweeps = {}
                    run.rounds.append(sweeps)
                    run.active_order, run.active_previous = list(names), previous
                    checkpoint()
                def updated(name, estimates, result, detail):
                    run.estimates = {key: dict(pair) for key, pair in estimates.items()}
                    run.results[name], run.minima[name], sweeps[name] = result, detail, result
                    if on_result is not None:
                        on_result(result)
                    checkpoint()
                    emit(_snapshot(run, "switch", round_number, name=name,
                                   scan={state: _scan_points(detail, state) for state in ("bar", "cross")}))
                    check_stop(stop_event)
                estimates, results, diagnostics = core.refine(run.estimates, round_number,
                                                              on_update=updated, skip_names=tuple(sweeps))
                run.estimates = {name: dict(pair) for name, pair in estimates.items()}
                run.results.update(results)
                run.minima.update(diagnostics)
                sweeps.update(results)
                change = _change(previous, run.estimates, names)
                costs = [state.get("objective") for detail in run.minima.values()
                         for state in detail.get("states", {}).values()
                         if isinstance(state.get("objective"), (int, float)) and math.isfinite(state["objective"])]
                loss = sum(costs) / len(costs) if costs else None
                # Independent verification is the acceptance test. Once the
                # measured leakage is low it is worth running even while the
                # voltages still drift slightly, which saves whole rounds.
                stable = round_number > 1 and (change <= tolerance_v
                                               or (loss is not None and loss <= VERIFY_LOSS))
                supported = len(sweeps) == len(names) and all(run.minima.get(name, {}).get("verified", False) for name in names)
                if stable and supported:
                    run.verified = _joint_verify(core, run, network, label_margin_db, max_label_tests, round_number,
                                                 on_label_test, on_labels, on_label_output, stop_event, checkpoint)
                    emit(_verification_snapshot(run, round_number))
                    if not run.verified:
                        run.warnings.append((round_number, "verification", "Shared table failed independent routing checks"))
                candidate_converged = bool(stable and supported and run.verified)
                run.pending_commit = candidate_converged and save
                run.changes.append(change)
                run.loss_history.append(loss)
                run.active_order, run.active_previous = [], {}
                checkpoint()
                emit(_snapshot(run, "round", round_number))
                if candidate_converged:
                    if save:
                        check_stop(stop_event)
                        controller.set_calibrations({name: dict(run.estimates[name]) for name in names})
                        run.saved = True
                    run.converged, run.pending_commit = True, False
                    checkpoint()
                    break
                if (run.restart_count == 0 and round_number >= 3 and max_rounds - round_number >= 2
                        and len(run.loss_history) >= 2 and loss is not None and loss > 0.03
                        and run.loss_history[-2] is not None
                        and abs(run.loss_history[-2] - loss) <= max(0.002, 0.02 * loss)):
                    run.restart_count += 1
                    run.warnings.append((round_number, "restart", "Routing loss stalled; trying one controlled new initialization"))
                    run.estimates = core.restart(run.estimates, attempt=run.restart_count)
                    run.minima.clear()
                    progress({"phase": "restart", "status": "running", "attempt": run.restart_count})
                    checkpoint()
                    emit(_snapshot(run, "restart", round_number))
            if not run.converged:
                run.warnings.append((len(run.changes), "calibration", "No complete stable table passed verification within the round budget"))
            return run
        except BaseException as error:
            current = getattr(core, "current_estimates", None)
            if run.initialized and current and set(current) == set(network.switches):
                run.estimates = {name: dict(pair) for name, pair in current.items()}
            name = getattr(core, "latest_name", None) or core.acq.latest_name or "initialization"
            detail = getattr(core, "latest_diagnostics", None)
            if name in names and isinstance(detail, dict):
                run.minima[name] = detail
            if not isinstance(error, CalibrationStopped):
                run.warnings.append((len(run.changes) + 1, name, str(error)))
                if on_failure is not None:
                    on_failure(name, str(error))
            try:
                checkpoint()
            except Exception as failure:
                if hasattr(error, "add_note"):
                    error.add_note(f"Partial joint calibration checkpoint failed: {failure}")
            raise

    return _session(controller, network, detector, body)


# --------------------------------------------------------------------------- saving


def _label_record(result: LabelResult, round_number):
    return {
        "round": round_number,
        "swapped": list(result.swapped),
        "remaining_assignments": result.remaining,
        "mismatched_readings": result.mismatches,
        "ambiguous": [{"test": index + 1, "input": source + 1} for index, source in result.ambiguous],
        "suspects_part_way": list(result.suspects),
        "tests": [{
            "test": number,
            "states": {name: "cross" if crossed else "bar" for name, crossed in test.states.items()},
            "expected_output_per_input": [output + 1 for output in test.expected],
            "brightest_output_per_input": [None if output is None else output + 1 for output in test.brightest],
            "margin_db_per_input": [None if margin is None or math.isinf(margin) else margin
                                    for margin in test.margins_db],
            "outputs_dbm_per_input": [[mw_to_dbm(power) for power in row] for row in test.powers],
        } for number, test in enumerate(result.tests, start=1)],
    }


def save_pm_calibration(folder, context, run: PMCalibrationRun) -> list[str]:
    """Archive the shared table, actual readings and independent routing evidence."""
    folder = Path(folder)
    context = {**context, "method": "joint_table_v3", "unit": "fraction", "saved_voltages": run.saved,
               "verified": run.verified, "converged": run.converged}
    files = save_calibration(folder, context, run.results)
    record = {
        **context,
        "method": "joint_table_v3",
        "metric": "direct wrong-output power divided by total power across shared routing contexts",
        "converged": run.converged,
        "verified": run.verified,
        "saved_voltages": run.saved,
        "input_wavelengths_nm": run.input_wavelengths_nm,
        "power_uncertainty": run.power_uncertainty,
        "meter_head_id": run.meter_head_id,
        "joint_searches": run.minima,
        "initialization": run.initialization,
        "acquisition": run.acquisition,
        "round_routing_loss": run.loss_history,
        "controlled_restarts": run.restart_count,
        "verification": run.checks,
        "verification_port_numbering": "zero-based input and output indices",
        "round_changes_v": [None if math.isinf(change) else change for change in run.changes],
        "final_voltages": run.estimates,
        "warnings": [{"round": number, "mzi": name, "message": message} for number, name, message in run.warnings],
        "rounds": [{name: {"input": item.probe.input + 1, "output": item.probe.output + 1,
                           "bright_state": "cross" if item.probe.bright_crossed else "bar",
                           "background_bar": list(item.probe.biased),
                           "cross_voltage_v": item.cross.voltage, "bar_voltage_v": item.bar.voltage,
                           "extinction_db": None if math.isinf(item.extinction_db) else item.extinction_db}
                    for name, item in sweeps.items()} for sweeps in run.rounds],
        "label_tests": [_label_record(result, number) for result, number in zip(run.labels, run.label_rounds)],
    }
    (folder / "pm_calibration.json").write_text(json.dumps(_finite_record(record), indent=2, allow_nan=False) + "\n", encoding="utf-8")
    files.append("pm_calibration.json")
    with (folder / "pm_label_tests.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["label_round", "test", "input", "expected_output", "brightest_output", "margin_db",
                         "clean"] + [f"output_{port}_dbm" for port in range(1, 7)])
        for round_number, result in zip(run.label_rounds, run.labels):
            for number, test in enumerate(result.tests, start=1):
                for source, row in enumerate(test.powers):
                    margin = test.margins_db[source]
                    writer.writerow([round_number, number, source + 1, test.expected[source] + 1,
                                     "" if test.brightest[source] is None else test.brightest[source] + 1,
                                     "" if margin is None else "inf" if math.isinf(margin) else f"{margin:.2f}",
                                     int(test.clean(source)),
                                     *("" if mw_to_dbm(power) is None else f"{mw_to_dbm(power):.2f}"
                                       for power in row)])
    files.append("pm_label_tests.csv")
    with (folder / "pm_raw_readings.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("elapsed_s", "phase", "input", "output", "voltage_v", "power_mw", "status", "attempt", "error"))
        for reading in run.acquisition.get("read_attempts", []):
            writer.writerow((reading.get("elapsed_s"), reading.get("measurement_phase"),
                             None if reading.get("input") is None else reading["input"] + 1,
                             None if reading.get("output") is None else reading["output"] + 1,
                             reading.get("voltage"), reading.get("power_mw"), reading.get("status"),
                             reading.get("attempt"), reading.get("raw_reading", "")))
    files.append("pm_raw_readings.csv")
    with (folder / "pm_voltage_table.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("mzi", "bar_v", "cross_v", "verified", "saved"))
        for name, pair in run.estimates.items():
            writer.writerow((name, pair["bar"], pair["cross"], int(run.verified), int(run.saved)))
    files.append("pm_voltage_table.csv")
    _save_joint_plots(folder, run)
    return files


def _save_joint_plots(folder, run):
    if not run.minima:
        return
    from matplotlib.figure import Figure
    for name, detail in run.minima.items():
        if not detail.get("states"):
            continue
        figure = Figure(figsize=(7, 4))
        axis = figure.add_subplot(111)
        for state, color in (("bar", "tab:orange"), ("cross", "tab:blue")):
            points = sorted(_scan_points(detail, state))
            if points:
                axis.plot([voltage for voltage, _ in points], [objective for _, objective in points],
                          ".", color=color, label=f"{state}: measured routing leakage")
            if name in run.estimates:
                voltage = run.estimates[name][state]
                axis.axvline(voltage, color=color, linestyle="--", label=f"{state} {voltage:.2f} V")
        axis.set(title=f"{name}: joint table refinement", xlabel="Voltage [V]",
                 ylabel="Wrong-output / total power")
        axis.grid(True)
        axis.legend(fontsize=8)
        figure.tight_layout()
        figure.savefig(folder / f"{name.replace('.', '_')}_sweep.png", dpi=150)
