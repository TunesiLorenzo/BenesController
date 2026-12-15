import tempfile
import unittest
from pathlib import Path

import numpy as np

from benes.thermal.model import (
    MATERIAL_PRESETS,
    ArmProbe,
    CircuitResistor,
    LayerGeometry,
    LayoutGeometry,
    Material,
    build_grid,
    build_heater_grid,
    calculate_arm_traces,
    electrical_from_lumped,
    load_gds,
    simulate_pulse,
    solve_lumped_circuit,
    solve_electrical,
)


def rectangle(x0, y0, x1, y1):
    return np.array(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), dtype=float)


class GdsLoadingTests(unittest.TestCase):
    def test_loads_top_cell_and_flattens_references(self):
        try:
            import gdstk
        except ImportError:
            self.skipTest("optional gdstk is not installed")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "layout.gds"
            library = gdstk.Library(unit=1e-6)
            child = library.new_cell("CHILD")
            child.add(gdstk.rectangle((0, 0), (10, 4), layer=7, datatype=2))
            top = library.new_cell("TOP")
            top.add(gdstk.Reference(child, origin=(20, 0)))
            library.write_gds(path)

            layout, names = load_gds(path)

        self.assertEqual(names, ("TOP",))
        self.assertEqual(layout.cell_name, "TOP")
        self.assertEqual(layout.layers[0].key, (7, 2))
        np.testing.assert_allclose(layout.layers[0].polygons[0].min(axis=0), (20, 0))


class ElectroThermalModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = (1, 0)
        # A 100 x 10 um strip, plus explicit 5 um contact polygons at each end.
        cls.layout = LayoutGeometry(
            Path("synthetic.gds"), "TOP", 1e-6,
            (LayerGeometry(cls.key, (
                rectangle(0, 0, 100, 10),
                rectangle(0, 0, 5, 10),
                rectangle(95, 0, 100, 10),
            )),),
        )
        cls.metal = Material("Test metal", 1e6, 100.0, 1000.0, 1000.0, 1.0)
        cls.grid = build_grid(
            cls.layout, {cls.key: cls.metal}, grid_um=1.0,
            background=MATERIAL_PRESETS["Silicon dioxide"],
        )

    def test_strip_resistance_and_power_conservation(self):
        electrical = solve_electrical(
            self.grid,
            self.grid.polygon_masks[(self.key, 1)],
            self.grid.polygon_masks[(self.key, 2)],
            voltage_v=1.0,
        )
        # The fixed-potential contact cell centres are about 91 um apart.
        self.assertAlmostEqual(electrical.resistance_ohm, 9.1, delta=0.15)
        self.assertAlmostEqual(electrical.total_power_w, electrical.voltage_v * electrical.current_a,
                               places=10)
        self.assertAlmostEqual(np.nanmax(electrical.potential_v), 1.0)
        self.assertAlmostEqual(np.nanmin(electrical.potential_v), 0.0)

    def test_contacts_can_select_two_ends_of_one_continuous_polygon(self):
        source = self.grid.contact_mask(2.5, 5.0, diameter_um=4.0)
        ground = self.grid.contact_mask(97.5, 5.0, diameter_um=4.0)
        electrical = solve_electrical(self.grid, source, ground, voltage_v=1.0)
        self.assertTrue(np.isfinite(electrical.resistance_ohm))
        self.assertGreater(electrical.current_a, 0)
        self.assertFalse(np.any(source & ground))

    def test_rectangular_pulse_heats_then_cools(self):
        electrical = solve_electrical(
            self.grid,
            self.grid.polygon_masks[(self.key, 1)],
            self.grid.polygon_masks[(self.key, 2)],
            voltage_v=0.1,
        )
        result = simulate_pulse(
            self.grid, electrical, pulse_duration_s=10e-6, total_time_s=40e-6,
            time_step_s=1e-6, ambient_c=20.0, substrate_h_w_m2k=1e6,
        )
        self.assertEqual(result.temperature_c.shape[0], 41)
        self.assertGreater(result.peak_temperature_c, 20.0)
        self.assertLess(result.max_temperature_c[-1], result.peak_temperature_c)
        self.assertAlmostEqual(result.times_s[-1], 40e-6)

    def test_disconnected_pads_are_rejected(self):
        isolated = LayoutGeometry(
            Path("isolated.gds"), "TOP", 1e-6,
            (LayerGeometry(self.key, (rectangle(0, 0, 5, 5), rectangle(20, 0, 25, 5))),),
        )
        grid = build_grid(isolated, {self.key: self.metal}, grid_um=1.0)
        with self.assertRaisesRegex(ValueError, "No conductive path"):
            solve_electrical(grid, grid.polygon_masks[(self.key, 0)],
                             grid.polygon_masks[(self.key, 1)], 1.0)


