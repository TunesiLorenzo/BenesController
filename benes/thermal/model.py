"""Numerical core of the GDS 2D electro-thermal simulator.

The GDS describes only the thermal problem.  Every enabled layer adds its film
(thermal conductivity x thickness, heat capacity x thickness) to a 2D sheet on
top of a background film; trench layers replace the stack.  A substrate
heat-transfer coefficient models the vertical heat loss.

Electrically, each heater is the heater-layer metal between two contact
regions.  Only that metal is meshed, to get the heater resistance and where its
Joule heat is deposited.  Everything else (pads, routing, shared grounds) is a
lumped resistor network drawn on top of the layout.  Drive pads are voltage
channels with their own waveforms; ground pads are 0 V.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

import numpy as np

LayerKey = tuple[int, int]
Point = tuple[float, float]

ROLES = ("Ignore", "Heater", "Routing", "Passive", "Trench")
ROLE_HELP = {
    "Ignore": "not part of the model",
    "Heater": "heater film: thermal, and meshed electrically between its contacts",
    "Routing": "thermal-only metal; where it overlaps a heater end it is the contact",
    "Passive": "thermal-only film, e.g. silicon waveguides",
    "Trench": "replaces the whole stack inside it, e.g. an etched isolation trench",
}


# ---------------------------------------------------------------------------
# Materials
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Material:
    """Isotropic film properties in SI units, except ``thickness_um``."""

    name: str
    electrical_conductivity: float
    thermal_conductivity: float
    density: float
    heat_capacity: float
    thickness_um: float

    def validate(self) -> None:
        values = (self.electrical_conductivity, self.thermal_conductivity, self.density,
                  self.heat_capacity, self.thickness_um)
        if not all(np.isfinite(values)):
            raise ValueError(f"{self.name}: material properties must be finite")
        if self.electrical_conductivity < 0 or self.thermal_conductivity < 0:
            raise ValueError(f"{self.name}: conductivities cannot be negative")
        if self.density <= 0 or self.heat_capacity <= 0 or self.thickness_um <= 0:
            raise ValueError(f"{self.name}: density, heat capacity and thickness must be positive")

    @property
    def sheet_resistance(self) -> float:
        """Ohm per square, or infinity for an insulator."""
        sheet = self.electrical_conductivity * self.thickness_um * 1e-6
        return 1.0 / sheet if sheet > 0 else float("inf")

    def with_sheet_resistance(self, ohm_per_square: float) -> "Material":
        if not np.isfinite(ohm_per_square) or ohm_per_square <= 0:
            raise ValueError("Sheet resistance must be positive")
        sigma = 1.0 / (ohm_per_square * self.thickness_um * 1e-6)
        return Material(self.name, sigma, self.thermal_conductivity, self.density,
                        self.heat_capacity, self.thickness_um)

    def to_dict(self) -> dict:
        return dict(vars(self))

    @classmethod
    def from_dict(cls, data: Mapping) -> "Material":
        return cls(str(data["name"]), float(data["electrical_conductivity"]),
                   float(data["thermal_conductivity"]), float(data["density"]),
                   float(data["heat_capacity"]), float(data["thickness_um"]))


MATERIAL_PRESETS: dict[str, Material] = {
    "Silicon": Material("Silicon", 1e-4, 130.0, 2329.0, 700.0, 0.22),
    "Silicon dioxide": Material("Silicon dioxide", 0.0, 1.4, 2200.0, 703.0, 2.0),
    "Aluminum": Material("Aluminum", 3.5e7, 237.0, 2700.0, 897.0, 1.0),
    "Gold": Material("Gold", 4.1e7, 317.0, 19300.0, 129.0, 0.5),
    "Titanium nitride": Material("Titanium nitride", 2.0e6, 20.0, 5400.0, 545.0, 0.2),
    "Air": Material("Air", 0.0, 0.026, 1.225, 1005.0, 2.0),
    # Routing metal of the Benes chip: TiW 200 nm under Au 400 nm, at heater level. Thermal
    # conductivity and heat capacity are thickness-weighted (k t = 12 x 0.2 + 317 x 0.4 um W/m K);
    # the electrical value is the parallel sheet (TiW 1.65e6 S/m, Au 4.1e7 S/m).
    "TiW/Au routing": Material("TiW/Au routing", 2.79e7, 215.3, 17700.0, 140.0, 0.6),
    # Die attach: a silicone thermal paste (k 1-5 W/m K); double-sided tape would be k ~0.2, 50-100 um.
    "Thermal paste": Material("Thermal paste", 0.0, 2.0, 2500.0, 800.0, 50.0),
    "Aluminium holder": Material("Aluminium holder", 3.5e7, 237.0, 2700.0, 897.0, 20000.0),
}

DEFAULT_ROLE_MATERIAL = {
    "Heater": "Titanium nitride",
    "Routing": "Aluminum",
    "Passive": "Silicon",
    "Trench": "Air",
}


@dataclass(frozen=True)
class LayerSetting:
    role: str = "Ignore"
    material: Material | None = None

    def validate(self, key: LayerKey) -> None:
        if self.role not in ROLES:
            raise ValueError(f"Layer {key[0]}/{key[1]}: unknown role {self.role!r}")
        if self.role != "Ignore":
            if self.material is None:
                raise ValueError(f"Layer {key[0]}/{key[1]}: a {self.role} layer needs a material")
            self.material.validate()
        if self.role == "Heater" and self.material.electrical_conductivity <= 0:
            raise ValueError(f"Layer {key[0]}/{key[1]}: a heater layer must be electrically conductive")


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LayerGeometry:
    key: LayerKey
    polygons: tuple[np.ndarray, ...]
    bboxes: np.ndarray = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if self.bboxes is None:
            boxes = np.array([(p[:, 0].min(), p[:, 1].min(), p[:, 0].max(), p[:, 1].max())
                              for p in self.polygons], dtype=float).reshape(-1, 4)
            object.__setattr__(self, "bboxes", boxes)

    def indices_in(self, box: Sequence[float], pad: float = 0.0) -> np.ndarray:
        x0, y0, x1, y1 = box
        b = self.bboxes
        return np.flatnonzero((b[:, 0] <= x1 + pad) & (b[:, 2] >= x0 - pad) &
                              (b[:, 1] <= y1 + pad) & (b[:, 3] >= y0 - pad))


@dataclass(frozen=True)
class LayoutGeometry:
    path: Path
    cell_name: str
    unit_m: float
    layers: tuple[LayerGeometry, ...]

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        boxes = np.vstack([layer.bboxes for layer in self.layers if len(layer.bboxes)])
        if not len(boxes):
            raise ValueError("The selected cell has no polygons")
        return (float(boxes[:, 0].min()), float(boxes[:, 1].min()),
                float(boxes[:, 2].max()), float(boxes[:, 3].max()))

    def layer(self, key: LayerKey) -> LayerGeometry:
        for layer in self.layers:
            if layer.key == key:
                return layer
        raise KeyError(f"Layer {key[0]}/{key[1]} is not in the layout")

    def has_layer(self, key: LayerKey) -> bool:
        return any(layer.key == key for layer in self.layers)

    def um(self, value_um: float) -> float:
        """Micrometres to GDS user units."""
        return value_um * 1e-6 / self.unit_m


def load_gds(path: str | Path, cell_name: str | None = None) -> tuple[LayoutGeometry, tuple[str, ...]]:
    """Load and flatten one GDS cell. Coordinates remain in GDS user units."""

    try:
        import gdstk
    except ImportError as exc:  # pragma: no cover - depends on optional environment
        raise ImportError("GDS loading needs gdstk: python -m pip install gdstk") from exc

    path = Path(path)
    library = gdstk.read_gds(path)
    cells = tuple(library.top_level()) or tuple(library.cells)
    names = tuple(cell.name for cell in cells)
    if not cells:
        raise ValueError(f"{path.name} contains no cells")
    if cell_name is None:
        cell = cells[0]
    else:
        matches = [candidate for candidate in library.cells if candidate.name == cell_name]
        if not matches:
            raise ValueError(f"Cell {cell_name!r} is not present in {path.name}")
        cell = matches[0]
    grouped: dict[LayerKey, list[np.ndarray]] = {}
    for polygon in cell.get_polygons(apply_repetitions=True, include_paths=True, depth=None):
        points = np.asarray(polygon.points, dtype=float)
        if len(points) >= 3:
            grouped.setdefault((int(polygon.layer), int(polygon.datatype)), []).append(points)
    layers = tuple(LayerGeometry(key, tuple(polygons)) for key, polygons in sorted(grouped.items()))
    if not layers:
        raise ValueError(f"Cell {cell.name!r} contains no polygonal geometry")
    return LayoutGeometry(path, cell.name, float(library.unit), layers), names


def point_in_polygon(x: float, y: float, polygon: np.ndarray) -> bool:
    inside = False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        yi, yj = polygon[i, 1], polygon[j, 1]
        if (yi > y) != (yj > y):
            crossing = (polygon[j, 0] - polygon[i, 0]) * (y - yi) / (yj - yi) + polygon[i, 0]
            if x < crossing:
                inside = not inside
        j = i
    return inside


# ---------------------------------------------------------------------------
# Rasterisation on a uniform grid (cell-centre sampling, even-odd rule)
# ---------------------------------------------------------------------------

def _fill_polygon(mask: np.ndarray, polygon: np.ndarray, x0: float, y0: float, step: float) -> None:
    """OR one polygon into ``mask``; cell (r, c) has centre (x0 + (c + .5) step, y0 + (r + .5) step)."""

    ny, nx = mask.shape
    px, py = polygon[:, 0], polygon[:, 1]
    r_lo = max(0, int(np.ceil((py.min() - y0) / step - 0.5)))
    r_hi = min(ny - 1, int(np.floor((py.max() - y0) / step - 0.5)))
    c_lo = max(0, int(np.ceil((px.min() - x0) / step - 0.5)))
    c_hi = min(nx - 1, int(np.floor((px.max() - x0) / step - 0.5)))
    if r_hi < r_lo or c_hi < c_lo:
        return
    xa, ya = px, py
    xb, yb = np.roll(px, -1), np.roll(py, -1)
    dy = np.where(yb == ya, 1.0, yb - ya)
    width = c_hi - c_lo + 1
    chunk = max(1, 2_000_000 // max(1, len(polygon)))
    for r0 in range(r_lo, r_hi + 1, chunk):
        r1 = min(r0 + chunk, r_hi + 1)
        rows = (y0 + (np.arange(r0, r1) + 0.5) * step)[:, None]
        cross = (ya <= rows) != (yb <= rows)
        if not cross.any():
            continue
        xi = np.where(cross, xa + (rows - ya) / dy * (xb - xa), np.inf)
        xi.sort(axis=1)
        count = int(cross.sum(axis=1).max())
        xi = xi[:, :count - count % 2]
        starts, ends = xi[:, 0::2], xi[:, 1::2]
        valid = np.isfinite(ends)
        if not valid.any():
            continue
        rr = np.broadcast_to(np.arange(r1 - r0)[:, None], ends.shape)[valid]
        c0 = np.clip(np.ceil((starts[valid] - x0) / step - 0.5).astype(np.int64) - c_lo, 0, width)
        c1 = np.clip(np.ceil((ends[valid] - x0) / step - 0.5).astype(np.int64) - c_lo, 0, width)
        diff = np.zeros((r1 - r0, width + 1), dtype=np.int32)
        np.add.at(diff, (rr, c0), 1)
        np.add.at(diff, (rr, c1), -1)
        mask[r0:r1, c_lo:c_hi + 1] |= np.cumsum(diff, axis=1)[:, :width] > 0


def rasterize_layer(layer: LayerGeometry, origin: Point, step: float, shape: tuple[int, int],
                    supersample: int = 1) -> np.ndarray:
    """Coverage fraction (supersample > 1) or boolean mask (supersample == 1) of one layer."""

    ny, nx = shape
    s = max(1, int(supersample))
    x0, y0 = origin
    box = (x0, y0, x0 + nx * step, y0 + ny * step)
    fine = np.zeros((ny * s, nx * s), dtype=bool)
    for index in layer.indices_in(box):
        _fill_polygon(fine, layer.polygons[index], x0, y0, step / s)
    if s == 1:
        return fine
    return fine.reshape(ny, s, nx, s).mean(axis=(1, 3))


# ---------------------------------------------------------------------------
# Thermal grid
# ---------------------------------------------------------------------------

@dataclass
class _UniformGrid:
    x: np.ndarray            # cell centres, GDS units
    y: np.ndarray
    step: float              # GDS units
    unit_m: float

    @property
    def shape(self) -> tuple[int, int]:
        return len(self.y), len(self.x)

    @property
    def step_m(self) -> float:
        return self.step * self.unit_m

    @property
    def origin(self) -> Point:
        return float(self.x[0] - self.step / 2), float(self.y[0] - self.step / 2)

    @property
    def extent(self) -> tuple[float, float, float, float]:
        x0, y0 = self.origin
        return (x0, x0 + len(self.x) * self.step, y0, y0 + len(self.y) * self.step)

    def cell_index(self, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        x0, y0 = self.origin
        return (np.floor((np.asarray(y) - y0) / self.step).astype(np.int64),
                np.floor((np.asarray(x) - x0) / self.step).astype(np.int64))


@dataclass
class ThermalGrid(_UniformGrid):
    """The top sheet: oxide stack plus every enabled layer, on a fine grid."""

    sheet_conductance: np.ndarray   # sum of k * t per cell [W/K]
    areal_capacity: np.ndarray      # sum of rho * cp * t per cell [J/(m^2 K)]


@dataclass
class HandleGrid(_UniformGrid):
    """The silicon handle under the oxide: graded sublayers on a coarse lateral grid.

    Sublayer ``l`` is ``thickness_m[l]`` thick; its cells hold the conductivity and the
    volumetric heat capacity, lowered where a deep trench cuts into the handle. The bottom
    of the last sublayer reaches the ambient through ``mount_h`` (0 = insulated).
    """

    thickness_m: np.ndarray              # (layers,)
    conductivity: np.ndarray             # (layers, ny, nx) W/(m K)
    volumetric_capacity: np.ndarray      # (layers, ny, nx) J/(m^3 K)
    mount_h: float
    # Graded lateral grid: cell widths in GDS units (None: every cell is ``step`` wide).
    dx: np.ndarray | None = None
    dy: np.ndarray | None = None
    # Which slab each sublayer belongs to (handle, adhesive, holder ...), for reports.
    slab: tuple[str, ...] = ()

    @property
    def layers(self) -> int:
        return len(self.thickness_m)

    @property
    def cells(self) -> int:
        return self.layers * len(self.x) * len(self.y)

    @property
    def widths(self) -> tuple[np.ndarray, np.ndarray]:
        """Cell widths along x and y, GDS units."""
        if self.dx is None:
            return np.full(len(self.x), self.step), np.full(len(self.y), self.step)
        return self.dx, self.dy

    @property
    def origin(self) -> Point:
        wx, wy = self.widths
        return float(self.x[0] - wx[0] / 2), float(self.y[0] - wy[0] / 2)

    @property
    def extent(self) -> tuple[float, float, float, float]:
        wx, wy = self.widths
        return (float(self.x[0] - wx[0] / 2), float(self.x[-1] + wx[-1] / 2),
                float(self.y[0] - wy[0] / 2), float(self.y[-1] + wy[-1] / 2))

    def cell_index(self, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        if self.dx is None:
            return super().cell_index(x, y)
        x0, y0 = self.origin
        ex = np.concatenate(([x0], x0 + np.cumsum(self.dx)))
        ey = np.concatenate(([y0], y0 + np.cumsum(self.dy)))
        ix = np.searchsorted(ex, np.asarray(x), side="right") - 1
        iy = np.searchsorted(ey, np.asarray(y), side="right") - 1
        ix[(np.asarray(x) < ex[0]) | (np.asarray(x) >= ex[-1])] = -1
        iy[(np.asarray(y) < ey[0]) | (np.asarray(y) >= ey[-1])] = -1
        return iy.astype(np.int64), ix.astype(np.int64)

    def uniform_index(self, step: float | None = None) -> tuple[np.ndarray, np.ndarray, tuple]:
        """(row, column) index maps that resample a (ny, nx) map on a uniform display grid, and its extent."""
        x0, x1, y0, y1 = self.extent
        if self.dx is None:
            return np.arange(len(self.y))[:, None], np.arange(len(self.x))[None, :], (x0, x1, y0, y1)
        step = step or float(max(self.dx.min() * 2, max(x1 - x0, y1 - y0) / 600))
        xs = np.arange(x0 + step / 2, x1, step)
        ys = np.arange(y0 + step / 2, y1, step)
        iy, ix = self.cell_index(np.repeat(xs[None, :], len(ys), 0), np.repeat(ys[:, None], len(xs), 1))
        return np.clip(iy, 0, len(self.y) - 1), np.clip(ix, 0, len(self.x) - 1), (x0, x1, y0, y1)


DEFAULT_HANDLE = Material("Silicon handle", 1e-4, 148.0, 2329.0, 700.0, 725.0)


def handle_layer_thicknesses(total_um: float, first_um: float = 5.0, ratio: float = 2.0) -> list[float]:
    """Sublayers that double in thickness downward: thin where the heat enters, coarse below.

    The last sublayer takes what is left rather than leaving a sliver (725 um: 5, 10, 20, 40,
    80, 160, 410).
    """

    if not (np.isfinite(total_um) and total_um > 0 and first_um > 0 and ratio >= 1):
        raise ValueError("The handle needs a positive thickness")
    layers, remaining, dz = [], float(total_um), float(first_um)
    while remaining > 1e-9:
        if remaining <= dz * (1 + ratio):
            layers.append(remaining)
            break
        layers.append(dz)
        remaining -= dz
        dz *= ratio
    return layers


def graded_axis(core_lo: float, core_hi: float, step: float, outer_lo: float, outer_hi: float,
                growth: float, stops: Sequence[float] = ()) -> tuple[np.ndarray, np.ndarray]:
    """Cell centres and widths: uniform ``step`` cells over the core, growing by ``growth`` outward.

    The core is rounded to whole cells (never past the outer bounds); each side then grows
    geometrically until it reaches the outer bound. A cell edge lands exactly on every value in
    ``stops`` (the die edges) and on the outer bounds; a sliver left before one of them is merged
    into its neighbour.
    """
    if growth < 1:
        raise ValueError("The handle grid growth must be at least 1")
    if not outer_lo <= core_lo < core_hi <= outer_hi:
        raise ValueError("The handle core must lie inside the outer bounds")
    centre = 0.5 * (core_lo + core_hi)
    count = max(1, int(np.ceil((core_hi - core_lo) / step - 1e-9)))
    while count > 1 and (centre - count * step / 2 < outer_lo - 1e-9 or centre + count * step / 2 > outer_hi + 1e-9):
        count -= 1
    core_lo, core_hi = centre - count * step / 2, centre + count * step / 2

    def side(span, marks):
        """Widths going outward over ``span``, with an edge on every mark (distances from the core)."""
        targets = sorted({m for m in marks if 1e-9 < m < span - 1e-9} | {span})
        widths, width, covered = [], step, 0.0
        for target in targets:
            while covered < target - 1e-9:
                width = width * growth
                widths.append(min(width, target - covered))
                covered += widths[-1]
            if len(widths) > 1 and widths[-1] < 0.5 * widths[-2]:
                sliver = widths.pop()
                widths[-1] += sliver
            width = max(width, widths[-1]) if widths else width
        return widths

    left = side(max(0.0, core_lo - outer_lo), [core_lo - m for m in stops])[::-1]
    right = side(max(0.0, outer_hi - core_hi), [m - core_hi for m in stops])
    widths = np.array(left + [step] * count + right, dtype=float)
    edges = (core_lo - sum(left)) + np.concatenate(([0.0], np.cumsum(widths)))
    return 0.5 * (edges[:-1] + edges[1:]), widths


@dataclass(frozen=True)
class Slab:
    """A layer under the handle (die attach, holder ...). ``die_only`` slabs are air outside the die."""

    material: Material
    die_only: bool = False
    first_layer_um: float | None = None     # thinnest sublayer; None = one sublayer for the whole slab

    def to_dict(self) -> dict:
        return {"material": self.material.to_dict(), "die_only": self.die_only,
                "first_layer_um": self.first_layer_um}

    @classmethod
    def from_dict(cls, data: Mapping) -> "Slab":
        first = data.get("first_layer_um")
        return cls(Material.from_dict(data["material"]), bool(data.get("die_only", False)),
                   None if first in (None, "") else float(first))


def build_handle_grid(
    layout: LayoutGeometry,
    layers: Mapping[LayerKey, LayerSetting],
    handle: Material,
    top_bounds: Sequence[float],
    grid_um: float,
    margin_um: float,
    trench_depth_um: float = 0.0,
    mount_h: float = 1e5,
    first_layer_um: float = 5.0,
    max_cells: int = 400_000,
    die_bounds: Sequence[float] | None = None,
    slabs: Sequence[Slab] = (),
    outer_margin_um: float = 0.0,
    growth: float = 1.3,
) -> HandleGrid:
    """The handle under ``top_bounds`` plus ``margin_um`` on every side, and the slabs below it.

    Trench layers cut ``trench_depth_um`` into the handle (measured from its top); a
    sublayer the trench only partly crosses gets the matching fraction of the trench material.

    With ``die_bounds`` (GDS units) the lateral grid is graded: ``grid_um`` cells over the
    heaters plus margin, growing by ``growth`` out to the die edge, and on to ``outer_margin_um``
    beyond it when a slab (the holder) is wider than the die. Outside the die the handle and
    the ``die_only`` slabs are air. ``mount_h`` joins the bottom of the last sublayer to the
    fixed-temperature sink (the ambient, or the regulated Peltier face under a holder).
    """

    handle.validate()
    for name, value in (("Handle grid", grid_um), ("Handle margin", margin_um),
                        ("Trench depth", trench_depth_um), ("Mount h", mount_h), ("Outer margin", outer_margin_um)):
        if not np.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be zero or positive")
    if grid_um <= 0:
        raise ValueError("Handle grid must be positive")
    step, margin = layout.um(grid_um), layout.um(margin_um)
    x0, y0, x1, y1 = map(float, top_bounds)
    core = (x0 - margin, y0 - margin, x1 + margin, y1 + margin)
    dx = dy = None
    if die_bounds is None:
        bounds = core
        ny, nx = thermal_grid_shape(bounds, step)
        x = bounds[0] + (np.arange(nx) + 0.5) * step
        y = bounds[1] + (np.arange(ny) + 0.5) * step
    else:
        d0, e0, d1, e1 = map(float, die_bounds)
        if not (d0 <= x0 and e0 <= y0 and d1 >= x1 and e1 >= y1):
            raise ValueError("The die outline does not contain the thermal box")
        outer = layout.um(outer_margin_um) if any(not slab.die_only for slab in slabs) else 0.0
        core = (max(core[0], d0), max(core[1], e0), min(core[2], d1), min(core[3], e1))
        x, dx = graded_axis(core[0], core[2], step, d0 - outer, d1 + outer, growth, (d0, d1))
        y, dy = graded_axis(core[1], core[3], step, e0 - outer, e1 + outer, growth, (e0, e1))
        ny, nx = len(y), len(x)
        bounds = (x[0] - dx[0] / 2, y[0] - dy[0] / 2, x[-1] + dx[-1] / 2, y[-1] + dy[-1] / 2)
    dz_um = list(handle_layer_thicknesses(handle.thickness_um, first_layer_um))
    names = ["handle"] * len(dz_um)
    materials = [handle] * len(dz_um)
    die_only = [True] * len(dz_um)
    for slab in slabs:
        slab.material.validate()
        parts = ([slab.material.thickness_um] if slab.first_layer_um is None
                 else handle_layer_thicknesses(slab.material.thickness_um, slab.first_layer_um))
        dz_um += parts
        names += [slab.material.name] * len(parts)
        materials += [slab.material] * len(parts)
        die_only += [slab.die_only] * len(parts)
    dz_um = np.array(dz_um)
    if ny * nx * len(dz_um) > max_cells:
        raise ValueError(f"The handle would have {ny * nx * len(dz_um):,} cells ({nx} x {ny} x {len(dz_um)} "
                         f"sublayers); use a coarser handle grid or a smaller margin")
    shape = (len(dz_um), ny, nx)
    conductivity = np.empty(shape)
    capacity = np.empty(shape)
    for level, material in enumerate(materials):
        conductivity[level] = material.thermal_conductivity
        capacity[level] = material.density * material.heat_capacity
    if die_bounds is not None:
        air = MATERIAL_PRESETS["Air"]
        outside = ((x[None, :] < d0) | (x[None, :] > d1) | (y[:, None] < e0) | (y[:, None] > e1))
        for level in range(len(dz_um)):
            if die_only[level]:
                conductivity[level][outside] = air.thermal_conductivity
                capacity[level][outside] = air.density * air.heat_capacity
    handle_levels = names.count("handle")
    if trench_depth_um > 0:
        handle_dz = dz_um[:handle_levels]
        tops = np.concatenate(([0.0], np.cumsum(handle_dz)[:-1]))
        crossed = np.clip((trench_depth_um - tops) / handle_dz, 0.0, 1.0)
        for key, setting in layers.items():
            if setting.role != "Trench" or not layout.has_layer(key):
                continue
            if dx is None:
                cover = rasterize_layer(layout.layer(key), bounds[:2], step, (ny, nx), supersample=4)
            else:
                cover = _rasterize_graded(layout.layer(key), x, y, dx, dy)
            air = setting.material
            for level, fraction in enumerate(crossed):
                c = cover * fraction
                conductivity[level] = (1 - c) * conductivity[level] + c * air.thermal_conductivity
                capacity[level] = (1 - c) * capacity[level] + c * air.density * air.heat_capacity
    return HandleGrid(x, y, step, layout.unit_m, dz_um * 1e-6, conductivity, capacity, float(mount_h),
                      dx, dy, tuple(names))


def _rasterize_graded(layer: LayerGeometry, x, y, dx, dy, samples: int = 4) -> np.ndarray:
    """Area coverage of a layer on a graded grid, from ``samples``^2 points per cell."""
    cover = np.zeros((len(y), len(x)))
    offsets = (np.arange(samples) + 0.5) / samples - 0.5
    for oy in offsets:
        for ox in offsets:
            px = (x + ox * dx)[None, :].repeat(len(y), 0)
            py = (y + oy * dy)[:, None].repeat(len(x), 1)
            inside = np.zeros(px.shape, dtype=bool)
            for polygon in layer.polygons:
                lo, hi = polygon.min(axis=0), polygon.max(axis=0)
                box = (px >= lo[0]) & (px <= hi[0]) & (py >= lo[1]) & (py <= hi[1])
                if not box.any():
                    continue
                idx = np.flatnonzero(box)
                hit = np.array([point_in_polygon(a, b, polygon) for a, b in zip(px.flat[idx], py.flat[idx])])
                inside.flat[idx[hit]] = True
            cover += inside
    return cover / samples ** 2


def thermal_grid_shape(bounds: Sequence[float], step: float) -> tuple[int, int]:
    """(rows, columns) of the thermal grid on ``bounds``; it starts at (x0, y0) and rounds up."""

    x0, y0, x1, y1 = map(float, bounds)
    return max(2, int(np.ceil((y1 - y0) / step))), max(2, int(np.ceil((x1 - x0) / step)))


def build_thermal_grid(
    layout: LayoutGeometry,
    layers: Mapping[LayerKey, LayerSetting],
    background: Material,
    bounds: Sequence[float],
    grid_um: float,
    supersample: int = 4,
    max_cells: int = 600_000,
) -> ThermalGrid:
    """Rasterise the enabled layers as area-weighted films on a uniform grid."""

    if not np.isfinite(grid_um) or grid_um <= 0:
        raise ValueError("Thermal grid size must be positive")
    background.validate()
    for key, setting in layers.items():
        setting.validate(key)
    step = layout.um(grid_um)
    x0, y0, x1, y1 = map(float, bounds)
    if not (x1 > x0 and y1 > y0):
        raise ValueError("The thermal domain is empty")
    ny, nx = thermal_grid_shape(bounds, step)
    if nx * ny > max_cells:
        suggested = grid_um * np.sqrt(nx * ny / max_cells)
        raise ValueError(f"The thermal grid would have {nx * ny:,} cells; use a grid of at least "
                         f"{suggested:.3g} um or deselect distant MZI probes")
    k_sheet = np.full((ny, nx), background.thermal_conductivity * background.thickness_um * 1e-6)
    capacity = np.full((ny, nx), background.density * background.heat_capacity * background.thickness_um * 1e-6)
    trenches = []
    for key, setting in layers.items():
        if setting.role == "Ignore" or not layout.has_layer(key):
            continue
        coverage = rasterize_layer(layout.layer(key), (x0, y0), step, (ny, nx), supersample)
        material = setting.material
        t = material.thickness_um * 1e-6
        if setting.role == "Trench":
            trenches.append((coverage, material))
            continue
        k_sheet += coverage * material.thermal_conductivity * t
        capacity += coverage * material.density * material.heat_capacity * t
    for coverage, material in trenches:
        t = material.thickness_um * 1e-6
        k_sheet = (1 - coverage) * k_sheet + coverage * material.thermal_conductivity * t
        capacity = (1 - coverage) * capacity + coverage * material.density * material.heat_capacity * t
    x = x0 + (np.arange(nx) + 0.5) * step
    y = y0 + (np.arange(ny) + 0.5) * step
    return ThermalGrid(x, y, step, layout.unit_m, k_sheet, capacity)


def _harmonic(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.divide(2 * a * b, a + b, out=np.zeros_like(a, dtype=float), where=(a + b) > 0)


def _laplacian(conductance_x: np.ndarray, conductance_y: np.ndarray, shape: tuple[int, int]):
    """Sparse graph Laplacian of a 4-connected grid from face conductances."""

    import scipy.sparse as sp

    ny, nx = shape
    index = np.arange(ny * nx).reshape(shape)
    a = np.concatenate((index[:, :-1].ravel(), index[:-1, :].ravel()))
    b = np.concatenate((index[:, 1:].ravel(), index[1:, :].ravel()))
    g = np.concatenate((conductance_x.ravel(), conductance_y.ravel()))
    keep = g > 0
    a, b, g = a[keep], b[keep], g[keep]
    rows = np.concatenate((a, b, a, b))
    cols = np.concatenate((b, a, a, b))
    data = np.concatenate((-g, -g, g, g))
    return sp.csr_matrix((data, (rows, cols)), shape=(ny * nx, ny * nx))


def thermal_system(grid: ThermalGrid, substrate_h: float, handle: HandleGrid | None = None):
    """Conductance matrix [W/K] and heat capacities [J/K] of every thermal node.

    The first ``grid`` cells are the top sheet. Without a handle each loses heat straight to
    the ambient through ``substrate_h``. With one, ``substrate_h`` is the oxide under the sheet:
    each top cell feeds the handle cell below it, in series with half the first sublayer;
    the handle sublayers follow (top first), and the last reaches the ambient through
    ``handle.mount_h``.
    """

    import scipy.sparse as sp

    count = grid.shape[0] * grid.shape[1]
    area = grid.step_m ** 2
    gx = _harmonic(grid.sheet_conductance[:, :-1], grid.sheet_conductance[:, 1:])
    gy = _harmonic(grid.sheet_conductance[:-1, :], grid.sheet_conductance[1:, :])
    conduction = _laplacian(gx, gy, grid.shape)
    top_capacity = grid.areal_capacity.ravel() * area
    if handle is None:
        return (conduction + sp.identity(count, format="csr") * (substrate_h * area)).tocsc(), top_capacity

    ny, nx = handle.shape
    per_layer = ny * nx
    wx, wy = (w * handle.unit_m for w in handle.widths)
    h_area = (wy[:, None] * wx[None, :]).ravel()
    dz = handle.thickness_m
    k = handle.conductivity.reshape(handle.layers, per_layer)
    blocks = []
    for level in range(handle.layers):
        kk = handle.conductivity[level]
        # Face conductance: the two half cells in series (the harmonic mean on a uniform grid).
        rx = (wx[:-1] / 2)[None, :] / kk[:, :-1] + (wx[1:] / 2)[None, :] / kk[:, 1:]
        ry = (wy[:-1] / 2)[:, None] / kk[:-1, :] + (wy[1:] / 2)[:, None] / kk[1:, :]
        gx = np.divide(dz[level] * wy[:, None], rx, out=np.zeros_like(rx), where=np.isfinite(rx) & (rx > 0))
        gy = np.divide(dz[level] * wx[None, :], ry, out=np.zeros_like(ry), where=np.isfinite(ry) & (ry > 0))
        blocks.append(_laplacian(gx, gy, (ny, nx)))
    rows, cols, data = [], [], []

    def link(a, b, g):
        rows.extend((a, b, a, b))
        cols.extend((b, a, a, b))
        data.extend((-g, -g, g, g))

    for level in range(handle.layers - 1):     # vertical: centre of one sublayer to the next
        resistance = (dz[level] / 2) / k[level] + (dz[level + 1] / 2) / k[level + 1]
        g = np.divide(h_area, resistance, out=np.zeros(per_layer), where=resistance > 0)
        a = count + level * per_layer + np.arange(per_layer)
        link(a, a + per_layer, g)
    if handle.mount_h > 0:                     # bottom: half the last sublayer, then the mount
        last = handle.layers - 1
        g = h_area / ((dz[last] / 2) / np.maximum(k[last], 1e-30) + 1.0 / handle.mount_h)
        index = count + last * per_layer + np.arange(per_layer)
        rows.append(index), cols.append(index), data.append(g)
    if substrate_h > 0:                        # top sheet -> first sublayer
        r, c = np.divmod(np.arange(count), grid.shape[1])
        iy, ix = handle.cell_index(grid.x[c], grid.y[r])
        if iy.min() < 0 or ix.min() < 0 or iy.max() >= ny or ix.max() >= nx:
            raise ValueError("The handle does not cover the thermal domain")
        below = iy * nx + ix
        resistance = 1.0 / substrate_h + (dz[0] / 2) / np.maximum(k[0][below], 1e-30)
        link(np.arange(count), count + below, area / resistance)
    total = count + handle.cells
    coupling = sp.csr_matrix((np.concatenate([np.atleast_1d(np.asarray(d, float)) for d in data]),
                              (np.concatenate([np.atleast_1d(r) for r in rows]),
                               np.concatenate([np.atleast_1d(c) for c in cols]))), shape=(total, total))
    stiffness = sp.block_diag([conduction] + blocks, format="csr") + coupling
    handle_capacity = (handle.volumetric_capacity.reshape(handle.layers, per_layer) * dz[:, None] * h_area[None, :]).ravel()
    return stiffness.tocsc(), np.concatenate((top_capacity, handle_capacity))


# ---------------------------------------------------------------------------
# Heaters: the only electrically meshed part
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Heater:
    """A heater between two clicked contacts; its circuit nodes are ``name:A`` and ``name:B``."""

    name: str
    point_a: Point
    point_b: Point

    @property
    def node_a(self) -> str:
        return f"{self.name}:A"

    @property
    def node_b(self) -> str:
        return f"{self.name}:B"

    def to_dict(self) -> dict:
        return {"name": self.name, "point_a": list(self.point_a), "point_b": list(self.point_b)}

    @classmethod
    def from_dict(cls, data: Mapping) -> "Heater":
        return cls(str(data["name"]), tuple(map(float, data["point_a"])), tuple(map(float, data["point_b"])))


@dataclass
class HeaterSolution:
    heater: Heater
    resistance_ohm: float
    x: np.ndarray                 # fine cell centres, GDS units
    y: np.ndarray
    step: float
    power_fraction: np.ndarray    # Joule heat distribution, sums to 1
    potential: np.ndarray         # V with 1 V across the heater (A = 1, B = 0), NaN off the heater
    contact_a: np.ndarray
    contact_b: np.ndarray

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        rows, cols = np.nonzero(self.power_fraction > 0)
        half = self.step / 2
        return (float(self.x[cols.min()] - half), float(self.y[rows.min()] - half),
                float(self.x[cols.max()] + half), float(self.y[rows.max()] + half))


def _sheet_solve(sheet: np.ndarray, source: np.ndarray, ground: np.ndarray):
    """Potential (source 1 V, ground 0 V), cell Joule power and current on square cells."""

    import scipy.ndimage as ndi
    import scipy.sparse.linalg as spla

    conductive = sheet > 0
    labels, _ = ndi.label(conductive)
    connected = np.intersect1d(np.unique(labels[source & conductive]), np.unique(labels[ground & conductive]))
    connected = connected[connected > 0]
    if not connected.size:
        raise ValueError("The two heater contacts are not joined by heater metal")
    active = np.isin(labels, connected)
    gx = _harmonic(sheet[:, :-1], sheet[:, 1:]) * (active[:, :-1] & active[:, 1:])
    gy = _harmonic(sheet[:-1, :], sheet[1:, :]) * (active[:-1, :] & active[1:, :])
    laplacian = _laplacian(gx, gy, sheet.shape)
    flat_active = active.ravel()
    fixed = (source | ground).ravel() & flat_active
    unknown = np.flatnonzero(flat_active & ~fixed)
    fixed_index = np.flatnonzero(fixed)
    potential = np.zeros(sheet.size)
    potential[source.ravel() & flat_active] = 1.0
    if unknown.size:
        lu = laplacian[unknown][:, unknown].tocsc()
        rhs = -(laplacian[unknown][:, fixed_index] @ potential[fixed_index])
        potential[unknown] = spla.spsolve(lu, rhs)
    current = float((laplacian @ potential)[source.ravel() & flat_active].sum())
    if not np.isfinite(current) or current <= 0:
        raise ValueError("The heater carries no current between its contacts")
    v = potential.reshape(sheet.shape)
    power = np.zeros(sheet.shape)
    for g, (sa, sb) in ((gx, ((slice(None), slice(None, -1)), (slice(None), slice(1, None)))),
                        (gy, ((slice(None, -1), slice(None)), (slice(1, None), slice(None))))):
        loss = g * (v[sa] - v[sb]) ** 2
        power[sa] += loss / 2
        power[sb] += loss / 2
    v = np.where(active, v, np.nan)
    return v, power, current


def _seed_polygons(layout: LayoutGeometry, keys: Iterable[LayerKey], point: Point, radius: float):
    found = []
    for key in keys:
        layer = layout.layer(key)
        for index in layer.indices_in((point[0], point[1], point[0], point[1]), pad=radius):
            polygon = layer.polygons[index]
            if point_in_polygon(point[0], point[1], polygon) or radius > 0 and np.min(
                    np.hypot(polygon[:, 0] - point[0], polygon[:, 1] - point[1])) <= radius:
                found.append((key, int(index)))
    if not found:
        # A click just outside a thin heater still counts if its bounding box is within reach.
        for key in keys:
            layer = layout.layer(key)
            found.extend((key, int(index)) for index in layer.indices_in(
                (point[0], point[1], point[0], point[1]), pad=radius))
    return found


@dataclass
class _HeaterRaster:
    x: np.ndarray
    y: np.ndarray
    step: float
    radius: float
    sheet: np.ndarray       # heater sheet conductance per square (S)
    routing: np.ndarray     # routing coverage (bool)

    @property
    def metal(self) -> np.ndarray:
        return self.sheet > 0

    def distance(self, point: Point) -> np.ndarray:
        xx, yy = np.meshgrid(self.x, self.y)
        return np.hypot(xx - point[0], yy - point[1])


def _layer_keys(layout: LayoutGeometry, layers: Mapping[LayerKey, LayerSetting], role: str) -> list[LayerKey]:
    return [key for key, s in layers.items() if s.role == role and layout.has_layer(key)]


def heater_polygon_at(layout: LayoutGeometry, layers: Mapping[LayerKey, LayerSetting], point: Point,
                      tolerance: float = 0.0) -> tuple[LayerKey, int] | None:
    """The smallest heater-layer polygon under ``point``, or within ``tolerance`` of it."""

    best = None
    for key in _layer_keys(layout, layers, "Heater"):
        layer = layout.layer(key)
        for index in layer.indices_in((point[0], point[1], point[0], point[1]), pad=tolerance):
            polygon = layer.polygons[index]
            if not point_in_polygon(point[0], point[1], polygon):
                if tolerance <= 0 or _distance_to_polygon(point, polygon) > tolerance:
                    continue
            b = layer.bboxes[index]
            area = (b[2] - b[0]) * (b[3] - b[1])
            if best is None or area < best[0]:
                best = (area, (key, int(index)))
    return None if best is None else best[1]


def _distance_to_polygon(point: Point, polygon: np.ndarray) -> float:
    a = polygon
    b = np.roll(polygon, -1, axis=0)
    ab = b - a
    length2 = np.maximum((ab ** 2).sum(axis=1), 1e-30)
    t = np.clip(((np.asarray(point) - a) * ab).sum(axis=1) / length2, 0, 1)
    nearest = a + t[:, None] * ab
    return float(np.min(np.hypot(*(nearest - np.asarray(point)).T)))


def _heater_raster(layout, layers, points, name, grid_um, contact_um, max_cells) -> _HeaterRaster:
    """Rasterise the heater metal (and routing) around the heater the points lie on."""

    heater_keys = _layer_keys(layout, layers, "Heater")
    routing_keys = _layer_keys(layout, layers, "Routing")
    if not heater_keys:
        raise ValueError("Give at least one GDS layer the Heater role")
    for key in heater_keys:
        layers[key].validate(key)
    if not np.isfinite(contact_um) or contact_um <= 0:
        raise ValueError("Contact diameter must be positive")
    radius = layout.um(contact_um) / 2
    seeds = []
    for label, point in points:
        found = _seed_polygons(layout, heater_keys, point, radius)
        if not found:
            raise ValueError(f"{name}: {label} is not on a heater-layer polygon")
        seeds.extend(found)
    chosen = set(seeds)
    box = np.array([np.inf, np.inf, -np.inf, -np.inf])

    def grow(item):
        key, index = item
        b = layout.layer(key).bboxes[index]
        box[:2] = np.minimum(box[:2], b[:2])
        box[2:] = np.maximum(box[2:], b[2:])

    for item in chosen:
        grow(item)
    # Pull in heater polygons that touch the region (meanders drawn as several polygons).
    for _ in range(50):
        added = False
        for key in heater_keys:
            for index in layout.layer(key).indices_in(box):
                if (key, int(index)) not in chosen:
                    chosen.add((key, int(index)))
                    grow((key, int(index)))
                    added = True
        if not added:
            break

    polygons = [layout.layer(key).polygons[index] for key, index in chosen]
    area = sum(abs(np.dot(p[:, 0], np.roll(p[:, 1], 1)) - np.dot(p[:, 1], np.roll(p[:, 0], 1))) / 2
               for p in polygons)
    perimeter = sum(np.hypot(*(np.roll(p, -1, axis=0) - p).T).sum() for p in polygons)
    width = 2 * area / perimeter if perimeter else (box[3] - box[1])
    # Snap to the narrow side of the first seed polygon, so a Manhattan heater is an
    # exact whole number of cells wide and its edges fall on cell boundaries.
    seed_box = layout.layer(seeds[0][0]).bboxes[seeds[0][1]]
    narrow = min(seed_box[2] - seed_box[0], seed_box[3] - seed_box[1])
    if grid_um is None:
        step = narrow / 8 if 0.5 * width <= narrow <= 2 * width else width / 8
    else:
        if not np.isfinite(grid_um) or grid_um <= 0:
            raise ValueError("Electrical grid size must be positive")
        step = layout.um(grid_um)
    pad = max(radius, 2 * step)
    span_x, span_y = box[2] - box[0] + 2 * pad, box[3] - box[1] + 2 * pad
    if span_x * span_y / step ** 2 > max_cells:
        step = np.sqrt(span_x * span_y / max_cells)
    cells_pad = int(np.ceil(pad / step))
    x0 = seed_box[0] - step * (cells_pad + int(np.ceil((seed_box[0] - box[0]) / step)))
    y0 = seed_box[1] - step * (cells_pad + int(np.ceil((seed_box[1] - box[1]) / step)))
    nx = int(np.ceil((box[2] + pad - x0) / step))
    ny = int(np.ceil((box[3] + pad - y0) / step))
    sheet = np.zeros((ny, nx))
    for key in heater_keys:
        material = layers[key].material
        mask = rasterize_layer(layout.layer(key), (x0, y0), step, (ny, nx))
        sheet += mask * material.electrical_conductivity * material.thickness_um * 1e-6
    routing = np.zeros((ny, nx), dtype=bool)
    for key in routing_keys:
        routing |= rasterize_layer(layout.layer(key), (x0, y0), step, (ny, nx))
    x = x0 + (np.arange(nx) + 0.5) * step
    y = y0 + (np.arange(ny) + 0.5) * step
    return _HeaterRaster(x, y, step, radius, sheet, routing)


def extract_heater(
    layout: LayoutGeometry,
    heater: Heater,
    layers: Mapping[LayerKey, LayerSetting],
    grid_um: float | None = None,
    contact_um: float = 3.0,
    max_cells: int = 400_000,
) -> HeaterSolution:
    """Solve one heater's resistance and Joule-heat distribution on its own fine grid.

    A contact is the heater/routing overlap region under the click when a Routing
    layer covers it there; otherwise it is the heater metal within ``contact_um``
    of the click.
    """

    import scipy.ndimage as ndi

    raster = _heater_raster(layout, layers, (("contact A", heater.point_a), ("contact B", heater.point_b)),
                            heater.name, grid_um, contact_um, max_cells)
    metal = raster.metal
    overlap_labels, _ = ndi.label(metal & raster.routing)

    def contact(point, label):
        near = metal & (raster.distance(point) <= max(raster.radius, raster.step))
        if not near.any():
            raise ValueError(f"{heater.name}: contact {label} does not touch heater metal; "
                             "click closer or increase the contact diameter")
        ids = np.unique(overlap_labels[near])
        ids = ids[ids > 0]
        return np.isin(overlap_labels, ids) if ids.size else near

    contact_a = contact(heater.point_a, "A")
    contact_b = contact(heater.point_b, "B")
    if np.any(contact_a & contact_b):
        raise ValueError(f"{heater.name}: contacts A and B overlap")
    potential, power, current = _sheet_solve(raster.sheet, contact_a, contact_b)
    return HeaterSolution(heater, 1.0 / current, raster.x, raster.y, raster.step, power / power.sum(),
                          potential, contact_a, contact_b)


def suggest_contacts(
    layout: LayoutGeometry,
    layers: Mapping[LayerKey, LayerSetting],
    point: Point,
    contact_um: float = 3.0,
    max_cells: int = 400_000,
) -> tuple[Point, Point]:
    """Two contact points for the heater under ``point``.

    Uses the two largest heater/routing overlaps when a Routing layer covers the
    heater ends; otherwise the two ends of the heater along its long axis.
    """

    import scipy.ndimage as ndi

    raster = _heater_raster(layout, layers, (("the click", point),), "Heater", None, contact_um, max_cells)
    labels, _ = ndi.label(raster.metal)
    distance = raster.distance(point)
    candidates = np.where(raster.metal, distance, np.inf)
    nearest = np.unravel_index(np.argmin(candidates), candidates.shape)
    island = labels == labels[nearest]
    xx, yy = np.meshgrid(raster.x, raster.y)

    def snap(mask, target):
        d = np.where(mask, np.hypot(xx - target[0], yy - target[1]), np.inf)
        r, c = np.unravel_index(np.argmin(d), d.shape)
        return float(raster.x[c]), float(raster.y[r])

    overlaps, count = ndi.label(island & raster.routing)
    if count >= 2:
        sizes = ndi.sum(np.ones_like(overlaps), overlaps, index=range(1, count + 1))
        best = np.argsort(sizes)[::-1][:2] + 1
        points = []
        for label in best:
            region = overlaps == label
            centre = (float(xx[region].mean()), float(yy[region].mean()))
            points.append(snap(region, centre))
        return tuple(sorted(points))
    # No routing contacts: use the ends of the island along its principal axis.
    cells = np.column_stack((xx[island], yy[island]))
    centre = cells.mean(axis=0)
    if len(cells) < 2:
        raise ValueError("The heater is too small for the heater mesh")
    _, _, vectors = np.linalg.svd(cells - centre, full_matrices=False)
    axis = vectors[0]
    projection = (cells - centre) @ axis
    inset = min(raster.radius, (projection.max() - projection.min()) / 4)
    ends = (centre + (projection.min() + inset) * axis, centre + (projection.max() - inset) * axis)
    return tuple(sorted(snap(island, end) for end in ends))


# ---------------------------------------------------------------------------
# Lumped circuit drawn on the layout
# ---------------------------------------------------------------------------

PAD_KINDS = ("Drive", "Ground", "Node")


@dataclass(frozen=True)
class Waveform:
    """Drive of one channel.

    kind: ``off``, ``constant`` (value V), ``step`` (value V before, high V from delay),
    ``square`` (low/high V, period, duty, delay) or ``temperature`` (open-loop target in C).
    """

    kind: str = "off"
    value: float = 0.0
    high: float = 0.0
    period_s: float = 1e-3
    duty: float = 0.5
    delay_s: float = 0.0

    KINDS = ("off", "constant", "step", "square", "temperature")

    def validate(self, name: str) -> None:
        if self.kind not in self.KINDS:
            raise ValueError(f"{name}: unknown waveform {self.kind!r}")
        values = (self.value, self.high, self.period_s, self.duty, self.delay_s)
        if not all(np.isfinite(values)):
            raise ValueError(f"{name}: waveform values must be finite")
        if self.kind == "square" and (self.period_s <= 0 or not 0 < self.duty < 1):
            raise ValueError(f"{name}: a square wave needs a positive period and 0 < duty < 1")
        if self.delay_s < 0:
            raise ValueError(f"{name}: the delay cannot be negative")

    def voltage(self, t: np.ndarray | float) -> np.ndarray:
        """Voltage at time t; ``temperature`` waveforms are resolved by the simulation."""
        t = np.asarray(t, dtype=float)
        if self.kind == "constant":
            return np.full(t.shape, self.value)
        if self.kind == "step":
            return np.where(t >= self.delay_s, self.high, self.value)
        if self.kind == "square":
            phase = np.mod(t - self.delay_s, self.period_s)
            on = (t >= self.delay_s) & (phase < self.duty * self.period_s)
            return np.where(on, self.high, self.value)
        return np.zeros(t.shape)

    def edges(self, until_s: float) -> list[float]:
        if self.kind == "step":
            return [self.delay_s]
        if self.kind == "square":
            starts = np.arange(self.delay_s, until_s, self.period_s)
            if len(starts) > 10_000:
                return []
            return sorted(np.concatenate((starts, starts + self.duty * self.period_s)).tolist())
        return []

    def describe(self) -> str:
        if self.kind == "off":
            return "off"
        if self.kind == "constant":
            return f"{self.value:g} V"
        if self.kind == "temperature":
            return f"target {self.value:g} C"
        if self.kind == "step":
            return f"{self.value:g} → {self.high:g} V at {self.delay_s * 1e6:g} us"
        return (f"square {self.value:g}/{self.high:g} V, {self.period_s * 1e6:g} us, "
                f"{self.duty * 100:g}%, delay {self.delay_s * 1e6:g} us")

    def to_dict(self) -> dict:
        return {"kind": self.kind, "value": self.value, "high": self.high, "period_s": self.period_s,
                "duty": self.duty, "delay_s": self.delay_s}

    @classmethod
    def from_dict(cls, data: Mapping | None) -> "Waveform":
        if not data:
            return cls()
        return cls(str(data.get("kind", "off")), float(data.get("value", 0)), float(data.get("high", 0)),
                   float(data.get("period_s", 1e-3)), float(data.get("duty", 0.5)), float(data.get("delay_s", 0)))


@dataclass(frozen=True)
class Pad:
    """A virtual circuit node drawn on the layout.

    ``Drive`` pads are voltage channels, ``Ground`` pads are 0 V and ``Node`` pads are junctions.
    A temperature waveform needs ``heater``: the heater whose temperature it sets.
    """

    name: str
    kind: str
    x: float
    y: float
    waveform: Waveform = Waveform()
    heater: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "x": self.x, "y": self.y,
                "waveform": self.waveform.to_dict(), "heater": self.heater}

    @classmethod
    def from_dict(cls, data: Mapping) -> "Pad":
        return cls(str(data["name"]), str(data["kind"]), float(data["x"]), float(data["y"]),
                   Waveform.from_dict(data.get("waveform")), str(data.get("heater", "")))


@dataclass(frozen=True)
class Resistor:
    name: str
    node_a: str
    node_b: str
    resistance_ohm: float

    def to_dict(self) -> dict:
        return dict(vars(self))

    @classmethod
    def from_dict(cls, data: Mapping) -> "Resistor":
        return cls(str(data["name"]), str(data["node_a"]), str(data["node_b"]), float(data["resistance_ohm"]))


class CircuitNetwork:
    """Linear resistor network with several drive channels and grounds.

    Node voltages are ``node_matrix @ u`` for the channel voltage vector ``u``.
    Sections with neither a drive nor a ground pad are left out; a heater there is an error.
    """

    def __init__(self, heaters: Sequence[tuple[Heater, float]], pads: Sequence[Pad],
                 resistors: Sequence[Resistor]):
        elements: list[tuple[str, str, str, float, bool]] = []
        names: set[str] = set()
        for heater, resistance in heaters:
            elements.append((heater.name, heater.node_a, heater.node_b, float(resistance), True))
        for resistor in resistors:
            elements.append((resistor.name, resistor.node_a, resistor.node_b, float(resistor.resistance_ohm), False))
        for name, a, b, r, _ in elements:
            if not name or name in names:
                raise ValueError(f"Element names must be unique and non-empty ({name!r})")
            names.add(name)
            if a == b:
                raise ValueError(f"{name}: both ends are on node {a}")
            if not np.isfinite(r) or r <= 0:
                raise ValueError(f"{name}: resistance must be positive")
        pad_names = [pad.name for pad in pads]
        if len(set(pad_names)) != len(pad_names):
            raise ValueError("Pad names must be unique")
        heater_nodes = {node for heater, _ in heaters for node in (heater.node_a, heater.node_b)}
        if heater_nodes & set(pad_names):
            raise ValueError("A pad cannot use a heater terminal name")
        known = heater_nodes | set(pad_names)
        for name, a, b, _, heater in elements:
            for node in (a, b):
                if node not in known:
                    raise ValueError(f"{name}: node {node!r} is neither a pad nor a heater contact")
        self.channels = [pad for pad in pads if pad.kind == "Drive"]
        grounds = {pad.name for pad in pads if pad.kind == "Ground"}
        if not grounds:
            raise ValueError("Add at least one Ground pad")
        for pad in self.channels:
            pad.waveform.validate(pad.name)
            if pad.waveform.kind == "temperature" and pad.heater not in {h.name for h, _ in heaters}:
                raise ValueError(f"{pad.name}: a temperature target needs the heater it controls")
        fixed = grounds | {pad.name for pad in self.channels}

        parent: dict[str, str] = {}

        def root(node):
            parent.setdefault(node, node)
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        for _, a, b, _, _ in elements:
            parent[root(a)] = root(b)
        anchored = {root(node) for node in fixed if node in parent}
        self.floating = [name for name, a, _, _, _ in elements if root(a) not in anchored]
        for name, a, _, _, heater in elements:
            if heater and root(a) not in anchored:
                raise ValueError(f"Heater {name} is not connected to any drive or ground pad")
        self.elements = [e for e in elements if root(e[1]) in anchored]
        nodes = sorted({node for e in self.elements for node in e[1:3]} | fixed)
        self.nodes = nodes
        index = {node: i for i, node in enumerate(nodes)}
        laplacian = np.zeros((len(nodes), len(nodes)))
        for _, a, b, r, _ in self.elements:
            g = 1.0 / r
            i, j = index[a], index[b]
            laplacian[i, i] += g
            laplacian[j, j] += g
            laplacian[i, j] -= g
            laplacian[j, i] -= g
        self.channel_names = [pad.name for pad in self.channels]
        fixed_list = sorted(fixed)
        drive = np.zeros((len(fixed_list), len(self.channels)))
        for c, pad in enumerate(self.channels):
            drive[fixed_list.index(pad.name), c] = 1.0
        f_idx = [index[n] for n in fixed_list]
        u_idx = [index[n] for n in nodes if n not in fixed]
        matrix = np.zeros((len(nodes), len(self.channels)))
        matrix[f_idx] = drive
        if u_idx:
            luu = laplacian[np.ix_(u_idx, u_idx)]
            luf = laplacian[np.ix_(u_idx, f_idx)]
            try:
                matrix[u_idx] = np.linalg.solve(luu, -luf @ drive)
            except np.linalg.LinAlgError as exc:
                raise ValueError("The resistor network is singular") from exc
        self.node_index = index
        self.node_matrix = matrix
        self.laplacian = laplacian
        self.heater_names = [heater.name for heater, _ in heaters]
        self.heater_resistance = np.array([float(r) for _, r in heaters])
        self.heater_matrix = np.array(
            [matrix[index[h.node_a]] - matrix[index[h.node_b]] for h, _ in heaters]).reshape(
                len(heaters), len(self.channels))

    def node_voltages(self, u: np.ndarray) -> dict[str, float]:
        values = self.node_matrix @ np.asarray(u, dtype=float)
        return {node: float(values[i]) for node, i in self.node_index.items()}

    def heater_powers(self, u: np.ndarray) -> np.ndarray:
        return (self.heater_matrix @ np.asarray(u, dtype=float)) ** 2 / self.heater_resistance

    def element_report(self, u: np.ndarray) -> list[dict]:
        v = self.node_matrix @ np.asarray(u, dtype=float)
        report = []
        for name, a, b, r, heater in self.elements:
            current = (v[self.node_index[a]] - v[self.node_index[b]]) / r
            report.append({"name": name, "node_a": a, "node_b": b, "resistance_ohm": r,
                           "current_a": float(current), "power_w": float(current ** 2 * r), "heater": heater})
        return report

    def channel_currents(self, u: np.ndarray) -> np.ndarray:
        injected = self.laplacian @ (self.node_matrix @ np.asarray(u, dtype=float))
        return np.array([injected[self.node_index[name]] for name in self.channel_names])


# ---------------------------------------------------------------------------
# MZI arm probes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ArmProbe:
    """Two full arm centre lines in the same coordinate system as the GDS."""

    name: str
    hot_points: np.ndarray
    cold_points: np.ndarray


@dataclass(frozen=True)
class ArmTemperatureTrace:
    name: str
    times_s: np.ndarray
    hot_temperature_c: np.ndarray
    cold_temperature_c: np.ndarray

    @property
    def differential_temperature_c(self) -> np.ndarray:
        return self.hot_temperature_c - self.cold_temperature_c


def _sampling_row(grid: ThermalGrid, points: np.ndarray) -> np.ndarray:
    """Dense weights giving the bilinear mean temperature along a polyline."""

    points = np.asarray(points, dtype=float)
    xmin, xmax, ymin, ymax = grid.extent
    if (points[:, 0].min() < xmin or points[:, 0].max() > xmax or
            points[:, 1].min() < ymin or points[:, 1].max() > ymax):
        raise ValueError("An arm probe lies outside the thermal domain")
    ny, nx = grid.shape
    fx = np.clip((points[:, 0] - grid.x[0]) / grid.step, 0, nx - 1)
    fy = np.clip((points[:, 1] - grid.y[0]) / grid.step, 0, ny - 1)
    ix0, iy0 = np.floor(fx).astype(int), np.floor(fy).astype(int)
    ix1, iy1 = np.minimum(ix0 + 1, nx - 1), np.minimum(iy0 + 1, ny - 1)
    tx, ty = fx - ix0, fy - iy0
    row = np.zeros(ny * nx)
    for iy, ix, w in ((iy0, ix0, (1 - tx) * (1 - ty)), (iy0, ix1, tx * (1 - ty)),
                      (iy1, ix0, (1 - tx) * ty), (iy1, ix1, tx * ty)):
        np.add.at(row, iy * nx + ix, w / len(points))
    return row


def _bilinear(grid: _UniformGrid, points: np.ndarray, weights: np.ndarray):
    """(flat cell indices, weights) spreading each point's weight bilinearly over the grid."""
    ny, nx = grid.shape
    # Fractional cell index between centres (graded handle grids included), clipped to the grid.
    fx = np.interp(points[:, 0], grid.x, np.arange(nx, dtype=float))
    fy = np.interp(points[:, 1], grid.y, np.arange(ny, dtype=float))
    ix0, iy0 = np.floor(fx).astype(int), np.floor(fy).astype(int)
    ix1, iy1 = np.minimum(ix0 + 1, nx - 1), np.minimum(iy0 + 1, ny - 1)
    tx, ty = fx - ix0, fy - iy0
    cells = np.concatenate([iy0 * nx + ix0, iy0 * nx + ix1, iy1 * nx + ix0, iy1 * nx + ix1])
    share = np.concatenate([(1 - tx) * (1 - ty), tx * (1 - ty), (1 - tx) * ty, tx * ty])
    return cells, share * np.tile(weights, 4)


