"""Write benes/BenesLayout_routed.gds: BenesLayout.gds plus the routing metal and the die outline.

BenesLayout.gds (cell TOP) has the waveguides (1/0), heaters (11/0) and trenches (203/0) only. The
routed chip GDS (SiSW_Polito_final_Flipped.gds) also has the TiW/Au routing (12/0) and the die
outline (201/0). The two frames differ by a 180-degree rotation, (x, y) -> (-x, -y); the script
checks this on the heaters (every BenesLayout heater must land on a routed heater of the same
area) before writing anything.

    python tools/make_routed_layout.py [path/to/SiSW_Polito_final_Flipped.gds]
"""
from __future__ import annotations

import sys
from pathlib import Path

import gdstk
import numpy as np

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "benes" / "BenesLayout.gds"
TARGET = REPO / "benes" / "BenesLayout_routed.gds"
ROUTED = Path.home() / "Downloads" / "SiSW_Polito_final_Flipped.gds"
COPY_LAYERS = ((12, 0), (201, 0))        # routing metal, die outline
TOLERANCE_UM = 1.0


def polygons(cell, key):
    return [p for p in cell.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
            if (p.layer, p.datatype) == key]


def main(routed_path: Path = ROUTED):
    base = gdstk.read_gds(SOURCE)
    top = next(c for c in base.cells if c.name == "TOP")
    routed = gdstk.read_gds(routed_path)
    chip = routed.top_level()[0]
    if abs(base.unit - routed.unit) > 1e-15:
        raise SystemExit("The two GDS files use different units")
    ours = polygons(top, (11, 0))
    theirs = polygons(chip, (11, 0))
    centres = -np.array([p.points.mean(axis=0) for p in theirs])
    for heater in ours:
        distance = np.hypot(*(centres - heater.points.mean(axis=0)).T)
        j = int(np.argmin(distance))
        if distance[j] > TOLERANCE_UM or abs(theirs[j].area() - heater.area()) > 0.01 * heater.area():
            raise SystemExit(f"Heater at {heater.points.mean(axis=0)} has no match in the routed GDS: "
                             "the (x, y) -> (-x, -y) frame does not hold")
    out = gdstk.Library("BenesLayout_routed", base.unit, base.precision)
    cell = out.new_cell("TOP")
    for polygon in top.get_polygons(apply_repetitions=True, include_paths=True, depth=None):
        cell.add(gdstk.Polygon(polygon.points, polygon.layer, polygon.datatype))
    added = {}
    for key in COPY_LAYERS:
        found = polygons(chip, key)
        for polygon in found:
            cell.add(gdstk.Polygon(-polygon.points, *key))
        added[key] = len(found)
    out.write_gds(TARGET, max_points=8190)       # the default 199 would split the waveguide bends
    print(f"{TARGET.name}: {len(ours)} heaters matched; added " +
          ", ".join(f"{k[0]}/{k[1]}: {n}" for k, n in added.items()))


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROUTED)
