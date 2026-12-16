"""Phase-only optical model of the Beneš network, driven by the electro-thermal arm temperatures.

Each MZI is two directional couplers around a phase section. The second coupler is 50:50; the
first may be off 50:50, which leaks the same share into the wrong port at cross and at bar, sets
the calibrated extinction ratio and keeps the MZI lossless (unitary). Its phase difference is

    phi(t) = phase0 + pi * x(t) / x_pi,

with ``x`` its heater drive in mW and ``x_pi``, ``phase0`` the calibration fit's values on the
cross output: phi = 0 is cross (the fabricated 0 V state), phi = pi is bar. During a simulation
``x`` is the *equivalent* drive: the simulated hot - cold arm temperature divided by the MZI's own
steady arm gain (K per mW of its heater). Its own heater then counts at full weight once settled,
and the transient, the shared-ground power changes and the thermal crosstalk from other heaters
come with it, in the same units as the measured coupling kappa.

Fields propagate coherently from each lit input through the stages and the links between them;
inputs are mutually incoherent (separate lasers), so their output powers add. Optical powers enter
and leave in dBm; only ``propagate`` works in linear power.
"""

from __future__ import annotations

import itertools
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from benes.core.network import BenesNetwork

CALIBRATION_FILE = "mzi_calibration.json"
DEFAULT_X_PI_MW = 25.0
DEFAULT_EXTINCTION_DB = 20.0     # for an MZI without a fit
# A calibration fit is trusted while its rms stays below this share of its amplitude.
FIT_TRUST_FRACTION = 0.15


@dataclass(frozen=True)
class MziPhase:
    """Cross-output phase model of one MZI; ``extinction_db`` None is a perfect null."""

    x_pi_mw: float = DEFAULT_X_PI_MW
    phase0_rad: float = 0.0
    extinction_db: float | None = None
    source: str = "default"
    # Lab pad voltages the calibration refined for each state (None without one).
    cross_voltage_v: float | None = None
    bar_voltage_v: float | None = None

    def state_voltage(self, state: str) -> float | None:
        """Calibrated pad voltage for ``cross`` or ``bar``; ``off`` is 0 V."""
        if state == "off":
            return 0.0
        if state not in ("cross", "bar"):
            raise ValueError(f"Unknown switch state {state!r}")
        return self.cross_voltage_v if state == "cross" else self.bar_voltage_v

    def phase(self, x_mw):
        return self.phase0_rad + math.pi * np.asarray(x_mw, dtype=float) / self.x_pi_mw

    @property
    def leak(self) -> float:
        """Share of the power in the wrong port at either extreme: ER = (1 - leak) / leak."""
        if self.extinction_db is None or not math.isfinite(self.extinction_db):
            return 0.0
        return 1.0 / (1.0 + 10 ** (self.extinction_db / 10))


def mzi_transfer(phi, leak: float = 0.0) -> np.ndarray:
    """Field transfer of an MZI, shape (2, 2) or (2, 2, T): port 0 is the pair's upper row.

    Coupler C(k1), arms exp(+-j phi / 2), coupler C(1/2), with C(k) = [[sqrt(1-k), j sqrt(k)],
    [j sqrt(k), sqrt(1-k)]]: phi = 0 sends each input to the other row (cross), phi = pi keeps it
    (bar). With k1 = 1/2 + sqrt(leak (1 - leak)) the cross power is
    1/2 + (1/2 - leak) cos(phi): the fit's cosine, with ``leak`` left in the dark port.
    """
    if not 0 <= leak <= 0.5:
        raise ValueError("The leak must be between 0 and 0.5")
    phi = np.asarray(phi, dtype=float)
    k1 = 0.5 + math.sqrt(leak * (1 - leak))
    t, c = math.sqrt(1 - k1), math.sqrt(k1)
    e, f = np.exp(0.5j * phi), np.exp(-0.5j * phi)
    # C(1/2) @ diag(e, f) @ C(k1), multiplied out.
    return np.array([[t * e - c * f, 1j * (c * e + t * f)],
                     [1j * (t * e + c * f), f * t - e * c]]) / math.sqrt(2)


