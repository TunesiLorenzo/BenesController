"""Heater-power model of the switch states, fitted inside complete configurations.

Heaters of one stage share a ground network (``benes.core.heater_circuit``), so
in a configuration each heater receives less power than its voltage alone would
give; the cold calibration table, swept one heater at a time, cannot see that.
The model keeps, per MZI and state, the heater power that sets it, measured in
place: the voltage optimizer tunes every MZI of random configurations for the
least leak, and the circuit turns the tuned voltages into heater powers. The
median over the configurations is the state's power. A configuration is then
set by solving the circuit for the voltages that deliver those powers.

An MZI that stopped at a search bound (0 V above all) has no true optimum: its
row is not used. A state no unpinned row reached keeps its cold-table power.
Ports and MZI names follow ``BenesNetwork``.

``run_in_place_calibration`` is the whole procedure: random switch states,
the leak optimizer in each, the fit, and held-out configurations whose leaks
are read with the cold calibration table, with the model, and after re-tuning.
"""

from __future__ import annotations

import csv
import json
import math
import random
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from benes.measurements.measurement_control import check_stop, wait
from benes.measurements.mzi_characterization import mw_to_dbm
from benes.measurements.voltage_optimizer import (HIGH_V, LOW_V, MAX_OFFSET_V, OBJECTIVE_LEAK, optimization_plan,
                                                  optimize_paths)

# A tuned voltage this close to a search bound is not an optimum.
BOUND_MARGIN_V = 0.005
# Only 24 powers are fitted, so a dozen configurations give each state several rows.
DEFAULT_TRAIN = 12
DEFAULT_VALIDATE = 6
# Once this many configurations are tuned, each new one starts from the model fitted so far.
WARM_START_AFTER = 3
# Heaters all change when a configuration is set; let the chip settle before reading.
CONFIGURATION_SETTLE_S = 1.0
MODEL_FOLDER = "In_place_model"
MODEL_FILE = "in_place_model.json"
COLD_TABLE_FILE = "cold_table.json"
STATES = ((True, "cross"), (False, "bar"))


@dataclass(frozen=True)
class TunedConfiguration:
    """One optimizer run: the switch states and every heater's voltage when it ended."""

    states: dict[str, bool]
    voltages: dict[str, float]
    # MZIs the optimizer tuned to an interior optimum, and those stopped at a bound.
    tuned: tuple[str, ...]
    pinned: tuple[str, ...] = ()

    def record(self, circuit=None) -> dict:
        record = {"states": {name: "cross" if crossed else "bar" for name, crossed in self.states.items()},
                  "voltages_v": self.voltages, "tuned": list(self.tuned), "pinned": list(self.pinned)}
        if circuit is not None:
            record["heater_power_mw"] = circuit.heater_powers_mw(self.voltages)
        return record

    @classmethod
    def from_record(cls, record: dict) -> TunedConfiguration:
        return cls({name: state == "cross" for name, state in record["states"].items()},
                   dict(record["voltages_v"]), tuple(record["tuned"]), tuple(record.get("pinned", ())))


def at_bound(start_v: float, best_v: float, low_v: float = LOW_V, high_v: float = HIGH_V,
             max_offset_v: float = MAX_OFFSET_V) -> bool:
    return (best_v <= low_v + BOUND_MARGIN_V or best_v >= high_v - BOUND_MARGIN_V
            or abs(best_v - start_v) >= max_offset_v - BOUND_MARGIN_V)


def tuned_configuration(controller, states, switches) -> TunedConfiguration:
    """Record the heaters as the optimizer left them; ``switches`` are its ``SwitchOptimum``s."""
    voltages = {name: float(voltage) for name, voltage in controller.applied_voltages.items()
                if name in states and voltage is not None}
    missing = sorted(set(states) - set(voltages))
    if missing:
        raise ValueError(f"{missing[0]} has no known voltage; every heater must be driven")
    tuned = tuple(item.name for item in switches if not at_bound(item.start_v, item.best_v))
    pinned = tuple(item.name for item in switches if at_bound(item.start_v, item.best_v))
    return TunedConfiguration(dict(states), voltages, tuned, pinned)


