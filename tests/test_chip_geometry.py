import unittest

import numpy as np

from benes.core import chip_geometry as cg
from benes.core.network import BenesNetwork


class LayoutTests(unittest.TestCase):
    def test_every_network_switch_has_one_mzi(self):
        self.assertEqual(sorted(m.name for m in cg.MZIS), sorted(BenesNetwork().switches))
        self.assertEqual(cg.mzi("mzi4"), cg.mzi("S2.1"))

    def test_first_switch_of_each_stage_is_on_top(self):
        for stage in range(1, 6):
            members = [m for m in cg.MZIS if m.stage == stage]
            self.assertEqual(max(members, key=lambda m: m.hot_y).name, f"S{stage}.1")
            self.assertEqual(len({m.x for m in members}), 1)

    def test_each_mzi_has_a_trench_between_its_arms(self):
        for m in cg.MZIS:
            inside = [t for t in cg.TRENCHES
                      if t[0] > m.x - 75 and t[2] < m.x + 75 and m.cold_y < t[1] and t[3] < m.hot_y]
            self.assertEqual(len(inside), 1, m.name)
        self.assertEqual(cg.trenches_between((cg.mzi("S1.1").x, 1517.4), (cg.mzi("S1.1").x, 1453.4)), 1)

    def test_arms_are_balanced_and_end_on_the_mmi_ports(self):
        m = cg.mzi("S3.2")
        hot, cold = m.arm_path("hot"), m.arm_path("cold")
        length = lambda p: np.sum(np.hypot(*np.diff(p, axis=0).T))
        self.assertAlmostEqual(length(hot), length(cold), places=6)
        self.assertAlmostEqual(hot[0, 1] - m.axis_y, 1.0)
        self.assertAlmostEqual(cold[-1, 1] - m.axis_y, -1.0)
        self.assertAlmostEqual(hot[:, 1].max(), m.hot_y)
        self.assertAlmostEqual(cold[:, 1].min(), m.cold_y)

    def test_pair_geometry(self):
        g = cg.pair_geometry("S1.1", "S1.2")
        self.assertAlmostEqual(g["to_hot_um"], 150.0)
        self.assertAlmostEqual(g["to_cold_um"], 86.0)
        self.assertEqual((g["trenches_to_hot"], g["trenches_to_cold"]), (2, 1))


class ThermalModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = cg.thermal_crosstalk(decay_length_um=50, trench_conductance=0.02, grid_um=8)

    def test_self_coupling_is_one(self):
        np.testing.assert_allclose(np.diag(self.result.kappa), 1.0)

    def test_neighbour_below_heats_the_cold_arm(self):
        self.assertLess(self.result.kappa_of("S1.1", "S1.2"), 0)
        self.assertGreater(self.result.kappa_of("S1.2", "S1.1"), 0)

    def test_trenches_reduce_coupling(self):
        open_chip = cg.thermal_crosstalk(decay_length_um=50, trench_conductance=1.0, grid_um=8)
        self.assertLess(abs(self.result.kappa_of("S1.1", "S1.2")), abs(open_chip.kappa_of("S1.1", "S1.2")))


if __name__ == "__main__":
    unittest.main()