def propagate(phases: Mapping[str, np.ndarray], input_power: Mapping[int, float], network: BenesNetwork | None = None,
              loss_db_per_mzi: float = 0.0, leaks: Mapping[str, float] | None = None) -> np.ndarray:
    """Linear output power per port, in the inputs' unit, for each time sample of the MZI phases.

    ``phases`` maps every switch name to its phase (scalar or a (T,) array); ``input_power`` maps a
    0-based input row to its power. Returns an array of shape (ports, T).
    """
    network = network or BenesNetwork()
    missing = sorted(set(network.switches) - set(phases))
    if missing:
        raise ValueError(f"No phase for {', '.join(missing)}")
    arrays = {name: np.atleast_1d(np.asarray(value, dtype=float)) for name, value in phases.items()}
    samples = max(len(a) for a in arrays.values())
    leaks = leaks or {}
    transfer = {name: mzi_transfer(np.broadcast_to(arrays[name], (samples,)), leaks.get(name, 0.0))
                for name in network.switches}
    amplitude_loss = 10 ** (-loss_db_per_mzi / 20)
    total = np.zeros((network.size, samples))
    for source, power in input_power.items():
        if not power:
            continue
        if not 0 <= source < network.size:
            raise ValueError(f"Input {source + 1} does not exist")
        field = np.zeros((network.size, samples), dtype=complex)
        field[source] = math.sqrt(power)
        for stage, pairs in enumerate(network.pairs):
            out = field.copy()
            for index, (a, b) in enumerate(pairs):
                m = transfer[f"S{stage + 1}.{index + 1}"] * amplitude_loss
                out[a] = m[0, 0] * field[a] + m[0, 1] * field[b]
                out[b] = m[1, 0] * field[a] + m[1, 1] * field[b]
            field = np.empty_like(out)
            field[list(network.links[stage])] = out      # row r continues on row links[stage][r]
        total += np.abs(field) ** 2
    return total


DARK_INPUT = {"off", "-", "dark", "none", "-inf"}


def parse_input_dbm(text: str, ports: int = 6) -> dict[int, float]:
    """'0, off, -3' → {0: 0.0, 2: -3.0}: launched powers in dBm, In1 first; 'off' and missing are dark."""
    parts = [part for part in str(text).replace(";", ",").replace(" ", ",").split(",") if part]
    if len(parts) > ports:
        raise ValueError(f"Give at most {ports} input powers (In1 … In{ports})")
    powers = {}
    for index, part in enumerate(parts):
        if part.lower() in DARK_INPUT:
            continue
        try:
            value = float(part)
        except ValueError as exc:
            raise ValueError(f"Input power In{index + 1} must be a power in dBm or 'off'") from exc
        if not np.isfinite(value):
            raise ValueError(f"Input power In{index + 1} must be finite dBm, or 'off'")
        powers[index] = value
    if not powers:
        raise ValueError("Light at least one input (e.g. '0, off, off, off, off, off' for 0 dBm into In1)")
    return powers


def dbm_to_mw(dbm):
    return 10 ** (np.asarray(dbm, dtype=float) / 10)


def mw_to_dbm(mw):
    with np.errstate(divide="ignore"):
        return 10 * np.log10(np.asarray(mw, dtype=float))


def detector_response(times_s, power, bandwidth_hz: float) -> np.ndarray:
    """What a photodiode head with a single-pole -3 dB ``bandwidth_hz`` reports for ``power``.

    ``power`` is linear (any unit), shape (T,) or (rows, T), sampled at ``times_s`` (any spacing).
    The head is tau dP_det/dt = P - P_det with tau = 1 / (2 pi bandwidth), solved exactly for a power
    that is linear between samples, and starts settled on the first sample.
    """
    if not (math.isfinite(bandwidth_hz) and bandwidth_hz > 0):
        raise ValueError("The detector bandwidth must be a positive number of Hz")
    times = np.asarray(times_s, dtype=float)
    power = np.asarray(power, dtype=float)
    if power.shape[-1] != len(times):
        raise ValueError("One power sample per time is needed")
    if np.any(np.diff(times) < 0):
        raise ValueError("The times must not decrease")
    tau = 1.0 / (2 * math.pi * bandwidth_hz)
    out = np.empty_like(power)
    if not len(times):
        return out
    out[..., 0] = power[..., 0]
    for n, dt in enumerate(np.diff(times)):
        if dt <= 0:
            out[..., n + 1] = out[..., n]
            continue
        a = math.exp(-dt / tau)
        ramp = 1.0 - tau / dt * (1.0 - a)        # weight of the in-sample change that is already seen
        out[..., n + 1] = a * out[..., n] + (1 - a) * power[..., n] + ramp * (power[..., n + 1] - power[..., n])
    return out


def parse_bandwidths(text) -> tuple[float, ...]:
    """'1000' → (1000,); '300-1000', '300 to 1000', '1k, 300' → (300, 1000): one head bandwidth or a range, Hz."""
    import re

    found = re.findall(r"(\d+(?:\.\d*)?(?:[eE][+]?\d+)?|\.\d+)\s*([kK])?", str(text))
    leftover = re.sub(r"(\d+(?:\.\d*)?(?:[eE][+]?\d+)?|\.\d+)\s*[kK]?|hz|to|[-–,;\s]", "", str(text), flags=re.I)
    values = sorted({float(number) * (1e3 if kilo else 1.0) for number, kilo in found})
    negative = str(text).strip().startswith(("-", "–"))
    if negative or leftover or not 1 <= len(values) <= 2 or not all(math.isfinite(v) and v > 0 for v in values):
        raise ValueError("Give the head bandwidth in Hz, or a range such as 300-1000")
    return tuple(values)


