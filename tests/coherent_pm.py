"""Complex-field bench fixture for joint power-only calibration tests."""

import math
import random

from benes.core.network import BenesNetwork
from benes.measurements.measurement_control import CalibrationStopped


class CoherentController:
    def __init__(self, network):
        self.applied_voltages = dict.fromkeys(network.switches, 0.0)
        self.sent = []

    def drive_voltage(self, name, voltage):
        voltage = round(voltage, 2)
        self.applied_voltages[name] = voltage
        self.sent.append((name, voltage))


class CoherentLasers:
    def __init__(self):
        self.lit = None
        self.changes = []

    def begin(self):
        self.initial = self.lit
        self.lit = None

    def dark(self, minimum_settle_s=0):
        self.lit = None

    def finish(self):
        self.lit = getattr(self, "initial", None)

    def light_only(self, source, minimum_settle_s=0):
        self.lit = source
        self.changes.append((source, minimum_settle_s))


class CoherentSelector:
    def __init__(self):
        self.output = 0

    def select_output(self, output):
        self.output = output - 1


class CoherentDetector:
    """Complex fields, arbitrary switch phases, and source-specific dispersion.

    The ordinary GUI simulator propagates powers only and cannot expose the
    false-null interference this fixture deliberately retains.
    """
    unit = "mW"
    background_settle_s = 0
    inputs = tuple(range(6))
    outputs = tuple(range(6))

    def __init__(self, controller, network, seed=41):
        self.controller, self.network = controller, network
        self.lasers, self.switch = CoherentLasers(), CoherentSelector()
        rng = random.Random(seed)
        self.phase0 = {name: rng.uniform(0.4, 5.8) for name in network.switches}
        self.v2_pi = {name: rng.uniform(4.0, 6.0) for name in network.switches}
        self.dispersion = {}
        self.floor = 1e-9
        self.missing_output = None
        self.flat = False
        self.dark = False
        self.profile_cache = {}
        # Facet, fiber and switch-channel losses: real ports are unequal.
        self.input_gain = [1.0] * 6
        self.output_gain = [1.0] * 6

    def phase(self, name, source=0):
        return (self.phase0[name] + self.dispersion.get((name, source), 0.0)
                + math.pi * self.controller.applied_voltages[name] ** 2 / self.v2_pi[name])

    def powers(self, source):
        key = source, tuple(self.controller.applied_voltages.values()), tuple(self.dispersion.items())
        if key in self.profile_cache:
            return self.profile_cache[key]
        fields = [0j] * 6
        fields[source] = 1
        for stage, pairs in enumerate(self.network.pairs):
            outgoing = fields[:]
            for index, (a, b) in enumerate(pairs):
                phase = self.phase(f"S{stage + 1}.{index + 1}", source)
                bar, cross = math.cos(phase / 2), 1j * math.sin(phase / 2)
                outgoing[a], outgoing[b] = (bar * fields[a] + cross * fields[b],
                                           cross * fields[a] + bar * fields[b])
            fields = [0j] * 6
            for row, value in enumerate(outgoing):
                fields[self.network.links[stage][row]] = value
        result = tuple(abs(value) ** 2 + self.floor for value in fields)
        self.profile_cache[key] = result
        return result

    def read_power(self):
        if self.switch.output == self.missing_output:
            return None
        if self.dark:
            return 0.0
        if self.flat:
            return 1 / 6
        if self.lasers.lit is None:
            return self.floor
        lit, output = self.lasers.lit, self.switch.output
        return (self.powers(lit)[output] - self.floor) * self.input_gain[lit] * self.output_gain[output] + self.floor

    def true_estimates(self):
        estimates = {}
        for name in self.network.switches:
            values = {}
            for state, parity in (("bar", 0), ("cross", 1)):
                candidates = [math.sqrt((turn * math.pi - self.phase0[name]) * self.v2_pi[name] / math.pi)
                              for turn in range(1, 12) if turn % 2 == parity
                              and 0 < (turn * math.pi - self.phase0[name]) * self.v2_pi[name] / math.pi < 25]
                values[state] = round(min(candidates), 2)
            estimates[name] = values
        return estimates