def append_configuration(path: Path, configuration: TunedConfiguration, circuit=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(configuration.record(circuit)) + "\n")


def load_configurations(path: Path) -> list[TunedConfiguration]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [TunedConfiguration.from_record(json.loads(line)) for line in lines if line.strip()]


def _median(values):
    values = sorted(values)
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def _stage(name: str) -> int:
    return int(name[1:].split(".")[0])


def heat_from_others(name: str, powers: dict[str, float]) -> tuple[float, float]:
    """Heater power of the other MZIs in the same stage and in the adjacent stages [mW]."""
    stage = _stage(name)
    same = sum(power for other, power in powers.items() if other != name and _stage(other) == stage)
    adjacent = sum(power for other, power in powers.items() if abs(_stage(other) - stage) == 1)
    return same, adjacent


@dataclass
class InPlaceModel:
    # Heater power per MZI and state (True = cross) with the other heaters off [mW].
    power_mw: dict[str, dict[bool, float]]
    # The netlist the powers were computed with.
    circuit: str = ""
    # Per MZI: rows used, and rms spread of the measured powers around the fitted ones [mW].
    rows: dict[str, int] = field(default_factory=dict)
    rms: dict[str, float | None] = field(default_factory=dict)
    # Heat coupling: an MZI needs this fraction of the other heaters' power less, per group.
    kappa_same: float = 0.0
    kappa_adjacent: float = 0.0

    def heater_powers(self, states: dict[str, bool]) -> dict[str, float]:
        """Powers that set ``states`` once each heater also feels the others' heat [mW]."""
        target = {name: self.power_mw[name][states[name]] for name in self.power_mw}
        powers = dict(target)
        if self.kappa_same or self.kappa_adjacent:
            # p = P0 − K·p, with no heater below 0 mW; κ ≪ 1, so this converges in a few passes.
            for _ in range(100):
                updated = {}
                for name in powers:
                    if target[name] < UNCOUPLED_BELOW_MW:
                        updated[name] = target[name]
                        continue
                    same, adjacent = heat_from_others(name, powers)
                    updated[name] = max(0.0, target[name] - self.kappa_same * same - self.kappa_adjacent * adjacent)
                change = max(abs(updated[name] - powers[name]) for name in powers)
                powers = updated
                if change < 1e-6:
                    break
        return powers

    def predict_voltages(self, circuit, states: dict[str, bool]) -> dict[str, float]:
        powers = self.heater_powers({name: states[name] for name in circuit.names})
        voltages = circuit.voltages_for_powers(powers)
        return {name: round(voltage, 2) for name, voltage in voltages.items()}

    def record(self) -> dict:
        return {"unit": "mW", "circuit": self.circuit,
                "heater_power_mw": {name: {"cross": values[True], "bar": values[False]}
                                    for name, values in self.power_mw.items()},
                "heat_coupling": {"same_stage": self.kappa_same, "adjacent_stage": self.kappa_adjacent},
                "rows": self.rows, "rms_mw": self.rms}

    @classmethod
    def from_record(cls, record: dict) -> InPlaceModel:
        if "heater_power_mw" not in record:
            raise ValueError("This in-place model is from the older κ format; run In-place calibration again")
        coupling = record.get("heat_coupling", {})
        return cls({name: {True: values["cross"], False: values["bar"]}
                    for name, values in record["heater_power_mw"].items()},
                   record.get("circuit", ""), record.get("rows", {}), record.get("rms_mw", {}),
                   coupling.get("same_stage", 0.0), coupling.get("adjacent_stage", 0.0))


# Heat only adds, and a few percent is all the chip shows; outside this the data are not resolving it.
KAPPA_RANGE = (0.0, 0.2)
# A state set this close to 0 mW is clipped there: the optimum the heat would ask for is often below
# 0 mW, so its tuned rows do not follow the coupling, and V ∝ √P makes any power error a large voltage one.
UNCOUPLED_BELOW_MW = 5.0


