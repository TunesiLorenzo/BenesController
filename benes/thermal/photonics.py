"""The Beneš optical circuit traced from the waveguide layer of the GDS, with path phases.

``extract_circuit`` turns the waveguide polygons into a graph: strips (four square corners: two end
caps joined by two sides) are chained end to end into routes; the 2x2 MMIs (two ports on each end)
join routes; waveguide crossings pass straight through. Each route keeps its centre line, so its
phase is

    theta = 2 pi n_eff(lambda) L / lambda + beta * integral of the temperature rise along it,

and light that leaks out of an MZI into the wrong port travels a different route to the output,
where it interferes with the main beam. Each MZI is its two MMIs plus its two arms: the arm
difference is the calibrated phase (phase0 + pi x / x_pi), the arm mean adds the common phase.
The first MMI of every MZI may be off 50:50 to give its extinction ratio (see ``optics``).
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Mapping, Sequence

import numpy as np

from benes.core.network import BenesNetwork

WAVEGUIDE_LAYER = (1, 0)
PORT_TOLERANCE_UM = 0.05       # abutting ends closer than this are joined
CORNER_DEG = 45.0              # a turn sharper than this is a square corner, not a bend
PORT_WIDTH_UM = (0.3, 0.8)     # a device port face is a single-mode waveguide wide
WAVELENGTH_NM = 1550.0
N_EFF = 2.36                   # 480 x 220 nm silicon wire, TE, 1550 nm
N_GROUP = 4.2
DN_DT = 1.8e-4                 # silicon thermo-optic coefficient, 1/K


@dataclass
class Route:
    """A waveguide between two terminals; ``points`` runs from ``ends[0]`` to ``ends[1]``."""

    name: str
    points: np.ndarray
    ends: tuple[tuple, tuple]

    @property
    def length_um(self) -> float:
        return float(np.sum(np.hypot(*np.diff(self.points, axis=0).T)))


@dataclass
class Mmi:
    centre: tuple[float, float]
    ports: dict[tuple[int, int], np.ndarray]     # (side 0 = low x / 1 = high x, slot 0 = low y / 1 = high y)


@dataclass
class OpticalCircuit:
    routes: list[Route]
    mmis: list[Mmi]
    # Per switch: (input MMI, output MMI, hot arm route, cold arm route).
    switches: dict[str, tuple[int, int, int, int]]
    inputs: dict[int, int]       # 0-based input row -> route index that starts at the open end
    outputs: dict[int, int]      # 0-based output row -> route index that ends at the open end
    order: list[int]             # MMIs in propagation order
    input_side: dict[int, int]   # MMI -> side light enters from
    notes: list[str] = field(default_factory=list)

    @property
    def phase_routes(self) -> list[int]:
        """Routes whose temperature matters: MMI-to-MMI links and the input and output feeders."""
        feeders = set(self.inputs.values()) | set(self.outputs.values())
        return [i for i in self.link_routes
                if i in feeders or all(end[0] == "mmi" for end in self.routes[i].ends)]

    def route_points(self) -> dict[str, np.ndarray]:
        return {self.routes[i].name: self.routes[i].points for i in self.phase_routes}

    @property
    def link_routes(self) -> list[int]:
        """Every route except the MZI arms (those take their phase from the calibration)."""
        arms = {i for _, _, hot, cold in self.switches.values() for i in (hot, cold)}
        return [i for i in range(len(self.routes)) if i not in arms]

    def static_phase(self, wavelength_nm=WAVELENGTH_NM, n_eff=N_EFF, n_group=N_GROUP) -> np.ndarray:
        """2 pi n_eff L / lambda per route, with n_eff following the group index away from 1550 nm."""
        lam = wavelength_nm * 1e-9
        n = n_eff - (n_group - n_eff) * (wavelength_nm - WAVELENGTH_NM) / WAVELENGTH_NM
        return np.array([2 * math.pi * n * r.length_um * 1e-6 / lam for r in self.routes])

    def fields(self, switch_phase: Mapping[str, np.ndarray], route_phase: np.ndarray,
               arm_common: Mapping[str, np.ndarray], leaks: Mapping[str, float] | None = None,
               loss_db_per_mzi: float = 0.0) -> np.ndarray:
        """Complex transfer (T, outputs, inputs) from each input grating to each output grating.

        ``switch_phase`` is each MZI's arm difference (T,), ``arm_common`` its arm mean phase (T,);
        ``route_phase`` (routes, T) is the phase of every other route.
        """
        leaks = leaks or {}
        route_phase = np.atleast_2d(route_phase)
        samples = route_phase.shape[1]
        transmission = np.exp(1j * route_phase)
        for name, (_, _, hot, cold) in self.switches.items():
            phi = np.broadcast_to(np.asarray(switch_phase[name], dtype=float), (samples,))
            common = np.broadcast_to(np.asarray(arm_common.get(name, 0.0), dtype=float), (samples,))
            transmission[hot] = np.exp(1j * (common + phi / 2))
            transmission[cold] = np.exp(1j * (common - phi / 2))
        amplitude_loss = 10 ** (-loss_db_per_mzi / 20)
        first = {mmi_in: name for name, (mmi_in, _, _, _) in self.switches.items()}
        attached = defaultdict(dict)        # MMI -> {(side, slot): (route, end)}
        for index, route in enumerate(self.routes):
            for end_number, end in enumerate(route.ends):
                if end[0] == "mmi":
                    attached[end[1]][(end[2], end[3])] = (index, end_number)
        transfer = np.zeros((samples, len(self.outputs), len(self.inputs)), dtype=complex)
        rows_out = sorted(self.outputs)
        for column, source in enumerate(sorted(self.inputs)):
            # Field arriving at the far end of each route that has been reached.
            arrived: dict[int, np.ndarray] = {self.inputs[source]: transmission[self.inputs[source]]}
            for m in self.order:
                side = self.input_side[m]
                fields = []
                for slot in (0, 1):
                    link = attached[m].get((side, slot))
                    fields.append(arrived.get(link[0], 0.0) if link is not None else 0.0)
                if not any(isinstance(f, np.ndarray) for f in fields):
                    continue
                split = 0.5
                if m in first:
                    leak = leaks.get(first[m], 0.0)
                    split = 0.5 + math.sqrt(leak * (1 - leak))
                t, c = math.sqrt(1 - split), math.sqrt(split)
                out = (t * fields[0] + 1j * c * fields[1], 1j * c * fields[0] + t * fields[1])
                if m in first:
                    out = tuple(o * amplitude_loss for o in out)
                for slot in (0, 1):
                    link = attached[m].get((1 - side, slot))
                    if link is not None:
                        arrived[link[0]] = out[slot] * transmission[link[0]]
            for row_number, row in enumerate(rows_out):
                route = self.outputs[row]
                if route in arrived:
                    transfer[:, row_number, column] = arrived[route]
        return transfer

    def propagate(self, switch_phase: Mapping[str, np.ndarray], route_phase: np.ndarray,
                  arm_common: Mapping[str, np.ndarray], input_power: Mapping[int, float],
                  leaks: Mapping[str, float] | None = None, loss_db_per_mzi: float = 0.0) -> np.ndarray:
        """Output power per port (rows, T), linear in the inputs' unit; inputs add incoherently."""
        for source in input_power:
            if source not in self.inputs:
                raise ValueError(f"Input {source + 1} does not exist")
        transfer = self.fields(switch_phase, route_phase, arm_common, leaks, loss_db_per_mzi)
        columns = sorted(self.inputs)
        power = np.zeros((transfer.shape[1], transfer.shape[0]))
        for source, value in input_power.items():
            if value:
                power += value * np.abs(transfer[:, :, columns.index(source)].T) ** 2
        return power


