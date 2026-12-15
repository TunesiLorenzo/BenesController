"""Quick optical confirmation that every electrical heater pad is contacted.

The voltage controller has no current readback, so a successful serial write
cannot prove that a probe needle touches the chip.  This test gives each MZI an
optical probe, drives it through ``0 -> half -> full -> 0`` and grades the
largest powered/unpowered optical change.  It never changes calibration.
"""

from __future__ import annotations

import csv
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

from benes.measurements.laser_calibration import reset_all
from benes.measurements.measurement_control import check_stop, wait
from benes.measurements.mzi_characterization import apply_background
from benes.measurements.mzi_fit import SweepPoint, mw_to_dbm


@dataclass(frozen=True)
class PadContactResult:
    name: str
    probe: object
    test_voltage: float
    points: tuple[SweepPoint, ...]
    change_db: float | None
    passed: bool

    @property
    def verdict(self) -> str:
        return "pass" if self.passed else "suspect"


def _mean(values):
    usable = [value for value in values if value is not None and math.isfinite(value) and value > 0]
    return None if not usable else sum(usable) / len(usable)


def _usable(value):
    return value is not None and math.isfinite(value) and value > 0


def optical_change_db(points: list[SweepPoint] | tuple[SweepPoint, ...]) -> float | None:
    """Largest powered change from the two 0 V baselines, in absolute dB.

    A missing reading on exactly one side represents a detector-floor crossing
    and therefore an unambiguously large change.  Missing readings everywhere
    cannot establish contact.
    """
    if len(points) != 4:
        raise ValueError("A pad-contact result needs four readings")
    baseline_values = (points[0].power, points[3].power)
    powered_values = (points[1].power, points[2].power)
    baseline, powered = _mean(baseline_values), _mean(powered_values)
    baseline_usable = tuple(map(_usable, baseline_values))
    powered_usable = tuple(map(_usable, powered_values))
    any_baseline, any_powered = any(baseline_usable), any(powered_usable)
    # Trust a floor crossing only when the repeated 0 V state agrees.  A lone
    # late baseline can instead mean that a newly selected laser/range settled
    # after the first readings and must not create a false pass.
    if all(baseline_usable) and not all(powered_usable):
        return math.inf
    if not any_baseline and any_powered:
        return math.inf
    if baseline is None or powered is None:
        return None
    # One state can contain both an in-range shoulder and a null below the HP
    # floor.  That floor crossing is stronger evidence than the finite point;
    # do not silently discard it and grade only the shoulder.
    changes = [abs(10 * math.log10(value / baseline))
               for value in powered_values if value is not None and math.isfinite(value) and value > 0]
    return max(changes, default=abs(10 * math.log10(powered / baseline)))


def evaluate_pad_contact(probe, test_voltage: float, points, minimum_change_db: float) -> PadContactResult:
    points = tuple(points)
    change = optical_change_db(points)
    return PadContactResult(probe.name, probe, test_voltage, points, change,
                            change is not None and change >= minimum_change_db)


def run_pad_contact_test(controller, detector, network, probes, test_voltages: dict[str, float],
                         settle_s: float, minimum_change_db: float, on_step=None, on_point=None,
                         on_result=None, stop_event=None, sleep=time.sleep) -> dict[str, PadContactResult]:
    """Exercise every planned pad and return a contact verdict for each MZI.

    ``detector`` is one of the calibration detectors, so it selects the probe's
    JDSU output and laser input.  All MZIs are reset even after stop or failure.
    """
    probes = tuple(probes)
    if not controller.connected:
        raise RuntimeError("Connect the voltage board first")
    if not probes:
        raise ValueError("No MZI probes were planned")
    if not math.isfinite(settle_s) or settle_s < 0:
        raise ValueError("Settling time must be a nonnegative number")
    if not math.isfinite(minimum_change_db) or minimum_change_db <= 0:
        raise ValueError("Minimum optical change must be positive")
    for probe in probes:
        if controller.settings["mapping"].get(probe.name) is None:
            raise ValueError(f"Assign a voltage-board pin to {probe.name} first")
        voltage = test_voltages.get(probe.name)
        if voltage is None or not math.isfinite(voltage) or voltage == 0:
            raise ValueError(f"Choose a nonzero finite test voltage for {probe.name}")

    results = {}
    failure = None
    try:
        reset_all(controller, network)
        detector.begin()
        for index, probe in enumerate(probes, start=1):
            check_stop(stop_event)
            if on_step is not None:
                on_step(probe, index, len(probes))
            before = dict(controller.applied_voltages)
            background = apply_background(controller, probe, zero_cross=True)
            detector.prepare(probe)
            if any(before.get(name) != voltage for name, voltage in background.items()):
                wait(max(settle_s, getattr(detector, "background_settle_s", 0.0)),
                     stop_event, sleep)
            voltage = float(test_voltages[probe.name])
            pattern = (0.0, voltage / 2, voltage, 0.0)
            points = []
            for point_index, level in enumerate(pattern, start=1):
                check_stop(stop_event)
                controller.drive_voltage(probe.name, level)
                wait(settle_s, stop_event, sleep)
                reading = detector.read(probe)
                point = SweepPoint(level, reading.power, reading.reference)
                points.append(point)
                if on_point is not None:
                    on_point(probe.name, point_index, len(pattern), point)
            controller.drive_voltage(probe.name, 0.0)
            result = evaluate_pad_contact(probe, voltage, points, minimum_change_db)
            results[probe.name] = result
            if on_result is not None:
                on_result(result, index, len(probes))
        return results
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            try:
                reset_all(controller, network)
            finally:
                detector.finish()
        except Exception as cleanup:
            if failure is None:
                raise
            failure.add_note(f"Cleanup also failed: {cleanup}")


def save_pad_contact_test(folder: Path, context: dict, results: dict[str, PadContactResult]) -> list[str]:
    """Save a compact machine-readable report and one row per electrical pad."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for result in results.values():
        rows.append({
            "mzi": result.name,
            "pin": context.get("switch_pins", {}).get(result.name),
            "probe": result.probe.describe(),
            "test_voltage_v": result.test_voltage,
            "change_db": (result.change_db if result.change_db is not None
                           and math.isfinite(result.change_db) else None),
            "change_beyond_detector_range": (result.change_db is not None
                                               and math.isinf(result.change_db)),
            "verdict": result.verdict,
            "readings": [{"voltage_v": point.voltage, "power_mw": point.power,
                          "power_dbm": mw_to_dbm(point.power)} for point in result.points],
        })
    record = {**context, "results": rows,
              "passed": sum(row["verdict"] == "pass" for row in rows),
              "tested": len(rows)}
    (folder / "pad_contact.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    with (folder / "pad_contact.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["mzi", "pin", "probe", "test_voltage_v", "zero_start_dbm",
                         "half_dbm", "full_dbm", "zero_end_dbm", "change_db", "verdict"])
        for result, row in zip(results.values(), rows):
            powers = [mw_to_dbm(point.power) for point in result.points]
            writer.writerow([row["mzi"], row["pin"], row["probe"], row["test_voltage_v"],
                             *powers, ("> detector range" if row["change_beyond_detector_range"]
                                       else row["change_db"]), row["verdict"]])
    return ["pad_contact.json", "pad_contact.csv"]
