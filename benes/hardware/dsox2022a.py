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


class DSOX2022APowerMeter:
    """Read the mean detector voltage from a DSO-X 2022A waveform.

    The public methods intentionally match the old Arduino meter where the
    measurement code needs them.  ``raw_mean`` is now volts at the selected
    oscilloscope channel rather than Arduino ADC counts.
    """

    supports_timed_events = True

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

    def _configure_waveform_transfer(self) -> None:
        scope = self._require_scope()
        channel = self.settings["channel"]
        scope.write(":TIMebase:MODE MAIN")
        scope.write(f":WAVeform:SOURce CHANnel{channel}")
        scope.write(":WAVeform:FORMat BYTE")
        scope.write(":WAVeform:UNSigned 1")
        scope.write(":WAVeform:POINts:MODE RAW")
        scope.write(f":WAVeform:POINts {self.settings['points']}")

    def _waveform_volts(self) -> tuple[list[float], list[float]]:
        scope = self._require_scope()
        self._configure_waveform_transfer()
        preamble = scope.query_ascii_values(":WAVeform:PREamble?")
        if len(preamble) < 10:
            raise RuntimeError(f"DSO-X returned an incomplete waveform preamble ({len(preamble)} fields)")
        raw = scope.query_binary_values(
            ":WAVeform:DATA?", datatype="B", is_big_endian=False, container=list,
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
        scope.write(":TRIGger:SWEep AUTO")
        scope.write(f":DIGitize CHANnel{self.settings['channel']}")
        scope.query("*OPC?")
        return self._waveform_volts()

    def read_current_power(self, ceiling_override: float | None = None,
                           range_tracking_mode: str | None = None,
                           ignore_jumps: bool = False) -> PowerReading:
        del range_tracking_mode, ignore_jumps
        with self._read_lock:
            duration = float(self.settings["duration"])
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

    def capture_with_events(self, total_s: float, events, stop=None, progress=None) -> dict:
        """Capture the post-trigger waveform while executing timed heater actions.

        The scope is armed with twice the requested span and force-triggered at
        the centre, leaving approximately ``total_s`` of post-trigger record.
        Event indices are derived from the waveform sample interval.
        """
        if not math.isfinite(total_s) or total_s <= 0:
            raise ValueError("Capture duration must be positive and finite")
        scheduled = sorted(events, key=lambda event: event[0])
        if any(not 0 <= float(when) <= total_s for when, _action in scheduled):
            raise ValueError("Timed events must fall within the capture duration")
        with self._read_lock:
            if self._calibration_capture:
                raise RuntimeError("The DSO-X is busy with a calibration capture")
            scope = self._require_scope()
            scope.timeout = max(5000, int(total_s * 4000 + 3000))
            scope.write(":STOP")
            scope.write(":TIMebase:MODE MAIN")
            scope.write(f":TIMebase:RANGe {2 * total_s:.12g}")
            scope.write(":TIMebase:POSition 0")
            scope.write(":TRIGger:SWEep NORMal")
            scope.write(":SINGle")
            time.sleep(min(0.02, total_s / 20))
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
                    scope.write(":STOP")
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
                scope.query("*OPC?")
            times, values = self._waveform_volts()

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
            "jump_indices": [],
            "events": marks,
            "elapsed_s": elapsed_s,
            "sample_period_s": period,
            "skipped_bytes": 0,
        }