# ------------------------------------------------------------------ geometry
def _clean(polygon) -> np.ndarray:
    p = np.asarray(polygon, dtype=float)
    keep = np.hypot(*np.diff(np.vstack([p, p[:1]]), axis=0).T) > 1e-6
    return p[keep]


def _turns(p: np.ndarray) -> np.ndarray:
    """Turning angle (degrees) at each vertex, positive to the left."""
    edges = np.diff(np.vstack([p, p[:1]]), axis=0)
    angle = np.arctan2(edges[:, 1], edges[:, 0])
    return np.degrees(np.angle(np.exp(1j * (angle - np.roll(angle, 1)))))


def _corners(p: np.ndarray) -> np.ndarray:
    return np.flatnonzero(np.abs(_turns(p)) > CORNER_DEG)


def _walk(p: np.ndarray, start: int, stop: int) -> np.ndarray:
    """Outline vertices from index ``start`` to ``stop`` (inclusive), going forward."""
    n = len(p)
    return p[[(start + k) % n for k in range((stop - start) % n + 1)]]


def _arc_length(points):
    return np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(points, axis=0).T))])


def _resample(points, count):
    s = _arc_length(points)
    t = np.linspace(0, s[-1], count)
    return np.column_stack([np.interp(t, s, points[:, 0]), np.interp(t, s, points[:, 1])])