def fit_heat_coupling(samples) -> tuple[float, float]:
    """κ_same and κ_adjacent from rows (configuration, key, own mW, same-stage mW, adjacent mW), or (0, 0).

    Each key (MZI, state) gets its own offset; the two κ are shared. They are kept
    only when they lower the error on configurations left out of the fit one at a
    time: rows of one configuration share its drift, so single rows would flatter κ.
    """
    import numpy as np

    keys = sorted({key for _, key, *_ in samples})
    groups = np.array([sample[0] for sample in samples])
    if len(samples) < 3 * (len(keys) + 2) or len(set(groups.tolist())) < 4:
        return 0.0, 0.0
    offsets = np.zeros((len(samples), len(keys)))
    for row, (_, key, *_) in enumerate(samples):
        offsets[row, keys.index(key)] = 1.0
    own = np.array([sample[2] for sample in samples])
    coupled = np.hstack([offsets, -np.array([sample[3:] for sample in samples])])

    def held_out_rms(design):
        squares = []
        for group in set(groups.tolist()):
            train, test = groups != group, groups == group
            # A key seen only in this configuration has no offset to predict it with.
            seen = offsets[train].any(axis=0)
            known = test & (offsets[:, ~seen].sum(axis=1) == 0) if (~seen).any() else test
            solution, *_ = np.linalg.lstsq(design[train], own[train], rcond=None)
            squares += ((own[known] - design[known] @ solution) ** 2).tolist()
        return math.sqrt(sum(squares) / len(squares)) if squares else math.inf

    solution, *_ = np.linalg.lstsq(coupled, own, rcond=None)
    kappa = [float(value) for value in solution[-2:]]
    if (not all(KAPPA_RANGE[0] <= value <= KAPPA_RANGE[1] for value in kappa)
            or held_out_rms(coupled) >= held_out_rms(offsets)):
        return 0.0, 0.0
    return kappa[0], kappa[1]


def fit_in_place_model(circuit, configurations, prior) -> InPlaceModel:
    """In-place heater power per MZI and state plus the shared heat coupling.

    ``prior`` (MZI -> {crossed: mW}) fills states no tuned row reached. Each state's
    power is the median of the tuned powers with the other heaters' heat added back.
    """
    samples = []
    for index, configuration in enumerate(configurations):
        powers = circuit.heater_powers_mw(configuration.voltages)
        for name in configuration.tuned:
            samples.append((index, (name, configuration.states[name]), powers[name],
                            *heat_from_others(name, powers)))
    plain = {key: _median([own for _, k, own, *_ in samples if k == key]) for key in {s[1] for s in samples}}
    coupled = [sample for sample in samples if plain[sample[1]] >= UNCOUPLED_BELOW_MW]
    kappa_same, kappa_adjacent = fit_heat_coupling(coupled)
    corrected = {(name, crossed): [] for name in circuit.names for crossed, _ in STATES}
    for _, key, own, same, adjacent in samples:
        heat = kappa_same * same + kappa_adjacent * adjacent if plain[key] >= UNCOUPLED_BELOW_MW else 0.0
        corrected[key].append(own + heat)
    power, rows, rms = {}, {}, {}
    for name in circuit.names:
        power[name], squares = {}, []
        for crossed, _ in STATES:
            values = corrected[name, crossed]
            power[name][crossed] = _median(values) if values else prior[name][crossed]
            squares += [(value - power[name][crossed]) ** 2 for value in values]
        rows[name] = sum(len(corrected[name, crossed]) for crossed, _ in STATES)
        rms[name] = math.sqrt(sum(squares) / len(squares)) if squares else None
    return InPlaceModel(power, str(circuit.path), rows, rms, kappa_same, kappa_adjacent)


def save_model(path: Path, model: InPlaceModel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(model.record(), indent=2) + "\n", encoding="utf-8")


