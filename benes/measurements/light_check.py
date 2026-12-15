"""Does an aggressor toggle change the detected light, and does that follow the probe route?

The two-quadrature κ runs attribute a -2 to -8 % change of transmitted light to most same-stage toggles, which
leaves the phase residual (κ ≈ -0.01) at the mercy of how that light change is separated. This check measures
the light change directly. The victim is parked at its calibrated bright voltage, where its transmission is at an
extremum and so first-order insensitive to its own phase: κ·ΔP ≈ 0.5 mW is ~0.06 rad, a ~0.1 % change, and the
same-stage ground drop (~1 mW, ~0.15 rad) costs at most ~0.5 %, always as a dip. The
aggressor is toggled as in the κ run, and the step relative to the bright level is the light change. The same is
repeated at the dark voltage, where the step shows how much light leaks past the victim.

Each pair is measured on up to ``routes`` probes of the victim (different input/output, so the light passes
different background MZIs), all keeping the aggressor's own light at least ``min_leak_order`` leaks from the
detector. Reading the result:

- the bright step is the same on every route → the change happens at the victim, or is common to the setup
  (fibre/grating coupling, laser);
- it differs between routes → the background MZIs on the route cause it (heat, or the shared-ground drop the
  circuit applies only to the victim);
- it is ≈ 0 → the light change in the κ runs is an artefact of the quadrature separation, not real light.
"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from benes.measurements.arduino_hp_range import DEFAULT_HIGH_ADC
from benes.measurements.measurement_control import check_stop, wait
from benes.measurements.mzi_probing import DEFAULT_MIN_LEAK_ORDER, _isolation, leak_order, probe_candidates
from benes.measurements.thermal_coupling import (HPRangeChanged, choose_fixed_range, confirm_fixed_range,
                                                 probe_voltages, state_voltages)
from benes.measurements.toggle_transient import (export_figure, run_toggle_transient, save_toggle_transient,
                                                 summarize, switch_folder_name)

FOLDER = "light_check"
DEFAULT_LEVEL_S = 0.25
DEFAULT_SETTLE_S = 0.3

# Pairs with the largest light change in the 2026-11-16 κ runs, plus S4.1 <- S4.2 as a near-zero control.
DEFAULT_PAIRS = (("S5.2", "S5.3"), ("S1.2", "S1.1"), ("S3.1", "S3.2"), ("S3.1", "S2.1"), ("S3.2", "S4.2"),
                 ("S4.1", "S4.2"))


@dataclass(frozen=True)
class RouteProbe:
    victim: str
    aggressor: str
    probe: object                 # mzi_probing.Probe
    leak_order: int | None
    path: tuple[str, ...]         # MZIs the lit light crosses with the victim bright, victim included


def plan_light_check(network, pairs, known=(), routes=2, min_leak_order=DEFAULT_MIN_LEAK_ORDER,
                     max_biased=2) -> tuple[list[RouteProbe], dict[tuple[str, str], str]]:
    """Up to ``routes`` probes per (victim, aggressor) pair, chosen to share as few path MZIs as possible."""
    chosen, skipped = [], {}
    for victim, aggressor in pairs:
        usable = []
        for probe in probe_candidates(network, victim, known=known, max_biased=max_biased):
            order = leak_order(network, probe, aggressor)
            if _isolation(order) >= min_leak_order:
                usable.append((probe, order, probe.bright_path(network)))
        if not usable:
            skipped[victim, aggressor] = f"no probe of {victim} keeps {aggressor} {min_leak_order}+ leaks away"
            continue
        # Fewest bars first, then most isolated, then a fixed order.
        usable.sort(key=lambda item: (len(item[0].biased), -_isolation(item[1]), item[0].input, item[0].output))
        picked = [usable[0]]
        while len(picked) < routes:
            used_paths = [set(item[2]) - {victim} for item in picked]
            used_ports = {(item[0].input, item[0].output) for item in picked}
            remaining = [item for item in usable if (item[0].input, item[0].output) not in used_ports]
            if not remaining:
                break
            picked.append(min(remaining, key=lambda item: (
                max(len((set(item[2]) - {victim}) & path) for path in used_paths), len(item[0].biased),
                -_isolation(item[1]), item[0].input, item[0].output)))
        chosen.extend(RouteProbe(victim, aggressor, probe, order, path) for probe, order, path in picked)
    return chosen, skipped


@dataclass
class LightStep:
    victim: str
    aggressor: str
    route: str                    # probe.describe()
    path: str                     # MZIs on the lit route, "→"-joined
    path_stage_mates: str         # route MZIs sharing the aggressor's stage ground
    leak_order: int | None
    aggressor_low_v: float
    aggressor_high_v: float
    bright_v: float
    dark_v: float
    bright_adc: float
    dark_adc: float
    bright_step_adc: float | None
    bright_step_se_adc: float | None
    dark_step_adc: float | None
    dark_step_se_adc: float | None
    hp_range_dbm: int | None = None
    folder: str = ""

    @property
    def bright_change_pct(self) -> float | None:
        if self.bright_step_adc is None or self.bright_adc <= 0:
            return None
        return 100 * self.bright_step_adc / self.bright_adc

    @property
    def dark_change_pct_of_bright(self) -> float | None:
        if self.dark_step_adc is None or self.bright_adc <= 0:
            return None
        return 100 * self.dark_step_adc / self.bright_adc


CSV_FIELDS = tuple(field for field in LightStep.__dataclass_fields__) + ("bright_change_pct",
                                                                          "dark_change_pct_of_bright")


def create_folder(dataset_root, fallback_root) -> Path:
    base = Path(dataset_root) if dataset_root else Path(fallback_root)
    folder = base / "aggressor_toggle" / f"{datetime.now():%Y%m%d_%H%M%S}_{FOLDER}"
    folder.mkdir(parents=True, exist_ok=False)
    return folder


def write_results(folder: Path, steps, failures, settings=None) -> None:
    folder = Path(folder)
    with (folder / "light_check.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for step in steps:
            row = asdict(step)
            row.update(bright_change_pct=step.bright_change_pct,
                       dark_change_pct_of_bright=step.dark_change_pct_of_bright)
            writer.writerow({key: "" if value is None else value for key, value in row.items()})
    record = {"settings": dict(settings or {}),
              "steps": [{**asdict(step), "bright_change_pct": step.bright_change_pct,
                         "dark_change_pct_of_bright": step.dark_change_pct_of_bright} for step in steps],
              "not_measured": {f"{aggressor}->{victim} {route}": reason
                               for (aggressor, victim, route), reason in failures.items()}}
    (folder / "light_check.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def run_light_check(controller, network, plan, meter, lasers, select_output, folder: Path, *,
                    half_period_s=1.0, cycles=20, jitter_s=0.024, settle_s=DEFAULT_SETTLE_S,
                    level_s=DEFAULT_LEVEL_S, hp=None, hp_channel=1, detector_high=DEFAULT_HIGH_ADC, stop=None,
                    on_status=None, sleep=time.sleep):
    """Measure every ``RouteProbe`` of ``plan`` with the victim at bright, then at dark. Returns (steps, failures).

    Hardware and restore behaviour match ``thermal_coupling.run_thermal_coupling``: every heater gets its previous
    voltage back at the end, also on error, and with ``hp`` the HP range is fixed per route and checked around
    every toggle (the caller restores the HP settings).
    """
    calibration = controller.settings["calibration"]
    previous = {name: controller.applied_voltages.get(name, controller.settings["voltage"][name])
                for name in network.switches}
    steps, failures = [], {}
    settings = {"half_period_s": half_period_s, "cycles": cycles, "jitter_s": jitter_s, "settle_s": settle_s,
                "level_s": level_s, "hp_fixed_range": hp is not None,
                "hp_channel": hp_channel if hp is not None else None,
                "detector_high": detector_high if hp is not None else None}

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
        for number, item in enumerate(plan, start=1):
            check_stop(stop)
            probe, victim, aggressor = item.probe, item.victim, item.aggressor
            key = (aggressor, victim, probe.describe())
            try:
                background = probe_voltages(probe, calibration)
                bright_v = state_voltages(victim, probe.bright_crossed, calibration)
                dark_v = state_voltages(victim, not probe.bright_crossed, calibration)
                crossed = dict(probe.background)[aggressor]
                low = state_voltages(aggressor, crossed, calibration)
                high = state_voltages(aggressor, not crossed, calibration)
            except ValueError as error:
                failures[key] = str(error)
                continue
            status(f"[{number}/{len(plan)}] {aggressor} → {victim}: {probe.describe()}")
            select_output(probe.output)
            lasers.light_only(probe.input)
            for name, voltage in background.items():
                controller.drive_voltage(name, voltage)

            def park(voltage):
                controller.drive_voltage(victim, round(voltage, 3))
                wait(settle_s, stop, sleep)

            fixed_range = None
            try:
                park(bright_v)
                if hp is not None:
                    fixed_range = choose_fixed_range(hp, hp_channel, read_level, high_adc=detector_high,
                                                     pause=lambda s: wait(s, stop, sleep))
                bright_adc = read_level()
                park(dark_v)
                dark_adc = read_level()
                measured = {}
                for label, voltage in (("bright", bright_v), ("dark", dark_v)):
                    park(voltage)
                    if hp is not None:
                        confirm_fixed_range(hp, hp_channel, fixed_range)
                    status(f"[{number}/{len(plan)}] {aggressor} → {victim} at {label} ({voltage:g} V): toggling "
                           f"{low:g} ↔ {high:g} V, {cycles} cycles")
                    result = run_toggle_transient(meter, controller, {aggressor: low}, {aggressor: high},
                                                  half_period_s, cycles, stop=stop, jitter_s=jitter_s)
                    if stop is not None and stop.is_set():
                        break
                    if hp is not None:
                        confirm_fixed_range(hp, hp_channel, fixed_range)
                    target = (Path(folder) / f"{switch_folder_name(victim)}_from_{switch_folder_name(aggressor)}"
                              / f"in{probe.input + 1}_out{probe.output + 1}_{label}")
                    save_toggle_transient(result, target, {
                        "mode": "light_check", "victim": victim, "aggressors": [aggressor], "park": label,
                        "victim_v": voltage, "output": probe.output + 1, "input": probe.input + 1,
                        "route": item.path, "applied_voltages": {**background, victim: voltage},
                        "bright_adc": bright_adc, "dark_adc": dark_adc, "hp_range_dbm": fixed_range})
                    try:
                        export_figure(result, target / "toggle_edges.png", None,
                                      f"{aggressor} → {victim} parked {label} · in {probe.input + 1} out "
                                      f"{probe.output + 1}")
                    except ImportError:
                        pass
                    summary = summarize(result)
                    measured[label] = (summary["anti_step_adc"], summary["anti_step_se_adc"])
                if stop is not None and stop.is_set():
                    break
            except (HPRangeChanged, RuntimeError) as error:
                failures[key] = str(error)
                status(f"{aggressor} → {victim}: skipped, {error}")
                if hp is not None and fixed_range is not None and isinstance(error, HPRangeChanged):
                    hp.set_fixed_analog_range(hp_channel, fixed_range)
                continue
            aggressor_stage = network.switches[aggressor][0]
            mates = [name for name in item.path
                     if name not in (victim, aggressor) and network.switches[name][0] == aggressor_stage]
            step = LightStep(victim, aggressor, probe.describe(), "→".join(item.path), ",".join(mates),
                             item.leak_order, low, high, bright_v, dark_v, bright_adc, dark_adc,
                             *measured["bright"], *measured["dark"], hp_range_dbm=fixed_range,
                             folder=f"{switch_folder_name(victim)}_from_{switch_folder_name(aggressor)}")
            steps.append(step)
            pct = step.bright_change_pct
            status(f"{aggressor} → {victim} ({probe.describe()}): bright "
                   f"{'n/a' if pct is None else f'{pct:+.2f} %'}")
            write_results(folder, steps, failures, settings)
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
        if steps or failures:
            write_results(folder, steps, failures, settings)
        if errors:
            raise RuntimeError("Could not restore the bench: " + "; ".join(errors))
    return steps, failures
