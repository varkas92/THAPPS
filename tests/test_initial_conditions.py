"""Check water and wall temperatures for snapshots and small networks."""

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from tests.support.coupled_tmvs import hierarchical_case
from thapps.coupled import run_coupled
from thapps.inputs import apply_initial_temperatures


class InitialTemperatureChecks(unittest.TestCase):
    def setUp(self):
        self.wn, self.inputs, self.props = hierarchical_case()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "initial.csv"
        self.frame = self.inputs.pipes[["ID", "element_type", "initial_T_C"]].copy()
        self.frame["initial_T_C"] = self.frame.initial_T_C.astype(float)
        self.frame.loc[self.frame.element_type == "pipe", "initial_T_C"] = 31.25
        self.frame["snapshot_time_s"] = 5400.0
        self.frame.to_csv(self.path, index=False)

    def test_only_initial_column_changes_and_input_is_not_mutated(self):
        before = self.inputs.pipes.copy(deep=True)
        other = apply_initial_temperatures(self.inputs, self.path)
        self.assertIsNot(other, self.inputs)
        pd.testing.assert_frame_equal(self.inputs.pipes, before)
        pd.testing.assert_frame_equal(
            other.pipes.drop(columns="initial_T_C"), before.drop(columns="initial_T_C")
        )
        self.assertTrue(
            (other.pipes.loc[other.pipes.element_type == "pipe", "initial_T_C"] == 31.25).all()
        )
        self.assertIs(other.patterns, self.inputs.patterns)
        self.assertIs(other.valves, self.inputs.valves)

    def test_boolean_snapshot_columns_cannot_set_temperatures_or_time(self):
        for field in ("initial_T_C", "initial_pipe_wall_T_C", "snapshot_time_s"):
            with self.subTest(field=field):
                frame = self.frame.copy()
                frame[field] = True
                frame.to_csv(self.path, index=False)
                with self.assertRaisesRegex(ValueError, field):
                    apply_initial_temperatures(self.inputs, self.path)

    def test_missing_unknown_duplicate_and_empty_ids_are_rejected(self):
        candidates = [
            self.frame.iloc[:-1],
            pd.concat([self.frame, self.frame.iloc[[0]].assign(ID="UNKNOWN")]),
            pd.concat([self.frame, self.frame.iloc[[0]]]),
            self.frame.assign(ID=[""] + list(self.frame.ID.iloc[1:])),
        ]
        for candidate in candidates:
            with self.subTest(ids=candidate.ID.tolist()):
                candidate.to_csv(self.path, index=False)
                with self.assertRaises(ValueError):
                    apply_initial_temperatures(self.inputs, self.path)

    def test_nonfinite_nonnumeric_and_wrong_column_are_rejected(self):
        for value in ["nan", "inf", "bad", ""]:
            frame = self.frame.copy()
            frame["initial_T_C"] = frame.initial_T_C.astype(object)
            frame.iloc[0, frame.columns.get_loc("initial_T_C")] = value
            frame.to_csv(self.path, index=False)
            with self.subTest(value=value), self.assertRaises(ValueError):
                apply_initial_temperatures(self.inputs, self.path)
        self.frame.rename(columns={"initial_T_C": "initial_T_K"}).to_csv(self.path, index=False)
        with self.assertRaisesRegex(ValueError, "requires ID and initial_T_C"):
            apply_initial_temperatures(self.inputs, self.path)

    def test_wrong_types_or_mixed_snapshot_times_are_rejected(self):
        for column, value in [("element_type", "heater"), ("snapshot_time_s", 12.0)]:
            frame = self.frame.copy()
            frame.iloc[0, frame.columns.get_loc(column)] = value
            frame.to_csv(self.path, index=False)
            with self.subTest(column=column), self.assertRaises(ValueError):
                apply_initial_temperatures(self.inputs, self.path)

    def test_source_and_heater_setpoints_cannot_be_overridden(self):
        for kind in ["boundary", "heater"]:
            frame = self.frame.copy()
            frame.loc[frame.element_type == kind, "initial_T_C"] = 50.0
            frame.to_csv(self.path, index=False)
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(ValueError, "cannot change prescribed"),
            ):
                apply_initial_temperatures(self.inputs, self.path)

    def test_no_snapshot_keeps_workbook_behaviour_and_minimal_csv_is_supported(self):
        self.assertIs(apply_initial_temperatures(self.inputs), self.inputs)
        self.frame[["ID", "initial_T_C"]].to_csv(self.path, index=False)
        other = apply_initial_temperatures(self.inputs, self.path)
        self.assertEqual(other.pipes.loc["PH", "initial_T_C"], 31.25)

    def test_actual_initial_bulk_values_are_used_without_integrating_heat(self):
        other = apply_initial_temperatures(self.inputs, self.path)
        run = run_coupled(self.wn, other, self.props, duration_s=0, time_step_s=1, note=None)
        self.assertEqual(run.summary["thermal_transport_steps"], 0)
        self.assertEqual(run.temperatures["links"][0]["PH"], 31.25)
        self.assertEqual(run.temperatures["links"][0]["SOURCE"], 6.0)
        self.assertEqual(run.temperatures["links"][0]["HWH_1"], 70.0)

    def test_workbook_temperatures_are_sufficient_for_a_cold_start(self):
        initial = self.inputs.pipes.loc["PH", "initial_T_C"]
        run = run_coupled(self.wn, self.inputs, self.props, duration_s=0, time_step_s=1, note=None)
        self.assertEqual(run.temperatures["links"][0]["PH"], initial)
