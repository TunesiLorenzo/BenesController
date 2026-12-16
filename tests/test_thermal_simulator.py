import dataclasses
import tempfile
import unittest
from pathlib import Path

import numpy as np

from benes.thermal.model import (
    DEFAULT_HANDLE,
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
    build_handle_grid,
    build_thermal_grid,
    extract_heater,
    handle_layer_thicknesses,
    heater_polygon_at,
    load_gds,
    network_domain,
    rasterize_layer,
    simulate_network,
    suggest_contacts,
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


    def test_hover_finds_the_heater_polygon(self):
        layout = strip_layout(count=2)
        self.assertEqual(heater_polygon_at(layout, strip_layers(), (50, 62), 0.5), (HEATER, 1))
        self.assertEqual(heater_polygon_at(layout, strip_layers(), (50, 5), 1.5), (HEATER, 0))
        self.assertIsNone(heater_polygon_at(layout, strip_layers(), (50, 30), 1.0))

    def test_one_click_suggests_contacts_on_the_routing_overlaps(self):
        layout = strip_layout(count=2)
        a, b = suggest_contacts(layout, strip_layers(), (40, 61))
        self.assertAlmostEqual(a[0], 2.5, delta=0.5)
        self.assertAlmostEqual(b[0], 97.5, delta=0.5)
        self.assertAlmostEqual(a[1], 62, delta=0.5)
        solution = extract_heater(layout, Heater("H2", a, b), strip_layers())
        self.assertAlmostEqual(solution.resistance_ohm, RS_HEATER * 22.5, delta=0.01 * RS_HEATER * 22.5)

    def test_one_click_without_routing_uses_the_heater_ends(self):
        layers = {HEATER: LayerSetting("Heater", heater_material())}
        a, b = suggest_contacts(strip_layout(), layers, (50, 2), contact_um=3)
        self.assertLess(a[0], 5)
        self.assertGreater(b[0], 95)
        extract_heater(strip_layout(), Heater("H1", a, b), layers, contact_um=3)

    def test_click_beside_any_heater_suggests_nothing(self):
        with self.assertRaises(ValueError):
            suggest_contacts(strip_layout(), strip_layers(), (50, 40))


class LayoutViewTests(unittest.TestCase):
    """Click, drag and pan logic of the layout view, driven by synthetic mouse events."""

    def setUp(self):
        import matplotlib

        matplotlib.use("Agg")
        from matplotlib.backend_bases import MouseEvent
        from matplotlib.figure import Figure

        from benes.thermal.layout_view import LayoutView

        class Toolbar:
            mode = ""

            def push_current(self):
                pass

            def update(self):
                pass

        self.MouseEvent = MouseEvent
        self.figure = Figure(figsize=(4, 4), dpi=100)
        from matplotlib.backends.backend_agg import FigureCanvasAgg

        self.canvas = FigureCanvasAgg(self.figure)
        self.view = LayoutView(self.figure, self.canvas, Toolbar())
        self.view.draw_base(lambda axis: axis.plot([0, 100], [0, 100]), keep_view=False)
        self.view.axis.set_xlim(0, 100)
        self.view.axis.set_ylim(0, 100)
        self.canvas.draw()
        self.events = []
        self.view.on_click = lambda point, pixel: self.events.append(("click", point))
        self.view.on_drag_start = lambda point, pixel: point[0] < 50
        self.view.on_drag_move = lambda point: self.events.append(("move", point))
        self.view.on_drag_end = lambda point, moved: self.events.append(("end", moved))

    def mouse(self, name, point, button=1):
        x, y = self.view.pixel(point)
        event = self.MouseEvent(name, self.canvas, x, y, button)
        self.canvas.callbacks.process(name, event)

    def test_click_fires_on_release_only(self):
        self.mouse("button_press_event", (70, 70))
        self.assertEqual(self.events, [])
        self.mouse("button_release_event", (70.2, 70))
        self.assertEqual(self.events[0][0], "click")

    def test_press_and_move_away_is_not_a_click(self):
        self.mouse("button_press_event", (70, 70))
        self.mouse("button_release_event", (90, 70))
        self.assertEqual(self.events, [])

    def test_drag_moves_the_item(self):
        self.mouse("button_press_event", (20, 20))
        self.mouse("motion_notify_event", (30, 25))
        self.mouse("button_release_event", (30, 25))
        self.assertEqual([e[0] for e in self.events], ["move", "end"])
        self.assertTrue(self.events[-1][1])

    def test_right_drag_pans_without_clicking(self):
        self.mouse("button_press_event", (50, 50), button=3)
        self.mouse("motion_notify_event", (60, 50), button=3)
        self.mouse("button_release_event", (60, 50), button=3)
        np.testing.assert_allclose(self.view.axis.get_xlim(), (-10, 90), atol=0.5)
        self.assertEqual(self.events, [])

    def test_overlay_is_replaced_not_stacked(self):
        draw = lambda axis: axis.plot([10], [10], "o")  # noqa: E731
        self.view.draw_overlay(draw)
        count = len(self.view.axis.lines)
        self.view.draw_overlay(draw)
        self.assertEqual(len(self.view.axis.lines), count)
        self.view.draw_overlay(None)
        self.assertEqual(len(self.view.axis.lines), count - 1)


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

    def test_arm_gain_turns_a_settled_rise_into_own_heater_power(self):
        from benes.thermal.optics import equivalent_drive_mw

        probe = ArmProbe("M", np.array(((0.0, 2.0), (100.0, 2.0))), np.array(((0.0, 30.0), (100.0, 30.0))))
        bounds = network_domain(self.solutions, (probe,), 20.0)
        grid = build_thermal_grid(self.layout, self.layers, MATERIAL_PRESETS["Silicon dioxide"], bounds, 2.0)
        result = simulate_network(grid, self.solutions, self.circuit(Waveform("constant", 1.0)), 8e-6, 4e-6,
                                  substrate_h_w_m2k=7e5, probes=(probe,), start_steady=True,
                                  probe_heaters={"M": "H1"})
        gain = result.arm_gain_k_per_w["M"]
        self.assertGreater(gain, 0)
        drive = equivalent_drive_mw(result.arm_traces["M"].differential_temperature_c, gain)
        np.testing.assert_allclose(drive, result.heater_power_w[0] * 1e3, rtol=1e-6)


class HandleTests(TransientTests):
    """The silicon handle as graded sublayers under the top sheet."""

    # TransientTests' own cases run there; only the handle cases run here.
    test_transient_settles_to_steady_state = test_square_wave_heats_and_cools = None
    test_temperature_target_is_reached_with_crosstalk = test_arm_probe_traces = None

    def handle(self, material=DEFAULT_HANDLE, mount_h=1e5, trench_depth_um=0.0, layers=None):
        return build_handle_grid(self.layout, layers or self.layers, material, self.bounds(), 20.0, 200.0,
                                 trench_depth_um, mount_h)

    def bounds(self):
        x0, x1, y0, y1 = self.grid.extent
        return x0, y0, x1, y1

    def test_sublayers_double_downward(self):
        self.assertEqual(handle_layer_thicknesses(725.0), [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 410.0])
        self.assertAlmostEqual(sum(handle_layer_thicknesses(123.4)), 123.4)

    def test_ideal_handle_matches_direct_loss(self):
        # A near-perfect conductor held at ambient underneath is the old direct loss to the ambient.
        ideal = dataclasses.replace(DEFAULT_HANDLE, thermal_conductivity=1e6, thickness_um=50.0)
        circuit = self.circuit(Waveform("constant", 1.0))
        direct = simulate_network(self.grid, self.solutions, circuit, 8e-6, 4e-6, substrate_h_w_m2k=7e5,
                                  start_steady=True)
        handled = simulate_network(self.grid, self.solutions, circuit, 8e-6, 4e-6, substrate_h_w_m2k=7e5,
                                   start_steady=True, handle=self.handle(ideal, mount_h=1e12))
        rise = direct.heater_temperature_c[:, 0] - 20
        np.testing.assert_allclose(handled.heater_temperature_c[:, 0] - 20, rise, rtol=2e-3, atol=1e-3)

    def test_handle_adds_a_slow_tail(self):
        circuit = self.circuit(Waveform("constant", 1.0))
        handle = self.handle()
        direct = simulate_network(self.grid, self.solutions, circuit, 400e-6, 4e-6, substrate_h_w_m2k=7e5)
        handled = simulate_network(self.grid, self.solutions, circuit, 400e-6, 4e-6, substrate_h_w_m2k=7e5,
                                   handle=handle, frame_count=5)
        t_direct, t_handle = direct.heater_temperature_c[0] - 20, handled.heater_temperature_c[0] - 20
        early, late = np.searchsorted(direct.times_s, 100e-6), -1
        self.assertAlmostEqual(t_direct[late], t_direct[early], delta=0.01 * t_direct[late])  # settled
        self.assertGreater(t_handle[late], t_direct[late])        # the handle adds heat...
        # ...and keeps adding it after the oxide alone has settled.
        self.assertGreater(t_handle[late] - t_handle[early], 10 * abs(t_direct[late] - t_direct[early]))
        self.assertEqual(handled.handle_frames.shape, (len(handled.frame_times_s), *handle.shape))
        self.assertGreater(handled.handle_frames[-1].max(), 20.0)
        self.assertIsNone(direct.handle_frames)

    def test_trench_cuts_into_the_handle(self):
        trench = (203, 0)
        layout = dataclasses.replace(self.layout, layers=self.layout.layers + (
            LayerGeometry(trench, (rectangle(0, -10, 100, 70),)),))   # covers the whole cell at (50, 30)
        layers = {**self.layers, trench: LayerSetting("Trench", MATERIAL_PRESETS["Air"])}
        handle = build_handle_grid(layout, layers, DEFAULT_HANDLE, self.bounds(), 20.0, 200.0, 30.0, 1e5)
        iy, ix = handle.cell_index(np.array([50.0]), np.array([30.0]))
        column = handle.conductivity[:, iy[0], ix[0]]
        k = DEFAULT_HANDLE.thermal_conductivity
        air = MATERIAL_PRESETS["Air"].thermal_conductivity
        self.assertAlmostEqual(column[0], air)                   # 0-5 um: air
        self.assertAlmostEqual(column[2], 0.25 * k + 0.75 * air)  # 15-35 um: cut to 30 um, 3/4 air
        self.assertEqual(column[3], k)                           # 35-75 um: below the trench
        self.assertEqual(handle.conductivity[0, 0, 0], k)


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
        self.assertEqual(again.handle, project.handle)

    def test_embedded_calibration_round_trip(self):
        from benes.thermal.optics import MziPhase, calibration_from_dict, calibration_to_dict

        fits = {"S1.1": MziPhase(24.9, -0.04, 28.1, "run_a", 0.51, 2.26), "S5.3": MziPhase(23.7, 0.2, None, "run_b")}
        project = Project("chip.gds", "TOP", strip_layers(), calibration=calibration_to_dict(fits))
        again = Project.from_json(project.to_json())
        self.assertEqual(calibration_from_dict(again.calibration), fits)
        self.assertNotIn('"calibration"', Project("chip.gds", "TOP", strip_layers()).to_json())

    def test_shipped_setup_embeds_every_mzi_calibration(self):
        from benes.core.network import BenesNetwork
        from benes.thermal.optics import calibration_from_dict

        setup = Path(__file__).resolve().parents[1] / "benes" / "thermal_setup.json"
        fits = calibration_from_dict(Project.from_json(setup.read_text(encoding="utf-8")).calibration)
        self.assertEqual(set(fits), set(BenesNetwork().switches))
        for fit in fits.values():
            self.assertIsNotNone(fit.cross_voltage_v)
            self.assertIsNotNone(fit.bar_voltage_v)

    def test_handle_round_trip(self):
        project = Project("chip.gds", "TOP", strip_layers(),
                          handle=dataclasses.replace(DEFAULT_HANDLE, thickness_um=500.0))
        project.settings.update(handle_enabled=True, trench_depth_um=400.0)
        again = Project.from_json(project.to_json())
        self.assertEqual(again.handle.thickness_um, 500.0)
        self.assertTrue(again.settings["handle_enabled"])
        self.assertEqual(again.settings["trench_depth_um"], 400.0)


class PadDialogTests(unittest.TestCase):
    def test_pad_kind_is_not_overwritten_by_waveform(self):
        import tkinter as tk

        from benes.thermal.gui import PadDialog

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        root.withdraw()
        try:
            dialog = PadDialog(root, Pad("P1", "Drive", 0.0, 0.0), None, ["H1"], taken=set())
            # Pick "Ground" in the Kind combobox itself, as a user does.
            kind_combo = next(w for w in dialog.body.winfo_children()
                              if w.winfo_class() == "TCombobox" and "Ground" in w.cget("values"))
            kind_combo.set("Ground")
            dialog.accept()
            self.assertEqual(dialog.pad.kind, "Ground")
        finally:
            root.destroy()


class SwitchStateDialogTests(unittest.TestCase):
    def test_route_and_step_set_the_pad_waveforms(self):
        import tkinter as tk

        from benes.core.network import BenesNetwork
        from benes.thermal.gui import SwitchStateDialog
        from benes.thermal.optics import MziPhase, route_states

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        root.withdraw()
        try:
            names = list(BenesNetwork().switches)
            rows = [(name, Pad(f"V{i}", "Drive", 0.0, 0.0), MziPhase(cross_voltage_v=0.1 * i, bar_voltage_v=2 + 0.1 * i))
                    for i, name in enumerate(names, start=1)]
            dialog = SwitchStateDialog(root, rows, "50")
            dialog.set_all("cross")
            dialog.routes.set("1>4")
            path = route_states([(0, 3)])
            stepped = next(name for name in names if name not in path)
            dialog.step_switch.set(stepped)
            dialog.accept()
            waveforms, inputs, _ = dialog.result
            self.assertEqual(inputs, "0, off, off, off, off, off")
            for i, name in enumerate(names, start=1):
                waveform = waveforms[f"V{i}"]
                if name == stepped:
                    self.assertEqual((waveform.kind, waveform.value, waveform.high),
                                     ("step", 0.1 * i, 2 + 0.1 * i))
                    self.assertAlmostEqual(waveform.delay_s, 50e-6)
                else:
                    expected = 0.1 * i if path.get(name, True) else 2 + 0.1 * i
                    self.assertEqual((waveform.kind, waveform.value), ("constant", expected))
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