def _inside(grid: _UniformGrid, points: np.ndarray) -> np.ndarray:
    xmin, xmax, ymin, ymax = grid.extent
    return (points[:, 0] >= xmin) & (points[:, 0] <= xmax) & (points[:, 1] >= ymin) & (points[:, 1] <= ymax)


def line_integral_row(grid: ThermalGrid, points: np.ndarray, handle: HandleGrid | None = None, step: float = 1.0):
    """Sparse (1 x nodes) row giving the integral of the rise along a polyline, in K x GDS units.

    Inside the top-sheet box the sheet temperature is used; outside it, the top of the handle
    (the oxide there follows the handle on the slow time scales that reach it); outside both,
    the ambient (no rise).
    """
    import scipy.sparse as sp

    points = np.asarray(points, dtype=float)
    segments = np.diff(points, axis=0)
    lengths = np.hypot(*segments.T)
    pieces = np.maximum(1, np.ceil(lengths / step).astype(int))
    starts = np.repeat(points[:-1], pieces, axis=0)
    fraction = np.concatenate([(np.arange(n) + 0.5) / n for n in pieces])
    middles = starts + np.repeat(segments, pieces, axis=0) * fraction[:, None]
    weights = np.repeat(lengths / pieces, pieces)
    count = grid.shape[0] * grid.shape[1]
    total = count + (handle.cells if handle is not None else 0)
    top = _inside(grid, middles)
    cells, values = _bilinear(grid, middles[top], weights[top])
    if handle is not None:
        under = ~top & _inside(handle, middles)
        more_cells, more_values = _bilinear(handle, middles[under], weights[under])
        cells, values = np.concatenate([cells, count + more_cells]), np.concatenate([values, more_values])
    return sp.csr_matrix((values, (np.zeros(len(cells), dtype=int), cells)), shape=(1, total))