def _strip(p: np.ndarray, corners: np.ndarray) -> np.ndarray | None:
    """Centre line of a strip with two square caps, from one cap midpoint to the other."""
    n = len(p)
    c = list(corners)
    outline = lambda a, b: float(_arc_length(_walk(p, a, b))[-1])
    pairing = min(((c[0], c[1], c[2], c[3]), (c[1], c[2], c[3], c[0])),
                  key=lambda q: outline(q[0], q[1]) + outline(q[2], q[3]))
    a0, a1, b0, b1 = pairing                  # caps a0..a1 and b0..b1; sides a1..b0 and b1..a0
    side_one = _walk(p, a1, b0)
    side_two = _walk(p, b1, a0)[::-1]
    length = max(_arc_length(side_one)[-1], _arc_length(side_two)[-1])
    count = max(2, int(math.ceil(length / 0.5)) + 1)
    return 0.5 * (_resample(side_one, count) + _resample(side_two, count))


def _device_ports(p: np.ndarray, corners: np.ndarray) -> list[np.ndarray]:
    """Port faces of an MMI or crossing: single-mode-wide edges between two square corners."""
    n = len(p)
    turns = _turns(p)
    x, y = p[:, 0], p[:, 1]
    orientation = np.sign(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))   # +1 counter-clockwise
    convex = {int(i) for i in corners if np.sign(turns[i]) == orientation}
    ports = []
    for i in sorted(convex):
        j = (i + 1) % n
        if j in convex and PORT_WIDTH_UM[0] <= float(np.hypot(*(p[j] - p[i]))) <= PORT_WIDTH_UM[1]:
            ports.append((p[i] + p[j]) / 2)
    return ports


