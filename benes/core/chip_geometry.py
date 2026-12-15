"""Physical layout of the Benes MZIs, heaters and isolation trenches, with a 2D heat-spreading model.

Coordinates are in micrometres and come from ``SiSW_Polito_final_Flipped.gds``: heaters are layer 11/0,
routing 12/0, waveguides 1/0 and isolation trenches 203/0. The mzi numbering was traced from the heaters to the
pads used by GDS_heater (``Benes.json``), and the S-name to mzi mapping matches ``benes_voltage_config.json``.

Every MZI is identical and balanced: 2x2 MMI, two arms 64 um apart centre to centre, 2x2 MMI. The heater (150 x 3 um)
sits on the upper ("hot") arm; the lower arm is the "cold" arm. A 130 x 20 um trench runs between the two arms of
each MZI, and another one between neighbouring MZIs of the same stage. There are no trenches between stages.

``thermal_crosstalk`` solves the steady-state in-plane heat equation with a substrate leak,
``div(k grad T) - T / L**2 = -q``, on a regular grid. ``k`` is 1 outside the trenches and ``trench_conductance``
inside them. The phase a victim MZI picks up is proportional to the mean temperature of its hot arm minus that of
its cold arm, so the model's crosstalk coefficient is that difference for the aggressor's heat, divided by the
same difference for the victim's own heater at equal power. This is the same definition as the measured kappa
(victim-equivalent mW per aggressor mW). Arm bends are drawn as circular arcs; the GDS uses Euler-type bends that
run up to ~0.6 um closer to the corner, which is far below the thermal grid and identical for both arms.

Against the aggressor-toggle kappa measured up to 2026-11-16, this model does not explain the data: any decay length
of 50 um or more predicts kappa of -0.05 to -0.4 when the aggressor sits below the victim (its heat reaches
the victim's cold arm first), while the measured same-stage kappa is about -0.01 regardless of side. The fit is best
for L <= 30 um, where lateral heat at the neighbour's arms is negligible.
"""

from dataclasses import dataclass
from functools import cached_property

import numpy as np

HEATER_LENGTH_UM = 150.0
HEATER_WIDTH_UM = 3.0
ARM_HALF_SEPARATION_UM = 32.0     # each arm's straight section is 32 um from the MMI axis
MMI_OFFSET_UM = 122.75            # MMI centre to MZI centre along x
MMI_HALF_LENGTH_UM = 31.75        # half of the 63.5 um MMI including its tapers
MMI_PORT_OFFSET_UM = 1.0          # access waveguides at +-1 um from the MMI axis
BEND_RADIUS_UM = 8.0
ARM_VERTICAL_UM = 15.0            # straight vertical run between the two bends on each side

# (S-name, GDS device, heater centre x, heater centre y = hot-arm y). Sx.1 is the topmost MZI of each stage.
_LAYOUT = (
    ("S1.1", "mzi1", -2344.51, 1517.4), ("S1.2", "mzi2", -2344.51, 1367.4), ("S1.3", "mzi3", -2344.51, 1217.4),
    ("S2.1", "mzi4", -1784.51, 1442.4), ("S2.2", "mzi5", -1784.51, 1217.4),
    ("S3.1", "mzi6", -1404.51, 1517.4), ("S3.2", "mzi7", -1404.51, 1292.4),
    ("S4.1", "mzi8", -1024.51, 1442.4), ("S4.2", "mzi9", -1024.51, 1217.4),
    ("S5.1", "mzi10", -464.51, 1517.4), ("S5.2", "mzi11", -464.51, 1367.4), ("S5.3", "mzi12", -464.51, 1217.4),
)