# ---------------------------------------------------------------------------
# Transient simulation
# ---------------------------------------------------------------------------

class SimulationCancelled(Exception):
    pass


@dataclass
class NetworkResult:
    times_s: np.ndarray
    heater_names: list[str]
    heater_temperature_c: np.ndarray     # (heaters, times), Joule-power-weighted heater mean
    heater_power_w: np.ndarray           # (heaters, times)
    channel_names: list[str]
    channel_voltage_v: np.ndarray        # (channels, times)
    frame_times_s: np.ndarray
    frames: np.ndarray                   # (frames, ny, nx) temperature in C
    ambient_c: float
    arm_traces: dict[str, ArmTemperatureTrace]
    temperature_voltages: dict[str, float]
    steady_matrix: np.ndarray | None     # K per W: heater j mean rise for 1 W in heater k
    handle_frames: np.ndarray | None = None   # (frames, ny, nx) top handle sublayer, C; None without a handle
    # Steady hot - cold arm rise of each probe per W of its own heater (probes given ``probe_heaters``).
    arm_gain_k_per_w: dict[str, float] = field(default_factory=dict)
    # Integral of the temperature rise along each waveguide route given ``routes``, K um, (times,).
    route_integrals_k_um: dict[str, np.ndarray] = field(default_factory=dict)

    @property
    def peak_temperature_c(self) -> float:
        return float(self.frames.max())

    def voltages_at(self, index: int) -> np.ndarray:
        return self.channel_voltage_v[:, index]


