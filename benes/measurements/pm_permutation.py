"""Permutation matrices with the HP 8152A: one laser at a time, every output through the JDSU.

The OSA batch lights all six inputs at once and separates them by wavelength. A power meter cannot, so here
each input is lit alone and the six outputs are read in turn: 36 GPIB dBm readings give the same 6 x 6 matrix
(rows = outputs, columns = inputs). Each matrix is taken in one go, with the MZIs driven once, so slow drift
does not mix into it.

The matrix is saved as ``pm_matrix.json`` with the same ``outputs[].lines[input].peak_dbm`` layout as
``wdm_scan.json``, so ``permutation_analysis`` reads both. A reading below the HP's range (its out-of-range
sentinel) is stored at ``FLOOR_DBM`` with ``below_floor: true``.

Drive modes, all through ``drive_voltages``:

- ``table``: the calibrated cross/bar voltages as they are;
- ``electrical``: each heater's single-switch (cold table) power, restored in the full configuration through the
  shared-ground circuit;
- ``in_place``: the in-place model's learned power per MZI and state, through the same circuit.
"""

from __future__ import annotations

import csv
import json
import time
from datetime import datetime
from pathlib import Path

from benes.measurements.measurement_control import check_stop, wait

DRIVE_TABLE = "table"
DRIVE_ELECTRICAL = "electrical"
DRIVE_IN_PLACE = "in_place"
DRIVE_LABELS = {DRIVE_TABLE: "Cold table", DRIVE_ELECTRICAL: "Cold + electrical",
                DRIVE_IN_PLACE: "In-place model"}
PORTS = tuple(range(1, 7))
# Stored for readings below the HP's lowest range; the HP 8152A ranges stop at -90 dBm.
FLOOR_DBM = -90.0
MATRIX_FILE = "pm_matrix.json"


def table_voltages(calibration, states) -> dict[str, float]:
    voltages = {}
    for name, crossed in states.items():
        value = calibration[name]["cross" if crossed else "straight"]
        if value is None:
            raise ValueError(f"{name} has no calibrated {'cross' if crossed else 'bar'} voltage")
        voltages[name] = float(value)
    return voltages


def electrical_voltages(circuit, calibration, states) -> dict[str, float]:
    """Voltages that give every heater its cold-table power despite the shared stage grounds."""
    table = table_voltages(calibration, states)
    powers = {name: circuit.alone_power_mw(name, table[name]) for name in circuit.names}
    return {name: round(max(0.0, voltage), 2) for name, voltage in circuit.voltages_for_powers(powers).items()}


def drive_voltages(mode, calibration, states, circuit=None, model=None) -> dict[str, float]:
    if mode == DRIVE_TABLE:
        return table_voltages(calibration, states)
    if circuit is None:
        raise ValueError(f"{DRIVE_LABELS.get(mode, mode)} needs the heater circuit")
    if mode == DRIVE_ELECTRICAL:
        return electrical_voltages(circuit, calibration, states)
    if mode == DRIVE_IN_PLACE:
        if model is None:
            raise ValueError("No in-place model is loaded; run In-place calibration first")
        return {name: max(0.0, voltage) for name, voltage in model.predict_voltages(circuit, states).items()}
    raise ValueError(f"Unknown drive mode: {mode}")


def measure_matrix(read_dbm, lasers, select_output, *, inputs=PORTS, outputs=PORTS, settle_s=0.5,
                   set_wavelength=None, stop=None, on_reading=None, sleep=time.sleep) -> dict:
    """{(input, output): dBm or None} for 1-based ports, lighting one input at a time.

    ``lasers.light_only`` takes a 0-based input and waits its own settling time; ``select_output`` takes a
    0-based output. ``set_wavelength(input)`` lets the HP use that laser's calibration wavelength. A reading
    that comes back out of range is retried once after another ``settle_s`` (autorange may still be moving).
    """
    readings = {}
    for input_port in inputs:
        check_stop(stop)
        lasers.light_only(input_port - 1)
        if set_wavelength is not None:
            set_wavelength(input_port)
        for output in outputs:
            check_stop(stop)
            select_output(output - 1)
            wait(settle_s, stop, sleep)
            value = read_dbm()
            if value is None:
                wait(settle_s, stop, sleep)
                value = read_dbm()
            readings[input_port, output] = value
            if on_reading is not None:
                on_reading(input_port, output, value)
    return readings


def matrix_record(permutation, readings, context=None) -> dict:
    """The ``wdm_scan.json``-compatible record for one permutation (outputs × inputs, dBm)."""
    permutation = tuple(int(value) for value in permutation)
    outputs = []
    for output in PORTS:
        lines = {}
        for input_port in PORTS:
            value = readings.get((input_port, output))
            lines[str(input_port)] = {"peak_dbm": FLOOR_DBM if value is None else float(value),
                                      "below_floor": value is None}
        outputs.append({"output": output, "routed_input": permutation.index(output) + 1, "lines": lines})
    return {"started_at": datetime.now().astimezone().isoformat(timespec="seconds"), **(context or {}),
            "detector": "HP 8152A (GPIB, dBm)", "method": "one input lit at a time",
            "floor_dbm": FLOOR_DBM, "permutation": list(permutation), "outputs": outputs}


def save_matrix(folder: Path, record: dict) -> list[str]:
    """Write ``pm_matrix.json`` and a readable ``pm_matrix.csv`` (rows = outputs, columns = inputs)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / MATRIX_FILE).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    with (folder / "pm_matrix.csv").open("w", encoding="utf-8", newline="") as file:
        file.write(f"# Power-meter permutation matrix saved {record['started_at']}\n")
        file.write(f"# Permutation (output per input 1-6): {' '.join(map(str, record['permutation']))}\n")
        file.write(f"# Drive: {record.get('drive', '')}; one input lit at a time; HP 8152A dBm over GPIB; "
                   f"{FLOOR_DBM:g} = below range\n")
        writer = csv.writer(file)
        writer.writerow(["output"] + [f"in{port}_dbm" for port in PORTS])
        for item in record["outputs"]:
            writer.writerow([item["output"]] + [f"{item['lines'][str(port)]['peak_dbm']:.3f}" for port in PORTS])
    return [MATRIX_FILE, "pm_matrix.csv"]


def routed_summary(record) -> tuple[float, float]:
    """(median routed dBm, worst isolation dB: routed minus the strongest leak of the same input)."""
    routed, isolation = [], []
    for input_port, target in enumerate(record["permutation"], start=1):
        values = {item["output"]: item["lines"][str(input_port)]["peak_dbm"] for item in record["outputs"]}
        routed.append(values[target])
        isolation.append(values[target] - max(value for output, value in values.items() if output != target))
    routed.sort()
    middle = len(routed) // 2
    median = routed[middle] if len(routed) % 2 else (routed[middle - 1] + routed[middle]) / 2
    return median, min(isolation)