def extract_circuit(polygons: Sequence[np.ndarray], mzis, network: BenesNetwork | None = None) -> OpticalCircuit:
    """Trace the waveguide layer into routes, MMIs and MZIs.

    ``mzis`` are the chip MZIs (``benes.core.chip_geometry.MZIS``): their GDS arm paths name the
    MMI pairs. The input and output rows are matched to ``network`` by checking that every cross
    and bar setting routes as the network says.
    """
    from scipy.spatial import cKDTree

    network = network or BenesNetwork()
    strips: list[np.ndarray] = []
    mmis: list[Mmi] = []
    skipped = 0
    for polygon in polygons:
        p = _clean(polygon)
        corners = _corners(p)
        if len(corners) == 4:
            line = _strip(p, corners)
            if line is not None:
                strips.append(line)
            continue
        ports = _device_ports(p, corners)
        if len(ports) != 4:
            skipped += 1
            continue
        centre = np.mean(ports, axis=0)
        left = [m for m in ports if m[0] < centre[0] - 1.0]
        right = [m for m in ports if m[0] > centre[0] + 1.0]
        span = np.ptp(np.array(ports)[:, 0])
        if len(left) == 2 and len(right) == 2 and span > 2 * np.ptp(np.array(ports)[:, 1]):
            found = {}                         # a 2x2 MMI: two ports on each end
            for side, faces in ((0, left), (1, right)):
                for slot, mid in enumerate(sorted(faces, key=lambda m: m[1])):
                    found[(side, slot)] = mid
            mmis.append(Mmi(tuple(centre), found))
        else:
            # A crossing: each port passes straight through to the one opposite it.
            rest = list(range(4))
            while rest:
                a = rest.pop(0)
                b = min(rest, key=lambda k: float(np.dot(ports[a] - centre, ports[k] - centre)))
                rest.remove(b)
                strips.append(np.array([ports[a], ports[b]]))

    # Join every strip end to whatever touches it.
    ends = [(k, e) for k in range(len(strips)) for e in (0, 1)]
    end_points = np.array([strips[k][0] if e == 0 else strips[k][-1] for k, e in ends])
    tree = cKDTree(end_points)
    mmi_ports = [(m, key, point) for m, mmi in enumerate(mmis) for key, point in mmi.ports.items()]
    neighbour: dict[tuple[int, int], tuple] = {}
    for i, (k, e) in enumerate(ends):
        close = [j for j in tree.query_ball_point(end_points[i], PORT_TOLERANCE_UM) if ends[j][0] != k]
        if close:
            neighbour[(k, e)] = ("strip",) + ends[close[0]]
    if mmi_ports:
        port_tree = cKDTree(np.array([point for _, _, point in mmi_ports]))
        for i, (k, e) in enumerate(ends):
            if (k, e) in neighbour:
                continue
            distance, j = port_tree.query(end_points[i])
            if distance < PORT_TOLERANCE_UM:
                m, (side, slot), _ = mmi_ports[j]
                neighbour[(k, e)] = ("mmi", m, side, slot)

    # Chain strips into routes between terminals (MMI ports or open ends).
    used = set()
    routes: list[Route] = []
    opens = 0

    def terminal(k, e):
        nonlocal opens
        found = neighbour.get((k, e))
        if found is None:
            opens += 1
            return ("open", opens - 1)
        return found

    for k in range(len(strips)):
        if k in used:
            continue
        # Walk back to a terminal first, then forward collecting strips.
        start, end = k, 0
        seen = {k}
        while True:
            link = neighbour.get((start, end))
            if link is None or link[0] != "strip" or link[1] in seen:
                break
            start, end = link[1], 1 - link[2]
            seen.add(start)
        pieces, current, entry = [], start, end
        while True:
            used.add(current)
            line = strips[current] if entry == 0 else strips[current][::-1]
            pieces.append(line)
            exit_end = 1 - entry
            link = neighbour.get((current, exit_end))
            if link is None or link[0] != "strip" or link[1] in used:
                last = (current, exit_end)
                break
            current, entry = link[1], link[2]
        points = np.vstack([pieces[0]] + [piece[1:] for piece in pieces[1:]])
        routes.append(Route(f"route{len(routes)}", points, (terminal(start, end), terminal(*last))))

    notes = [f"{len(strips)} strips, {len(mmis)} MMIs, {len(routes)} routes"]
    if skipped:
        notes.append(f"{skipped} waveguide polygon(s) of unknown shape ignored")

    # MZIs: the two MMIs either side of each MZI centre, and the two routes between them.
    switches = {}
    centres = np.array([mmi.centre for mmi in mmis])
    for mzi in mzis:
        hot, cold = mzi.gds_arm_path("hot"), mzi.gds_arm_path("cold")
        axis = 0.5 * (hot.mean(axis=0) + cold.mean(axis=0))
        near = np.argsort(np.hypot(*(centres - axis).T))[:2]
        between = [i for i, r in enumerate(routes)
                   if {r.ends[0][:2], r.ends[1][:2]} == {("mmi", int(near[0])), ("mmi", int(near[1]))}]
        if len(between) != 2:
            raise ValueError(f"{mzi.name}: found {len(between)} arm routes between its MMIs")
        distance = lambda route, path: float(np.mean(np.min(np.hypot(
            route.points[:, None, 0] - path[None, :, 0], route.points[:, None, 1] - path[None, :, 1]), axis=1)))
        hot_route = min(between, key=lambda i: distance(routes[i], hot))
        cold_route = between[1 - between.index(hot_route)]
        switches[mzi.name] = [int(near[0]), int(near[1]), hot_route, cold_route]

    # Propagation direction: from the open ends that reach a stage-1 MZI.
    attached = defaultdict(dict)
    for index, route in enumerate(routes):
        for end_number, end in enumerate(route.ends):
            if end[0] == "mmi":
                attached[end[1]][(end[2], end[3])] = (index, end_number)
    stage_one = [name for name in switches if name.startswith("S1.")]
    first_mmis = {m for name in stage_one for m in switches[name][:2]}
    input_routes = [i for i, r in enumerate(routes)
                    if any(e[0] == "open" for e in r.ends) and any(e[0] == "mmi" and e[1] in first_mmis for e in r.ends)]
    input_side: dict[int, int] = {}
    queue = deque()
    for i in input_routes:
        mmi_end = next(e for e in routes[i].ends if e[0] == "mmi")
        if mmi_end[1] not in input_side:
            input_side[mmi_end[1]] = mmi_end[2]
            queue.append(mmi_end[1])
    while queue:
        m = queue.popleft()
        for slot in (0, 1):
            link = attached[m].get((1 - input_side[m], slot))
            if link is None:
                continue
            far = routes[link[0]].ends[1 - link[1]]
            if far[0] == "mmi" and far[1] not in input_side:
                input_side[far[1]] = far[2]
                queue.append(far[1])
    # Topological order: an MMI after every MMI that feeds its input side.
    feeds = defaultdict(set)
    for m, side in input_side.items():
        for slot in (0, 1):
            link = attached[m].get((side, slot))
            if link is None:
                continue
            far = routes[link[0]].ends[1 - link[1]]
            if far[0] == "mmi" and far[1] in input_side:
                feeds[m].add(far[1])
    order, done = [], set()
    pending = set(input_side)
    while pending:
        ready = sorted(m for m in pending if feeds[m] <= done)
        if not ready:
            raise ValueError("The waveguide graph has a loop between MMIs")
        order += ready
        done |= set(ready)
        pending -= set(ready)
    for name, (a, b, hot, cold) in switches.items():
        if a not in input_side or b not in input_side:
            raise ValueError(f"{name}: no light reaches it from the inputs")
        if input_side[b] == 1 - input_side[a] and order.index(b) < order.index(a):
            a, b = b, a
        if order.index(a) > order.index(b):
            a, b = b, a
        switches[name] = (a, b, hot, cold)

    # Inputs and outputs: the open ends at stage 1 and stage 5, numbered as the network rows.
    last_stage = max(int(name[1]) for name in switches)
    last_mmis = {switches[name][1] for name in switches if int(name[1]) == last_stage}
    output_routes = [i for i, r in enumerate(routes)
                     if any(e[0] == "open" for e in r.ends) and any(e[0] == "mmi" and e[1] in last_mmis for e in r.ends)]
    circuit = OpticalCircuit(routes, mmis, switches, {}, {}, order, input_side, notes)
    _number_ports(circuit, input_routes, output_routes, network)
    return circuit


