"""Agilent/Keysight DSO-X 2022A waveform reader used as the optical detector."""

from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from typing import Callable

from benes.hardware.power_meter import PowerReading, RANGE_TRACKING_OFF
from benes.hardware.visa_resources import remember_default_resource_manager
from benes.paths import app_dir


AUTO_RESOURCE = "AUTO"
DEFAULT_POINTS = 1000
DEFAULT_CEILING_V = 10.0
EXPECTED_MODEL = "DSO-X 2022A"
MAX_POINTS = 1_000_000
MAX_SPAN_S = 500.0
# Timed (heater-event) captures are split into blocks of at most this length.
# Measured on the 2022A in high-resolution mode: a 1.05 s screen holds
# 26 250 points (40 us); 2.07 s holds 20 691 (100 us).
TIMED_BLOCK_S = 1.0
# The record runs a little past the requested span so USB latency of the
# force-trigger write never cuts the end of the schedule.
TIMED_SPAN_MARGIN = 1.05
MIN_V_PER_DIV = 0.001
MAX_V_PER_DIV = 5.0
MIN_FIT_SPAN_V = 0.02
CLIP_EDGE_FRACTION = 0.01


class DSOX2022APowerMeter:
    """Read the mean detector voltage from a DSO-X 2022A waveform.

    The public methods intentionally match the old Arduino meter where the
    measurement code needs them.  ``raw_mean`` is now volts at the selected
    oscilloscope channel rather than Arduino ADC counts.
    """

    supports_timed_events = True
    max_capture_s = TIMED_BLOCK_S

    def __init__(self, config_path: Path | None = None,
                 resource_manager_factory: Callable[[], object] | None = None):
        self.config_path = config_path or app_dir() / "benes_power_meter_config.json"
        self._resource_manager_factory = resource_manager_factory
        self.resource_manager = None
        self.scope = None
        self.identity = ""
        self.settings = self._load()
        self.last_reading: PowerReading | None = None
        self._calibration_capture = False
        self._read_lock = threading.RLock()

    @staticmethod
    def _defaults() -> dict:
        return {
            "resource": AUTO_RESOURCE,
            "channel": 1,
            "duration": 0.10,
            "points": DEFAULT_POINTS,
            "scale": 1.0,
            "offset": 0.0,
            "unit": "V",
            "ceiling": DEFAULT_CEILING_V,
            # Kept for measurement code that checks the detector capabilities.
            # "raw" means a time-resolved detector waveform to the existing
            # calibration/transient code (as opposed to a scalar-only meter).
            "stream_format": "raw",
            "jump_guard_ms": 0.0,
            "range_tracking": RANGE_TRACKING_OFF,
        }

    def _load(self) -> dict:
        settings = self._defaults()
        if not self.config_path.exists():
            return settings
        try:
            stored = json.loads(self.config_path.read_text(encoding="utf-8"))
            # An Arduino configuration has no VISA resource.  Do not reuse its
            # count-to-power calibration for measurements that are now volts.
            if "resource" not in stored:
                return settings
            settings.update({name: stored[name] for name in settings if name in stored})
            self._validate_settings(settings)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return self._defaults()
        return settings

    @staticmethod
    def _validate_settings(settings: dict) -> None:
        if not str(settings.get("resource", "")).strip():
            raise ValueError("Enter AUTO or a VISA USB resource")
        if int(settings.get("channel", 0)) not in (1, 2):
            raise ValueError("The DSO-X 2022A channel must be 1 or 2")
        duration = float(settings.get("duration", 0))
        if not math.isfinite(duration) or not 0 < duration <= MAX_SPAN_S:
            raise ValueError(f"Acquisition span must be positive and no more than {MAX_SPAN_S:g} s")
        points = int(settings.get("points", 0))
        if not 100 <= points <= MAX_POINTS:
            raise ValueError(f"Waveform points must be between 100 and {MAX_POINTS:,}")
        for name in ("scale", "offset"):
            if not math.isfinite(float(settings.get(name, 0))):
                raise ValueError(f"DSO-X {name} must be finite")
        ceiling = float(settings.get("ceiling", 0))
        if not math.isfinite(ceiling) or ceiling <= 0:
            raise ValueError("The voltage ceiling must be positive and finite")

    def configure(self, resource: object, channel: object, duration: object, points: object,
                  scale: object, offset: object, unit: object,
                  ceiling: object = DEFAULT_CEILING_V) -> None:
        settings = {
            "resource": str(resource).strip(),
            "channel": int(channel),
            "duration": float(duration),
            "points": int(points),
            "scale": float(scale),
            "offset": float(offset),
            "unit": str(unit).strip() or "V",
            "ceiling": float(ceiling),
            "stream_format": "raw",
            "jump_guard_ms": 0.0,
            "range_tracking": RANGE_TRACKING_OFF,
        }
        self._validate_settings(settings)
        self.settings = settings
        self.save()

    def save(self) -> None:
        temp_path = self.config_path.with_suffix(self.config_path.suffix + ".tmp")
        temp_path.write_text(json.dumps(self.settings, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp_path.replace(self.config_path)

    def configure_acquisition(self, duration: object, points: object) -> None:
        """Change only the waveform window while keeping the open VISA session."""
        updated = dict(self.settings)
        updated["duration"] = float(duration)
        updated["points"] = int(points)
        self._validate_settings(updated)
        self.settings = updated
        self.save()

    @property
    def connected(self) -> bool:
        return self.scope is not None

    @property
    def full_scale(self) -> float:
        # Compatibility with range-selection code.  The scope's actual input
        # range is represented in volts by the preamble, not a fixed ADC code.
        return 1e9

    @property
    def ceiling(self) -> float:
        return float(self.settings["ceiling"])

    def _open_resource_manager(self):
        if self._resource_manager_factory is not None:
            return self._resource_manager_factory()
        try:
            import pyvisa
        except ImportError as error:
            raise RuntimeError("PyVISA is required to connect the DSO-X 2022A") from error
        return remember_default_resource_manager(pyvisa.ResourceManager())

    def _close_private_resource_manager(self, manager) -> None:
        if manager is not None and self._resource_manager_factory is not None:
            manager.close()

    @staticmethod
    def _is_expected_scope(identity: str) -> bool:
        normalized = identity.upper().replace("DSOX", "DSO-X ")
        return EXPECTED_MODEL in normalized

    def _discover_resource(self, manager) -> str:
        try:
            resources = manager.list_resources()
        except Exception as error:
            raise RuntimeError(
                "VISA discovery failed. Enter the scope's full USB resource instead of AUTO"
            ) from error
        attempted = []
        for resource in resources:
            if not str(resource).upper().startswith("USB"):
                continue
            attempted.append(str(resource))
            candidate = None
            try:
                candidate = manager.open_resource(resource)
                candidate.timeout = 3000
                identity = candidate.query("*IDN?").strip()
                if self._is_expected_scope(identity):
                    return str(resource)
            except Exception:
                pass
            finally:
                if candidate is not None:
                    try:
                        candidate.close()
                    except Exception:
                        pass
        detail = f" USB instruments checked: {', '.join(attempted)}." if attempted else ""
        raise RuntimeError(f"No DSO-X 2022A was found by VISA.{detail}")

    def connect(self) -> None:
        if self.connected:
            return
        manager = self._open_resource_manager()
        scope = None
        try:
            resource = self.settings["resource"]
            if resource.upper() == AUTO_RESOURCE:
                resource = self._discover_resource(manager)
            scope = manager.open_resource(resource)
            scope.timeout = max(5000, int(self.settings["duration"] * 4000 + 3000))
            # Keep PyVISA's conservative USBTMC chunk size.  This firmware
            # rejects oversized read requests even for short ASCII replies.
            scope.write_termination = "\r\n"
            # USBTMC signals the end of each response itself.  Enabling VISA's
            # term-character mode makes some older 2000-X firmware report an
            # input protocol violation after an interrupted transfer.
            scope.read_termination = None
            # Recover cleanly if a previous process was interrupted halfway
            # through a binary block transfer.
            try:
                scope.clear()
            except Exception:
                pass
            identity = scope.query("*IDN?").strip()
            if not self._is_expected_scope(identity):
                raise RuntimeError(f"VISA resource is not a DSO-X 2022A: {identity or 'no identity returned'}")
            self.resource_manager = manager
            self.scope = scope
            self.identity = identity
            if self.settings["resource"] != resource:
                self.settings["resource"] = resource
                self.save()
            self._configure_waveform_transfer()
        except Exception:
            if scope is not None:
                try:
                    scope.close()
                except Exception:
                    pass
            try:
                self._close_private_resource_manager(manager)
            except Exception:
                pass
            raise

    def disconnect(self) -> None:
        self.cancel_pending_io()
        with self._read_lock:
            scope, manager = self.scope, self.resource_manager
            self.scope = None
            self.resource_manager = None
            self.identity = ""
            self._calibration_capture = False
            if scope is not None:
                try:
                    scope.close()
                finally:
                    self._close_private_resource_manager(manager)

    def cancel_pending_io(self) -> None:
        """Abort a blocked USBTMC transfer without waiting for the read lock."""
        scope = self.scope
        if scope is not None:
            try:
                scope.clear()
            except Exception:
                # The transfer may already have completed or the cable may be gone.
                pass

    def _require_scope(self):
        if self.scope is None:
            raise RuntimeError("Connect the DSO-X 2022A first")
        return self.scope

    def _configure_waveform_transfer(self, points: int | str | None = None) -> None:
        scope = self._require_scope()
        channel = self.settings["channel"]
        scope.write(":TIMebase:MODE MAIN")
        scope.write(f":WAVeform:SOURce CHANnel{channel}")
        # 16-bit transfer: BYTE would truncate high-resolution acquisitions
        # back to the raw 8-bit ADC codes.
        scope.write(":WAVeform:FORMat WORD")
        scope.write(":WAVeform:BYTeorder LSBFirst")
        scope.write(":WAVeform:UNSigned 1")
        scope.write(":WAVeform:POINts:MODE RAW")
        if points is None:
            points = self.settings["points"]
        # "MAXimum" returns the whole stored record.
        scope.write(f":WAVeform:POINts {points if isinstance(points, str) else int(points)}")

    def _waveform_volts(self, points: int | str | None = None) -> tuple[list[float], list[float]]:
        scope = self._require_scope()
        self._configure_waveform_transfer(points)
        preamble = scope.query_ascii_values(":WAVeform:PREamble?")
        if len(preamble) < 10:
            raise RuntimeError(f"DSO-X returned an incomplete waveform preamble ({len(preamble)} fields)")
        raw = scope.query_binary_values(
            ":WAVeform:DATA?", datatype="H", is_big_endian=False, container=list,
        )
        if not raw:
            raise RuntimeError("DSO-X returned an empty waveform")
        x_increment, x_origin, x_reference = preamble[4:7]
        y_increment, y_origin, y_reference = preamble[7:10]
        times = [x_origin + (index - x_reference) * x_increment for index in range(len(raw))]
        volts = [(sample - y_reference) * y_increment + y_origin for sample in raw]
        return times, volts

    def _acquire(self, duration: float) -> tuple[list[float], list[float]]:
        scope = self._require_scope()
        scope.timeout = max(5000, int(duration * 4000 + 3000))
        scope.write(":TIMebase:MODE MAIN")
        scope.write(f":TIMebase:RANGe {duration:.12g}")
        # Undo a timed capture's left-edge trigger placement.
        scope.write(":TIMebase:REFerence CENTer")
        scope.write(":TIMebase:POSition 0")
        scope.write(":TRIGger:SWEep AUTO")
        scope.write(f":DIGitize CHANnel{self.settings['channel']}")
        scope.query("*OPC?")
        return self._waveform_volts()

    def read_current_power(self, ceiling_override: float | None = None,
                           range_tracking_mode: str | None = None,
                           ignore_jumps: bool = False,
                           duration_s: float | None = None) -> PowerReading:
        """Acquire and average a waveform, optionally using a shorter temporary span.

        ``duration_s`` does not change the saved acquisition span.  It is used by
        lightweight displays that must not inherit a long transient-capture window.
        """
        del range_tracking_mode, ignore_jumps
        with self._read_lock:
            duration = float(self.settings["duration"] if duration_s is None else duration_s)
            if not math.isfinite(duration) or not 0 < duration <= MAX_SPAN_S:
                raise ValueError(f"Acquisition span must be positive and no more than {MAX_SPAN_S:g} s")
            _times, samples = self._acquire(duration)
            ceiling = self.ceiling if ceiling_override is None else float(ceiling_override)
            if not math.isfinite(ceiling) or ceiling <= 0:
                raise ValueError("Voltage ceiling must be positive and finite")
            finite = [sample for sample in samples if math.isfinite(sample)]
            clean = [sample for sample in finite if abs(sample) < ceiling]
            rejected = len(samples) - len(clean)
            if not clean:
                raise RuntimeError("The DSO-X waveform contains no samples below the configured voltage ceiling")
            raw_mean = sum(clean) / len(clean)
            reading = PowerReading(
                value=raw_mean * self.settings["scale"] + self.settings["offset"],
                unit=self.settings["unit"],
                raw_mean=raw_mean,
                sample_count=len(clean),
                rejected_count=rejected,
                sample_rate_hz=len(samples) / duration,
            )
            self.last_reading = reading
            return reading

    def read_waveform(self) -> tuple[list[float], list[float]]:
        """Acquire one configured time span and return ``(seconds, volts)``."""
        with self._read_lock:
            return self._acquire(float(self.settings["duration"]))

    def begin_calibration_curve(self) -> None:
        self._calibration_capture = True

    def end_calibration_curve(self) -> None:
        self._calibration_capture = False

    def start_stream(self) -> None:
        self._require_scope()

    def stop_stream(self) -> None:
        return

    def read_timed_samples(self, duration: float, reset_buffer: bool = True):
        del reset_buffer
        with self._read_lock:
            times, values = self._acquire(float(duration))
        period = times[1] - times[0] if len(times) > 1 else None
        return [(value, False) for value in values], {"sample_period_s": period}

    # -- vertical range ------------------------------------------------------

    def vertical_state(self) -> tuple[float, float]:
        """Return the detector channel's ``(volts/div, offset volts)``."""
        scope = self._require_scope()
        channel = self.settings["channel"]
        return (float(scope.query(f":CHANnel{channel}:SCALe?")),
                float(scope.query(f":CHANnel{channel}:OFFSet?")))

    def restore_vertical(self, state: tuple[float, float]) -> None:
        with self._read_lock:
            self._set_vertical(*state)

    def _set_vertical(self, scale: float, offset: float) -> None:
        scope = self._require_scope()
        channel = self.settings["channel"]
        scale = min(MAX_V_PER_DIV, max(MIN_V_PER_DIV, float(scale)))
        # Scale first: the allowed offset range depends on it.
        scope.write(f":CHANnel{channel}:SCALe {scale:.6g}")
        scope.write(f":CHANnel{channel}:OFFSet {float(offset):.6g}")

    @staticmethod
    def _clipped_count(values, state: tuple[float, float]) -> int:
        """Samples at (or within 1 % of) the top or bottom of the 8-division screen."""
        scale, offset = state
        span = 8 * scale
        top = offset + span / 2 - CLIP_EDGE_FRACTION * span
        bottom = offset - span / 2 + CLIP_EDGE_FRACTION * span
        return sum(1 for value in values if not math.isfinite(value) or value >= top or value <= bottom)

    def fit_vertical(self, values, clipped: bool = False) -> bool:
        """Re-centre the detector channel on ``values``; return whether it changed.

        ``clipped`` widens the range at least four times, because a clipped
        trace under-reports its own span.  Otherwise the range only tightens,
        and only when the signal uses less than half of the screen, leaving
        the signal about 40 % of the screen height.
        """
        finite = [value for value in values if math.isfinite(value)]
        if not finite:
            return False
        low, high = min(finite), max(finite)
        with self._read_lock:
            scale, _offset = self.vertical_state()
            if clipped:
                if scale >= MAX_V_PER_DIV:
                    return False
                new_scale = max(scale * 4, (high - low) * 2 / 8)
            else:
                span = max((high - low) * 2.5, MIN_FIT_SPAN_V)
                if span >= 8 * scale / 2:
                    return False
                new_scale = span / 8
            self._set_vertical(new_scale, (high + low) / 2)
        return True

    def prepare_timed_capture(self, attempts: int = 5) -> None:
        """Fit the vertical range around the present (heaters idle) signal.

        The fit is tight; a timed capture that clips is widened and repeated
        by the caller (see ``benes.measurements.timed_capture``).
        """
        with self._read_lock:
            for _attempt in range(attempts):
                _times, values = self._acquire(0.05)
                if not self._clipped_count(values, self.vertical_state()):
                    self.fit_vertical(values)
                    return
                if not self.fit_vertical(values, clipped=True):
                    break
        raise RuntimeError("The detector signal clips the DSO-X screen even at the widest vertical range")

    # -- timed capture -------------------------------------------------------

    def _query_int(self, command: str) -> int:
        return int(float(self._require_scope().query(command).strip()))

    def _wait_for(self, condition, timeout_s: float, message: str) -> None:
        deadline = time.perf_counter() + timeout_s
        while not condition():
            if time.perf_counter() >= deadline:
                raise RuntimeError(message)
            time.sleep(0.01)

    def capture_with_events(self, total_s: float, events, stop=None, progress=None) -> dict:
        """Capture ``total_s`` of waveform from a forced trigger while firing timed heater actions.

        The trigger sits at the left edge of the record, so the scope needs no
        pre-trigger fill: it arms at once and t = 0 is the force-trigger
        write.  (A centred trigger would only fire after half the window had
        been recorded, putting every heater edge in the discarded half.)
        Acquisition is high-resolution with 16-bit transfer of the whole
        record.  The scope is stopped once the span has elapsed (``*OPC?``
        does not wait for a ``:SINGle`` acquisition) and ``:TER?`` confirms
        the trigger.  ``clipped_count`` reports samples
        at the edge of the screen.  Long schedules should go through
        ``benes.measurements.timed_capture.capture_schedule``, which splits
        them into ``max_capture_s`` blocks.
        """
        if not math.isfinite(total_s) or total_s <= 0:
            raise ValueError("Capture duration must be positive and finite")
        span = total_s * TIMED_SPAN_MARGIN
        if span > MAX_SPAN_S:
            raise ValueError(
                f"A timed DSO-X capture must be no longer than {MAX_SPAN_S / TIMED_SPAN_MARGIN:.4g} s; "
                "reduce the cycle count or half-period")
        scheduled = sorted(events, key=lambda event: event[0])
        if any(not 0 <= float(when) <= total_s for when, _action in scheduled):
            raise ValueError("Timed events must fall within the capture duration")
        with self._read_lock:
            if self._calibration_capture:
                raise RuntimeError("The DSO-X is busy with a calibration capture")
            scope = self._require_scope()
            vertical = self.vertical_state()
            trigger_source = scope.query(":TRIGger:EDGE:SOURce?").strip()
            scope.timeout = max(5000, int(span * 4000 + 3000))
            try:
                scope.write(":STOP")
                scope.write(":TIMebase:MODE MAIN")
                scope.write(":ACQuire:TYPE HRESolution")
                scope.write(f":TIMebase:RANGe {span:.12g}")
                # Reference one division from the left, delayed by one
                # division: the screen starts exactly at the trigger.
                scope.write(":TIMebase:REFerence LEFT")
                scope.write(f":TIMebase:POSition {span / 10:.12g}")
                scope.write(":TRIGger:SWEep NORMal")
                # With a CH1 edge trigger this firmware (01.21) never arms
                # after the vertical range changes; the forced trigger does
                # not need a source, and the open EXT input never fires.
                scope.write(":TRIGger:EDGE:SOURce EXTernal")
                # Reading the latched arm/trigger events clears them.
                scope.query(":TER?")
                scope.query(":AER?")
                scope.write(":SINGle")
                self._wait_for(lambda: self._query_int(":AER?") == 1, 5.0 + span,
                               "The DSO-X did not arm for the timed capture")
                scope.write(":TRIGger:FORCe")
                start = time.perf_counter()
                fired_at = []
                pending = 0
                next_progress = start + 0.25
                cancelled = False
                while True:
                    now = time.perf_counter()
                    elapsed = now - start
                    if stop is not None and stop.is_set():
                        cancelled = True
                        break
                    while pending < len(scheduled) and elapsed >= scheduled[pending][0]:
                        scheduled[pending][1]()
                        fired_at.append(time.perf_counter() - start)
                        pending += 1
                        now = time.perf_counter()
                        elapsed = now - start
                    if elapsed >= total_s:
                        break
                    if progress is not None and now >= next_progress:
                        progress(elapsed, 0)
                        next_progress = now + 0.25
                    time.sleep(min(0.001, max(0.0, total_s - elapsed)))
                if not cancelled:
                    # The scope keeps acquiring ~2x the screen after the
                    # trigger; once the screen span is recorded, stopping
                    # leaves the same complete record and saves seconds.
                    remaining = span + 0.1 - (time.perf_counter() - start)
                    if remaining > 0:
                        time.sleep(remaining)
                scope.write(":STOP")
                self._wait_for(lambda: not self._query_int(":OPERegister:CONDition?") & 8, 5.0,
                               "The DSO-X timed capture did not stop")
                if not cancelled and self._query_int(":TER?") != 1:
                    raise RuntimeError("The DSO-X never triggered; the forced trigger was not accepted")
                times, values = self._waveform_volts("MAXimum")
            finally:
                try:
                    scope.write(f":TRIGger:EDGE:SOURce {trigger_source}")
                except Exception:
                    pass

        if len(times) > 1:
            period = abs(times[1] - times[0])
        else:
            period = None
        first = min(range(len(times)), key=lambda index: abs(times[index])) if times else 0
        post_values = values[first:]
        if period:
            post_values = post_values[:max(1, round(total_s / period))]
            marks = [(min(len(post_values), max(0, round(elapsed / period))), elapsed)
                     for elapsed in fired_at]
        else:
            marks = [(0, elapsed) for elapsed in fired_at]
        elapsed_s = min(total_s, time.perf_counter() - start)
        return {
            "values": post_values,
            "signal_unit": "V",
            "detector": "DSO-X 2022A",
            "jump_indices": [],
            "events": marks,
            "elapsed_s": elapsed_s,
            "sample_period_s": period,
            "skipped_bytes": 0,
            "clipped_count": self._clipped_count(post_values, vertical),
            "volts_per_div": vertical[0],
        }