def network_domain(solutions: Sequence[HeaterSolution], probes: Sequence[ArmProbe], margin: float):
    boxes = [s.bounds for s in solutions]
    for probe in probes:
        points = np.vstack((probe.hot_points, probe.cold_points))
        boxes.append((points[:, 0].min(), points[:, 1].min(), points[:, 0].max(), points[:, 1].max()))
    if not boxes:
        raise ValueError("Define at least one heater")
    boxes = np.asarray(boxes, dtype=float)
    return (boxes[:, 0].min() - margin, boxes[:, 1].min() - margin,
            boxes[:, 2].max() + margin, boxes[:, 3].max() + margin)


def heater_source_matrix(grid: ThermalGrid, solutions: Sequence[HeaterSolution]):
    """Sparse (cells x heaters) matrix: 1 W of heater k spread onto the thermal grid."""

    import scipy.sparse as sp

    ny, nx = grid.shape
    rows, cols, data = [], [], []
    for k, solution in enumerate(solutions):
        r, c = np.nonzero(solution.power_fraction > 0)
        iy, ix = grid.cell_index(solution.x[c], solution.y[r])
        if iy.min() < 0 or ix.min() < 0 or iy.max() >= ny or ix.max() >= nx:
            raise ValueError(f"Heater {solution.heater.name} lies outside the thermal domain")
        rows.append(iy * nx + ix)
        cols.append(np.full(len(r), k))
        data.append(solution.power_fraction[r, c])
    if not rows:
        return sp.csc_matrix((ny * nx, 0))
    return sp.csc_matrix((np.concatenate(data), (np.concatenate(rows), np.concatenate(cols))),
                         shape=(ny * nx, len(solutions)))


