"""Heater boundaries use signed one-second rates, including the opening sample."""

import unittest

import numpy as np

from thapps.dashboard import _add_boundary_volumes, _heater_boundaries


class HeaterBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.model = {"links": [{"id": name} for name in ("A", "B", "C", "D")]}

    def test_parallel_paths_and_reverse_flow_across_blocks(self):
        defs = _heater_boundaries(self.model, {
            "outlet": {"D": 1}, "fresh": {"A": 1, "B": -1}, "bypass": {"C": 1}
        })
        self.assertEqual([d["name"] for d in defs], ["fresh", "bypass", "outlet"])
        totals = np.zeros(3)
        flows = np.array([[2, 3, -1, 999], [-1, -1, 1, 999], [0, 2, 0, 999], [5, 6, 7, 999]])
        _add_boundary_volumes(defs, flows[:, :2], [0, 1], 3, totals)
        np.testing.assert_allclose(totals * 60, [7, 2, 11])
        _add_boundary_volumes(defs, flows[:, 2:], [2, 3], 3, totals)
        np.testing.assert_allclose(totals * 60, [5, 2, 18])
        _add_boundary_volumes(defs, flows[:, -1:], [3], 3, totals)
        np.testing.assert_allclose(totals * 60, [5, 2, 18])

    def test_only_explicit_link_sets_are_counted(self):
        self.assertEqual(_heater_boundaries(self.model, None), [])
        for value in ({}, {"fresh": {}}, {"other": {"A": 1}}, {"fresh": {"missing": 1}},
                      {"fresh": {"A": 0}}, {"fresh": {"A": True}}, {"fresh": 1},
                      {"fresh": {"B": 1}, "bypass": {"B": -1}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _heater_boundaries(self.model, value)