def load_model(path: Path) -> InPlaceModel:
    return InPlaceModel.from_record(json.loads(Path(path).read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- pipeline


@dataclass(frozen=True)
class ValidationResult:
    """Leak per MZI of one held-out configuration [mW], read three ways."""

    states: dict[str, bool]
    table_mw: dict[str, float | None]
    model_mw: dict[str, float | None]
    tuned_mw: dict[str, float | None]
    # Model minus tuned voltage per tuned MZI [V].
    voltage_error_v: dict[str, float]


@dataclass
class InPlaceRun:
    """Filled as the run goes, so a stopped run keeps what was measured."""

    folder: Path
    training: list = field(default_factory=list)
    validation: list = field(default_factory=list)
    model: InPlaceModel | None = None


def random_states(network, rng) -> dict[str, bool]:
    """Every one of the 2^n state sets routes a permutation; random ones mix every MZI pair."""
    return {name: bool(rng.getrandbits(1)) for name in network.switches}


def table_voltages(controller, states) -> dict[str, float]:
    calibration = controller.settings["calibration"]
    voltages = {}
    for name, crossed in states.items():
        voltage = calibration[name]["cross" if crossed else "straight"]
        if voltage is None:
            raise ValueError(f"{name} has no calibrated {'cross' if crossed else 'bar'} voltage; "
                             "run the Arduino + HP BNC calibration first")
        voltages[name] = voltage
    return voltages


def cold_table(controller, network) -> dict[str, dict[str, float]]:
    """The calibration table, per MZI and state name."""
    return {name: {key: table_voltages(controller, {name: crossed})[name] for crossed, key in STATES}
            for name in network.switches}


def table_prior(circuit, table) -> dict[str, dict[bool, float]]:
    """Cold-table heater powers: each state was swept with that heater alone."""
    return {name: {crossed: circuit.alone_power_mw(name, table[name][key]) for crossed, key in STATES}
            for name in circuit.names}


def drive_all(controller, voltages, settle_s, stop_event=None, sleep=time.sleep):
    for name, voltage in voltages.items():
        check_stop(stop_event)
        controller.drive_voltage(name, voltage)
    wait(settle_s, stop_event, sleep)


def read_leaks(plan, read, light, select_output, settle_s, stop_event=None, sleep=time.sleep):
    """One reading of each planned MZI's leak output with the voltages as they are."""
    leaks = {}
    for source, _, switches in plan:
        if light is not None:
            light(source)
        for name, leak in switches:
            check_stop(stop_event)
            select_output(leak)
            wait(settle_s, stop_event, sleep)
            leaks[name] = read()
    return leaks


def run_in_place_calibration(controller, network, circuit, read, light, select_output, results_dir: Path, *,
                            train=DEFAULT_TRAIN, validate=DEFAULT_VALIDATE, allowed=None, seed=None,
                            settle_s=CONFIGURATION_SETTLE_S, on_progress=None, on_read=None, stop_event=None,
                            sleep=time.sleep) -> InPlaceRun:
    """Tune ``train`` random configurations, fit, then score ``validate`` held-out ones.

    ``read()`` returns mW, ``light(source)`` lights one input (None when the detector
    separates inputs itself) and ``select_output(output)`` brings an output to the
    meter, all 0-based. The model is saved in the run folder and, when the run
    finishes, as the current model in ``results_dir``.
    """
    if select_output is None:
        raise ValueError("The in-place calibration reads each MZI's leak output; put the meter behind the JDSU")
    if train < WARM_START_AFTER:
        raise ValueError(f"Use at least {WARM_START_AFTER} training configurations")
    table = cold_table(controller, network)
    prior = table_prior(circuit, table)
    rng = random.Random(seed)
    folder = Path(results_dir) / MODEL_FOLDER / datetime.now().strftime("%Y%m%d_%H%M%S")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / COLD_TABLE_FILE).write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")
    run = InPlaceRun(folder)
    sources = range(network.size)
    total = train + validate
    held_out = []

    def progress(index, phase):
        if on_progress is not None:
            on_progress(index, total, phase, run)

    def tune(states, plan):
        switches = []
        optimize_paths(controller, plan, read, objective=OBJECTIVE_LEAK, light=light,
                       select_output=select_output, allowed=allowed, stop_event=stop_event, sleep=sleep,
                       results=switches, on_read=on_read)
        configuration = tuned_configuration(controller, states, switches)
        append_configuration(folder / "configurations.jsonl", configuration, circuit)
        return configuration, {item.name: item.best_mw for item in switches}

    def start_voltages(states):
        """The model fitted so far once there is enough data, otherwise the cold table."""
        if len(run.training) < WARM_START_AFTER:
            return table_voltages(controller, states)
        return fit_in_place_model(circuit, run.training, prior).predict_voltages(circuit, states)

    for index in range(train):
        states = random_states(network, rng)
        progress(index, "training")
        drive_all(controller, start_voltages(states), settle_s, stop_event, sleep)
        run.training.append(tune(states, optimization_plan(network, sources, states))[0])

    run.model = fit_in_place_model(circuit, run.training, prior)
    save_model(folder / MODEL_FILE, run.model)
    for index in range(validate):
        states = random_states(network, rng)
        plan = optimization_plan(network, sources, states)
        progress(train + index, "validation")
        drive_all(controller, table_voltages(controller, states), settle_s, stop_event, sleep)
        table_mw = read_leaks(plan, read, light, select_output, settle_s, stop_event, sleep)
        predicted = run.model.predict_voltages(circuit, states)
        drive_all(controller, predicted, settle_s, stop_event, sleep)
        model_mw = read_leaks(plan, read, light, select_output, settle_s, stop_event, sleep)
        configuration, tuned_mw = tune(states, plan)
        held_out.append(configuration)
        errors = {name: predicted[name] - configuration.voltages[name] for name in configuration.tuned}
        run.validation.append(ValidationResult(states, table_mw, model_mw, tuned_mw, errors))
        save_validation(folder, run.validation)
    progress(total, "done")
    # Once scored, the held-out configurations also train the model that is kept.
    run.model = fit_in_place_model(circuit, run.training + held_out, prior)
    save_model(folder / MODEL_FILE, run.model)
    shutil.copyfile(folder / MODEL_FILE, current_model_path(results_dir))
    return run


def _dbm(value):
    return None if value is None or value <= 0 else mw_to_dbm(value)


def save_validation(folder: Path, results) -> None:
    with (folder / "validation.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["configuration", "mzi", "state", "leak_table_dbm", "leak_model_dbm", "leak_tuned_dbm",
                         "model_minus_tuned_v"])
        for index, result in enumerate(results, start=1):
            for name, crossed in result.states.items():
                cells = [_dbm(values.get(name)) for values in (result.table_mw, result.model_mw, result.tuned_mw)]
                error = result.voltage_error_v.get(name)
                writer.writerow([index, name, "cross" if crossed else "bar"]
                                + ["" if cell is None else f"{cell:.2f}" for cell in cells]
                                + ["" if error is None else f"{error:+.3f}"])


