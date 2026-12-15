import dataclasses
import tempfile
import unittest
from pathlib import Path

import numpy as np

from benes.thermal.model import (
    MATERIAL_PRESETS,
    ArmProbe,
    CircuitNetwork,
    Heater,
    LayerGeometry,
    LayerSetting,
    LayoutGeometry,
    Material,
    Pad,
    Resistor,
    Waveform,
    build_thermal_grid,
    extract_heater,
    load_gds,
    network_domain,
    rasterize_layer,
    simulate_network,
)
from benes.thermal.project import Project

HEATER, ROUTING = (11, 0), (12, 0)
RS_HEATER = 3.0


def rectangle(x0, y0, x1, y1):
    return np.array(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), dtype=float)


def heater_material():
    base = MATERIAL_PRESETS["Titanium nitride"]
    return Material("TiN", 1.0, base.thermal_conductivity, base.density, base.heat_capacity,
                    0.2).with_sheet_resistance(RS_HEATER)


def strip_layout(count=1, pitch=60.0):
    """``count`` 100 x 4 um heaters with 5 um routing overlaps at both ends."""

    heaters, routing = [], []
    for i in range(count):
        y = i * pitch
        heaters.append(rectangle(0, y, 100, y + 4))
        routing.append(rectangle(-20, y - 2, 5, y + 6))
        routing.append(rectangle(95, y - 2, 120, y + 6))
    return LayoutGeometry(Path("synthetic.gds"), "TOP", 1e-6, (
        LayerGeometry(HEATER, tuple(heaters)), LayerGeometry(ROUTING, tuple(routing))))


def strip_layers():
    return {HEATER: LayerSetting("Heater", heater_material()),
            ROUTING: LayerSetting("Routing", MATERIAL_PRESETS["Aluminum"])}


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
        self.assertEqual(layout.layers[0].key, (7, 2))
        np.testing.assert_allclose(layout.layers[0].bboxes[0], (20, 0, 30, 4))


class RasterTests(unittest.TestCase):
    def test_coverage_is_area_weighted(self):
        layer = LayerGeometry((1, 0), (rectangle(0, 0, 3, 1.5),))
        coverage = rasterize_layer(layer, (0, 0), 1.0, (2, 4), supersample=4)
        np.testing.assert_allclose(coverage, [[1, 1, 1, 0], [0.5, 0.5, 0.5, 0]])

    def test_trench_replaces_stack_and_films_add(self):
        layout = LayoutGeometry(Path("t.gds"), "TOP", 1e-6, (
            LayerGeometry((1, 0), (rectangle(0, 0, 10, 10),)),
            LayerGeometry((2, 0), (rectangle(0, 0, 4, 10),)),
        ))
        silicon, air = MATERIAL_PRESETS["Silicon"], MATERIAL_PRESETS["Air"]
        oxide = MATERIAL_PRESETS["Silicon dioxide"]
        grid = build_thermal_grid(layout, {(1, 0): LayerSetting("Passive", silicon),
                                           (2, 0): LayerSetting("Trench", air)},
                                  oxide, (0, 0, 10, 10), grid_um=2.0)
        film = oxide.thermal_conductivity * 2e-6 + silicon.thermal_conductivity * 0.22e-6
        self.assertAlmostEqual(grid.sheet_conductance[0, -1], film)
        self.assertAlmostEqual(grid.sheet_conductance[0, 0], air.thermal_conductivity * 2e-6)

    def test_boundary_beyond_the_gds_is_background_film(self):
        layout = LayoutGeometry(Path("t.gds"), "TOP", 1e-6, (LayerGeometry((1, 0), (rectangle(0, 0, 10, 10),)),))
        oxide = MATERIAL_PRESETS["Silicon dioxide"]
        grid = build_thermal_grid(layout, {(1, 0): LayerSetting("Passive", MATERIAL_PRESETS["Silicon"])},
                                  oxide, (-40, -40, 50, 50), grid_um=2.0)
        self.assertEqual(grid.extent, (-40.0, 50.0, -40.0, 50.0))
        self.assertAlmostEqual(grid.sheet_conductance[0, 0], oxide.thermal_conductivity * 2e-6)
        self.assertGreater(grid.sheet_conductance[22, 22], grid.sheet_conductance[0, 0])


class HeaterExtractionTests(unittest.TestCase):
    def test_routing_overlap_defines_contacts(self):
        layout = strip_layout()
        solution = extract_heater(layout, Heater("H1", (2, 2), (98, 2)), strip_layers())
        # 90 um between the overlaps over a 4 um width: 22.5 squares.
        self.assertAlmostEqual(solution.resistance_ohm, RS_HEATER * 22.5, delta=0.01 * RS_HEATER * 22.5)
        self.assertAlmostEqual(solution.power_fraction.sum(), 1.0)
        self.assertGreater(solution.contact_a.sum(), 0)

    def test_circular_contacts_without_routing(self):
        layers = {HEATER: LayerSetting("Heater", heater_material())}
        solution = extract_heater(strip_layout(), Heater("H1", (1, 2), (99, 2)), layers, contact_um=3)
        self.assertGreater(solution.resistance_ohm, RS_HEATER * 22.5)
        self.assertLess(solution.resistance_ohm, RS_HEATER * 25.5)

    def test_click_off_metal_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "contact A"):
            extract_heater(strip_layout(), Heater("H1", (50, 40), (98, 2)), strip_layers())


