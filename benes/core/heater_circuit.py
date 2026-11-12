"""Heater and shared-ground circuit from a GDS_heater netlist (``.cir``).

Heaters of one stage return through a shared ground network, so a heater's
current depends on every voltage in its group. The circuit is linear: heater
currents are I = A·V for the applied voltages V, with every ground pad at 0 V.
Heater power is I²·R_heater, and the voltages for wanted heater powers are
V = A⁻¹·I. MZIs are matched to netlist devices through the Mapping tab's
Device column.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from benes.paths import app_dir

DEFAULT_CIRCUIT = app_dir().parent / "GDS_heater" / "Setups" / "Benes_circuit.cir"
# "* mzi1: + t0, ground t12, heater nodes h_1 ret_1"
_DEVICE_LINE = re.compile(r"\*\s*(\S+):\s*\+\s*(\S+),\s*ground\s+(\S+),\s*heater nodes\s+(\S+)\s+(\S+)")


class HeaterCircuit:
    def __init__(self, path: Path, devices: dict[str, str], lead_ohm: float = 0.0, pad_ohm: float = 0.0,
                 common_ohm: float = 0.0):
        """``devices`` maps each MZI name to its device name in the netlist.

        The netlist ends at the chip pads. Off the chip each + pad is fed through
        ``lead_ohm``, each ground pad returns through ``pad_ohm`` to a node shared
        by every stage, and that node through ``common_ohm`` to the DAC ground.
        A shared return couples the stages; with all three at 0 the pads are ideal.
        """
        import numpy as np

        self.path = Path(path)
        text = self.path.read_text(encoding="utf-8")
        terminals = {match[1]: (match[2], match[3], match[4], match[5])
                     for match in map(_DEVICE_LINE.match, text.splitlines()) if match}
        resistors = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 4 and parts[0][:1].upper() == "R":
                value = float(parts[3])
                if not math.isfinite(value) or value <= 0:
                    raise ValueError(f"{self.path.name}: {parts[0]} needs a positive resistance")
                resistors.append((parts[1], parts[2], value))
        missing = sorted(device for device in devices.values() if device not in terminals)
        if missing:
            raise ValueError(f"{self.path.name} has no device {missing[0]}; check the Device column in Mapping")
        if not resistors:
            raise ValueError(f"{self.path.name} contains no resistors")
        for value in (lead_ohm, pad_ohm, common_ohm):
            if not math.isfinite(value) or value < 0:
                raise ValueError("Off-chip resistances must be zero or positive")
        self.names = tuple(devices)
        self.devices = dict(devices)
        self.lead_ohm, self.pad_ohm, self.common_ohm = lead_ohm, pad_ohm, common_ohm
        # Off-chip: a zero resistance merges its two nodes instead of adding a resistor.
        pads = {ground for _, ground, _, _ in terminals.values()}
        common, dac_ground = "<common ground>", "<DAC ground>"
        if pad_ohm:
            resistors += [(pad, common, pad_ohm) for pad in sorted(pads)]
        else:
            resistors = [(common if a in pads else a, common if b in pads else b, r) for a, b, r in resistors]
        if common_ohm:
            resistors.append((common, dac_ground, common_ohm))
        ground = dac_ground if common_ohm else common
        plus = {}
        for name in self.names:
            pad = terminals[devices[name]][0]
            plus[name] = f"<source {pad}>" if lead_ohm else pad
            if lead_ohm:
                resistors.append((plus[name], pad, lead_ohm))
        fixed = set(plus.values()) | {ground}
        nodes = sorted({node for a, b, _ in resistors for node in (a, b)} - fixed)
        index = {node: i for i, node in enumerate(nodes)}
        heater_r = {}
        for name in self.names:
            high, low = terminals[devices[name]][2:]
            matches = [r for a, b, r in resistors if {a, b} == {high, low}]
            if len(matches) != 1:
                raise ValueError(f"{self.path.name}: no single heater resistor between {high} and {low}")
            heater_r[name] = matches[0]
        self.r_heater = heater_r

        conductance = np.zeros((len(nodes), len(nodes)))
        # Injection into each free node per volt on each MZI's + terminal.
        drive = np.zeros((len(nodes), len(self.names)))
        source_of = {terminal: column for column, terminal in enumerate(plus[name] for name in self.names)}
        for a, b, r in resistors:
            for x, y in ((a, b), (b, a)):
                if x in index:
                    conductance[index[x], index[x]] += 1 / r
                    if y in index:
                        conductance[index[x], index[y]] -= 1 / r
                    elif y in source_of:
                        drive[index[x], source_of[y]] += 1 / r
        node_volts = np.linalg.solve(conductance, drive)
        rows = []
        for name in self.names:
            high, low = terminals[devices[name]][2:]
            rows.append((node_volts[index[high]] - node_volts[index[low]]) / heater_r[name])
        # Heater current [A] per applied volt, MZI × MZI.
        self.current_per_volt = np.array(rows)
        self.volt_per_current = np.linalg.inv(self.current_per_volt)

    def currents(self, voltages: dict[str, float]) -> dict[str, float]:
        import numpy as np

        values = self.current_per_volt @ np.array([voltages.get(name, 0.0) for name in self.names])
        return dict(zip(self.names, map(float, values)))

    def heater_powers_mw(self, voltages: dict[str, float]) -> dict[str, float]:
        return {name: 1000 * current ** 2 * self.r_heater[name] for name, current in self.currents(voltages).items()}

    def alone_power_mw(self, name: str, voltage: float) -> float:
        """Heater power with only this MZI driven, as in a single-switch sweep."""
        return self.heater_powers_mw({name: voltage})[name]

    def pad_resistance(self, name: str) -> float:
        """Pad-to-pad resistance seen by one heater alone, to check against the Mapping table."""
        return 1 / float(self.current_per_volt[self.names.index(name), self.names.index(name)])

    def voltages_for_powers(self, powers_mw: dict[str, float]) -> dict[str, float]:
        import numpy as np

        currents = np.array([math.sqrt(max(powers_mw[name], 0.0) / (1000 * self.r_heater[name]))
                             for name in self.names])
        return dict(zip(self.names, map(float, self.volt_per_current @ currents)))


def circuit_for(controller, names) -> HeaterCircuit:
    """The controller's netlist with each MZI matched to its Mapping-tab device."""
    devices = {name: controller.heater_device(name) for name in names}
    unassigned = sorted(name for name, device in devices.items() if not device)
    if unassigned:
        raise ValueError(f"Assign a heater device to {unassigned[0]} in Mapping first")
    path = controller.heater_circuit_path()
    if not path.exists():
        raise ValueError(f"Heater circuit {path} not found; import one in Mapping")
    offchip = controller.settings["offchip_ohm"]
    return HeaterCircuit(path, devices, offchip["lead"], offchip["pad"], offchip["common"])
