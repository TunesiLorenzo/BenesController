"""The real mount under the handle (graded grid, die attach, holder), the drive stage and heater rows."""

import dataclasses
import math
import unittest
from pathlib import Path

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla

from benes.thermal.live import StepResponse, compute_step_response
from benes.thermal.model import (
    DEFAULT_HANDLE,
    MATERIAL_PRESETS,
    ArmProbe,
    CircuitNetwork,
    Heater,
    LayerGeometry,
    LayoutGeometry,
    Pad,
    Resistor,
    Slab,
    Waveform,
    build_handle_grid,
    build_thermal_grid,
    extract_heater,
    graded_axis,
    load_gds,
    network_domain,
    simulate_network,
    thermal_system,
)
from benes.thermal.project import Project, default_slabs
from tests.test_thermal_simulator import strip_layers, strip_layout

REPO = Path(__file__).resolve().parents[1]


class GradedAxisTests(unittest.TestCase):
    def test_core_is_uniform_and_cells_grow_outward(self):
        x, w = graded_axis(0.0, 100.0, 10.0, -1000.0, 1300.0, 1.3)
        edges = np.concatenate(([x[0] - w[0] / 2], x + w / 2))
        self.assertAlmostEqual(edges[0], -1000.0)
        self.assertAlmostEqual(edges[-1], 1300.0)
        core = (x > 0) & (x < 100)
        np.testing.assert_allclose(w[core], 10.0)
        right = w[x > 100]
        self.assertTrue(np.all(right[1:-1] / right[:-2] <= 1.3 + 1e-9))
        self.assertTrue(np.all(np.diff(right[:-1]) > 0))

    def test_no_growth_room_gives_the_uniform_grid(self):
        x, w = graded_axis(0.0, 100.0, 10.0, 0.0, 100.0, 1.3)
        np.testing.assert_allclose(w, 10.0)
        np.testing.assert_allclose(x, np.arange(5.0, 100.0, 10.0))


