"""Numerical core for the standalone 2D GDS electro-thermal simulator.

The model is deliberately a 2D sheet approximation.  GDS polygons are
rasterised onto a regular grid.  Electrical conductivity and film thickness
produce sheet conductance, while thermal conductivity, density and heat
capacity produce lateral thermal conductance and areal heat capacity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping

import numpy as np

LayerKey = tuple[int, int]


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
        values = (
            self.electrical_conductivity,
            self.thermal_conductivity,
            self.density,
            self.heat_capacity,
            self.thickness_um,
        )
        if not all(np.isfinite(values)):
            raise ValueError(f"{self.name}: material properties must be finite")
        if self.electrical_conductivity < 0 or self.thermal_conductivity <= 0:
            raise ValueError(f"{self.name}: conductivities must be non-negative/positive")
        if self.density <= 0 or self.heat_capacity <= 0 or self.thickness_um <= 0:
            raise ValueError(f"{self.name}: density, heat capacity and thickness must be positive")


MATERIAL_PRESETS: dict[str, Material] = {
    "Silicon": Material("Silicon", 1e-4, 130.0, 2329.0, 700.0, 0.22),
    "Silicon dioxide": Material("Silicon dioxide", 1e-14, 1.4, 2200.0, 703.0, 2.0),
    "Aluminum": Material("Aluminum", 3.5e7, 237.0, 2700.0, 897.0, 1.0),
    "Gold": Material("Gold", 4.1e7, 317.0, 19300.0, 129.0, 0.5),
    "Titanium nitride": Material("Titanium nitride", 2.0e6, 20.0, 5400.0, 545.0, 0.1),
    "Air": Material("Air", 1e-15, 0.026, 1.225, 1005.0, 10.0),
}


@dataclass(frozen=True)
class LayerGeometry:
    key: LayerKey
    polygons: tuple[np.ndarray, ...]


@dataclass(frozen=True)
class LayoutGeometry:
    path: Path
    cell_name: str
    unit_m: float
    layers: tuple[LayerGeometry, ...]

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        polygons = [polygon for layer in self.layers for polygon in layer.polygons]
        if not polygons:
            raise ValueError("The selected cell has no polygons")
        return (
            min(float(p[:, 0].min()) for p in polygons),
            min(float(p[:, 1].min()) for p in polygons),
            max(float(p[:, 0].max()) for p in polygons),
            max(float(p[:, 1].max()) for p in polygons),
        )

    def layer(self, key: LayerKey) -> LayerGeometry:
        return next(layer for layer in self.layers if layer.key == key)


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
    layers = tuple(
        LayerGeometry(key, tuple(polygons)) for key, polygons in sorted(grouped.items())
    )
    if not layers:
        raise ValueError(f"Cell {cell.name!r} contains no polygonal geometry")
    return LayoutGeometry(path, cell.name, float(library.unit), layers), names


@dataclass
class GridModel:
    x: np.ndarray
    y: np.ndarray
    dx_m: float
    dy_m: float
    material_name: np.ndarray
    sigma: np.ndarray
    thermal_k: np.ndarray
    density: np.ndarray
    heat_capacity: np.ndarray
    thickness_m: np.ndarray
    polygon_masks: dict[tuple[LayerKey, int], np.ndarray]
    polygon_points: dict[tuple[LayerKey, int], np.ndarray]

    @property
    def shape(self) -> tuple[int, int]:
        return self.sigma.shape

    @property
    def extent(self) -> tuple[float, float, float, float]:
        return (
            float(self.x[0] - self.dx_m / self.coordinate_unit_m / 2),
            float(self.x[-1] + self.dx_m / self.coordinate_unit_m / 2),
            float(self.y[0] - self.dy_m / self.coordinate_unit_m / 2),
            float(self.y[-1] + self.dy_m / self.coordinate_unit_m / 2),
        )

    @property
    def coordinate_unit_m(self) -> float:
        return self.dx_m / float(self.x[1] - self.x[0]) if len(self.x) > 1 else self.dy_m

    def polygon_at(self, x: float, y: float, conductive_only: bool = True) -> tuple[LayerKey, int] | None:
        ix = int(np.argmin(abs(self.x - x)))
        iy = int(np.argmin(abs(self.y - y)))
        candidates = []
        for key, mask in self.polygon_masks.items():
            if mask[iy, ix] and (not conductive_only or self.sigma[iy, ix] > 0):
                points = self.polygon_points[key]
                area = abs(np.dot(points[:, 0], np.roll(points[:, 1], 1)) -
                           np.dot(points[:, 1], np.roll(points[:, 0], 1))) / 2
                candidates.append((area, key))
        return min(candidates)[1] if candidates else None

    def contact_mask(self, x: float, y: float, diameter_um: float,
                     conductivity_floor: float = 1e-12) -> np.ndarray:
        """Circular electrical contact centred at a clicked GDS coordinate."""

        if not np.isfinite(diameter_um) or diameter_um <= 0:
            raise ValueError("Pad contact diameter must be positive")
        unit = self.coordinate_unit_m
        xx, yy = np.meshgrid(self.x, self.y)
        radius_m = diameter_um * 0.5e-6
        contact = ((xx - x) * unit) ** 2 + ((yy - y) * unit) ** 2 <= radius_m ** 2
        contact &= self.sigma > conductivity_floor
        if not contact.any():
            raise ValueError("The contact area contains no conductive grid cells; use a finer grid or larger contact")
        return contact


def _points_in_polygon(x: np.ndarray, y: np.ndarray, polygon: np.ndarray) -> np.ndarray:
    """Vectorised even-odd test for arrays of points."""

    inside = np.zeros(np.broadcast(x, y).shape, dtype=bool)
    px, py = polygon[:, 0], polygon[:, 1]
    x, y = np.broadcast_arrays(x, y)
    j = len(polygon) - 1
    for i in range(len(polygon)):
        crosses = (py[i] > y) != (py[j] > y)
        x_cross = (px[j] - px[i]) * (y - py[i]) / (py[j] - py[i] + 1e-300) + px[i]
        inside ^= crosses & (x < x_cross)
        j = i
    return inside


def build_grid(
    layout: LayoutGeometry,
    assignments: Mapping[LayerKey, Material | None],
    grid_um: float,
    background: Material | None = None,
    margin_um: float = 0.0,
    max_cells: int = 250_000,
) -> GridModel:
    """Rasterise enabled GDS layers and material properties onto a regular grid."""

    if not np.isfinite(grid_um) or grid_um <= 0:
        raise ValueError("Grid size must be positive")
    if margin_um < 0:
        raise ValueError("Grid margin cannot be negative")
    enabled = {key: material for key, material in assignments.items() if material is not None}
    if not enabled:
        raise ValueError("Enable at least one GDS layer")
    for material in enabled.values():
        material.validate()
    if background is not None:
        background.validate()

    # Convert the requested micrometre resolution into the GDS user coordinate.
    step = grid_um * 1e-6 / layout.unit_m
    margin = margin_um * 1e-6 / layout.unit_m
    x0, y0, x1, y1 = layout.bounds
    x0, y0, x1, y1 = x0 - margin, y0 - margin, x1 + margin, y1 + margin
    nx = max(2, int(np.ceil((x1 - x0) / step)))
    ny = max(2, int(np.ceil((y1 - y0) / step)))
    if nx * ny > max_cells:
        suggested = grid_um * np.sqrt(nx * ny / max_cells)
        raise ValueError(f"Grid has {nx * ny:,} cells; use a grid size of at least {suggested:.3g} um")
    x = x0 + (np.arange(nx) + 0.5) * (x1 - x0) / nx
    y = y0 + (np.arange(ny) + 0.5) * (y1 - y0) / ny
    xx, yy = np.meshgrid(x, y)

    base = background or MATERIAL_PRESETS["Silicon dioxide"]
    material_name = np.full((ny, nx), base.name, dtype=object)
    sigma = np.full((ny, nx), base.electrical_conductivity, dtype=float)
    thermal_k = np.full((ny, nx), base.thermal_conductivity, dtype=float)
    density = np.full((ny, nx), base.density, dtype=float)
    heat_capacity = np.full((ny, nx), base.heat_capacity, dtype=float)
    thickness_m = np.full((ny, nx), base.thickness_um * 1e-6, dtype=float)
    polygon_masks: dict[tuple[LayerKey, int], np.ndarray] = {}
    polygon_points: dict[tuple[LayerKey, int], np.ndarray] = {}

    # Later/higher layers overwrite earlier ones in overlapping pixels.
    for layer in layout.layers:
        material = enabled.get(layer.key)
        for index, polygon in enumerate(layer.polygons):
            px0, py0 = polygon.min(axis=0)
            px1, py1 = polygon.max(axis=0)
            bounds = (xx >= px0) & (xx <= px1) & (yy >= py0) & (yy <= py1)
            mask = np.zeros((ny, nx), dtype=bool)
            if np.any(bounds):
                mask[bounds] = _points_in_polygon(xx[bounds], yy[bounds], polygon)
            key = (layer.key, index)
            polygon_masks[key] = mask
            polygon_points[key] = polygon
            if material is None or not np.any(mask):
                continue
            material_name[mask] = material.name
            sigma[mask] = material.electrical_conductivity
            thermal_k[mask] = material.thermal_conductivity
            density[mask] = material.density
            heat_capacity[mask] = material.heat_capacity
            thickness_m[mask] = material.thickness_um * 1e-6

    return GridModel(
        x=x,
        y=y,
        dx_m=(x1 - x0) * layout.unit_m / nx,
        dy_m=(y1 - y0) * layout.unit_m / ny,
        material_name=material_name,
        sigma=sigma,
        thermal_k=thermal_k,
        density=density,
        heat_capacity=heat_capacity,
        thickness_m=thickness_m,
        polygon_masks=polygon_masks,
        polygon_points=polygon_points,
    )


def _harmonic(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.divide(2 * a * b, a + b, out=np.zeros_like(a), where=(a + b) > 0)


def _reachable(mask: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """Four-connected flood fill, implemented without another dependency."""

    from collections import deque

    reached = np.zeros_like(mask, dtype=bool)
    queue = deque(map(tuple, np.argwhere(mask & seeds)))
    for point in queue:
        reached[point] = True
    ny, nx = mask.shape
    while queue:
        i, j = queue.popleft()
        for ii, jj in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)):
            if 0 <= ii < ny and 0 <= jj < nx and mask[ii, jj] and not reached[ii, jj]:
                reached[ii, jj] = True
                queue.append((ii, jj))
    return reached


@dataclass
class ElectricalResult:
    potential_v: np.ndarray
    power_w: np.ndarray
    current_a: float
    resistance_ohm: float
    voltage_v: float
    circuit: "LumpedCircuitResult | None" = None

    @property
    def total_power_w(self) -> float:
        return float(self.power_w.sum())


@dataclass(frozen=True)
class CircuitResistor:
    """One resistor between two named circuit terminals."""

    name: str
    node_a: str
    node_b: str
    resistance_ohm: float


@dataclass
class LumpedCircuitResult:
    node_voltages_v: dict[str, float]
    currents_a: dict[str, float]
    powers_w: dict[str, float]
    source_current_a: float
    equivalent_resistance_ohm: float
    source_node: str
    ground_node: str
    voltage_v: float


def solve_lumped_circuit(
    resistors: Iterable[CircuitResistor],
    source_node: str,
    ground_node: str,
    voltage_v: float,
) -> LumpedCircuitResult:
    """Solve an arbitrary resistor network using modified nodal analysis."""

    resistors = tuple(
        CircuitResistor(
            resistor.name.strip(), resistor.node_a.strip(), resistor.node_b.strip(), resistor.resistance_ohm)
        for resistor in resistors
    )
    source_node, ground_node = source_node.strip(), ground_node.strip()
    if not source_node or not ground_node or source_node == ground_node:
        raise ValueError("Source and ground must be two different named terminals")
    if not np.isfinite(voltage_v) or voltage_v == 0:
        raise ValueError("Pulse voltage must be finite and non-zero")
    if not resistors:
        raise ValueError("The lumped circuit has no resistors")
    names = [resistor.name for resistor in resistors]
    if any(not name for name in names) or len(names) != len(set(names)):
        raise ValueError("Every resistor needs a unique non-empty name")
    for resistor in resistors:
        if not resistor.node_a.strip() or not resistor.node_b.strip():
            raise ValueError(f"{resistor.name}: both terminals need a node name")
        if resistor.node_a == resistor.node_b:
            raise ValueError(f"{resistor.name}: terminals cannot use the same node")
        if not np.isfinite(resistor.resistance_ohm) or resistor.resistance_ohm <= 0:
            raise ValueError(f"{resistor.name}: resistance must be positive")

    adjacency: dict[str, set[str]] = {}
    for resistor in resistors:
        adjacency.setdefault(resistor.node_a, set()).add(resistor.node_b)
        adjacency.setdefault(resistor.node_b, set()).add(resistor.node_a)
    if source_node not in adjacency or ground_node not in adjacency:
        raise ValueError("Source and ground terminals must both occur in the resistor network")
    connected = {source_node}
    pending = [source_node]
    while pending:
        node = pending.pop()
        for neighbour in adjacency[node] - connected:
            connected.add(neighbour)
            pending.append(neighbour)
    if ground_node not in connected:
        raise ValueError("No resistor path joins the source and ground terminals")
    unused = set(adjacency) - connected
    if unused:
        raise ValueError(f"Terminal {sorted(unused)[0]!r} is in a disconnected circuit section")

    fixed = {source_node: float(voltage_v), ground_node: 0.0}
    unknown = sorted(connected - set(fixed))
    index = {node: number for number, node in enumerate(unknown)}
    matrix = np.zeros((len(unknown), len(unknown)))
    rhs = np.zeros(len(unknown))
    for resistor in resistors:
        conductance = 1.0 / resistor.resistance_ohm
        for node, other in ((resistor.node_a, resistor.node_b), (resistor.node_b, resistor.node_a)):
            if node not in index:
                continue
            row = index[node]
            matrix[row, row] += conductance
            if other in index:
                matrix[row, index[other]] -= conductance
            else:
                rhs[row] += conductance * fixed[other]
    voltages = dict(fixed)
    if unknown:
        try:
            solution = np.linalg.solve(matrix, rhs)
        except np.linalg.LinAlgError as exc:
            raise ValueError("The resistor network is singular; check its terminal connections") from exc
        voltages.update({node: float(solution[index[node]]) for node in unknown})

    currents = {}
    powers = {}
    source_current = 0.0
    for resistor in resistors:
        current = (voltages[resistor.node_a] - voltages[resistor.node_b]) / resistor.resistance_ohm
        currents[resistor.name] = float(current)
        powers[resistor.name] = float(current * current * resistor.resistance_ohm)
        if resistor.node_a == source_node:
            source_current += current
        if resistor.node_b == source_node:
            source_current -= current
    source_current = abs(float(source_current))
    equivalent = abs(voltage_v) / source_current if source_current > 0 else float("inf")
    return LumpedCircuitResult(
        voltages, currents, powers, source_current, equivalent,
        source_node, ground_node, float(voltage_v),
    )


def build_heater_grid(
    rectangle: tuple[float, float, float, float],
    coordinate_unit_m: float,
    heater_material: Material,
    background: Material,
    grid_um: float,
    margin_um: float,
    include_points: Iterable[np.ndarray] = (),
    max_cells: int = 250_000,
) -> tuple[GridModel, np.ndarray]:
    """Build a cropped thermal mesh containing one axis-aligned heater rectangle."""

    x0, y0, x1, y1 = map(float, rectangle)
    if not all(np.isfinite((x0, y0, x1, y1))) or x1 <= x0 or y1 <= y0:
        raise ValueError("Heater rectangle must have positive width and height")
    if not np.isfinite(coordinate_unit_m) or coordinate_unit_m <= 0:
        raise ValueError("GDS coordinate unit must be positive")
    key = (-1, 0)
    polygon = np.asarray(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), dtype=float)
    layers = [LayerGeometry(key, (polygon,))]
    included = [np.asarray(points, dtype=float) for points in include_points]
    if included:
        for points in included:
            if points.ndim != 2 or points.shape[1] != 2 or not np.all(np.isfinite(points)):
                raise ValueError("Included domain points must be finite x/y arrays")
        all_points = np.vstack((polygon, *included))
        bx0, by0 = all_points.min(axis=0)
        bx1, by1 = all_points.max(axis=0)
        boundary = np.asarray(((bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)))
        layers.append(LayerGeometry((-2, 0), (boundary,)))
    layout = LayoutGeometry(Path("<rectangular heater>"), "HEATER", coordinate_unit_m, tuple(layers))
    grid = build_grid(
        layout, {key: heater_material}, grid_um, background,
        margin_um=margin_um, max_cells=max_cells,
    )
    mask = grid.polygon_masks[(key, 0)]
    if not mask.any():
        raise ValueError("The heater is smaller than the grid; use a finer grid")
    return grid, mask


def electrical_from_lumped(
    grid: GridModel,
    heater_mask: np.ndarray,
    circuit: LumpedCircuitResult,
    heater_name: str,
) -> ElectricalResult:
    """Deposit one lumped resistor's Joule power uniformly in its 2D footprint."""

    mask = np.asarray(heater_mask, dtype=bool)
    if mask.shape != grid.shape or not mask.any():
        raise ValueError("Heater mask must contain cells on the thermal grid")
    if heater_name not in circuit.powers_w:
        raise ValueError(f"The circuit has no heater resistor named {heater_name!r}")
    power = np.zeros(grid.shape)
    power[mask] = circuit.powers_w[heater_name] / int(mask.sum())
    potential = np.full(grid.shape, np.nan)
    return ElectricalResult(
        potential, power, circuit.source_current_a, circuit.equivalent_resistance_ohm,
        circuit.voltage_v, circuit,
    )