class LumpedCircuitTests(unittest.TestCase):
    def setUp(self):
        self.resistors = (
            CircuitResistor("input lead", "VIN", "H+", 10.0),
            CircuitResistor("heater", "H+", "H-", 80.0),
            CircuitResistor("return lead", "H-", "GND", 10.0),
        )

    def test_series_network_finds_heater_current_and_power(self):
        result = solve_lumped_circuit(self.resistors, "VIN", "GND", 10.0)
        self.assertAlmostEqual(result.equivalent_resistance_ohm, 100.0)
        self.assertAlmostEqual(result.source_current_a, 0.1)
        self.assertAlmostEqual(result.node_voltages_v["H+"], 9.0)
        self.assertAlmostEqual(result.node_voltages_v["H-"], 1.0)
        self.assertAlmostEqual(result.powers_w["heater"], 0.8)

    def test_parallel_branch_is_included_in_supply_current(self):
        circuit = self.resistors + (CircuitResistor("bypass", "VIN", "GND", 100.0),)
        result = solve_lumped_circuit(circuit, "VIN", "GND", 10.0)
        self.assertAlmostEqual(result.source_current_a, 0.2)
        self.assertAlmostEqual(result.equivalent_resistance_ohm, 50.0)
        self.assertAlmostEqual(result.powers_w["heater"], 0.8)

    def test_only_heater_power_is_deposited_in_cropped_domain(self):
        circuit = solve_lumped_circuit(self.resistors, "VIN", "GND", 10.0)
        grid, mask = build_heater_grid(
            (0, 0, 100, 5), 1e-6, self.metal(), MATERIAL_PRESETS["Silicon dioxide"],
            grid_um=1.0, margin_um=10.0,
        )
        electrical = electrical_from_lumped(grid, mask, circuit, "heater")
        self.assertEqual(grid.shape, (25, 120))
        self.assertAlmostEqual(electrical.total_power_w, 0.8)
        self.assertTrue(np.all(electrical.power_w[~mask] == 0))
        self.assertIs(electrical.circuit, circuit)

    def test_selected_arm_paths_expand_domain_and_produce_differential_trace(self):
        circuit = solve_lumped_circuit(self.resistors, "VIN", "GND", 1.0)
        hot = np.array(((0.0, 1.0), (100.0, 1.0)))
        cold = np.array(((0.0, -20.0), (100.0, -20.0)))
        probe = ArmProbe("MZI", hot, cold)
        grid, mask = build_heater_grid(
            (0, 0, 100, 2), 1e-6, self.metal(), MATERIAL_PRESETS["Silicon dioxide"],
            grid_um=1.0, margin_um=2.0, include_points=(hot, cold),
        )
        electrical = electrical_from_lumped(grid, mask, circuit, "heater")
        result = simulate_pulse(grid, electrical, 5e-6, 10e-6, 1e-6)
        result.arm_traces = calculate_arm_traces(grid, result, (probe,))
        trace = result.arm_traces["MZI"]
        self.assertAlmostEqual(trace.hot_temperature_c[0], 20.0)
        self.assertGreater(trace.hot_temperature_c.max(), trace.cold_temperature_c.max())
        self.assertGreater(trace.differential_temperature_c.max(), 0)
        self.assertLessEqual(grid.extent[2], cold[:, 1].min())
        self.assertGreaterEqual(grid.extent[3], hot[:, 1].max())

    def test_disconnected_circuit_section_is_rejected(self):
        circuit = self.resistors + (CircuitResistor("unused", "X", "Y", 1.0),)
        with self.assertRaisesRegex(ValueError, "disconnected"):
            solve_lumped_circuit(circuit, "VIN", "GND", 10.0)

    @staticmethod
    def metal():
        return Material("Heater", 1e6, 20.0, 5000.0, 500.0, 0.2)


if __name__ == "__main__":
    unittest.main()
