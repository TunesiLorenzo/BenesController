"""Build the live electro-thermal-optical model from a setup file, without the GUI.

The GUI does the same in ``gui._prepare_model`` and ``start_live_switching``; this module is the
script path to it (model checks against measurements, batch runs):

    model = build_live_model("benes/thermal_setup.json")
    session = model.session({2: 0.0})        # input row -> dBm
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import pickle
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

import numpy as np

from benes.core.network import BenesNetwork
from benes.thermal.live import LiveSession, StepResponse, compute_step_response
from benes.thermal.model import (
    ArmProbe,
    CircuitNetwork,
    HandleGrid,
    HeaterSolution,
    LayoutGeometry,
    ThermalGrid,
    build_thermal_grid,
    extract_heater,
    load_gds,
    network_domain,
)
from benes.thermal.optics import DEFAULT_EXTINCTION_DB, MziPhase, calibration_from_dict
from benes.thermal.project import Project

NUMERIC = ("thermal_grid_um", "margin_um", "contact_um", "substrate_h", "handle_grid_um", "handle_margin_um",
           "mount_h", "trench_depth_um", "optical_x_pi_mw", "handle_growth", "holder_margin_um")


def load_project(path: str | Path) -> tuple[Project, LayoutGeometry, dict]:
    """The setup, its layout and its settings with numbers parsed (GDS path relative to the setup)."""
    path = Path(path)
    project = Project.from_json(path.read_text(encoding="utf-8"))
    gds = Path(project.gds_path)
    if not gds.is_absolute():
        gds = path.parent / gds
    layout, _ = load_gds(gds, project.cell or None)
    settings = dict(project.settings)
    for key in NUMERIC:
        if key in settings and settings[key] not in (None, ""):
            settings[key] = float(settings[key])
    return project, layout, settings


def solve_heaters(project: Project, layout: LayoutGeometry, settings: Mapping) -> list[HeaterSolution]:
    text = str(settings.get("electrical_grid_um", "auto")).strip().lower()
    grid = None if text in ("", "auto") else float(text)
    return [extract_heater(layout, heater, project.layers, grid, float(settings.get("contact_um", 3.0)))
            for heater in project.heaters]


def benes_probes() -> tuple[dict[str, ArmProbe], dict[str, str]]:
    """Arm probes of the 12 MZIs (BenesLayout.gds frame) and switch -> device (mzi1 ...)."""
    from benes.core.chip_geometry import MZIS

    probes = {m.name: ArmProbe(m.name, m.gds_arm_path("hot"), m.gds_arm_path("cold")) for m in MZIS}
    return probes, {m.name: m.device for m in MZIS}


def optical_models(project: Project, extinction_db: float | None = None,
                   use_phase0: bool = True) -> dict[str, MziPhase]:
    """Per-switch phase models from the fits embedded in the setup, as ``gui.optical_models``."""
    fits = calibration_from_dict(project.calibration) if project.calibration else {}
    x_pi = float(project.settings.get("optical_x_pi_mw", 25.0))
    models = {}
    for name in BenesNetwork().switches:
        fit = fits.get(name) or MziPhase(x_pi, 0.0, DEFAULT_EXTINCTION_DB, "default")
        if not use_phase0:
            fit = dataclasses.replace(fit, phase0_rad=0.0)
        if extinction_db is not None or fit.extinction_db is None:
            fit = dataclasses.replace(fit, extinction_db=extinction_db or DEFAULT_EXTINCTION_DB)
        models[name] = fit
    return models


@dataclass
class LiveModel:
    project: Project
    layout: LayoutGeometry
    settings: dict
    solutions: list[HeaterSolution]
    circuit: CircuitNetwork
    probe_heaters: dict[str, str]          # switch -> heater name
    response: StepResponse
    grid: ThermalGrid
    handle: HandleGrid | None
    models: dict[str, MziPhase]
    optical_circuit: object | None = None     # photonics.OpticalCircuit traced from the GDS, or None

    def path_optics(self):
        """GDS path optics on this response's arm gains (needs the route rows in the response)."""
        from benes.thermal.photonics import PathOptics

        if self.optical_circuit is None:
            return None
        c = self.optical_circuit
        gains = self.response.arm_gain_k_per_w(self.probe_heaters)
        arms = {name: c.routes[hot].length_um for name, (_, _, hot, _) in c.switches.items()}
        return PathOptics(c, self.models, gains, arms)

    def session(self, input_dbm: Mapping[int, float], loss_db_per_mzi: float = 0.0, paths: bool = True,
                **kwargs) -> LiveSession:
        """A live session; with ``paths`` (and route rows) the outputs use the GDS path optics."""
        optics = self.path_optics() if paths and self.response.route_names else None
        return LiveSession(self.response, self.circuit, self.probe_heaters, self.models, input_dbm,
                           loss_db_per_mzi, paths=optics, **kwargs)