def detected_dbm(times_s, output_dbm, bandwidth_hz: float) -> np.ndarray:
    """Port powers in dBm as the head reports them: filtered in linear power, then back to dBm."""
    return mw_to_dbm(np.maximum(detector_response(times_s, dbm_to_mw(output_dbm), bandwidth_hz), 0.0))


def equivalent_drive_mw(differential_k, gain_k_per_w: float) -> np.ndarray:
    """Hot - cold arm rise expressed as the own-heater power that would cause it, in mW."""
    if not gain_k_per_w > 0:
        raise ValueError("The arm gain must be positive")
    return np.asarray(differential_k, dtype=float) / (gain_k_per_w * 1e-3)


def load_calibration(root: Path) -> dict[str, MziPhase]:
    """The newest trusted fit per MZI among every ``mzi_calibration.json`` under ``root``.

    The fit describes the probe's output; a probe that is bright at bar measures the bar output,
    whose phase is the cross phase plus pi, so its phase0 is shifted to the cross convention.
    """
    found = {}
    for path in sorted(Path(root).rglob(CALIBRATION_FILE), key=lambda item: item.parent.name):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for name, item in (record.get("mzi_calibrations") or {}).items():
            fit = item.get("fit") if isinstance(item, dict) else None
            if not _usable(fit):
                continue
            phase0 = float(fit["phase0_rad"]) + (math.pi if item.get("bright_state") == "bar" else 0.0)
            phase0 = math.remainder(phase0, 2 * math.pi)
            extinction = item.get("extinction_db")
            found[name] = MziPhase(float(fit["x_pi"]), phase0,
                                   float(extinction) if isinstance(extinction, (int, float)) else None,
                                   path.parent.name, _volts(item.get("cross_voltage_v")),
                                   _volts(item.get("bar_voltage_v")))
    return found


def calibration_to_dict(fits: Mapping[str, MziPhase]) -> dict:
    """Compact JSON form of the per-MZI fits, for embedding in a simulator setup."""
    return {name: {"x_pi_mw": fit.x_pi_mw, "phase0_rad": fit.phase0_rad, "extinction_db": fit.extinction_db,
                   "source": fit.source, "cross_voltage_v": fit.cross_voltage_v, "bar_voltage_v": fit.bar_voltage_v}
            for name, fit in sorted(fits.items())}


def calibration_from_dict(data) -> dict[str, MziPhase]:
    """Inverse of :func:`calibration_to_dict`; entries without a positive finite x_pi are skipped."""
    fits = {}
    for name, item in (data or {}).items():
        if not isinstance(item, dict):
            continue
        x_pi, phase0 = item.get("x_pi_mw"), item.get("phase0_rad", 0.0)
        if not (isinstance(x_pi, (int, float)) and math.isfinite(x_pi) and x_pi > 0
                and isinstance(phase0, (int, float)) and math.isfinite(phase0)):
            continue
        extinction = item.get("extinction_db")
        fits[str(name)] = MziPhase(float(x_pi), float(phase0),
                                   float(extinction) if isinstance(extinction, (int, float)) else None,
                                   str(item.get("source", "setup")), _volts(item.get("cross_voltage_v")),
                                   _volts(item.get("bar_voltage_v")))
    return fits


