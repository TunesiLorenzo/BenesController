"""Persistent bridge between the Beneš GUI and VoltageTuner's board API."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Callable

from benes.core.heater_circuit import DEFAULT_CIRCUIT
from benes.core.heater_setup import BREAK_CURRENT_DENSITY, SAFE_CURRENT_DENSITY, HeaterDevice, voltage_limit
from benes.paths import app_dir, sibling_module_path


DEFAULT_PORT = "COM4"
OFFCHIP_KEYS = ("lead", "pad", "common")
DEFAULT_BAUD = 115200


def validate_voltage(value: object) -> float:
    """Return a board-safe voltage, using VoltageTuner's -10 to +10 V limits."""
    voltage = float(value)
    if not math.isfinite(voltage):
        raise ValueError("Voltage must be finite")
    return min(10.0, max(-10.0, voltage))


class BenesVoltageController:
    """Own the persisted MZI configuration and the optional serial-board link."""

    def __init__(
        self,
        switch_names: tuple[str, ...] | list[str],
        config_path: Path | None = None,
        board_factory: Callable[..., object] | None = None,
        unsafe_voltage_authorizer: Callable[[str, float], bool] | None = None,
        current_density_authorizer: Callable[[str, float, float], bool] | None = None,
    ):
        self.switch_names = tuple(switch_names)
        self.config_path = config_path or app_dir() / "benes_voltage_config.json"
        self._board_factory = board_factory
        self.unsafe_voltage_authorizer = unsafe_voltage_authorizer
        # Asked with (name, voltage, safe limit) before exceeding the safe current density.
        self.current_density_authorizer = current_density_authorizer
        self.board = None
        self.applied_voltages: dict[str, float] = {}
        self.load_error = ""
        self.settings = self._load()

    def _defaults(self) -> dict:
        # Reserve pin 8 for the electrical monitor on new configurations.
        pins = [pin for pin in range(16) if pin != 8]
        return {
            "port": DEFAULT_PORT,
            "baud": DEFAULT_BAUD,
            "mapping": {name: pins[index] if index < len(pins) else None
                        for index, name in enumerate(self.switch_names)},
            "voltage": {name: 0.0 for name in self.switch_names},
            "calibration": {name: {"straight": None, "cross": None} for name in self.switch_names},
            # Per-pin heater data: I = V / R_total and heater power = I^2 * R_heater.
            # Pins without an R heater use the default; a blank R total equals R heater.
            "heater_resistance_ohm": {},
            "default_heater_resistance_ohm": None,
            "total_resistance_ohm": {},
            # Worst peak current density per volt [mA/µm²/V], for the voltage limits.
            "current_density_per_v": {},
            "heater_device": {},
            # Device table from the last GDS_heater CSV import.
            "imported_heaters": {},
            # GDS_heater shared-ground netlist; None uses DEFAULT_CIRCUIT.
            "heater_circuit": None,
            # Off the chip [Ω]: each + lead, each ground pad to the shared node, and that node to the DAC ground.
            "offchip_ohm": dict.fromkeys(OFFCHIP_KEYS, 0.0),
        }

    def _load(self) -> dict:
        settings = self._defaults()
        if not self.config_path.exists():
            return settings
        try:
            stored = json.loads(self.config_path.read_text(encoding="utf-8"))
            settings["port"] = str(stored.get("port", settings["port"]))
            settings["baud"] = int(stored.get("baud", settings["baud"]))
            for name in self.switch_names:
                pin = stored.get("mapping", {}).get(name, settings["mapping"][name])
                settings["mapping"][name] = self._validate_pin(pin, allow_none=True)
                settings["voltage"][name] = validate_voltage(stored.get("voltage", {}).get(name, 0.0))
                calibration = stored.get("calibration", {}).get(name, {})
                settings["calibration"][name] = {
                    state: self._optional_voltage(calibration.get(state))
                    for state in ("straight", "cross")
                }
            self._ensure_unique_pins(settings["mapping"])
            for key in ("heater_resistance_ohm", "total_resistance_ohm", "current_density_per_v"):
                settings[key] = {
                    str(self._validate_pin(int(pin))): self._optional_resistance(value)
                    for pin, value in stored.get(key, {}).items()
                    if value is not None
                }
            settings["heater_device"] = {
                str(self._validate_pin(int(pin))): str(value)
                for pin, value in stored.get("heater_device", {}).items() if value
            }
            settings["imported_heaters"] = {
                str(name): {key: self._optional_resistance(device.get(key))
                            for key in ("r_total_ohm", "r_heater_ohm", "j_peak_per_v")}
                for name, device in stored.get("imported_heaters", {}).items()
            }
            settings["default_heater_resistance_ohm"] = self._optional_resistance(
                stored.get("default_heater_resistance_ohm"))
            circuit = stored.get("heater_circuit")
            settings["heater_circuit"] = str(circuit) if circuit else None
            settings["offchip_ohm"] = self._offchip(stored.get("offchip_ohm", {}))
            return settings
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            self.load_error = f"Could not read {self.config_path.name}: {error}. Defaults are in use."
            return self._defaults()

    @staticmethod
    def _optional_voltage(value: object) -> float | None:
        return None if value in (None, "") else validate_voltage(value)

    @staticmethod
    def _optional_resistance(value: object) -> float | None:
        if value is None or str(value).strip() == "":
            return None
        resistance = float(value)
        if not math.isfinite(resistance) or resistance <= 0:
            raise ValueError("Heater resistances and current densities must be positive numbers")
        return resistance

    def set_heater_resistances(self, per_pin: dict[int, object], default: object) -> None:
        """Store per-pin heater resistances; blank values fall back to the default."""
        self.set_heater_parameters({pin: {"r_heater": value} for pin, value in per_pin.items()}, default)

    def set_heater_parameters(self, per_pin: dict[int, dict], default: object) -> None:
        """Store per-pin heater data; keys left out of a pin's entry are unchanged.

        Entry keys are ``r_heater``, ``r_total``, ``j_per_v`` and ``device``;
        a blank value clears that pin's value.
        """
        keys = {"r_heater": "heater_resistance_ohm", "r_total": "total_resistance_ohm",
                "j_per_v": "current_density_per_v"}
        checked = {}
        for pin, values in per_pin.items():
            self._validate_pin(pin)
            checked[pin] = {key: self._optional_resistance(values[key]) for key in keys if key in values}
            if "device" in values:
                checked[pin]["device"] = str(values["device"] or "").strip() or None
        default = self._optional_resistance(default)
        for pin, values in checked.items():
            for key, value in values.items():
                stored = self.settings[keys.get(key, "heater_device")]
                if value is None:
                    stored.pop(str(pin), None)
                else:
                    stored[str(pin)] = value
        self.settings["default_heater_resistance_ohm"] = default
        self.save()

    def set_imported_heaters(self, devices: dict[str, HeaterDevice]) -> None:
        """Remember a GDS_heater device table so it can be assigned to pins later."""
        self.settings["imported_heaters"] = {
            name: {"r_total_ohm": device.r_total_ohm, "r_heater_ohm": device.r_heater_ohm,
                   "j_peak_per_v": device.j_peak_per_v}
            for name, device in devices.items()
        }
        self.save()

    def heater_circuit_path(self) -> Path:
        stored = self.settings["heater_circuit"]
        return Path(stored) if stored else DEFAULT_CIRCUIT

    @staticmethod
    def _offchip(values: dict) -> dict[str, float]:
        resistances = {}
        for key in OFFCHIP_KEYS:
            value = values.get(key)
            resistance = 0.0 if value is None or str(value).strip() == "" else float(value)
            if not math.isfinite(resistance) or resistance < 0:
                raise ValueError("Off-chip resistances must be zero or positive numbers")
            resistances[key] = resistance
        return resistances

    def set_offchip_resistances(self, lead: object, pad: object, common: object) -> None:
        """Store the resistances between the chip pads and the DAC board; blank means 0 Ω."""
        self.settings["offchip_ohm"] = self._offchip({"lead": lead, "pad": pad, "common": common})
        self.save()

    def set_heater_circuit(self, path) -> None:
        """Use a GDS_heater ``.cir`` netlist for the shared heater grounds; None restores the default."""
        self.settings["heater_circuit"] = None if path is None else str(Path(path))
        self.save()

    def imported_heaters(self) -> dict[str, HeaterDevice]:
        return {name: HeaterDevice(name, values["r_total_ohm"], values["r_heater_ohm"], values["j_peak_per_v"])
                for name, values in self.settings["imported_heaters"].items()}

    def _pin_value(self, name: str, key: str):
        self._require_switch(name)
        pin = self.settings["mapping"][name]
        return None if pin is None else self.settings[key].get(str(pin))

    def heater_resistance(self, name: str) -> float | None:
        """Resistance of the heater on an MZI's mapped pin, or the global default."""
        resistance = self._pin_value(name, "heater_resistance_ohm")
        return resistance if resistance is not None else self.settings["default_heater_resistance_ohm"]

    def total_resistance(self, name: str) -> float | None:
        """Pad-to-pad resistance (heater plus routing); equals R heater when not set."""
        resistance = self._pin_value(name, "total_resistance_ohm")
        return resistance if resistance is not None else self.heater_resistance(name)

    def heater_device(self, name: str) -> str | None:
        return self._pin_value(name, "heater_device")

    def heater_current_ma(self, name: str, voltage: float) -> float | None:
        resistance = self.total_resistance(name)
        return None if resistance is None else voltage / resistance * 1000

    def heater_power_mw(self, name: str, voltage: float) -> float | None:
        """Power dissipated in the heater, I^2 R_heater with I = V / R_total."""
        current = self.heater_current_ma(name, voltage)
        return None if current is None else current * current * self.heater_resistance(name) / 1000

    def voltage_limits(self, name: str) -> tuple[float | None, float | None]:
        """Voltages at the safe and break current densities, when J per volt is known."""
        density = self._pin_value(name, "current_density_per_v")
        return voltage_limit(density, SAFE_CURRENT_DENSITY), voltage_limit(density, BREAK_CURRENT_DENSITY)

    @staticmethod
    def _validate_pin(pin: object, allow_none: bool = False) -> int | None:
        if pin is None and allow_none:
            return None
        if isinstance(pin, bool) or not isinstance(pin, int) or not 0 <= pin <= 15:
            raise ValueError("Pin must be an integer from 0 to 15, or unassigned")
        return pin

    @staticmethod
    def _ensure_unique_pins(mapping: dict[str, int | None]) -> None:
        pins = [pin for pin in mapping.values() if pin is not None]
        if len(pins) != len(set(pins)):
            raise ValueError("A physical pin can only be assigned to one MZI")

    def save(self) -> None:
        # A unique file keeps an earlier failed save available for recovery.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.config_path.parent,
            prefix=f"{self.config_path.name}.", suffix=".tmp", delete=False,
        ) as pending:
            pending.write(json.dumps(self.settings, indent=2, sort_keys=True) + "\n")
            temp_path = Path(pending.name)
        for attempt in range(5):
            try:
                os.replace(temp_path, self.config_path)
                return
            except PermissionError as error:
                if attempt == 4:
                    raise OSError(
                        f"Could not replace {self.config_path} after retrying; "
                        f"the new settings remain in {temp_path}"
                    ) from error
                time.sleep(0.1 * (attempt + 1))

    @property
    def connected(self) -> bool:
        return self.board is not None

    def configure_connection(self, port: str, baud: object) -> None:
        baud = int(baud)
        if not port.strip():
            raise ValueError("Enter a serial port, for example COM4")
        if baud <= 0:
            raise ValueError("Baud rate must be positive")
        self.settings.update(port=port.strip(), baud=baud)
        self.save()

    def set_mapping(self, mapping: dict[str, int | None]) -> None:
        if set(mapping) != set(self.switch_names):
            raise ValueError("The mapping must include every MZI")
        checked = {name: self._validate_pin(pin, allow_none=True) for name, pin in mapping.items()}
        self._ensure_unique_pins(checked)
        self.settings["mapping"] = checked
        self.save()
        self.send_configured_voltages()

    def set_voltage(self, name: str, value: object) -> float:
        self._require_switch(name)
        voltage = validate_voltage(value)
        self._check_voltage(name, voltage)
        self.settings["voltage"][name] = voltage
        self.save()
        self._send(name, voltage)
        return voltage

    def drive_voltage(self, name: str, value: object) -> float:
        """Send a temporary voltage without changing the saved manual setting."""
        self._require_switch(name)
        voltage = validate_voltage(value)
        self._send(name, voltage)
        return voltage

    def drive_with_mirror(self, name: str, value: object, mirror_pin: int) -> tuple[float, float]:
        """Send one edge to an MZI and a mirror pin in a single unpaced serial write.

        VoltageTuner's Board.send sleeps 10 ms per command and pyserial's Windows
        flush() polls in 50 ms steps, so both are bypassed here. Returns the
        estimated perf_counter times at which each command finished arriving.
        """
        self._require_switch(name)
        voltage = validate_voltage(value)
        pin = self.settings["mapping"][name]
        if self.board is None or pin is None:
            raise RuntimeError(f"{name} is not connected to a board pin")
        self._check_voltage(name, voltage)
        serial = getattr(self.board, "serial", None)
        if serial is None:
            # Test boards without a serial handle keep their own pacing and logging.
            self.board.send(pin, voltage)
            target_time = time.perf_counter()
            self.board.send(mirror_pin, voltage)
            self.applied_voltages[name] = voltage
            return target_time, time.perf_counter()
        # Same text protocol as VoltageTuner's Board.send.
        target = f"DC {pin} {voltage:.2f}\n".encode("ascii")
        payload = target + f"DC {mirror_pin} {voltage:.2f}\n".encode("ascii")
        start = time.perf_counter()
        if serial.write(payload) != len(payload):
            raise OSError("Incomplete serial write")
        self.applied_voltages[name] = voltage
        seconds_per_byte = 10 / self.settings["baud"]
        return (start + len(target) * seconds_per_byte,
                start + len(payload) * seconds_per_byte)

    def drive_unpaced(self, voltages: dict[str, object]) -> None:
        """Send several temporary voltages as one unpaced serial write.

        Every voltage is checked before anything is sent, so a refused value
        leaves all outputs unchanged. Used where the switches must change
        together, without Board.send's 10 ms pause between commands.
        """
        commands = []
        for name, value in voltages.items():
            self._require_switch(name)
            voltage = validate_voltage(value)
            pin = self.settings["mapping"][name]
            if self.board is None or pin is None:
                raise RuntimeError(f"{name} is not connected to a board pin")
            self._check_voltage(name, voltage)
            commands.append((name, pin, voltage))
        serial = getattr(self.board, "serial", None)
        if serial is None:
            for _name, pin, voltage in commands:
                self.board.send(pin, voltage)
        else:
            payload = b"".join(f"DC {pin} {voltage:.2f}\n".encode("ascii") for _name, pin, voltage in commands)
            if serial.write(payload) != len(payload):
                raise OSError("Incomplete serial write")
        for name, _pin, voltage in commands:
            self.applied_voltages[name] = voltage

    def set_calibration(self, name: str, straight: object, cross: object) -> None:
        self._require_switch(name)
        self.settings["calibration"][name] = {
            "straight": self._optional_voltage(straight),
            "cross": self._optional_voltage(cross),
        }
        self.save()

    def set_calibrations(self, values: dict[str, dict[str, object]]) -> None:
        """Commit cross/bar pairs together after validating the complete batch.

        Public ``bar`` values use the persisted ``straight`` key. A failed
        save restores the previous complete in-memory calibration table;
        ``save`` replaces its on-disk file atomically.
        """
        checked = {}
        for name, pair in values.items():
            self._require_switch(name)
            checked[name] = {"straight": self._optional_voltage(pair["bar"]),
                             "cross": self._optional_voltage(pair["cross"])}
        if not checked:
            return
        previous = self.settings["calibration"]
        self.settings["calibration"] = {**previous, **checked}
        try:
            self.save()
        except BaseException:
            self.settings["calibration"] = previous
            raise

    def clear_calibration(self, names, state=None) -> None:
        """Forget selected saved voltages without changing board outputs."""
        names = tuple(names)
        for name in names:
            self._require_switch(name)
        if state not in (None, "straight", "cross"):
            raise ValueError(f"Unknown calibration state: {state}")
        for name in names:
            if state is None:
                self.settings["calibration"][name] = {"straight": None, "cross": None}
            else:
                self.settings["calibration"][name][state] = None
        self.save()

    def connect(self) -> None:
        if self.connected:
            return
        factory = self._board_factory or self._load_board_factory()
        self.board = factory(
            port=self.settings["port"],
            baud=self.settings["baud"],
        )
        try:
            self.send_configured_voltages()
        except Exception:
            self.disconnect()
            raise

    def disconnect(self) -> None:
        if self.board is not None:
            board, self.board = self.board, None
            self.applied_voltages.clear()
            board.close()

    def apply_calibrated_states(self, states: dict[str, bool]) -> None:
        """Send calibrated cross/straight voltages where they have been defined."""
        for name in self.switch_names:
            self.apply_calibrated_state(name, states[name])

    def apply_calibrated_state(self, name: str, crossed: bool) -> float | None:
        """Send one switch's calibrated voltage, if that state has one."""
        self._require_switch(name)
        state = "cross" if crossed else "straight"
        voltage = self.settings["calibration"][name][state]
        if voltage is not None:
            self._send(name, voltage)
        return voltage

    def send_configured_voltages(self) -> None:
        """Synchronize every currently mapped MZI to its saved manual voltage."""
        for name in self.switch_names:
            self._send(name, self.settings["voltage"][name])

    def _send(self, name: str, voltage: float) -> None:
        if self.board is None:
            return
        pin = self.settings["mapping"][name]
        if pin is not None:
            self._check_voltage(name, voltage)
            self.board.send(pin, voltage)
            self.applied_voltages[name] = voltage

    def check_current_density(self, name: str, voltage: float) -> float | None:
        """Refuse voltages at the break current density; return the safe limit if it is exceeded.

        The heater current flows either way, so the sign of the voltage is ignored.
        """
        safe, broken = self.voltage_limits(name)
        if broken is not None and abs(voltage) >= broken:
            raise ValueError(
                f"{name}: {voltage:g} V would reach the {BREAK_CURRENT_DENSITY:g} mA/µm² break current "
                f"density (hard limit below {broken:.2f} V); the voltage was not sent"
            )
        return safe if safe is not None and abs(voltage) > safe else None

    def _check_voltage(self, name: str, voltage: float) -> None:
        safe = self.check_current_density(name, voltage)
        if safe is not None and (self.current_density_authorizer is None
                                 or not self.current_density_authorizer(name, voltage, safe)):
            raise ValueError(
                f"{name}: {voltage:g} V exceeds the {SAFE_CURRENT_DENSITY:g} mA/µm² safe current density "
                f"({safe:.2f} V) and was not confirmed"
            )
        if 0.0 <= voltage <= 5.0:
            return
        if self.unsafe_voltage_authorizer is None or not self.unsafe_voltage_authorizer(name, voltage):
            raise ValueError(
                f"{name}: {voltage:g} V is outside the default 0–5 V range and was not confirmed"
            )

    def _require_switch(self, name: str) -> None:
        if name not in self.switch_names:
            raise ValueError(f"Unknown MZI: {name}")

    @staticmethod
    def _load_board_factory() -> Callable[..., object]:
        board_path = sibling_module_path("VoltageTuner", "board.py")
        if not board_path.exists():
            raise RuntimeError(f"VoltageTuner board module was not found at {board_path}")
        spec = importlib.util.spec_from_file_location("benes_voltage_tuner_board", board_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not load VoltageTuner's board module")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.Board