def _cache_key(project: Project, settings: Mapping, extra: Mapping) -> str:
    data = json.loads(project.to_json())
    for key in ("calibration", "pads", "resistors", "probes"):    # the step responses do not depend on these
        data.pop(key, None)
    data["settings"] = {k: settings.get(k) for k in sorted(settings)}
    data["extra"] = dict(extra)
    return hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]


def build_live_model(setup: str | Path | tuple, cache_dir: str | Path | None = None,
                     overrides: Mapping | None = None,
                     progress: Callable[[float, float], None] | None = None,
                     project_hook: Callable[[Project, LayoutGeometry, dict], None] | None = None,
                     routes: bool = False,
                     **response_kwargs) -> LiveModel:
    """Solve the heaters, build the grids and integrate the step responses of every heater.

    ``setup`` is a setup path or an already loaded ``(project, layout, settings)``.
    ``overrides`` replaces settings; ``project_hook`` may edit the project before the build. With
    ``routes`` the waveguide circuit is traced from the GDS and the response gets one row per
    route (its temperature integral), for the path optics. The step response is cached in
    ``cache_dir`` (keyed on the setup and settings) when given.
    """
    project, layout, settings = load_project(setup) if not isinstance(setup, tuple) else setup
    settings = {**settings, **(overrides or {})}
    if project_hook is not None:
        project_hook(project, layout, settings)
    solutions = solve_heaters(project, layout, settings)
    circuit = CircuitNetwork([(s.heater, s.resistance_ohm) for s in solutions], project.pads, project.resistors)
    probes, devices = benes_probes()
    heater_names = {h.name for h in project.heaters}
    probe_heaters = {}
    for name, device in devices.items():
        for candidate in ("H" + device.removeprefix("mzi"), device):
            if candidate in heater_names:
                probe_heaters[name] = candidate
                break
    chosen = tuple(probes[name] for name in probe_heaters)
    bounds = settings.get("domain") or network_domain(solutions, chosen, layout.um(settings["margin_um"]))
    grid = build_thermal_grid(layout, project.layers, project.background, bounds, settings["thermal_grid_um"])
    handle = None
    if settings.get("handle_enabled"):
        handle = project.handle_grid(layout, bounds, settings, max_cells=1_500_000)
    optical_circuit, route_points = None, None
    if routes:
        from benes.core.chip_geometry import MZIS
        from benes.thermal.photonics import load_circuit

        optical_circuit = load_circuit(layout, MZIS)
        route_points = optical_circuit.route_points()
    response = None
    path = None
    if cache_dir is not None:
        key = _cache_key(project, settings, {**response_kwargs, "routes": bool(routes),
                                             "layout": Path(layout.path).resolve().name})
        path = Path(cache_dir) / f"step_response_{key}.pkl"
        if path.exists():
            response = pickle.loads(path.read_bytes())
    if response is None:
        response = compute_step_response(grid, solutions, settings["substrate_h"], chosen, handle,
                                         progress=progress, routes=route_points, **response_kwargs)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pickle.dumps(response))
    return LiveModel(project, layout, settings, solutions, circuit, probe_heaters, response, grid, handle,
                     optical_models(project), optical_circuit)


__all__ = ["load_project", "solve_heaters", "benes_probes", "optical_models", "LiveModel", "build_live_model"]