# Isolation trenches (layer 203/0) as (xmin, ymin, xmax, ymax).
TRENCHES = (
    (-2409.51, 1473.4, -2279.51, 1493.4), (-2409.51, 1406.25, -2279.51, 1426.25),
    (-2409.51, 1323.4, -2279.51, 1343.4), (-2409.51, 1253.43, -2279.51, 1273.43),
    (-2409.51, 1173.4, -2279.51, 1193.4),
    (-1849.51, 1398.4, -1719.51, 1418.4), (-1849.51, 1309.21, -1719.51, 1329.21),
    (-1849.51, 1173.4, -1719.51, 1193.4),
    (-1469.51, 1473.4, -1339.51, 1493.4), (-1469.51, 1349.46, -1339.51, 1369.46),
    (-1469.51, 1248.4, -1339.51, 1268.4),
    (-1089.51, 1398.4, -959.51, 1418.4), (-1089.51, 1309.53, -959.51, 1329.53),
    (-1089.51, 1173.4, -959.51, 1193.4),
    (-529.51, 1473.4, -399.51, 1493.4), (-529.51, 1323.4, -399.51, 1343.4),
    (-529.51, 1173.4, -399.51, 1193.4), (-526.96, 1406.25, -396.96, 1426.25),
    (-526.96, 1253.43, -396.96, 1273.43),
)


@dataclass(frozen=True)
class Mzi:
    name: str          # network name, e.g. "S1.1"
    device: str        # GDS / heater-circuit name, e.g. "mzi1"
    x: float           # heater and MZI centre
    hot_y: float       # heated arm (and heater) centre line

    @property
    def stage(self) -> int:
        return int(self.name[1])

    @property
    def axis_y(self) -> float:
        """MMI axis, half way between the arms."""
        return self.hot_y - ARM_HALF_SEPARATION_UM

    @property
    def cold_y(self) -> float:
        return self.hot_y - 2 * ARM_HALF_SEPARATION_UM

    @property
    def heater(self) -> tuple[float, float, float, float]:
        half_l, half_w = HEATER_LENGTH_UM / 2, HEATER_WIDTH_UM / 2
        return (self.x - half_l, self.hot_y - half_w, self.x + half_l, self.hot_y + half_w)

    @property
    def mmi_x(self) -> tuple[float, float]:
        return (self.x - MMI_OFFSET_UM, self.x + MMI_OFFSET_UM)

    def arm_path(self, arm: str, step_um: float = 0.5) -> np.ndarray:
        """Centre line of one arm from the input MMI port to the output MMI port, as (N, 2) points."""
        if arm not in ("hot", "cold"):
            raise ValueError("arm must be 'hot' or 'cold'")
        sign = 1.0 if arm == "hot" else -1.0
        start = self.x - MMI_OFFSET_UM + MMI_HALF_LENGTH_UM
        r = BEND_RADIUS_UM
        # Left half in local coordinates (x from the MMI port, y from the MMI axis, upward for the hot arm).
        segments = []
        segments.append(_arc((0.0, MMI_PORT_OFFSET_UM + r), r, -90, 0, step_um))
        y_vertical = MMI_PORT_OFFSET_UM + r
        segments.append(_line((r, y_vertical), (r, y_vertical + ARM_VERTICAL_UM), step_um))
        segments.append(_arc((2 * r, y_vertical + ARM_VERTICAL_UM), r, 180, 90, step_um))
        half_span = self.x - start
        segments.append(_line((2 * r, ARM_HALF_SEPARATION_UM), (half_span, ARM_HALF_SEPARATION_UM), step_um))
        left = np.vstack(segments)
        right = left[::-1].copy()
        right[:, 0] = 2 * half_span - right[:, 0]
        local = np.vstack([left, right[1:]])
        return np.column_stack([start + local[:, 0], self.axis_y + sign * local[:, 1]])

    def gds_arm_path(self, arm: str, step_um: float = 0.5) -> np.ndarray:
        """Return an arm centre line in the coordinate system of ``BenesLayout.gds``.

        The analytical Benes geometry uses the orientation convenient for the network model.
        The shipped GDS is rotated by 180 degrees: ``(-x, y)`` maps to ``(x, -y)``.
        This also puts the unheated arm 64 um above the heater in the GDS view.
        """
        return -self.arm_path(arm, step_um)


def _arc(centre, radius, start_deg, stop_deg, step_um):
    count = max(2, int(np.ceil(abs(np.radians(stop_deg - start_deg)) * radius / step_um)) + 1)
    angles = np.radians(np.linspace(start_deg, stop_deg, count))
    return np.column_stack([centre[0] + radius * np.cos(angles), centre[1] + radius * np.sin(angles)])


