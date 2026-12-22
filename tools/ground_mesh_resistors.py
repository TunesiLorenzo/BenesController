"""Replace a thermal setup's stage-ground chain with the full extracted ground mesh.

GDS_heater/Setups/Benes_circuit.cir reduces each stage's shared return to a complete resistor
mesh between its heater return nodes (ret_n) and its ground pad (t12 ... t16). The simulator
setups kept three of the six stage-1 resistors as a chain; the controller's HeaterCircuit uses
the full mesh. This writes the full mesh into a setup: ret_n -> Hn:A, t12..t16 -> GND1..GND5.

    python tools/ground_mesh_resistors.py benes/thermal_setup_physical.json
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NETLIST = REPO.parent / "GDS_heater" / "Setups" / "Benes_circuit.cir"
DEVICE = re.compile(r"\*\s*mzi(\d+):\s*\+\s*(\S+),\s*ground\s+(\S+),\s*heater nodes\s+(\S+)\s+(\S+)")


def mesh_resistors(netlist: Path = NETLIST) -> list[dict]:
    text = netlist.read_text(encoding="utf-8")
    nodes, grounds = {}, []
    for match in map(DEVICE.match, text.splitlines()):
        if match:
            n, _, ground, _, ret = match.groups()
            nodes[ret] = f"H{n}:A"
            if ground not in grounds:
                grounds.append(ground)
    nodes.update({ground: f"GND{k + 1}" for k, ground in enumerate(grounds)})
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0].startswith("Rground"):
            out.append({"name": parts[0], "node_a": nodes[parts[1]], "node_b": nodes[parts[2]],
                        "resistance_ohm": float(parts[3])})
    return out


def apply(setup: Path):
    data = json.loads(setup.read_text(encoding="utf-8"))
    keep = [r for r in data["resistors"] if not (r["node_a"].endswith(":A") or r["node_b"].endswith(":A"))]
    data["resistors"] = keep + mesh_resistors()
    setup.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"{setup.name}: {len(keep)} drive resistors kept, {len(data['resistors']) - len(keep)} ground mesh resistors")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        apply(Path(arg))
