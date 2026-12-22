"""Simulator setups: JSON save and load."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from benes.thermal.model import (
    DEFAULT_HANDLE,
    DEFAULT_ROLE_MATERIAL,
    MATERIAL_PRESETS,
    Heater,
    LayerKey,
    LayerSetting,
    Material,
    Pad,
    Resistor,
    Slab,
    build_handle_grid,
)

DEFAULT_SETTINGS = {
    "thermal_grid_um": 2.0,
    "margin_um": 20.0,
    "electrical_grid_um": "auto",
    "contact_um": 3.0,
    "total_us": 2000.0,
    "step_us": 5.0,
    "ambient_c": 20.0,
    "substrate_h": 7e5,
    "frames": 101,
    "start_steady": False,
    "domain": None,
    # Silicon handle under the oxide (off: the oxide loses heat straight to the ambient).
    "handle_enabled": False,
    "handle_grid_um": 20.0,
    "handle_margin_um": 1000.0,
    "mount_h": 1e5,
    "trench_depth_um": 0.0,
    # Real mount under the handle: the handle spans the whole die (graded lateral grid) and the
    # setup's slabs (die attach, holder) sit below it; mount h then joins the last slab to the
    # regulated Peltier face.
    "mount_stack_enabled": False,
    "die_bounds": None,                 # "x0, y0, x1, y1" in GDS units
    "handle_growth": 1.3,
    "holder_margin_um": 10000.0,        # holder beyond the die on every side
    # Phase-only optical model of the network, driven by the MZI arm temperatures.
    "optical_enabled": False,
    "optical_inputs_dbm": "0, off, off, off, off, off",
    "optical_calibration": "",
    "optical_x_pi_mw": 25.0,
    "optical_loss_db": 0.0,
    "optical_extinction_db": "fitted",
    "optical_use_phase0": True,
    # Photodiode head seen by the scope: a single-pole low-pass on the port powers, drawn dashed.
    "detector_enabled": False,
    # One value, or the range of an HP 81521B analog output (300 to 1000 Hz with range and head).
    "detector_bandwidth_hz": "300-1000",
}


def default_slabs() -> list[Slab]:
    """Die attach (paste, on the die only) and an aluminium holder down to the Peltier face."""
    return [Slab(MATERIAL_PRESETS["Thermal paste"], die_only=True),
            Slab(MATERIAL_PRESETS["Aluminium holder"], die_only=False, first_layer_um=200.0)]


def parse_bounds(value) -> tuple[float, float, float, float] | None:
    """'x0, y0, x1, y1' (or a list) as a box; None or empty for none."""
    if value in (None, ""):
        return None
    parts = [float(v) for v in (str(value).replace(";", ",").split(",") if isinstance(value, str) else value)]
    if len(parts) != 4 or not (parts[2] > parts[0] and parts[3] > parts[1]):
        raise ValueError("Die bounds must be x0, y0, x1, y1 with x1 > x0 and y1 > y0")
    return tuple(parts)


def key_text(key: LayerKey) -> str:
    return f"{key[0]}/{key[1]}"


def parse_key(text: str) -> LayerKey:
    layer, datatype = str(text).split("/")
    return int(layer), int(datatype)


def default_setting(role: str, base: Material | None = None) -> LayerSetting:
    if role == "Ignore":
        return LayerSetting("Ignore", None)
    return LayerSetting(role, base or MATERIAL_PRESETS[DEFAULT_ROLE_MATERIAL[role]])


@dataclass
class Project:
    gds_path: str = ""
    cell: str = ""
    layers: dict[LayerKey, LayerSetting] = field(default_factory=dict)
    background: Material = MATERIAL_PRESETS["Silicon dioxide"]
    heaters: list[Heater] = field(default_factory=list)
    pads: list[Pad] = field(default_factory=list)
    resistors: list[Resistor] = field(default_factory=list)
    settings: dict = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    probes: list[str] = field(default_factory=list)
    handle: Material = DEFAULT_HANDLE
    # MZI calibration fits embedded in the setup (optics.calibration_to_dict form), so the
    # setup runs without the calibration folder.
    calibration: dict = field(default_factory=dict)
    # Layers under the handle, top first (die attach, holder), used with mount_stack_enabled.
    slabs: list[Slab] = field(default_factory=list)

    def handle_grid(self, layout, bounds, settings, **kwargs):
        """The handle (and, with the mount stack, the slabs under it) for a thermal box."""
        stack = bool(settings.get("mount_stack_enabled"))
        die = parse_bounds(settings.get("die_bounds")) if stack else None
        if stack and die is None:
            raise ValueError("The mount stack needs the die outline (die bounds x0, y0, x1, y1)")
        return build_handle_grid(layout, self.layers, self.handle, bounds, float(settings["handle_grid_um"]),
                                 float(settings["handle_margin_um"]), float(settings["trench_depth_um"]),
                                 float(settings["mount_h"]), die_bounds=die,
                                 slabs=tuple(self.slabs) if stack else (),
                                 outer_margin_um=float(settings.get("holder_margin_um") or 0.0),
                                 growth=float(settings.get("handle_growth") or 1.3), **kwargs)

    def node_names(self) -> list[str]:
        nodes = [pad.name for pad in self.pads]
        for heater in self.heaters:
            nodes.extend((heater.node_a, heater.node_b))
        return nodes

    def node_position(self, node: str) -> tuple[float, float] | None:
        for pad in self.pads:
            if pad.name == node:
                return pad.x, pad.y
        for heater in self.heaters:
            if node == heater.node_a:
                return heater.point_a
            if node == heater.node_b:
                return heater.point_b
        return None

    def to_json(self) -> str:
        data = {
            "format": "benes.thermal.setup", "version": 1,
            "gds_path": self.gds_path, "cell": self.cell,
            "layers": {key_text(k): {"role": s.role, "material": None if s.material is None else s.material.to_dict()}
                       for k, s in self.layers.items()},
            "background": self.background.to_dict(),
            "heaters": [h.to_dict() for h in self.heaters],
            "pads": [p.to_dict() for p in self.pads],
            "resistors": [r.to_dict() for r in self.resistors],
            "settings": self.settings,
            "probes": list(self.probes),
            "handle": self.handle.to_dict(),
        }
        if self.calibration:
            data["calibration"] = self.calibration
        if self.slabs:
            data["slabs"] = [slab.to_dict() for slab in self.slabs]
        return json.dumps(data, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "Project":
        data = json.loads(text)
        if data.get("format") != "benes.thermal.setup":
            raise ValueError("This is not a thermal simulator setup file")
        layers = {}
        for key, value in data.get("layers", {}).items():
            material = value.get("material")
            layers[parse_key(key)] = LayerSetting(value["role"], None if material is None else Material.from_dict(material))
        settings = dict(DEFAULT_SETTINGS)
        settings.update(data.get("settings", {}))
        return cls(
            str(data.get("gds_path", "")), str(data.get("cell", "")), layers,
            Material.from_dict(data["background"]) if data.get("background") else MATERIAL_PRESETS["Silicon dioxide"],
            [Heater.from_dict(h) for h in data.get("heaters", [])],
            [Pad.from_dict(p) for p in data.get("pads", [])],
            [Resistor.from_dict(r) for r in data.get("resistors", [])],
            settings, list(data.get("probes", [])),
            Material.from_dict(data["handle"]) if data.get("handle") else DEFAULT_HANDLE,
            dict(data.get("calibration") or {}),
            [Slab.from_dict(item) for item in data.get("slabs", [])],
        )