def _volts(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None


def parse_routes(text: str, ports: int = 6) -> list[tuple[int, int]]:
    """'1>4, 3>2' → [(0, 3), (2, 1)]: lightpaths In -> Out, 1-based in the text, 0-based out."""
    routes = []
    for part in str(text).replace(";", ",").split(","):
        part = part.strip().replace("->", ">").replace("→", ">")
        if not part:
            continue
        try:
            source, destination = (int(value) for value in part.split(">"))
        except ValueError as exc:
            raise ValueError(f"Write each lightpath as In>Out, e.g. 1>4 (got {part!r})") from exc
        if not (1 <= source <= ports and 1 <= destination <= ports):
            raise ValueError(f"Ports run from 1 to {ports} (got {part!r})")
        routes.append((source - 1, destination - 1))
    for index, (column, label) in enumerate(((0, "input"), (1, "output"))):
        used = [route[column] for route in routes]
        repeated = sorted({value + 1 for value in used if used.count(value) > 1})
        if repeated:
            raise ValueError(f"Each {label} can carry one lightpath (repeated: {repeated[0]})")
    return routes


def route_states(routes: Sequence[tuple[int, int]], prefer: Mapping[str, bool] | None = None,
                 network: BenesNetwork | None = None) -> dict[str, bool]:
    """Switch states (True = cross) that carry every lightpath; switches off the paths are left out.

    Among the consistent choices the one changing fewest switches from ``prefer`` (cross by
    default, the 0 V state) wins.
    """
    network = network or BenesNetwork()
    prefer = prefer or {}
    options = [network.routes(source, destination) for source, destination in routes]
    best, fewest = None, math.inf
    for choice in itertools.product(*options):
        states: dict[str, bool] = {}
        if not all(states.setdefault(name, crossed) == crossed for route in choice for name, crossed in route.states):
            continue
        changes = sum(crossed != prefer.get(name, True) for name, crossed in states.items())
        if changes < fewest:
            best, fewest = states, changes
    if best is None:
        paths = ", ".join(f"{a + 1}>{b + 1}" for a, b in routes)
        raise ValueError(f"No switch setting carries {paths} at once")
    return best


def _usable(fit) -> bool:
    if not isinstance(fit, dict) or fit.get("x_unit") != "mW":
        return False
    values = [fit.get(key) for key in ("x_pi", "phase0_rad", "amplitude", "rms")]
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values):
        return False
    x_pi, _, amplitude, rms = values
    return x_pi > 0 and amplitude > 0 and rms < FIT_TRUST_FRACTION * amplitude


@dataclass
class OpticalResult:
    times_s: np.ndarray
    switch_names: list[str]
    phase_rad: np.ndarray          # (switches, T)
    drive_mw: np.ndarray           # (switches, T) equivalent own-heater drive (electrical mW)
    output_dbm: np.ndarray         # (ports, T); -inf where no light arrives
    input_dbm: dict[int, float]
    notes: list[str]


def optical_outputs(result, mzis: Mapping[str, MziPhase], input_dbm: Mapping[int, float],
                    loss_db_per_mzi: float = 0.0, network: BenesNetwork | None = None, paths=None) -> OpticalResult:
    """Port powers (dBm) over a thermal ``NetworkResult`` whose probes are named after the switches.

    ``input_dbm`` maps a 0-based input row to its launched power; dark inputs are left out.
    ``paths`` (a ``photonics.PathOptics``) uses the waveguide routes traced from the GDS, with
    the route temperature integrals of the run, instead of the ideal network.
    """
    network = network or BenesNetwork()
    names = list(network.switches)
    samples = len(result.times_s)
    drive = np.zeros((len(names), samples))
    notes = []
    for i, name in enumerate(names):
        trace = result.arm_traces.get(name)
        gain = result.arm_gain_k_per_w.get(name)
        if trace is None or not gain:
            notes.append(f"{name}: no arm probe or gain, held at its 0 V phase")
            continue
        drive[i] = equivalent_drive_mw(trace.differential_temperature_c, gain)
    models = {name: mzis.get(name, MziPhase()) for name in names}
    phase = np.vstack([models[name].phase(drive[i]) for i, name in enumerate(names)])
    if paths is not None:
        hot, cold = np.zeros_like(phase), np.zeros_like(phase)
        for i, name in enumerate(names):
            trace = result.arm_traces.get(name)
            if trace is not None:
                hot[i] = trace.hot_temperature_c - result.ambient_c
                cold[i] = trace.cold_temperature_c - result.ambient_c
        missing = set(paths.route_names) - set(result.route_integrals_k_um)
        if missing:
            notes.append(f"{len(missing)} waveguide route(s) without a temperature integral: phase held")
        output = paths.outputs_dbm(names, phase, hot, cold, result.route_integrals_k_um, input_dbm,
                                   loss_db_per_mzi)
        return OpticalResult(result.times_s, names, phase, drive, output, dict(input_dbm), notes)
    output = port_powers(names, phase, models, input_dbm, loss_db_per_mzi, network)
    return OpticalResult(result.times_s, names, phase, drive, output, dict(input_dbm), notes)


def port_powers(names: Sequence[str], phase: np.ndarray, models: Mapping[str, MziPhase],
                input_dbm: Mapping[int, float], loss_db_per_mzi: float = 0.0,
                network: BenesNetwork | None = None) -> np.ndarray:
    """Output dBm per port (ports, T) for phases (switches in ``names`` order, T)."""
    linear = {row: float(dbm_to_mw(value)) for row, value in input_dbm.items()}
    output = propagate(dict(zip(names, phase)), linear, network, loss_db_per_mzi,
                       {name: models[name].leak if name in models else 0.0 for name in names})
    return mw_to_dbm(output)