def solve_electrical(
    grid: GridModel,
    source_mask: np.ndarray,
    ground_mask: np.ndarray,
    voltage_v: float,
    conductivity_floor: float = 1e-12,
) -> ElectricalResult:
    """Solve ``div(sigma * thickness * grad(V)) = 0`` and cell Joule power."""

    import scipy.sparse as sp
    import scipy.sparse.linalg as spla

    if not np.isfinite(voltage_v) or voltage_v == 0:
        raise ValueError("Pulse voltage must be finite and non-zero")
    source = np.asarray(source_mask, dtype=bool)
    ground = np.asarray(ground_mask, dtype=bool)
    if source.shape != grid.shape or ground.shape != grid.shape:
        raise ValueError("Pad masks must match the simulation grid")
    if np.any(source & ground):
        raise ValueError("Driven and ground pads overlap")
    sheet = grid.sigma * grid.thickness_m
    conductive = sheet > conductivity_floor * grid.thickness_m
    source &= conductive
    ground &= conductive
    if not source.any() or not ground.any():
        raise ValueError("Both selected pads must cover electrically conductive material")
    from_source = _reachable(conductive, source)
    if not np.any(from_source & ground):
        raise ValueError("No conductive path joins the selected pads")
    active = from_source
    fixed = source | ground
    unknown = active & ~fixed
    index = np.full(grid.shape, -1, dtype=int)
    index[unknown] = np.arange(unknown.sum())
    rows: list[int] = []
    cols: list[int] = []
    data: list[float] = []
    rhs = np.zeros(int(unknown.sum()))
    diagonal = np.zeros(int(unknown.sum()))

    gx = _harmonic(sheet[:, :-1], sheet[:, 1:]) * grid.dy_m / grid.dx_m
    gy = _harmonic(sheet[:-1, :], sheet[1:, :]) * grid.dx_m / grid.dy_m

    def add_faces(a: tuple[np.ndarray, np.ndarray], b: tuple[np.ndarray, np.ndarray], conductance: np.ndarray) -> None:
        ai, aj = a
        bi, bj = b
        valid = active[ai, aj] & active[bi, bj] & (conductance > 0)
        for i1, j1, i2, j2, g in zip(ai[valid], aj[valid], bi[valid], bj[valid], conductance[valid]):
            u1, u2 = index[i1, j1], index[i2, j2]
            if u1 >= 0:
                diagonal[u1] += g
                if u2 >= 0:
                    rows.append(u1)
                    cols.append(u2)
                    data.append(-g)
                elif source[i2, j2]:
                    rhs[u1] += g * voltage_v
            if u2 >= 0:
                diagonal[u2] += g
                if u1 >= 0:
                    rows.append(u2)
                    cols.append(u1)
                    data.append(-g)
                elif source[i1, j1]:
                    rhs[u2] += g * voltage_v

    iy, ix = np.indices(grid.shape)
    add_faces((iy[:, :-1], ix[:, :-1]), (iy[:, 1:], ix[:, 1:]), gx)
    add_faces((iy[:-1, :], ix[:-1, :]), (iy[1:, :], ix[1:, :]), gy)
    rows.extend(range(len(diagonal)))
    cols.extend(range(len(diagonal)))
    data.extend(diagonal)
    matrix = sp.csr_matrix((data, (rows, cols)), shape=(len(diagonal), len(diagonal)))
    potential = np.full(grid.shape, np.nan)
    potential[ground] = 0.0
    potential[source] = voltage_v
    if unknown.any():
        potential[unknown] = spla.spsolve(matrix, rhs)

    power = np.zeros(grid.shape)
    current = 0.0

    def dissipate(a, b, conductance):
        nonlocal current
        ai, aj = a
        bi, bj = b
        valid = active[ai, aj] & active[bi, bj] & (conductance > 0)
        va, vb, g = potential[ai[valid], aj[valid]], potential[bi[valid], bj[valid]], conductance[valid]
        loss = g * (va - vb) ** 2
        np.add.at(power, (ai[valid], aj[valid]), loss / 2)
        np.add.at(power, (bi[valid], bj[valid]), loss / 2)
        source_a, source_b = source[ai[valid], aj[valid]], source[bi[valid], bj[valid]]
        current += float(np.sum(g[source_a] * (va[source_a] - vb[source_a])))
        current += float(np.sum(g[source_b] * (vb[source_b] - va[source_b])))

    dissipate((iy[:, :-1], ix[:, :-1]), (iy[:, 1:], ix[:, 1:]), gx)
    dissipate((iy[:-1, :], ix[:-1, :]), (iy[1:, :], ix[1:, :]), gy)
    current = abs(current)
    resistance = abs(voltage_v) / current if current > 0 else float("inf")
    return ElectricalResult(potential, power, current, resistance, voltage_v)