def _number_ports(circuit: OpticalCircuit, input_routes, output_routes, network: BenesNetwork):
    """Name the open ends In1…In6 and Out1…Out6 so that cross and bar route as ``network``."""

    def row_of(route_index, stage_names, mmi_pick):
        route = circuit.routes[route_index]
        end = next(e for e in route.ends if e[0] == "mmi")
        for name in stage_names:
            if circuit.switches[name][mmi_pick] == end[1]:
                return name, end[3]
        raise ValueError("An open end does not reach its stage")

    first = sorted(n for n in circuit.switches if n.startswith("S1."))
    last_stage = max(int(n[1]) for n in circuit.switches)
    last = sorted(n for n in circuit.switches if n.startswith(f"S{last_stage}."))
    pair_rows = lambda stage: {f"S{stage + 1}.{i + 1}": pair for i, pair in enumerate(network.pairs[stage])}
    first_rows, last_rows = pair_rows(0), pair_rows(last_stage - 1)
    rng = np.random.default_rng(0)
    states = [dict.fromkeys(network.switches, True), dict.fromkeys(network.switches, False)]
    states += [dict(zip(network.switches, rng.random(len(network.switches)) < 0.5)) for _ in range(6)]
    for flip_in in (False, True):
        for flip_out in (False, True):
            inputs, outputs = {}, {}
            for i in input_routes:
                name, slot = row_of(i, first, 0)
                inputs[first_rows[name][slot ^ flip_in]] = i
            for i in output_routes:
                name, slot = row_of(i, last, 1)
                outputs[last_rows[name][slot ^ flip_out]] = i
            if len(inputs) != network.size or len(outputs) != network.size:
                raise ValueError(f"Found {len(inputs)} inputs and {len(outputs)} outputs, expected {network.size}")
            circuit.inputs, circuit.outputs = dict(sorted(inputs.items())), dict(sorted(outputs.items()))
            if all(_routes_like(circuit, network, state) for state in states):
                return
    raise ValueError("The traced waveguides do not route like the Beneš network")


def _routes_like(circuit: OpticalCircuit, network: BenesNetwork, state) -> bool:
    phases = {name: 0.0 if crossed else math.pi for name, crossed in state.items()}
    zero = np.zeros((len(circuit.routes), 1))
    mapping = network.mapping(state)
    for source in range(network.size):
        out = circuit.propagate(phases, zero, {}, {source: 1.0})[:, 0]
        if int(np.argmax(out)) != mapping[source] or abs(out.max() - 1.0) > 1e-9:
            return False
    return True