class CircuitTests(unittest.TestCase):
    def test_series_drive_and_heater_power(self):
        heater = Heater("H", (0, 0), (1, 0))
        pads = [Pad("VIN", "Drive", 0, 0, Waveform("constant", 10.0)), Pad("GND", "Ground", 0, 0)]
        resistors = [Resistor("Rin", "VIN", "H:A", 10.0), Resistor("Rout", "H:B", "GND", 10.0)]
        circuit = CircuitNetwork([(heater, 80.0)], pads, resistors)
        np.testing.assert_allclose(circuit.heater_powers([10.0]), [0.8])
        np.testing.assert_allclose(circuit.channel_currents([10.0]), [0.1])
        self.assertAlmostEqual(circuit.node_voltages([10.0])["H:A"], 9.0)

    def test_shared_ground_couples_two_channels(self):
        h1, h2 = Heater("H1", (0, 0), (1, 0)), Heater("H2", (0, 1), (1, 1))
        pads = [Pad("P1", "Drive", 0, 0), Pad("P2", "Drive", 0, 0), Pad("G", "Ground", 0, 0)]
        resistors = [Resistor("R1", "P1", "H1:A", 1.0), Resistor("R2", "P2", "H2:A", 1.0),
                     Resistor("Rj1", "H1:B", "J", 1.0), Resistor("Rj2", "H2:B", "J", 1.0),
                     Resistor("Rg", "J", "G", 10.0)]
        pads.append(Pad("J", "Node", 0, 0))
        circuit = CircuitNetwork([(h1, 100.0), (h2, 100.0)], pads, resistors)
        alone = circuit.heater_powers([5.0, 0.0])[0]
        together = circuit.heater_powers([5.0, 5.0])[0]
        self.assertLess(together, alone)  # the shared ground lifts H1's return node
        self.assertGreater(circuit.heater_powers([5.0, 0.0])[1], 0)  # H2 sees part of H1's drop

    def test_unconnected_sections_are_ignored_but_floating_heaters_rejected(self):
        heater = Heater("H", (0, 0), (1, 0))
        pads = [Pad("VIN", "Drive", 0, 0), Pad("GND", "Ground", 0, 0), Pad("X", "Node", 0, 0),
                Pad("Y", "Node", 0, 0)]
        resistors = [Resistor("Rin", "VIN", "H:A", 1.0), Resistor("Rout", "H:B", "GND", 1.0),
                     Resistor("Rxy", "X", "Y", 1.0)]
        circuit = CircuitNetwork([(heater, 10.0)], pads, resistors)
        self.assertEqual(circuit.floating, ["Rxy"])
        with self.assertRaisesRegex(ValueError, "not connected"):
            CircuitNetwork([(heater, 10.0)], pads, resistors[2:])
        with self.assertRaisesRegex(ValueError, "neither a pad"):
            CircuitNetwork([(heater, 10.0)], pads, [Resistor("Rz", "VIN", "Z", 1.0)])


class WaveformTests(unittest.TestCase):
    def test_square_and_step(self):
        square = Waveform("square", 0.5, 2.0, period_s=10e-6, duty=0.3, delay_s=5e-6)
        t = np.array([0, 5.5, 7.9, 8.1, 15.5, 18.5]) * 1e-6
        np.testing.assert_allclose(square.voltage(t), [0.5, 2, 2, 0.5, 2, 0.5])
        step = Waveform("step", 1.0, 3.0, delay_s=2e-6)
        np.testing.assert_allclose(step.voltage(np.array([1e-6, 2e-6, 3e-6])), [1, 3, 3])
        with self.assertRaises(ValueError):
            Waveform("square", 0, 1, period_s=0).validate("P")


class TransientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.layout = strip_layout(count=2)
        cls.layers = strip_layers()
        cls.heaters = [Heater("H1", (2, 2), (98, 2)), Heater("H2", (2, 62), (98, 62))]
        cls.solutions = [extract_heater(cls.layout, h, cls.layers) for h in cls.heaters]
        bounds = network_domain(cls.solutions, (), 20.0)
        cls.grid = build_thermal_grid(cls.layout, cls.layers, MATERIAL_PRESETS["Silicon dioxide"], bounds, 2.0)

    def circuit(self, w1, w2=Waveform(), heater1=""):
        pads = [Pad("P1", "Drive", 0, 0, w1, heater1), Pad("P2", "Drive", 0, 60, w2), Pad("G", "Ground", 0, 0)]
        resistors = [Resistor("R1", "P1", "H1:A", 20.0), Resistor("R2", "P2", "H2:A", 20.0),
                     Resistor("G1", "H1:B", "G", 2.0), Resistor("G2", "H2:B", "G", 2.0)]
        return CircuitNetwork([(s.heater, s.resistance_ohm) for s in self.solutions], pads, resistors)

    def test_transient_settles_to_steady_state(self):
        circuit = self.circuit(Waveform("constant", 1.0))
        transient = simulate_network(self.grid, self.solutions, circuit, 400e-6, 4e-6, substrate_h_w_m2k=7e5)
        steady = simulate_network(self.grid, self.solutions, circuit, 8e-6, 4e-6, substrate_h_w_m2k=7e5,
                                  start_steady=True)
        self.assertAlmostEqual(transient.heater_temperature_c[0, -1], steady.heater_temperature_c[0, 0],
                               delta=0.01 * (steady.heater_temperature_c[0, 0] - 20))
        np.testing.assert_allclose(steady.heater_temperature_c[0], steady.heater_temperature_c[0, 0], rtol=1e-9)
        self.assertGreater(steady.heater_temperature_c[0, 0], steady.heater_temperature_c[1, 0] + 1)
        self.assertGreater(steady.heater_temperature_c[1, 0], 20.0)  # thermal crosstalk

    def test_square_wave_heats_and_cools(self):
        circuit = self.circuit(Waveform(), Waveform("square", 0.0, 1.0, 100e-6, 0.5, 20e-6))
        result = simulate_network(self.grid, self.solutions, circuit, 200e-6, 2e-6, substrate_h_w_m2k=7e5)
        t2 = result.heater_temperature_c[1]
        times = result.times_s
        self.assertAlmostEqual(t2[0], 20.0)
        self.assertEqual(result.heater_power_w[1, np.searchsorted(times, 10e-6)], 0.0)
        on_end, off_end = np.searchsorted(times, 70e-6), np.searchsorted(times, 120e-6)
        self.assertGreater(t2[on_end], t2[on_end - 10])
        self.assertLess(t2[off_end], t2[on_end])
        self.assertTrue(any(abs(t - 70e-6) < 3e-6 for t in result.frame_times_s))

    def test_temperature_target_is_reached_with_crosstalk(self):
        circuit = self.circuit(Waveform("temperature", 45.0), Waveform("constant", 1.5), heater1="H1")
        result = simulate_network(self.grid, self.solutions, circuit, 8e-6, 4e-6, substrate_h_w_m2k=7e5,
                                  start_steady=True)
        self.assertAlmostEqual(result.heater_temperature_c[0, 0], 45.0, places=4)
        self.assertIn("P1", result.temperature_voltages)
        # A weak substrate leak (~50 um thermal length) lets H2 alone heat H1 above the target.
        low = self.circuit(Waveform("temperature", 20.001), Waveform("constant", 3.0), heater1="H1")
        with self.assertRaisesRegex(ValueError, "below"):
            simulate_network(self.grid, self.solutions, low, 8e-6, 4e-6, substrate_h_w_m2k=1e3)

    def test_arm_probe_traces(self):
        probe = ArmProbe("M", np.array(((0.0, 2.0), (100.0, 2.0))), np.array(((0.0, 30.0), (100.0, 30.0))))
        bounds = network_domain(self.solutions, (probe,), 20.0)
        grid = build_thermal_grid(self.layout, self.layers, MATERIAL_PRESETS["Silicon dioxide"], bounds, 2.0)
        result = simulate_network(grid, self.solutions, self.circuit(Waveform("constant", 1.0)), 40e-6, 4e-6,
                                  probes=(probe,))
        trace = result.arm_traces["M"]
        self.assertGreater(trace.differential_temperature_c[-1], 0)
        self.assertEqual(len(trace.hot_temperature_c), len(result.times_s))


class ProjectTests(unittest.TestCase):
    def test_project_round_trip(self):
        project = Project("chip.gds", "TOP", strip_layers(), heaters=[Heater("H1", (1, 2), (3, 4))],
                          pads=[Pad("P", "Drive", 1, 2, Waveform("square", 0, 2, 1e-3, 0.25, 0), "H1")],
                          resistors=[Resistor("R", "P", "H1:A", 5.0)], probes=["S1.1"])
        project.settings["domain"] = [0.0, -5.0, 120.0, 70.0]
        again = Project.from_json(project.to_json())
        self.assertEqual(again.heaters, project.heaters)
        self.assertEqual(again.pads, project.pads)
        self.assertEqual(again.resistors, project.resistors)
        self.assertEqual(again.layers, project.layers)
        self.assertEqual(again.settings["domain"], [0.0, -5.0, 120.0, 70.0])
        self.assertEqual(dataclasses.asdict(again.background), dataclasses.asdict(project.background))


if __name__ == "__main__":
    unittest.main()
