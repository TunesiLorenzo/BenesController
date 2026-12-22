"""Continuous electro-thermal-optical model for interactive switching.

The thermal model is linear in the heater powers, so the arm temperatures for any switching history
are a superposition of step responses. ``compute_step_response`` integrates one unit step of every
heater at once on the full grid (handle included), with time steps that grow geometrically from
sub-microsecond to the settling time, and keeps only the arm probe rows. ``LiveSession`` then
replays any sequence of voltage changes at no grid cost: each change is an event whose power step
is convolved with the stored responses, the drive circuit is re-solved at every change (so the
shared-ground crosstalk is exact), and the arm rises go through the optical phase model.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Mapping, Sequence

import numpy as np

from benes.core.network import BenesNetwork
from benes.thermal.model import (
    ArmProbe,
    CircuitNetwork,
    HandleGrid,
    HeaterSolution,
    SimulationCancelled,
    ThermalGrid,
    _factorize,
    _sampling_row,
    heater_source_matrix,
    line_integral_row,
    thermal_system,
)
from benes.thermal.optics import MziPhase, mw_to_dbm, port_powers

FIRST_STEP_S = 0.25e-6


@dataclass
class StepResponse:
    """Arm temperature rises for a 1 W step of each heater at t = 0.

    Outputs are two rows per probe, hot arm then cold arm, in ``probe_names`` order, then one row
    per waveguide route in ``route_names`` order: the integral of the rise along it, K um per W;
    then, with ``heater_rows``, one row per heater: its power-weighted mean rise (what sets its
    resistance), in ``heater_names`` order.
    """

    times_s: np.ndarray            # (T,), starting at 0
    response: np.ndarray           # (T, outputs, heaters), K per W
    steady: np.ndarray             # (outputs, heaters), K per W
    heater_names: list[str]
    probe_names: list[str]
    settled: bool = True           # False when the integration stopped before reaching the steady state
    route_names: list[str] = field(default_factory=list)
    heater_rows: bool = False

    @property
    def heater_offset(self) -> int:
        """Index of the first heater row (valid with ``heater_rows``)."""
        return 2 * len(self.probe_names) + len(self.route_names)

    @property
    def settle_s(self) -> float:
        return float(self.times_s[-1])

    def at(self, lags) -> np.ndarray:
        """Responses at the given delays after the step, shape (len(lags), outputs, heaters)."""
        lags = np.asarray(lags, dtype=float).ravel()
        t = self.times_s
        index = np.clip(np.searchsorted(t, lags, side="right") - 1, 0, len(t) - 2)
        weight = np.clip((lags - t[index]) / (t[index + 1] - t[index]), 0.0, 1.0)[:, None, None]
        values = (1 - weight) * self.response[index] + weight * self.response[index + 1]
        values[lags <= 0] = 0.0
        values[lags >= t[-1]] = self.steady
        return values

    def filtered(self, delay_s: float, tau_s: float, poles: int = 2) -> "StepResponse":
        """The response to a power step that arrives through a dead time and ``poles`` equal poles.

        This is the drive (measurement-chain) stage: the lag between the PC write and the heater
        power, which the thermal model does not contain. Each increment of the stored response is
        convolved exactly with the stage's own step response, the regularised incomplete gamma
        function P(n, t / tau) shifted by ``delay_s``.
        """
        from scipy.special import gammainc

        if delay_s < 0 or tau_s < 0 or poles < 1:
            raise ValueError("The drive stage needs a delay and a time constant of zero or more")
        if delay_s == 0 and tau_s == 0:
            return self
        t = self.times_s
        middles = 0.5 * (t[1:] + t[:-1])                      # each increment sits mid-interval
        increments = np.diff(self.response, axis=0)          # (T-1, outputs, heaters)
        span = (12 + 2 * poles) * tau_s
        own = np.linspace(0.0, span, 120)[1:] if tau_s > 0 else np.zeros(0)
        times = np.unique(np.concatenate(([0.0], t + delay_s, delay_s + own, t[-1] + delay_s + own)))

        def stage(lag):
            lag = np.maximum(lag, 0.0)
            return gammainc(poles, lag / tau_s) if tau_s > 0 else (lag > 0).astype(float)

        weights = stage(times[:, None] - delay_s - middles[None, :])          # (times, T-1)
        values = (weights @ increments.reshape(len(increments), -1)).reshape((len(times),) + self.steady.shape)
        values += stage(times - delay_s)[:, None, None] * self.response[0]
        return StepResponse(times, values, self.steady.copy(), list(self.heater_names), list(self.probe_names),
                            self.settled, list(self.route_names), self.heater_rows)

    def arm_gain_k_per_w(self, probe_heaters: Mapping[str, str]) -> dict[str, float]:
        """Steady hot - cold rise of each probe per W of its own heater."""
        gains = {}
        for i, name in enumerate(self.probe_names):
            heater = probe_heaters.get(name)
            if heater in self.heater_names:
                k = self.heater_names.index(heater)
                gains[name] = float(self.steady[2 * i, k] - self.steady[2 * i + 1, k])
        return gains


def compute_step_response(
    grid: ThermalGrid,
    solutions: Sequence[HeaterSolution],
    substrate_h_w_m2k: float,
    probes: Sequence[ArmProbe],
    handle: HandleGrid | None = None,
    first_step_s: float = FIRST_STEP_S,
    steps_per_level: int = 10,
    growth: float = 2.0,
    tolerance: float = 2e-3,
    max_time_s: float = 100.0,
    progress: Callable[[float, float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    routes: Mapping[str, np.ndarray] | None = None,
    floor: float | None = None,
    heater_rows: bool = False,
) -> StepResponse:
    """Implicit-Euler step response of every heater, ``steps_per_level`` steps per time step size.

    The step size grows by ``growth`` per level until every probe row is within ``tolerance`` of
    the largest steady rise (arm rows and route rows each against their own largest). With
    ``floor`` every (row, heater) element must instead be within ``tolerance`` of its own steady
    value plus ``floor`` times the largest: crosstalk rows, a thousand times smaller than the
    self-heating, then settle on their own (slow, chip-scale) time scale. ``routes`` adds the
    temperature integral along each waveguide route. ``progress(time_s, residual)`` reports each
    level.
    """

    import scipy.sparse as sp

    if not probes:
        raise ValueError("The live model needs at least one MZI arm probe")
    if substrate_h_w_m2k <= 0 or (handle is not None and handle.mount_h <= 0):
        raise ValueError("The live model needs a steady state: set substrate h (and, with the handle, "
                         "mount h) above zero")
    ny, nx = grid.shape
    count = ny * nx
    stiffness, capacity = thermal_system(grid, substrate_h_w_m2k, handle)
    total = len(capacity)
    source = heater_source_matrix(grid, solutions)
    if total > count:
        source = sp.vstack([source, sp.csc_matrix((total - count, source.shape[1]))]).tocsc()
    source = np.asfortranarray(source.toarray())
    rows = [row for probe in probes for row in (_sampling_row(grid, probe.hot_points),
                                                 _sampling_row(grid, probe.cold_points))]
    sampling = sp.csr_matrix(np.vstack(rows))
    if total > count:
        sampling = sp.hstack([sampling, sp.csr_matrix((sampling.shape[0], total - count))]).tocsr()
    route_names = list(routes or {})
    if route_names:
        sampling = sp.vstack([sampling] + [line_integral_row(grid, routes[name], handle) for name in route_names]).tocsr()
    if heater_rows:
        # Power-weighted mean temperature of each heater: its own Joule-heat distribution as weights.
        weights = sp.csr_matrix(source.T / np.maximum(source.sum(axis=0), 1e-300)[:, None])
        sampling = sp.vstack([sampling, weights]).tocsr()
    arm_rows = 2 * len(probes)

    steady = sampling @ _factorize(stiffness)(source)
    scale = np.ones((len(steady), 1))
    scale[:arm_rows] = np.abs(steady[:arm_rows]).max() or 1.0
    if route_names:
        scale[arm_rows:arm_rows + len(route_names)] = np.abs(steady[arm_rows:arm_rows + len(route_names)]).max() or 1.0
    if heater_rows:
        scale[arm_rows + len(route_names):] = np.abs(steady[arm_rows + len(route_names):]).max() or 1.0
    rise = np.zeros_like(source)
    times, values = [0.0], [np.zeros_like(steady)]
    t, dt, residual = 0.0, first_step_s, math.inf
    while True:
        system = _factorize(stiffness + sp.diags(capacity / dt))
        weight = (capacity / dt)[:, None]
        for _ in range(steps_per_level):
            if cancelled is not None and cancelled():
                raise SimulationCancelled()
            rise = system(np.asfortranarray(weight * rise + source))
            t += dt
            times.append(t)
            values.append(sampling @ rise)
        if floor is None:
            residual = float((np.abs(values[-1] - steady) / scale).max())
        else:
            residual = float((np.abs(values[-1] - steady) / (np.abs(steady) + floor * scale)).max())
        if progress is not None:
            progress(t, residual)
        if residual <= tolerance or t >= max_time_s:
            break
        dt *= growth
    return StepResponse(np.asarray(times), np.asarray(values), np.asarray(steady),
                        [s.heater.name for s in solutions], [p.name for p in probes], residual <= tolerance,
                        route_names, heater_rows)


@dataclass
class LiveFrame:
    times_s: np.ndarray            # (M,)
    drive_mw: np.ndarray           # (switches, M) equivalent own-heater drive (electrical mW)
    phase_rad: np.ndarray          # (switches, M)
    output_dbm: np.ndarray         # (ports, M)


class LiveSession:
    """Interactive replay: set pad voltages at the current time, then advance and sample."""

    def __init__(self, response: StepResponse, circuit: CircuitNetwork, switch_heaters: Mapping[str, str],
                 models: Mapping[str, MziPhase], input_dbm: Mapping[int, float], loss_db_per_mzi: float = 0.0,
                 network: BenesNetwork | None = None, paths=None):
        if list(response.heater_names) != list(circuit.heater_names):
            raise ValueError("The step response and the circuit have different heaters")
        self.response, self.circuit = response, circuit
        self.network = network or BenesNetwork()
        self.switch_names = list(self.network.switches)
        self.models = {name: models.get(name, MziPhase()) for name in self.switch_names}
        self.input_dbm, self.loss_db = dict(input_dbm), loss_db_per_mzi
        self.paths = paths            # a ``photonics.PathOptics`` (routes traced from the GDS), or None
        gains = response.arm_gain_k_per_w(switch_heaters)
        # Switch -> (probe index, heater index, channel index, own gain K/W); None without a probe.
        self.links: dict[str, tuple[int, int, int, float] | None] = {}
        for name in self.switch_names:
            heater = switch_heaters.get(name)
            if name not in response.probe_names or heater not in circuit.heater_names or not gains.get(name, 0) > 0:
                self.links[name] = None
                continue
            k = circuit.heater_names.index(heater)
            channel = int(np.argmax(np.abs(circuit.heater_matrix[k])))
            self.links[name] = (response.probe_names.index(name), k, channel, gains[name])
        self.voltages = np.zeros(len(circuit.channels))
        self.power = circuit.heater_powers(self.voltages)
        self.time_s = 0.0
        self.settled_power = self.power.copy()
        self.events: list[tuple[float, np.ndarray]] = []

    # ------------------------------------------------------------ drive
    def channel_of(self, switch: str) -> int | None:
        link = self.links.get(switch)
        return None if link is None else link[2]

    def solo_voltage(self, switch: str, drive_mw: float) -> float:
        """Pad voltage that alone puts ``drive_mw`` into the switch's heater."""
        link = self.links.get(switch)
        if link is None:
            raise ValueError(f"{switch} has no simulated heater")
        _, k, channel, _ = link
        transfer = abs(self.circuit.heater_matrix[k, channel])
        return math.sqrt(max(drive_mw, 0.0) * 1e-3 * self.circuit.heater_resistance[k]) / transfer

    def state_drive_mw(self, switch: str, bar: bool, trim_cross: bool = True) -> float:
        """Own-heater power for bar (phase pi) or cross (phase 0 mod 2 pi, or 0 V untrimmed)."""
        model = self.models[switch]
        if not bar and not trim_cross:
            return 0.0
        target = math.pi if bar else 0.0
        return ((target - model.phase0_rad) % (2 * math.pi)) * model.x_pi_mw / math.pi

    def state_voltages(self, drives_mw: Mapping[str, float], compensate: bool = False) -> dict[int, float]:
        """Pad voltages that give each listed switch its own-heater drive in mW.

        Without ``compensate`` each voltage is the solo value (every other pad at 0 V, as the
        one-at-a-time calibration); the shared grounds then shift the powers once several pads are
        on. With it, the listed pads are solved together, the others held at their present voltage,
        so that every listed heater gets exactly its drive.
        """
        names = [name for name in drives_mw if self.links.get(name) is not None]
        if not compensate:
            return {self.links[name][2]: self.solo_voltage(name, drives_mw[name]) for name in names}
        heaters = [self.links[name][1] for name in names]
        channels = [self.links[name][2] for name in names]
        if len(set(channels)) != len(channels):
            raise ValueError("Two switches share a drive pad; their voltages cannot be solved separately")
        matrix = self.circuit.heater_matrix
        others = [c for c in range(len(self.voltages)) if c not in channels]
        target = np.array([math.copysign(math.sqrt(max(drives_mw[name], 0.0) * 1e-3 *
                                                   self.circuit.heater_resistance[k]), matrix[k, c])
                           for name, k, c in zip(names, heaters, channels)])
        target -= matrix[np.ix_(heaters, others)] @ self.voltages[others]
        try:
            volts = np.linalg.solve(matrix[np.ix_(heaters, channels)], target)
        except np.linalg.LinAlgError as exc:
            raise ValueError("The drive circuit cannot set these heaters independently") from exc
        return dict(zip(channels, volts.tolist()))

    def set_voltage(self, channel: int, volts: float):
        """Change a drive pad's voltage at the current time."""
        self.set_voltages({channel: volts})

    def set_voltages(self, volts: Mapping[int, float]):
        """Change several pads at once: one power step at the current time."""
        for channel, value in volts.items():
            if not math.isfinite(value):
                raise ValueError("The voltage must be finite")
            self.voltages[channel] = value
        power = self.circuit.heater_powers(self.voltages)
        step = power - self.power
        if np.any(step):
            self.events.append((self.time_s, step))
        self.power = power

    def reset(self, steady: bool = True):
        """Forget the history: start settled at the present drive, or cold with it just switched on."""
        self.events = []
        if steady:
            self.settled_power = self.power.copy()
        else:
            self.settled_power = np.zeros_like(self.power)
            if np.any(self.power):
                self.events.append((self.time_s, self.power.copy()))

    # ---------------------------------------------------------- sampling
    def arm_rise(self, times) -> np.ndarray:
        """Probe rows (hot, cold per probe) above ambient at absolute times, shape (M, outputs)."""
        times = np.atleast_1d(np.asarray(times, dtype=float))
        rise = np.tile(self.response.steady @ self.settled_power, (len(times), 1))
        if self.events:
            starts = np.array([t for t, _ in self.events])
            steps = np.array([p for _, p in self.events])
            lags = times[:, None] - starts[None, :]
            responses = self.response.at(lags).reshape(len(times), len(starts), *self.response.steady.shape)
            rise += np.einsum("meoh,eh->mo", responses, steps)
        return rise

    def advance(self, duration_s: float, samples: int = 25) -> LiveFrame:
        """Move the clock on by ``duration_s`` and sample it ``samples`` times (just now if 0)."""
        if duration_s > 0:
            times = self.time_s + duration_s * np.arange(1, samples + 1) / samples
        else:
            times = np.array([self.time_s])
        rise = self.arm_rise(times)
        self.time_s = float(times[-1])
        self._fold_settled()
        drive = np.zeros((len(self.switch_names), len(times)))
        for i, name in enumerate(self.switch_names):
            link = self.links[name]
            if link is not None:
                probe, _, _, gain = link
                drive[i] = (rise[:, 2 * probe] - rise[:, 2 * probe + 1]) / (gain * 1e-3)
        phase = np.vstack([self.models[name].phase(drive[i]) for i, name in enumerate(self.switch_names)])
        if self.paths is not None:
            output = self._path_outputs(phase, rise)
        else:
            output = port_powers(self.switch_names, phase, self.models, self.input_dbm, self.loss_db, self.network)
        return LiveFrame(times, drive, phase, output)

    def _path_outputs(self, phase, rise):
        names = self.response.probe_names
        hot = np.zeros_like(phase)
        cold = np.zeros_like(phase)
        for i, name in enumerate(self.switch_names):
            if name in names:
                probe = names.index(name)
                hot[i], cold[i] = rise[:, 2 * probe], rise[:, 2 * probe + 1]
        offset = 2 * len(names)
        integrals = {name: rise[:, offset + k] for k, name in enumerate(self.response.route_names)}
        return self.paths.outputs_dbm(self.switch_names, phase, hot, cold, integrals, self.input_dbm,
                                      self.loss_db)

    def _fold_settled(self):
        """Events older than the settling time count as steady power."""
        horizon = self.time_s - self.response.settle_s
        keep = []
        for start, step in self.events:
            if start <= horizon:
                self.settled_power = self.settled_power + step
            else:
                keep.append((start, step))
        self.events = keep


__all__ = ["StepResponse", "compute_step_response", "LiveSession", "LiveFrame", "mw_to_dbm"]