def _line(start, stop, step_um):
    count = max(2, int(np.ceil(np.hypot(stop[0] - start[0], stop[1] - start[1]) / step_um)) + 1)
    t = np.linspace(0.0, 1.0, count)[:, None]
    return np.asarray(start) + t * (np.asarray(stop) - np.asarray(start))


MZIS = tuple(Mzi(*row) for row in _LAYOUT)
BY_NAME = {m.name: m for m in MZIS} | {m.device: m for m in MZIS}


def mzi(name: str) -> Mzi:
    """Look up an MZI by network name ("S2.1") or GDS device name ("mzi4")."""
    return BY_NAME[name]


def _segment_crosses_rect(p, q, rect) -> bool:
    """Liang-Barsky clip of segment p-q against an axis-aligned rectangle."""
    x0, y0, x1, y1 = rect
    dx, dy = q[0] - p[0], q[1] - p[1]
    lo, hi = 0.0, 1.0
    for denom, num in ((-dx, p[0] - x0), (dx, x1 - p[0]), (-dy, p[1] - y0), (dy, y1 - p[1])):
        if denom == 0:
            if num < 0:
                return False
            continue
        t = num / denom
        if denom < 0:
            lo = max(lo, t)
        else:
            hi = min(hi, t)
        if lo > hi:
            return False
    return True


def trenches_between(p, q) -> int:
    """Number of isolation trenches the straight segment p-q passes through."""
    return sum(_segment_crosses_rect(p, q, rect) for rect in TRENCHES)


def pair_geometry(victim: str, aggressor: str) -> dict:
    """Distances (um) and trench counts from the aggressor heater centre to the victim's two arm mid-points."""
    v, a = mzi(victim), mzi(aggressor)
    source = (a.x, a.hot_y)
    hot, cold = (v.x, v.hot_y), (v.x, v.cold_y)
    return {
        "victim": v.name, "aggressor": a.name, "stage_distance": abs(v.stage - a.stage),
        "dx_um": v.x - a.x, "dy_um": v.hot_y - a.hot_y,
        "to_hot_um": float(np.hypot(hot[0] - source[0], hot[1] - source[1])),
        "to_cold_um": float(np.hypot(cold[0] - source[0], cold[1] - source[1])),
        "trenches_to_hot": trenches_between(source, hot), "trenches_to_cold": trenches_between(source, cold),
    }


@dataclass
class ThermalResult:
    names: tuple[str, ...]
    # delta[i, j]: mean(hot arm) - mean(cold arm) of MZI i for unit heat in heater j (arbitrary units).
    delta: np.ndarray
    common: np.ndarray            # mean of the two arms, same indexing
    decay_length_um: float
    trench_conductance: float
    grid_um: float

    @cached_property
    def kappa(self) -> np.ndarray:
        """kappa[i, j] = delta[i, j] / delta[i, i]: victim-equivalent power per unit aggressor power."""
        return self.delta / np.diag(self.delta)[:, None]

    def kappa_of(self, victim: str, aggressor: str) -> float:
        return float(self.kappa[self.names.index(mzi(victim).name), self.names.index(mzi(aggressor).name)])


