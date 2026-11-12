"""Power-only acquisition for a shared, globally verified MZI voltage table.

The selector stays on one output for an entire voltage scan.  A profile is
assembled from six such scans, with exactly one known input laser enabled.
Every attempted meter read remains in the diagnostics, including partial
measurements interrupted by an instrument error or the Stop button.
"""

from __future__ import annotations

import math
import time
from statistics import median

from benes.measurements.measurement_control import check_stop, select_output, wait

# Thermal settling after a whole routing table is applied.
HEATER_SETTLE_S = 0.2

class MeasurementError(ValueError):
    """Required optical evidence could not be measured reliably."""

    measurement_failure = True


class JointAcquisition:
    """Acquire complete output profiles without assuming an initial MZI state.

    Inputs and outputs in this API and its records are zero-based.  The caller
    owns laser/meter sessions and final restoration of the hardware.  Call
    :meth:`initialise` once inside that session to measure the dark offset.
    The voltage interval is an approved limit for every commanded heater.
    """

    def __init__(self, controller, detector, network, voltages, settle_s,
                 tolerance_v=0.05, on_progress=None, stop_event=None, sleep=time.sleep):
        requested = tuple(float(value) for value in voltages)
        if (len(requested) < 2 or any(not math.isfinite(v) or not 0 <= v <= 10 for v in requested)
                or min(requested) == max(requested)):
            raise ValueError("Joint calibration needs a finite approved voltage interval within 0–10 V")
        self.requested_low, self.requested_high = min(requested), max(requested)
        self._low_tick = math.ceil(self.requested_low * 100 - 1e-9)
        self._high_tick = math.floor(self.requested_high * 100 + 1e-9)
        if self._high_tick - self._low_tick < 2:
            raise ValueError("The approved interval needs at least three reachable 0.01 V settings")
        if not math.isfinite(settle_s) or settle_s < 0:
            raise ValueError("Heater settling time must be finite and nonnegative")
        if not math.isfinite(tolerance_v) or tolerance_v < 0.01:
            raise ValueError("Voltage tolerance must be at least the 0.01 V board resolution")
        if getattr(detector, "switch", None) is None:
            raise ValueError("Joint calibration requires the JDSU output selector")
        if tuple(sorted(detector.outputs)) != tuple(range(network.size)):
            raise ValueError("Joint calibration requires all device outputs")
        if getattr(detector, "unit", "mW") != "mW":
            raise ValueError("Joint calibration requires linear power in mW")
        uncertainty = getattr(detector, "power_uncertainty", None)
        if uncertainty is not None:
            if (len(uncertainty) != 2 or any(not math.isfinite(float(v)) or v < 0 for v in uncertainty)):
                raise ValueError("Meter uncertainty must have finite nonnegative absolute and relative bounds")
            uncertainty = tuple(float(v) for v in uncertainty)
        self.controller, self.detector, self.network = controller, detector, network
        self.low, self.high = self._low_tick / 100, self._high_tick / 100
        self.voltages = tuple(self._command(value) for value in requested)
        self.settle_s, self.tolerance_v = float(settle_s), float(tolerance_v)
        self.on_progress, self.stop_event, self.sleep = on_progress, stop_event, sleep
        self.power_uncertainty = uncertainty
        self.dark_offsets_mw = [0.0] * network.size
        self.noise_mw = [0.0] * network.size
        self.history = []
        self.completed_reads = 0
        self.selector_selections = 0
        self.started = time.monotonic()
        self._source_verified = None
        self._references = {}
        self._expected_references = {}
        # Best power seen at each (input, expected output) pair. Near a correct
        # table this is input power times output coupling; see output_coupling.
        self.best_expected_mw = {}
        self.latest_name = None
        self.latest_diagnostics = {
            "read_attempts": [], "profiles": self.history, "power_uncertainty": uncertainty,
            "dark": None, "active_measurement": None, "completed_reads": 0,
            "selector_selections": 0,
        }

    def _progress(self, phase, **values):
        event = {"phase": phase, "name": self.latest_name, "input": None,
                 "output": None, "voltage": None, "completed_reads": self.completed_reads,
                 "selector_selections": self.selector_selections,
                 "elapsed_s": time.monotonic() - self.started}
        event.update(values)
        if self.on_progress is not None:
            self.on_progress(event)

    def _command(self, voltage):
        if isinstance(voltage, bool):
            raise ValueError("A Boolean is not a heater voltage")
        voltage = float(voltage)
        if not math.isfinite(voltage) or not self.requested_low <= voltage <= self.requested_high:
            raise ValueError("Heater voltage is outside the approved calibration interval")
        tick = max(self._low_tick, min(self._high_tick, round(voltage * 100)))
        return tick / 100

    def _states(self, states):
        if set(states) != set(self.network.switches) or any(type(v) is not bool for v in states.values()):
            raise ValueError("A measurement needs a Boolean state for every switch")
        return dict(states)

    def _source_index(self, source):
        if type(source) is not int or not 0 <= source < self.network.size:
            raise ValueError("Input port is outside the device")
        return source

    def _table(self, states, estimates, overrides=None):
        self._states(states)
        if set(estimates) != set(self.network.switches):
            raise ValueError("A voltage estimate is required for every switch")
        # Validate both settings before any commands, including an unused state.
        table = {}
        for name in self.network.switches:
            pair = estimates[name]
            if not isinstance(pair, dict) or not {"cross", "bar"} <= set(pair):
                raise ValueError(f"Both cross and bar voltage estimates are required for {name}")
            checked = {state: self._command(pair[state]) for state in ("cross", "bar")}
            table[name] = checked["cross" if states[name] else "bar"]
        overrides = {} if overrides is None else dict(overrides)
        if not set(overrides) <= set(self.network.switches):
            raise ValueError("Voltage override names an unknown switch")
        table.update({name: self._command(value) for name, value in overrides.items()})
        return table

    def _drive(self, name, voltage):
        check_stop(self.stop_event)
        if getattr(self.controller, "applied_voltages", {}).get(name) != voltage:
            self.controller.drive_voltage(name, voltage)

    def _apply(self, table, source, phase):
        self._progress("background", input=source, measurement_phase=phase, status="applying")
        for name, voltage in table.items():
            self._drive(name, voltage)
        # Heaters only: the selector and the lasers wait for themselves in
        # select_output and light_only, so their settling is not repeated here.
        wait(max(self.settle_s, HEATER_SETTLE_S), self.stop_event, self.sleep)
        check_stop(self.stop_event)
        if self._source_verified != source or getattr(self.detector.lasers, "lit", None) != source:
            self._progress("laser", input=source, measurement_phase=phase, status="switching")
            self.detector.lasers.light_only(source, minimum_settle_s=5.0)
            self._source_verified = source
        check_stop(self.stop_event)

    def _sources(self, sources):
        """Distinct sources in order, starting with the one already lit."""
        order = list(dict.fromkeys(sources))
        lit = getattr(self.detector.lasers, "lit", None)
        if lit in order:
            order.remove(lit)
            order.insert(0, lit)
        return order

    def _select(self, output):
        check_stop(self.stop_event)
        select_output(self.detector.switch, output)
        self.selector_selections += 1
        self.latest_diagnostics["selector_selections"] = self.selector_selections
        check_stop(self.stop_event)

    def _read(self, source, output, voltage, phase, attempts):
        for attempt in range(1, 4):
            check_stop(self.stop_event)
            event = {"input": source, "output": output, "voltage": voltage,
                     "measurement_phase": phase, "attempt": attempt, "total_attempts": 3}
            self._progress("raw_read", **event, status="reading")
            error, value = None, None
            try:
                value = self.detector.read_power()
            except Exception as caught:
                error = caught
            self.completed_reads += 1
            self.latest_diagnostics["completed_reads"] = self.completed_reads
            try:
                number = float(value) if value is not None and not isinstance(value, bool) else None
            except (ValueError, TypeError, OverflowError):
                number = None
            finite = number is not None and math.isfinite(number)
            valid = finite and (number >= 0 or getattr(self.detector, "allow_negative_readings", False))
            retry = ((value is None and error is None) or getattr(error, "measurement_retryable", False))
            status = ("zero_offset" if valid and number < 0 else "valid" if valid else
                      "under_range" if retry else "invalid")
            record = {**event, "status": status, "power_mw": number if finite else None,
                      "elapsed_s": time.monotonic() - self.started}
            if not valid:
                record["raw_reading"] = str(error) if error is not None else str(value)
            attempts.append(record)
            self.latest_diagnostics["read_attempts"].append(record)
            self._progress("raw_read", **event, status=status, power_mw=record["power_mw"])
            check_stop(self.stop_event)
            if valid:
                return number
            if not retry or attempt == 3:
                label = f"input {source + 1}" if source is not None else "lasers off"
                raise MeasurementError(f"Unreadable power at {label}, output {output + 1}: "
                                       f"{record.get('raw_reading', status)}") from error
            wait(0.3, self.stop_event, self.sleep)
        raise AssertionError("Unreachable meter retry state")

    @staticmethod
    def _repeats(repeats):
        if type(repeats) is not int or not 1 <= repeats <= 99:
            raise ValueError("Use between 1 and 99 repeated meter readings")
        return repeats

    def initialise(self):
        """Measure all-off offsets once; caller has already opened the session."""
        return self.dark()

    def dark(self, repeats=3):
        repeats = self._repeats(repeats)
        check_stop(self.stop_event)
        self._progress("laser", measurement_phase="dark", status="switching_off")
        self.detector.lasers.dark(minimum_settle_s=5.0)
        self._source_verified = None
        record = {"kind": "dark", "input": None, "powers_mw": [None] * self.network.size,
                  "samples_mw": [[] for _ in range(self.network.size)], "attempts": [], "complete": False}
        self.latest_diagnostics["active_measurement"] = record
        self.history.append(record)
        for output in range(self.network.size):
            self._select(output)
            for _ in range(repeats):
                record["samples_mw"][output].append(self._read(None, output, None, "dark", record["attempts"]))
            center = median(record["samples_mw"][output])
            self.dark_offsets_mw[output] = center
            self.noise_mw[output] = 1.4826 * median(abs(value - center) for value in record["samples_mw"][output])
            record["powers_mw"][output] = center
        record.update(complete=True, offsets_mw=list(self.dark_offsets_mw), noise_mw=list(self.noise_mw))
        self.latest_diagnostics["dark"] = record
        return record

    def _new_profile(self, states, source, phase, expected=None, voltage=None):
        profile = {"kind": "profile", "input": source, "states": dict(states), "phase": phase,
                   "expected_output": expected, "voltage_v": voltage,
                   "powers_mw": [None] * self.network.size,
                   "raw_signed_powers_mw": [None] * self.network.size,
                   "samples_mw": [[] for _ in range(self.network.size)], "attempts": [],
                   "complete": False, "valid": False, "elapsed_s": time.monotonic() - self.started}
        self.history.append(profile)
        self.latest_diagnostics["active_measurement"] = profile
        return profile

    def _store(self, profile, output):
        raw = median(profile["samples_mw"][output])
        profile["raw_signed_powers_mw"][output] = raw
        corrected = raw - self.dark_offsets_mw[output]
        absolute = self.power_uncertainty[0] if self.power_uncertainty is not None else 0.0
        bound = max(absolute, 4 * self.noise_mw[output])
        if corrected < -bound:
            raise MeasurementError(f"Negative power offset at output {output + 1} exceeds measured noise/uncertainty")
        # This is only a bounded, finite, measured offset. Missing readings never
        # reach this projection or the objective.
        profile["powers_mw"][output] = max(0.0, corrected)

    def _noise_bound(self):
        absolute = self.power_uncertainty[0] if self.power_uncertainty is not None else 0.0
        return sum(max(absolute, 4 * noise) for noise in self.noise_mw)

    def _finish(self, profile, require_light=True):
        """Totals and the raw leakage fraction.

        Port losses on a real chip are unequal, so one configuration can send
        almost all light into a weakly coupled output. Scans and verification
        therefore accept dim profiles (``require_light=False``) and judge them
        against their context instead of aborting the run.
        """
        powers = profile["powers_mw"]
        if any(value is None for value in powers):
            raise MeasurementError("Incomplete output profile")
        total = sum(powers)
        noise_bound = self._noise_bound()
        profile.update(total_power_mw=total, noise_bound_mw=noise_bound,
                       power_uncertainty=self.power_uncertainty, complete=True)
        if total <= noise_bound or total <= 0:
            if require_light:
                raise MeasurementError("No resolved optical power above the dark/noise bound")
            profile.update(wrong_power_mw=None, objective=1.0, loss=1.0, valid=True, dim=True,
                           finished_elapsed_s=time.monotonic() - self.started)
            return profile
        target = profile["expected_output"]
        if target is not None:
            wrong = sum(power for index, power in enumerate(powers) if index != target)
            profile.update(wrong_power_mw=wrong, objective=wrong / total, loss=wrong / total)
        profile["valid"] = True
        profile["finished_elapsed_s"] = time.monotonic() - self.started
        return profile

    def profile(self, states, source, estimates, phase="verification", overrides=None, repeats=1):
        states, source = self._states(states), self._source_index(source)
        table, repeats = self._table(states, estimates, overrides), self._repeats(repeats)
        expected = self.network.mapping(states)[source]
        record = self._new_profile(states, source, phase, expected)
        record["voltages_v"] = dict(table)
        self._apply(table, source, phase)
        for output in range(self.network.size):
            self._select(output)
            for _ in range(repeats):
                record["samples_mw"][output].append(self._read(source, output, None, phase, record["attempts"]))
            self._store(record, output)
        return self._finish(record)

    def batch(self, contexts, estimates, phase="verification", repeats=3):
        """Read many configurations with six selector moves per distinct input.

        Backgrounds are reapplied and thermally settled for every reading.
        Results retain the caller's context order even though acquisition is
        grouped by input and output to avoid expensive selector transitions.
        """
        repeats = self._repeats(repeats)
        prepared = []
        for index, context in enumerate(contexts):
            states = self._states(context["states"])
            source = self._source_index(context["input"])
            expected = self._source_index(context["expected_output"])
            table = self._table(states, estimates)
            alternative = context.get("alternative_output")
            if alternative is not None:
                self._source_index(alternative)
            prepared.append((index, states, source, expected, alternative, table))
        records = []
        for index, states, source, expected, alternative, table in prepared:
            record = self._new_profile(states, source, phase, expected)
            record.update(context_index=index, voltages_v=dict(table), alternative_output=alternative)
            records.append(record)
        self.latest_diagnostics["active_batch"] = records
        for source in self._sources(entry[2] for entry in prepared):
            selected = [entry for entry in prepared if entry[2] == source]
            # Establish this source once before reading its first output.
            self._apply(selected[0][5], source, phase)
            for output in range(self.network.size):
                self._select(output)
                for index, states, _, expected, alternative, table in selected:
                    record = records[index]
                    self.latest_diagnostics["active_measurement"] = record
                    self._apply(table, source, phase)
                    for _ in range(repeats):
                        record["samples_mw"][output].append(self._read(source, output, None, phase, record["attempts"]))
                    self._store(record, output)
        return [self._finish(record, require_light=False) for record in records]

    def reset_references(self):
        """Forget per-context reference powers before the next switch.

        Fiber coupling drifts by several dB over hours; a reference kept from
        before a drop would make every later point look like leakage.
        """
        self._expected_references.clear()

    def output_coupling(self):
        """Relative coupling of each output (brightest 1), from a rank-one fit.

        log P(input, output) = log a_input + log eta_output over the best
        expected-output powers. Medians make the fit robust to a pair whose
        best reading was still misrouted. Outputs never seen keep 1.0.
        """
        pairs = {pair: math.log(power) for pair, power in self.best_expected_mw.items() if power > 0}
        size = self.network.size
        sources, outputs = [0.0] * size, [0.0] * size
        for _ in range(20):
            for source in range(size):
                values = [value - outputs[o] for (s, o), value in pairs.items() if s == source]
                if values:
                    sources[source] = median(values)
            for output in range(size):
                values = [value - sources[s] for (s, o), value in pairs.items() if o == output]
                if values:
                    outputs[output] = median(values)
        seen = {o for _, o in pairs}
        top = max((outputs[o] for o in seen), default=0.0)
        return [math.exp(outputs[o] - top) if o in seen else 1.0 for o in range(size)]

    def line(self, name, voltages, contexts, estimates, phase="search", repeats=1):
        if name not in self.network.switches:
            raise ValueError("Unknown switch for voltage scan")
        grid = tuple(self._command(value) for value in voltages)
        if not grid:
            raise ValueError("A voltage scan needs at least one point")
        repeats = self._repeats(repeats)
        # Preflight the entire block before moving a single instrument.
        prepared = []
        for context in contexts:
            states = self._states(context["states"])
            source = self._source_index(context["input"])
            expected = self._source_index(context["expected_output"])
            table = self._table(states, estimates)
            table.pop(name)
            prepared.append((states, source, expected, table))
        if not prepared:
            raise ValueError("A voltage scan needs at least one routing context")
        self.latest_name = name
        results = [{"voltage_v": voltage, "objective": None, "valid": False, "profiles": []}
                   for voltage in grid]
        self.latest_diagnostics["active_line"] = {"name": name, "phase": phase, "points": results}
        measured = []
        for states, source, expected, table in prepared:
            profiles = [self._new_profile(states, source, phase, expected, voltage) for voltage in grid]
            for result, profile in zip(results, profiles):
                profile["voltages_v"] = {**table, name: result["voltage_v"]}
                result["profiles"].append(profile)
            measured.append((states, source, expected, table, profiles))
        # Only the expected output of each configuration is read: one laser
        # change per input and one selector move per distinct expected output.
        # Light routed anywhere else, including a lossy or unread port, shows
        # up as missing from that output. Verification still reads all six.
        for source in self._sources(entry[1] for entry in measured):
            selected = [entry for entry in measured if entry[1] == source]
            self._apply(selected[0][3], source, phase)
            for output in sorted({entry[2] for entry in selected}):
                self._select(output)
                for states, _, expected, table, profiles in selected:
                    if expected != output:
                        continue
                    self._apply(table, source, phase)
                    for voltage, profile in zip(grid, profiles):
                        self.latest_diagnostics["active_measurement"] = profile
                        self._drive(name, voltage)
                        wait(self.settle_s, self.stop_event, self.sleep)
                        for _ in range(repeats):
                            profile["samples_mw"][output].append(self._read(source, output, voltage, phase, profile["attempts"]))
                        self._store(profile, output)
        for states, source, expected, table, profiles in measured:
            pair = (source, expected)
            best = max(profile["powers_mw"][expected] for profile in profiles)
            self.best_expected_mw[pair] = max(self.best_expected_mw.get(pair, 0.0), best)
        brightest = max(self.best_expected_mw.values(), default=0.0)
        absolute = self.power_uncertainty[0] if self.power_uncertainty is not None else 0.0
        for states, source, expected, table, profiles in measured:
            key = (name, source, tuple(sorted(states.items())))
            # Score by the power reaching the expected output relative to the
            # best seen in this context. Unlike wrong/total this is unaffected
            # by unequal output coupling. A context whose expected output never
            # rises clearly above the meter floor carries no information.
            reference = max(self._expected_references.get(key, 0.0),
                            max(profile["powers_mw"][expected] for profile in profiles))
            self._expected_references[key] = reference
            floor = max(20 * max(absolute, 4 * self.noise_mw[expected]), 0.001 * brightest)
            informative = reference > floor
            for profile in profiles:
                share = min(1.0, max(0.0, profile["powers_mw"][expected]) / reference) if informative else None
                profile.update(expected_reference_mw=reference, informative=informative, complete=True,
                               valid=True, objective=None if share is None else 1.0 - share,
                               loss=None if share is None else 1.0 - share,
                               finished_elapsed_s=time.monotonic() - self.started)
        for result in results:
            values = [profile["objective"] for profile in result["profiles"] if profile["objective"] is not None]
            result["objective"] = sum(values) / len(values) if values else None
            result["valid"] = bool(values)
        if not any(result["valid"] for result in results):
            raise MeasurementError(f"{name}: no measurable light at any expected output; "
                                   "check the lasers and output fibers")
        self._progress("scan_complete", measurement_phase=phase, status="complete", points=len(results))
        return results
