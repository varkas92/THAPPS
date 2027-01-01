"""Heater boundaries use signed one-second rates, including the opening sample."""

import unittest
from pathlib import Path
import ast
import re

import numpy as np

from thapps.dashboard import _add_boundary_volumes, _heater_boundaries, heater_measurements


class HeaterBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.model = {"links": [{"id": name} for name in ("A", "B", "C", "D")]}

    def test_parallel_paths_and_reverse_flow_across_blocks(self):
        defs = _heater_boundaries(self.model, {
            "outlet": "D", "fresh": ["A", "B"], "bypass": "C"
        })
        self.assertEqual([d["name"] for d in defs], ["fresh", "bypass", "outlet"])
        totals = np.zeros(3)
        # Real reverse flows must retain their sign. The final sample has no duration.
        flows = np.array([[2, 3, -1, 999], [1, 1, -1, 999], [0, 2, 0, 999], [5, 6, 7, 999]])
        _add_boundary_volumes(defs, flows[:, :2], [0, 1], 3, totals)
        np.testing.assert_allclose(totals * 60, [7, 2, 11])
        _add_boundary_volumes(defs, flows[:, 2:], [2, 3], 3, totals)
        np.testing.assert_allclose(totals * 60, [5, 2, 18])

    def test_require_both_measurements_only_when_table_configured(self):
        self.assertEqual(_heater_boundaries(self.model, None), [])
        minimal = dict(fresh="A", outlet="D")
        self.assertEqual(len(_heater_boundaries(self.model, minimal)), 2)
        for value in ({}, {"fresh": "A"}, {"outlet": "D"}, {"fresh": "A", "outlet": "A"},
                      dict(minimal, other="C"), dict(minimal, bypass="A"),
                      dict(minimal, return_to_heaters="C", return_to_tmv="C"),
                      dict(minimal, bypass="C", return_to_tmv="C")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _heater_boundaries(self.model, value)
        for value in ([], "", None, "missing", ["C", "C"], ["A", 1], {"A": 1},
                      {"A": -1}, 1, -1, ["A", " "], [["A"]]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _heater_boundaries(self.model, dict(minimal, fresh=value))

    def test_complete_example_matches_the_schematic(self):
        root = Path(__file__).resolve().parents[1]
        guide = (root / "README.md").read_text(encoding="utf-8")
        example = re.search(r"```python\nHEATER_BOUNDARIES = (\{.*?\})\n```", guide, re.S)
        table = ast.literal_eval(example[1])
        diagram = (root / "docs" / "heater_measurements.svg").read_text(encoding="utf-8")
        self.assertEqual(len(table), 10)
        self.assertEqual(len(set(table.values())), 10)
        self.assertEqual(set(heater_measurements(table.values(), table)), set(table))
        for link in table.values():
            self.assertIn(">" + link + "<", diagram)

    def test_api_rejects_invalid_locations_before_creating_output(self):
        from tests.support.coupled_tmvs import circulation_case
        from thapps.coupled import CoupledModel
        from tempfile import TemporaryDirectory
        model = CoupledModel(*circulation_case(), 7, {}, {})
        with TemporaryDirectory() as t:
            folder = Path(t) / "invalid"
            with self.assertRaisesRegex(ValueError, "Missing required measurement: fresh"):
                model.run(output_dir=folder, duration_s=1, heater_boundaries={"outlet": "D"})
            self.assertFalse(folder.exists())