def thermal_beta_rad_per_k_um(wavelength_nm=WAVELENGTH_NM, dn_dt=DN_DT) -> float:
    """Physical thermo-optic phase per K per um of waveguide."""
    return 2 * math.pi / (wavelength_nm * 1e-9) * dn_dt * 1e-6


# --------------------------------------------------------------- path optics
class PathOptics:
    """Port powers of the traced circuit from the arm temperatures and the route temperature integrals.

    The thermal phase scale comes from the calibration: an MZI's arm difference is
    pi x / x_pi = B (T_hot - T_cold) with B = pi / (gain x_pi) rad/K of arm mean temperature, so a
    route picks up beta = B / L_arm rad per K um of its temperature integral (the median over the
    MZIs), on the same temperature scale as the simulation. The arm mean adds B (T_hot + T_cold) / 2.
    The input and output feeders are integrated too, although they are common to every beam
    meeting at a port and so do not change what reaches it.
    """

    def __init__(self, circuit: OpticalCircuit, models: Mapping, gains_k_per_w: Mapping[str, float],
                 arm_length_um: Mapping[str, float], wavelength_nm: float = WAVELENGTH_NM, n_eff: float = N_EFF,
                 n_group: float = N_GROUP):
        from benes.thermal.optics import MziPhase

        self.circuit = circuit
        self.models = {name: models.get(name, MziPhase()) for name in circuit.switches}
        self.arm_scale = {}
        betas = []
        for name, model in self.models.items():
            gain = gains_k_per_w.get(name)
            if gain and gain > 0:
                self.arm_scale[name] = math.pi / (gain * 1e-3 * model.x_pi_mw)
                if arm_length_um.get(name):
                    betas.append(self.arm_scale[name] / arm_length_um[name])
        self.beta_physical = thermal_beta_rad_per_k_um(wavelength_nm)
        self.beta = float(np.median(betas)) if betas else self.beta_physical
        self.routes = circuit.phase_routes
        self.route_names = [circuit.routes[i].name for i in self.routes]
        self.set_wavelength(wavelength_nm, n_eff, n_group)

    def set_wavelength(self, wavelength_nm: float, n_eff: float | None = None, n_group: float | None = None):
        self.wavelength_nm = float(wavelength_nm)
        self.n_eff = self.n_eff if n_eff is None else float(n_eff)
        self.n_group = self.n_group if n_group is None else float(n_group)
        self.static = self.circuit.static_phase(self.wavelength_nm, self.n_eff, self.n_group)

    def route_points(self) -> dict[str, np.ndarray]:
        return self.circuit.route_points()

    def outputs_dbm(self, names: Sequence[str], phase: np.ndarray, hot_rise: np.ndarray, cold_rise: np.ndarray,
                    route_integrals: Mapping[str, np.ndarray], input_dbm: Mapping[int, float],
                    loss_db_per_mzi: float = 0.0) -> np.ndarray:
        """dBm per port (ports, T); ``phase``, ``hot_rise``, ``cold_rise`` are (switches, T) in ``names`` order."""
        from benes.thermal.optics import dbm_to_mw, mw_to_dbm

        samples = np.atleast_2d(phase).shape[1]
        route_phase = np.zeros((len(self.circuit.routes), samples))
        route_phase += self.static[:, None]
        for i, name in zip(self.routes, self.route_names):
            if name in route_integrals:
                route_phase[i] += self.beta * np.asarray(route_integrals[name], dtype=float)
        switch_phase, common = {}, {}
        for k, name in enumerate(names):
            if name not in self.circuit.switches:
                continue
            hot = self.circuit.switches[name][2]
            switch_phase[name] = phase[k]
            common[name] = self.static[hot] + self.arm_scale.get(name, 0.0) * 0.5 * (hot_rise[k] + cold_rise[k])
        linear = {row: float(dbm_to_mw(value)) for row, value in input_dbm.items()}
        power = self.circuit.propagate(switch_phase, route_phase, common, linear,
                                       {name: model.leak for name, model in self.models.items()}, loss_db_per_mzi)
        return mw_to_dbm(power)


def load_circuit(layout, mzis, layer=WAVEGUIDE_LAYER) -> OpticalCircuit:
    """Trace the circuit from a loaded layout's waveguide layer."""
    found = next((item for item in layout.layers if tuple(item.key) == tuple(layer)), None)
    if found is None:
        raise ValueError(f"The layout has no waveguide layer {layer[0]}/{layer[1]}")
    return extract_circuit(found.polygons, mzis)