class MountStackTests(unittest.TestCase):
    """Uniform heat over a small die must follow the 1D series stack exactly."""

    @classmethod
    def setUpClass(cls):
        cls.layout, cls.layers = strip_layout(count=1), strip_layers()
        cls.die = (-40.0, -40.0, 140.0, 44.0)
        cls.grid = build_thermal_grid(cls.layout, cls.layers, MATERIAL_PRESETS["Silicon dioxide"], cls.die, 4.0)

    def stack(self, holder_die_only=True, growth=1.3, margin=0.0):
        paste = Slab(MATERIAL_PRESETS["Thermal paste"], die_only=True)
        holder = Slab(dataclasses.replace(MATERIAL_PRESETS["Aluminium holder"], thickness_um=2000.0),
                      die_only=holder_die_only, first_layer_um=100.0)
        return build_handle_grid(self.layout, self.layers, DEFAULT_HANDLE, self.die, 20.0, 0.0, 0.0, 5e5,
                                 die_bounds=self.die, slabs=(paste, holder), outer_margin_um=margin, growth=growth)

    def test_uniform_flux_matches_the_series_resistance(self):
        handle = self.stack()
        h_sub = 3e5
        stiffness, capacity = thermal_system(self.grid, h_sub, handle)
        count = self.grid.shape[0] * self.grid.shape[1]
        area = self.grid.step_m ** 2
        q = 1e4                                         # W/m^2 over the whole die
        source = np.zeros(len(capacity))
        source[:count] = q * area
        rise = spla.spsolve(stiffness.tocsc(), source)
        dz = handle.thickness_m
        k = handle.conductivity[:, 0, 0]
        expected = q * (1 / h_sub + np.sum(dz / k) + 1 / handle.mount_h)
        np.testing.assert_allclose(rise[:count], expected, rtol=1e-3)
        self.assertEqual(handle.slab[-1], "Aluminium holder")
        self.assertEqual(handle.slab[7], "Thermal paste")

    def test_holder_slab_decays_with_its_diffusion_time(self):
        # A thin handle straight on a 2 mm aluminium slab whose bottom face is held fixed: the
        # slowest mode decays with tau = 4 L^2 / (pi^2 alpha).
        thin = dataclasses.replace(DEFAULT_HANDLE, thickness_um=5.0)
        holder = Slab(dataclasses.replace(MATERIAL_PRESETS["Aluminium holder"], thickness_um=2000.0),
                      die_only=True, first_layer_um=50.0)
        handle = build_handle_grid(self.layout, self.layers, thin, self.die, 20.0, 0.0, 0.0, 1e9,
                                   die_bounds=self.die, slabs=(holder,))
        stiffness, capacity = thermal_system(self.grid, 3e5, handle)
        count = self.grid.shape[0] * self.grid.shape[1]
        source = np.zeros(len(capacity))
        source[:count] = 1e4 * self.grid.step_m ** 2
        state = spla.spsolve(stiffness.tocsc(), source)      # steady, then switch off
        dt = 1e-3
        step = spla.factorized((stiffness + sp.diags(capacity / dt)).tocsc())
        top = []
        for _ in range(80):
            state = step(capacity / dt * state)
            top.append(state[:count].mean())
        top = np.array(top)
        rate = -np.polyfit(np.arange(40, 80) * dt, np.log(top[40:]), 1)[0]
        al = MATERIAL_PRESETS["Aluminium holder"]
        alpha = al.thermal_conductivity / (al.density * al.heat_capacity)
        tau = 4 * (2000e-6) ** 2 / (math.pi ** 2 * alpha)
        self.assertAlmostEqual(1 / rate, tau, delta=0.1 * tau)

    def test_holder_wider_than_the_die_spreads_heat(self):
        narrow = self.stack()
        wide = self.stack(holder_die_only=False, margin=2000.0)
        self.assertGreater(wide.cells, narrow.cells)
        x0, x1, y0, y1 = wide.extent
        self.assertLess(x0, self.die[0] - 1999)
        # Outside the die the handle and the paste are air; the holder is aluminium.
        iy, ix = wide.cell_index(np.array([x0 + 10.0]), np.array([y0 + 10.0]))
        column = wide.conductivity[:, iy[0], ix[0]]
        self.assertAlmostEqual(column[0], MATERIAL_PRESETS["Air"].thermal_conductivity)
        self.assertAlmostEqual(column[-1], MATERIAL_PRESETS["Aluminium holder"].thermal_conductivity)
        k_series = lambda h: thermal_system(self.grid, 3e5, h)
        count = self.grid.shape[0] * self.grid.shape[1]
        rises = []
        for h in (narrow, wide):
            stiffness, capacity = k_series(h)
            source = np.zeros(len(capacity))
            source[:count] = 1e4 * self.grid.step_m ** 2
            rises.append(spla.spsolve(stiffness.tocsc(), source)[:count].mean())
        self.assertLess(rises[1], rises[0])          # lateral spreading in the holder lowers the rise

    def test_graded_cells_are_found(self):
        handle = self.stack(holder_die_only=False, margin=500.0)
        xs = np.array([handle.x[0], handle.x[len(handle.x) // 2], handle.x[-1]])
        ys = np.array([handle.y[0], handle.y[len(handle.y) // 2], handle.y[-1]])
        iy, ix = handle.cell_index(xs, ys)
        np.testing.assert_array_equal(ix, [0, len(handle.x) // 2, len(handle.x) - 1])
        np.testing.assert_array_equal(iy, [0, len(handle.y) // 2, len(handle.y) - 1])
        x0, x1, y0, y1 = handle.extent
        iy, ix = handle.cell_index(np.array([x1 + 1.0]), np.array([y0 - 1.0]))
        self.assertEqual((iy[0], ix[0]), (-1, -1))


class ProjectStackTests(unittest.TestCase):
    def test_slabs_round_trip_and_build(self):
        project = Project(slabs=default_slabs())
        again = Project.from_json(project.to_json())
        self.assertEqual(again.slabs, project.slabs)
        settings = {**project.settings, "mount_stack_enabled": True, "die_bounds": "-100, -100, 200, 200",
                    "handle_grid_um": 20.0, "handle_margin_um": 20.0, "holder_margin_um": 500.0}
        layout, layers = strip_layout(), strip_layers()
        again.layers = layers
        handle = again.handle_grid(layout, (-10.0, -10.0, 110.0, 14.0), settings)
        self.assertIn("Aluminium holder", handle.slab)
        with self.assertRaises(ValueError):
            again.handle_grid(layout, (-10.0, -10.0, 110.0, 14.0), {**settings, "die_bounds": None})


class DriveStageTests(unittest.TestCase):
    def test_two_pole_dead_time_on_an_instant_step(self):
        t = np.concatenate(([0.0], np.geomspace(1e-9, 1.0, 400)))
        instant = np.ones((len(t), 1, 1))
        instant[0] = 0.0
        response = StepResponse(t, instant, np.ones((1, 1)), ["H1"], ["P"])
        delay, tau = 0.27e-3, 0.15e-3
        filtered = response.filtered(delay, tau)
        lags = np.array([0.2e-3, 0.3e-3, 0.5e-3, 1.0e-3, 2.0e-3])
        x = np.clip((lags - delay) / tau, 0, None)
        expected = 1 - np.exp(-x) * (1 + x)
        np.testing.assert_allclose(filtered.at(lags)[:, 0, 0], expected, atol=5e-3)


class HeaterRowTests(unittest.TestCase):
    def test_heater_rows_match_the_transient_heater_temperature(self):
        layout, layers = strip_layout(count=2), strip_layers()
        heaters = [Heater("H1", (2, 2), (98, 2)), Heater("H2", (2, 62), (98, 62))]
        solutions = [extract_heater(layout, h, layers) for h in heaters]
        probes = (ArmProbe("S1.1", np.array(((0.0, 2.0), (100.0, 2.0))), np.array(((0.0, 30.0), (100.0, 30.0)))),)
        bounds = network_domain(solutions, probes, 20.0)
        grid = build_thermal_grid(layout, layers, MATERIAL_PRESETS["Silicon dioxide"], bounds, 2.0)
        plain = compute_step_response(grid, solutions, 7e5, probes)
        rows = compute_step_response(grid, solutions, 7e5, probes, heater_rows=True, floor=1e-3)
        np.testing.assert_allclose(rows.steady[:2], plain.steady, rtol=1e-9)
        pads = [Pad("P1", "Drive", 0, 0, Waveform("constant", 1.0)), Pad("P2", "Drive", 0, 60, Waveform()),
                Pad("G", "Ground", 0, 0)]
        resistors = [Resistor("R1", "P1", "H1:A", 20.0), Resistor("R2", "P2", "H2:A", 20.0),
                     Resistor("G1", "H1:B", "G", 2.0), Resistor("G2", "H2:B", "G", 2.0)]
        circuit = CircuitNetwork([(s.heater, s.resistance_ohm) for s in solutions], pads, resistors)
        full = simulate_network(grid, solutions, circuit, 4e-6, 2e-6, 0.0, 7e5, probes, start_steady=True)
        power = full.heater_power_w[:, -1]
        np.testing.assert_allclose(rows.steady[rows.heater_offset:] @ power, full.heater_temperature_c[:, -1],
                                   rtol=1e-6)
        self.assertTrue(rows.settled)


class RoutedLayoutTests(unittest.TestCase):
    def test_routed_layout_keeps_the_heaters_and_adds_routing_and_die(self):
        base, _ = load_gds(REPO / "benes" / "BenesLayout.gds", "TOP")
        routed, _ = load_gds(REPO / "benes" / "BenesLayout_routed.gds", "TOP")
        a = sorted(tuple(np.round(p.mean(axis=0), 3)) for p in base.layer((11, 0)).polygons)
        b = sorted(tuple(np.round(p.mean(axis=0), 3)) for p in routed.layer((11, 0)).polygons)
        self.assertEqual(a, b)
        for key in ((1, 0), (203, 0)):          # copied whole (gdstk must not split the bends)
            ours, theirs = base.layer(key).polygons, routed.layer(key).polygons
            self.assertEqual(len(ours), len(theirs))
            self.assertTrue(all(np.allclose(p, q) for p, q in zip(ours, theirs)))
        self.assertTrue(routed.has_layer((12, 0)))
        die = routed.layer((201, 0)).polygons[0]
        np.testing.assert_allclose([die[:, 0].min(), die[:, 1].min(), die[:, 0].max(), die[:, 1].max()],
                                   [-4650, -4650, 4650, 4650], atol=0.01)


if __name__ == "__main__":
    unittest.main()