@dataclass
class SimulationResult:
    times_s: np.ndarray
    temperature_c: np.ndarray
    max_temperature_c: np.ndarray
    electrical: ElectricalResult
    pulse_duration_s: float
    ambient_c: float
    arm_traces: dict[str, "ArmTemperatureTrace"] = field(default_factory=dict)

    @property
    def peak_temperature_c(self) -> float:
        return float(self.max_temperature_c.max())


@dataclass(frozen=True)
class ArmProbe:
    """Two full arm centre lines in the same coordinate system as the GDS."""

    name: str
    hot_points: np.ndarray
    cold_points: np.ndarray

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("An arm probe needs a name")
        for label, points in (("hot", self.hot_points), ("cold", self.cold_points)):
            points = np.asarray(points)
            if points.ndim != 2 or points.shape[1] != 2 or len(points) < 2:
                raise ValueError(f"{self.name}: {label} arm needs at least two x/y points")
            if not np.all(np.isfinite(points)):
                raise ValueError(f"{self.name}: {label} arm points must be finite")


@dataclass(frozen=True)
class ArmTemperatureTrace:
    name: str
    times_s: np.ndarray
    hot_temperature_c: np.ndarray
    cold_temperature_c: np.ndarray

    @property
    def differential_temperature_c(self) -> np.ndarray:
        return self.hot_temperature_c - self.cold_temperature_c