def validation_summary(results) -> str:
    """Median leak with the cold table, with the model and re-tuned, plus the model's voltage error."""
    def median_dbm(key):
        values = [value for result in results for value in map(_dbm, getattr(result, key).values())
                  if value is not None]
        return _median(values) if values else None

    table, model, tuned = (median_dbm(key) for key in ("table_mw", "model_mw", "tuned_mw"))
    if table is None or model is None or tuned is None:
        return "no validation leak was readable"
    text = f"median leak: table {table:.1f} dBm, model {model:.1f} dBm, re-tuned {tuned:.1f} dBm"
    errors = [error for result in results for error in result.voltage_error_v.values()]
    if errors:
        text += f"; model voltages {math.sqrt(sum(e * e for e in errors) / len(errors)):.3f} V rms from re-tuned"
    return text


def current_model_path(results_dir: Path) -> Path:
    return Path(results_dir) / MODEL_FOLDER / MODEL_FILE


def migrate_thermal_results(results_dir: Path) -> bool:
    """Runs before the rename were saved in ``Thermal_model/`` with ``thermal_*`` files; move them once.

    A ``thermal_*`` file replaces an ``in_place_*`` one of the same name: it was written later.
    """
    old, new = Path(results_dir) / "Thermal_model", Path(results_dir) / MODEL_FOLDER
    if not old.is_dir() or new.exists():
        return False
    old.rename(new)
    for file in sorted(new.rglob("thermal_*")):
        file.replace(file.with_name("in_place_" + file.name[len("thermal_"):]))
    return True