def _factorize(matrix):
    """Sparse LU solve function for a symmetric thermal matrix.

    Minimum-degree ordering on A + A^T keeps the fill far below SuperLU's default COLAMD on
    these grids (about half the solve time for the top sheet, a third with the handle).
    """

    import scipy.sparse.linalg as spla

    lu = spla.splu(matrix.tocsc(), permc_spec="MMD_AT_PLUS_A", options={"SymmetricMode": True})
    return lu.solve


def simulate_network(
    grid: ThermalGrid,
    solutions: Sequence[HeaterSolution],
    circuit: CircuitNetwork,
    total_time_s: float,
    time_step_s: float,
    ambient_c: float = 20.0,
    substrate_h_w_m2k: float = 1e5,
    probes: Sequence[ArmProbe] = (),
    frame_count: int = 101,
    start_steady: bool = False,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    max_steps: int = 50_000,
    live: Callable[[float, np.ndarray], None] | None = None,
    handle: HandleGrid | None = None,
    probe_heaters: Mapping[str, str] | None = None,
    routes: Mapping[str, np.ndarray] | None = None,
    live_probes: Callable[[float, np.ndarray, Mapping[str, float]], None] | None = None,
) -> NetworkResult:
    """Implicit-Euler transient with every channel following its own waveform.

    ``live(time_s, rise_k)``, if given, is called after every step with the flat temperature
    rise above ambient; the array is reused by the next step, so copy what you keep.
    ``live_probes(time_s, arm_rise_k, arm_gain_k_per_w)`` likewise gets the probe rows (hot,
    cold per probe, rise above ambient) after every step, for live optical outputs.

    ``handle``, if given, puts the silicon handle under the top sheet (see ``thermal_system``):
    ``substrate_h`` is then the oxide between them, and the handle's slow heating feeds back.

    ``routes`` maps a name to a waveguide centre line; ``route_integrals_k_um`` then holds the
    integral of the rise along each (see ``line_integral_row``), for its thermal phase.

    ``probe_heaters`` maps a probe name to the heater on its hot arm; each such probe gets its
    steady self-gain (hot - cold rise per W of that heater) in ``arm_gain_k_per_w``, the scale
    that turns its arm temperature into an equivalent heater power for the optical model.

    ``temperature`` channels are open loop: at t = 0 their voltage is chosen so that,
    in steady state with every other channel at its t = 0 voltage, the controlled
    heater reaches its target. The voltage is then held.
    """

    import scipy.sparse as sp

    values = (total_time_s, time_step_s, ambient_c, substrate_h_w_m2k)
    if not all(np.isfinite(values)) or total_time_s <= 0 or time_step_s <= 0:
        raise ValueError("Total time and time step must be positive")
    if substrate_h_w_m2k < 0:
        raise ValueError("The substrate heat-transfer coefficient cannot be negative")
    if [s.heater.name for s in solutions] != circuit.heater_names:
        raise ValueError("Heater solutions do not match the circuit")
    steps = int(np.ceil(total_time_s / time_step_s - 1e-9))
    if steps > max_steps:
        raise ValueError(f"{steps:,} time steps exceed the limit of {max_steps:,}; increase the time step")
    dt = total_time_s / steps
    ny, nx = grid.shape
    count = ny * nx                                          # top-sheet cells; handle nodes follow
    stiffness, capacity = thermal_system(grid, substrate_h_w_m2k, handle)
    total = len(capacity)
    grounded = substrate_h_w_m2k > 0 and (handle is None or handle.mount_h > 0)
    source = heater_source_matrix(grid, solutions)          # cells x heaters
    if total > count:
        source = sp.vstack([source, sp.csc_matrix((total - count, source.shape[1]))]).tocsc()
    sensor = source.T.tocsr()                                # weights sum to 1 per heater
    channels = circuit.channels
    kinds = [pad.waveform.kind for pad in channels]
    probe_rows = []
    for probe in probes:
        probe_rows.append(_sampling_row(grid, probe.hot_points))
        probe_rows.append(_sampling_row(grid, probe.cold_points))
    probe_matrix = sp.csr_matrix(np.vstack(probe_rows)) if probe_rows else None
    if probe_matrix is not None and total > count:
        probe_matrix = sp.hstack([probe_matrix, sp.csr_matrix((probe_matrix.shape[0], total - count))]).tocsr()
    route_names = list(routes or {})
    route_matrix = sp.vstack([line_integral_row(grid, routes[name], handle) for name in route_names]).tocsr() \
        if route_names else None
    heater_index = {s.heater.name: k for k, s in enumerate(solutions)}
    gain_pairs = [(i, probe.name, heater_index[(probe_heaters or {})[probe.name]])
                  for i, probe in enumerate(probes) if (probe_heaters or {}).get(probe.name) in heater_index]
    needs_steady = start_steady or "temperature" in kinds or bool(gain_pairs)

    steady_matrix = None
    steady_solve = None
    if needs_steady:
        if not grounded:
            raise ValueError("Steady states and temperature targets need a substrate h (and, with the "
                             "handle, a mount h) above zero")
        steady_solve = _factorize(stiffness)
        responses = np.column_stack([steady_solve(source[:, k].toarray().ravel())
                                     for k in range(source.shape[1])]) if source.shape[1] else np.zeros((total, 0))
        steady_matrix = np.asarray(sensor @ responses)
    arm_gain = {}
    for i, name, k in gain_pairs:
        values = probe_matrix @ responses[:, k]
        arm_gain[name] = float(values[2 * i] - values[2 * i + 1])

    def channel_voltages(t: float, fixed: dict[int, float]) -> np.ndarray:
        u = np.array([float(pad.waveform.voltage(t)) for pad in channels])
        for c, value in fixed.items():
            u[c] = value
        return u

    temperature_voltages: dict[str, float] = {}
    fixed: dict[int, float] = {}
    targets = [c for c, kind in enumerate(kinds) if kind == "temperature"]
    if targets:
        fixed = _solve_temperature_targets(circuit, steady_matrix, channel_voltages(0.0, {}), targets, ambient_c)
        temperature_voltages = {channels[c].name: v for c, v in fixed.items()}

    edges = sorted({e for pad in channels for e in pad.waveform.edges(total_time_s)})
    edge_steps = {int(round(e / dt)) for e in edges if 0 < e < total_time_s}
    wanted = set(np.linspace(0, steps, min(max(2, frame_count), steps + 1)).round().astype(int).tolist())
    if len(edge_steps) <= frame_count:
        wanted |= {s for e in edge_steps for s in (e, min(steps, e + 1)) if 0 <= s <= steps}

    times = np.arange(steps + 1) * dt
    heater_t = np.zeros((len(solutions), steps + 1))
    heater_p = np.zeros_like(heater_t)
    channel_v = np.zeros((len(channels), steps + 1))
    probe_values = np.zeros((len(probe_rows), steps + 1))
    route_values = np.zeros((len(route_names), steps + 1))

    u0 = channel_voltages(0.0, fixed)
    p0 = circuit.heater_powers(u0)
    rise = steady_solve(source @ p0) if start_steady else np.zeros(total)
    system = _factorize(stiffness + sp.diags(capacity / dt))

    frames, frame_times, handle_frames = [], [], []

    def record(n, u, p):
        heater_t[:, n] = sensor @ rise + ambient_c
        heater_p[:, n] = p
        channel_v[:, n] = u
        if probe_matrix is not None:
            probe_values[:, n] = probe_matrix @ rise + ambient_c
        if route_matrix is not None:
            route_values[:, n] = route_matrix @ rise
        if n in wanted:
            frames.append((rise[:count].reshape(grid.shape) + ambient_c).astype(np.float32))
            frame_times.append(n * dt)
            if handle is not None:
                top = rise[count:count + handle.shape[0] * handle.shape[1]]
                handle_frames.append((top.reshape(handle.shape) + ambient_c).astype(np.float32))

    record(0, u0, p0)
    if live is not None:
        live(0.0, rise[:count])
    if live_probes is not None and probe_matrix is not None:
        live_probes(0.0, probe_values[:, 0] - ambient_c, arm_gain)
    for n in range(1, steps + 1):
        if cancelled is not None and cancelled():
            raise SimulationCancelled()
        u = channel_voltages((n - 0.5) * dt, fixed)
        p = circuit.heater_powers(u)
        rise = system(capacity / dt * rise + source @ p)
        record(n, u, p)
        if live is not None:
            live(n * dt, rise[:count])
        if live_probes is not None and probe_matrix is not None:
            live_probes(n * dt, probe_values[:, n] - ambient_c, arm_gain)
        if progress is not None and (n == steps or n % max(1, steps // 200) == 0):
            progress(n, steps)

    traces = {}
    for i, probe in enumerate(probes):
        traces[probe.name] = ArmTemperatureTrace(probe.name, times, probe_values[2 * i], probe_values[2 * i + 1])
    return NetworkResult(times, list(circuit.heater_names), heater_t, heater_p, list(circuit.channel_names),
                         channel_v, np.asarray(frame_times), np.asarray(frames), ambient_c, traces,
                         temperature_voltages, steady_matrix,
                         np.asarray(handle_frames) if handle is not None else None, arm_gain,
                         {name: route_values[i] for i, name in enumerate(route_names)})


def _solve_temperature_targets(circuit: CircuitNetwork, steady: np.ndarray, u: np.ndarray,
                               targets: Sequence[int], ambient_c: float) -> dict[int, float]:
    from scipy.optimize import least_squares

    heater_index = {name: k for k, name in enumerate(circuit.heater_names)}
    controlled = [heater_index[circuit.channels[c].heater] for c in targets]
    if len(set(controlled)) != len(controlled):
        raise ValueError("Two temperature channels control the same heater")
    wanted = np.array([circuit.channels[c].waveform.value - ambient_c for c in targets])
    u = np.array(u, dtype=float)
    u[list(targets)] = 0.0
    baseline = steady[controlled] @ circuit.heater_powers(u)
    for c, need, base in zip(targets, wanted, baseline):
        if need < base - 1e-9:
            raise ValueError(f"{circuit.channels[c].name}: target {need + ambient_c:.4g} C is below the "
                             f"{base + ambient_c:.4g} C its heater already reaches from the other channels")
    # Start from the decoupled estimate: own-heater response only.
    gain = np.array([steady[k, k] for k in controlled])
    power = np.maximum(wanted - baseline, 0) / gain
    heater_v = np.sqrt(power * circuit.heater_resistance[controlled])
    coupling = circuit.heater_matrix[np.ix_(controlled, list(targets))]
    try:
        guess = np.abs(np.linalg.lstsq(coupling, heater_v, rcond=None)[0])
    except np.linalg.LinAlgError:
        guess = np.ones(len(targets))

    def residual(values):
        trial = u.copy()
        trial[list(targets)] = values
        return steady[controlled] @ circuit.heater_powers(trial) - wanted

    solution = least_squares(residual, guess, bounds=(0, np.inf), xtol=1e-12, ftol=1e-12)
    error = np.abs(residual(solution.x))
    if np.any(error > 1e-3 + 1e-6 * np.abs(wanted)):
        worst = int(np.argmax(error))
        raise ValueError(f"{circuit.channels[targets[worst]].name}: cannot reach its temperature target "
                         "(check that the channel drives that heater)")
    return {c: float(v) for c, v in zip(targets, solution.x)}