def _sample_temperature_at_points(grid: GridModel, frames: np.ndarray, points: np.ndarray) -> np.ndarray:
    """Bilinearly sample every temperature frame and average over one arm."""

    points = np.asarray(points, dtype=float)
    xmin, xmax, ymin, ymax = grid.extent
    if (np.any(points[:, 0] < xmin) or np.any(points[:, 0] > xmax) or
            np.any(points[:, 1] < ymin) or np.any(points[:, 1] > ymax)):
        raise ValueError("An arm probe lies outside the thermal domain; increase the margin")
    fx = (points[:, 0] - grid.x[0]) / (grid.x[1] - grid.x[0])
    fy = (points[:, 1] - grid.y[0]) / (grid.y[1] - grid.y[0])
    fx = np.clip(fx, 0, len(grid.x) - 1)
    fy = np.clip(fy, 0, len(grid.y) - 1)
    ix0 = np.floor(fx).astype(int)
    iy0 = np.floor(fy).astype(int)
    ix1 = np.minimum(ix0 + 1, len(grid.x) - 1)
    iy1 = np.minimum(iy0 + 1, len(grid.y) - 1)
    tx, ty = fx - ix0, fy - iy0
    values = (
        frames[:, iy0, ix0] * ((1 - tx) * (1 - ty))[None, :] +
        frames[:, iy0, ix1] * (tx * (1 - ty))[None, :] +
        frames[:, iy1, ix0] * ((1 - tx) * ty)[None, :] +
        frames[:, iy1, ix1] * (tx * ty)[None, :]
    )
    return values.mean(axis=1)