def thermal_crosstalk(decay_length_um: float = 50.0, trench_conductance: float = 0.02,
                      grid_um: float = 4.0, margin_um: float | None = None) -> ThermalResult:
    """Solve the 2D heat-spreading model once per heater and return the arm-temperature differences.

    ``decay_length_um`` is the in-plane spreading length set by the leak to the substrate, and ``trench_conductance``
    is the trench's in-plane conductivity relative to the cladding (0 = perfect cut). The domain edge is held at
    the substrate temperature.
    """
    import scipy.sparse as sp
    import scipy.sparse.linalg as spla

    margin = 4 * decay_length_um if margin_um is None else margin_um
    margin = max(margin, 3 * grid_um)
    xs = [m.x for m in MZIS]
    ys = [m.hot_y for m in MZIS] + [m.cold_y for m in MZIS]
    x0 = min(xs) - MMI_OFFSET_UM - MMI_HALF_LENGTH_UM - margin
    x1 = max(xs) + MMI_OFFSET_UM + MMI_HALF_LENGTH_UM + margin
    y0, y1 = min(ys) - margin, max(ys) + margin
    nx, ny = int(np.ceil((x1 - x0) / grid_um)), int(np.ceil((y1 - y0) / grid_um))
    cx = x0 + (np.arange(nx) + 0.5) * grid_um
    cy = y0 + (np.arange(ny) + 0.5) * grid_um

    conductivity = np.ones((ny, nx))
    for tx0, ty0, tx1, ty1 in TRENCHES:
        conductivity[np.ix_((cy >= ty0) & (cy <= ty1), (cx >= tx0) & (cx <= tx1))] = trench_conductance

    index = np.arange(nx * ny).reshape(ny, nx)
    rows, cols, vals = [], [], []
    diagonal = np.full((ny, nx), (grid_um / decay_length_um) ** 2)

    def couple(a_idx, b_idx, k_face):
        rows.extend([a_idx, b_idx]), cols.extend([b_idx, a_idx]), vals.extend([-k_face, -k_face])

    # Harmonic-mean face conductances; boundary faces lead to a T = 0 ghost cell.
    kx = 2 * conductivity[:, 1:] * conductivity[:, :-1] / (conductivity[:, 1:] + conductivity[:, :-1])
    ky = 2 * conductivity[1:, :] * conductivity[:-1, :] / (conductivity[1:, :] + conductivity[:-1, :])
    couple(index[:, 1:].ravel(), index[:, :-1].ravel(), kx.ravel())
    couple(index[1:, :].ravel(), index[:-1, :].ravel(), ky.ravel())
    diagonal[:, 1:] += kx
    diagonal[:, :-1] += kx
    diagonal[1:, :] += ky
    diagonal[:-1, :] += ky
    diagonal[:, 0] += conductivity[:, 0]
    diagonal[:, -1] += conductivity[:, -1]
    diagonal[0, :] += conductivity[0, :]
    diagonal[-1, :] += conductivity[-1, :]
    rows.append(index.ravel()), cols.append(index.ravel()), vals.append(diagonal.ravel())
    matrix = sp.csc_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
                           shape=(nx * ny, nx * ny))
    solver = spla.splu(matrix)

    sources = np.zeros((nx * ny, len(MZIS)))
    for j, m in enumerate(MZIS):
        hx0, hy0, hx1, hy1 = m.heater
        # Overlap-weighted cells so a 3 um heater on a coarser grid still carries unit power.
        wx = np.clip(np.minimum(cx + grid_um / 2, hx1) - np.maximum(cx - grid_um / 2, hx0), 0, None)
        wy = np.clip(np.minimum(cy + grid_um / 2, hy1) - np.maximum(cy - grid_um / 2, hy0), 0, None)
        weight = np.outer(wy, wx)
        sources[:, j] = (weight / weight.sum()).ravel()
    fields = solver.solve(sources)

    def sample(points):
        fx = np.clip((points[:, 0] - x0) / grid_um - 0.5, 0, nx - 1.000001)
        fy = np.clip((points[:, 1] - y0) / grid_um - 0.5, 0, ny - 1.000001)
        ix, iy = fx.astype(int), fy.astype(int)
        tx, ty = fx - ix, fy - iy
        corners = ((iy, ix, (1 - tx) * (1 - ty)), (iy, ix + 1, tx * (1 - ty)),
                   (iy + 1, ix, (1 - tx) * ty), (iy + 1, ix + 1, tx * ty))
        return sum(w[:, None] * fields[index[r, c]] for r, c, w in corners).mean(axis=0)

    hot = np.array([sample(m.arm_path("hot")) for m in MZIS])
    cold = np.array([sample(m.arm_path("cold")) for m in MZIS])
    return ThermalResult(tuple(m.name for m in MZIS), hot - cold, (hot + cold) / 2,
                         decay_length_um, trench_conductance, grid_um)