def calculate_arm_traces(
    grid: GridModel,
    result: SimulationResult,
    probes: Iterable[ArmProbe],
) -> dict[str, ArmTemperatureTrace]:
    """Return full-arm mean temperatures and hot-minus-cold traces."""

    traces = {}
    for probe in probes:
        probe.validate()
        if probe.name in traces:
            raise ValueError(f"Duplicate arm probe name {probe.name!r}")
        hot = _sample_temperature_at_points(grid, result.temperature_c, probe.hot_points)
        cold = _sample_temperature_at_points(grid, result.temperature_c, probe.cold_points)
        traces[probe.name] = ArmTemperatureTrace(probe.name, result.times_s, hot, cold)
    return traces


def simulate_pulse(
    grid: GridModel,
    electrical: ElectricalResult,
    pulse_duration_s: float,
    total_time_s: float,
    time_step_s: float,
    ambient_c: float = 20.0,
    substrate_h_w_m2k: float = 1e5,
    sample_count: int = 151,
    progress=None,
) -> SimulationResult:
    """Implicit-Euler transient thermal solve for a rectangular voltage pulse."""

    import scipy.sparse as sp
    import scipy.sparse.linalg as spla

    values = (pulse_duration_s, total_time_s, time_step_s, ambient_c, substrate_h_w_m2k)
    if not all(np.isfinite(values)):
        raise ValueError("Thermal simulation settings must be finite")
    if pulse_duration_s < 0 or total_time_s <= 0 or time_step_s <= 0:
        raise ValueError("Pulse duration cannot be negative; total time and time step must be positive")
    if pulse_duration_s > total_time_s:
        raise ValueError("Pulse duration cannot exceed total simulation time")
    if substrate_h_w_m2k < 0:
        raise ValueError("Substrate heat-transfer coefficient cannot be negative")
    # Avoid an extra step when two decimal inputs convert to a ratio such as
    # 30.000000000000004 in binary floating point.
    steps = int(np.ceil(total_time_s / time_step_s - 1e-12))
    if steps > 20_000:
        raise ValueError("Simulation exceeds 20,000 time steps; increase the time step")
    dt = total_time_s / steps
    ny, nx = grid.shape
    count = nx * ny
    area = grid.dx_m * grid.dy_m
    heat_capacity = grid.density * grid.heat_capacity * grid.thickness_m * area
    thermal_sheet = grid.thermal_k * grid.thickness_m
    gx = _harmonic(thermal_sheet[:, :-1], thermal_sheet[:, 1:]) * grid.dy_m / grid.dx_m
    gy = _harmonic(thermal_sheet[:-1, :], thermal_sheet[1:, :]) * grid.dx_m / grid.dy_m
    index = np.arange(count).reshape(grid.shape)
    rows: list[np.ndarray] = []
    cols: list[np.ndarray] = []
    data: list[np.ndarray] = []
    diagonal = heat_capacity.ravel() / dt + substrate_h_w_m2k * area

    def faces(a, b, conductance):
        ia, ib, g = index[a].ravel(), index[b].ravel(), conductance.ravel()
        rows.extend((ia, ib))
        cols.extend((ib, ia))
        data.extend((-g, -g))
        np.add.at(diagonal, ia, g)
        np.add.at(diagonal, ib, g)

    faces((slice(None), slice(None, -1)), (slice(None), slice(1, None)), gx)
    faces((slice(None, -1), slice(None)), (slice(1, None), slice(None)), gy)
    rows.append(index.ravel())
    cols.append(index.ravel())
    data.append(diagonal)
    matrix = sp.csc_matrix((np.concatenate(data), (np.concatenate(rows), np.concatenate(cols))),
                           shape=(count, count))
    solver = spla.factorized(matrix)
    relative = np.zeros(count)
    capacity_term = heat_capacity.ravel() / dt
    leak_ambient = substrate_h_w_m2k * area * 0.0  # relative temperature has ambient = 0
    wanted = np.linspace(0, steps, min(sample_count, steps + 1)).round().astype(int)
    # Always retain the pulse edge, even when a long run is down-sampled for the UI.
    last_on = min(steps, max(0, int(np.floor(pulse_duration_s / dt + 0.5 + 1e-12))))
    wanted = np.unique(np.concatenate((wanted, (last_on, min(steps, last_on + 1)))))
    frames = [np.full(grid.shape, ambient_c, dtype=np.float32)]
    times = [0.0]
    maxima = [ambient_c]
    wanted_set = set(map(int, wanted[1:]))
    for step in range(1, steps + 1):
        midpoint = (step - 0.5) * dt
        applied = electrical.power_w.ravel() if midpoint <= pulse_duration_s else 0.0
        relative = solver(capacity_term * relative + leak_ambient + applied)
        if step in wanted_set:
            field = (relative.reshape(grid.shape) + ambient_c).astype(np.float32)
            frames.append(field)
            times.append(step * dt)
            maxima.append(float(field.max()))
        if progress is not None and (step == steps or step % max(1, steps // 100) == 0):
            progress(step, steps)
    return SimulationResult(
        np.asarray(times), np.asarray(frames), np.asarray(maxima), electrical,
        pulse_duration_s, ambient_c,
    )
